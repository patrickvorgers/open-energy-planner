"""Assemble the shared HTTP snapshot for app reads and installation save responses."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from aiohttp import web

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.cycles.service import ApplianceView
from open_energy_planner.appliances.cycles.start_authority import StartAuthority
from open_energy_planner.appliances.forecasting import ConsumerView
from open_energy_planner.build_info import RELEASE
from open_energy_planner.demand.basis import forecast_usable as demand_usable
from open_energy_planner.home_assistant.market_prices import price_request
from open_energy_planner.home_assistant.observation_wire import (
    configuration_document,
    observation_status,
)
from open_energy_planner.home_assistant.routes import authorized_recorder_peer
from open_energy_planner.home_assistant.source_choices import configured_sources
from open_energy_planner.installation.api import catalogue as installation_catalogue
from open_energy_planner.installation.api import warnings as installation_warnings
from open_energy_planner.installation.storage import document as installation_document
from open_energy_planner.runtime.diagnostics.http import phase, timed_lock, timed_thread
from open_energy_planner.runtime.diagnostics.measurement_outages import (
    configured_availability_sources,
)
from open_energy_planner.solar.basis import forecast_usable as solar_usable
from open_energy_planner.solar.runtime import learning_document
from open_energy_planner.storage.writes import complete_write

HA_GRID_FIELDS = (
    "grid_power_entity",
    "grid_power_inverted",
    "grid_export_entity",
    "import_limit_w",
    "export_limit_w",
)


def _defer_history_request(document, live, usable):
    """Do not offer a new optional Recorder batch while the optimizer owns the foreground."""
    if live and usable and live.background_work.planning.is_set():
        return {**document, "request": None}
    return document


def monthly_peak_offer(installation, live, now, paired_peer):
    """Offer optional grid history only between planning rounds."""
    if not paired_peer:
        return {}
    settings = installation.current
    if settings is None or settings.monthly_peak_target_kw is None or settings.monthly_peak_entity:
        return {"monthly_peak_history_pending": False}
    if (
        not (live and live.report and live.report.location)
        or live.background_work.planning.is_set()
    ):
        return {}
    offer = installation.monthly_peak.recorded.request(settings, now, live.report.location.timezone)
    return {"monthly_peak_request": offer, "monthly_peak_history_pending": bool(offer)}


def device_catalogue(installation, solar, setup, installation_basis, synthetic_batteries, live):
    """Resolve configuration, Energy membership and synthetic capabilities consistently."""
    devices = installation_catalogue(installation, solar, live.current_snapshot if live else None)
    if installation_basis or installation.current is not None:
        devices = setup.devices(devices)
    if devices is not None:
        return devices
    return (
        []
        if live
        else [
            {
                "id": unit.device_id,
                "kind": "battery",
                "name": "Battery",
                "configured": True,
                "can_follow_grid": unit.can_follow_grid,
            }
            for unit in synthetic_batteries
        ]
    )


@dataclass(frozen=True, eq=False)
class SnapshotProjection:
    """Own bound read inputs for one capture, with no references to mutable services."""

    document: dict
    demand_document: Callable[[], dict]
    consumers: ConsumerView
    appliances: ApplianceView
    solar_learning: dict
    plan: dict | None
    enabled: bool
    ha_requests: bool
    captured_at: datetime

    def project(self):
        """Render forecast series, appliance evidence and plan commands off the event loop."""
        document = {
            **self.document,
            "demand": self.demand_document(),
            "appliances": self.appliances.document(self.captured_at, self.enabled, self.plan),
        }
        if self.ha_requests:
            document["consumers"] = self.consumers.ha_projection(self.captured_at)
            return document
        return {
            **document,
            "plan": {
                key: value
                for key, value in self.plan.items()
                if key
                not in {
                    "reference_forecast",
                    "reference_forecast_issue",
                    "comparison_bindings",
                    "comparison_names",
                    "comparison_generated_names",
                }
            }
            if self.plan
            else None,
            "consumers": self.consumers.document(now=self.captured_at),
            "solar": {**self.document["solar"], "learning": learning_document(self.solar_learning)},
        }

    def valid_plan_at(self, now):
        """Use the published command deadline without mutating an archived plan."""
        return self.plan is not None and now < instant(self.plan["valid_until"])

    def can_respond(self, authority: StartAuthority, current_appliances, state_locked, document):
        """Reject superseded plans or start requests after asynchronous preparation."""
        if self.plan is not authority.plan or self.enabled != authority.enabled:
            return False
        return all(
            not state_locked
            and self.appliances.same_inputs(current_appliances)
            and self.valid_plan_at(authority.now)
            and authority.now < instant(row["request"]["expires_at"])
            for row in document["appliances"]["devices"]
            if row["request"]
        )


def _split_settlement_offers(settlement):
    """Expose the optional inventory job independently on the paired HA snapshot."""
    cash, pending = settlement
    if not cash or "inventory_offer" not in cash:
        return cash, pending, None
    cash = dict(cash)
    inventory = cash.pop("inventory_offer")
    return cash or None, pending, inventory


def create_snapshot_handler(
    *,
    lock,
    now,
    source,
    repository,
    settlement_requests,
    savings_runtime,
    live,
    current_prices,
    contract_api,
    bonus_counters,
    forecast_history_request,
    demand,
    appliances,
    ev,
    solar,
    thermal,
    installation,
    installation_basis,
    setup_catalogue,
    synthetic_batteries,
    planner,
):
    """Bind the snapshot to app-owned services and return its shared request handler.

    Sample the clock and the active price runtime on each use. Keep settlement
    outside the app lock. Refresh and capture state under it before projecting and encoding.
    """

    settlement_request, cached_settlement_request = settlement_requests

    async def snapshot(request, *, ha_requests=False):
        """Read cached settlement for HA, or await fresh settlement for the full snapshot."""
        settlement = None, None
        if not ha_requests:
            async with timed_lock(request, "snapshot_capture_wait", lock):
                pending_settlement = settlement_request()
            with phase(request, "snapshot_settlement"):
                settlement = await pending_settlement, None
        async with timed_lock(request, "snapshot_state_wait", lock):
            if ha_requests:
                settlement = cached_settlement_request()
            else:
                with phase(request, "snapshot_appliance_tick"):
                    cancellation = await complete_write(
                        appliances.tick,
                        now(),
                        repository.state["enabled"],
                        repository.state["plan"],
                    )
                    if cancellation is not None:
                        raise cancellation
                if live:
                    with phase(request, "snapshot_live_refresh"):
                        await live.refresh_async()
            projection = capture_projection(request, settlement, now(), ha_requests=ha_requests)
        while True:
            document = await timed_thread(
                request, "snapshot_document_queue", "snapshot_document", projection.project
            )
            response = await timed_thread(
                request, "snapshot_json_queue", "snapshot_json", web.json_response, document
            )
            state = repository.state
            current_appliances = lock.settings.appliances
            state_locked = lock.locked()
            authority = StartAuthority(now(), state["enabled"], state["plan"])
            if projection.can_respond(authority, current_appliances, state_locked, document):
                return response
            async with timed_lock(request, "snapshot_state_wait", lock):
                if ha_requests:
                    settlement = cached_settlement_request()
                projection = capture_projection(request, settlement, now(), ha_requests=ha_requests)

    def capture_demand(request, now, ha_requests):
        """Capture demand's peer history offer or operator forecast under the source owner."""
        with phase(request, "snapshot_demand"):
            if not ha_requests:
                return demand.capture_document(now, include_consumer_request=True)
            return partial(
                dict,
                _defer_history_request(
                    demand.ha_history(now),
                    live,
                    demand_usable(demand.configuration, demand.forecast, now),
                ),
            )

    def capture_solar(now, ha_requests):
        """Defer optional solar learning only when its current forecast is usable."""
        if not ha_requests:
            return solar.document(now, include_learning=False)
        usable = solar.configuration and solar_usable(
            solar.configuration, solar.forecast, solar.location, now
        )
        return _defer_history_request(solar.ha_history(now), live, usable)

    def capture_projection(request, settlement, now, *, ha_requests):
        """Capture bounded state on its owner and borrow only immutable/replaced values."""
        settlement_offer, settlement_pending, inventory_offer = _split_settlement_offers(settlement)
        with phase(request, "snapshot_bonus_history"):
            pending_history = contract_api.history_request()
        with phase(request, "snapshot_forecast_history"):
            quality_request, quality_pending = (
                forecast_history_request(now) if source == "home_assistant" else (None, False)
            )
        demand_document = capture_demand(request, now, ha_requests)
        background_paused = bool(ha_requests and live and live.background_work.planning.is_set())
        if background_paused:
            settlement_offer = quality_request = inventory_offer = None
        with phase(request, "snapshot_projection_capture"):
            devices = device_catalogue(
                installation, solar, setup_catalogue, installation_basis, synthetic_batteries, live
            )
            document = {
                "release": RELEASE,
                **({"background_paused": True} if background_paused else {}),
                "settlement_request": settlement_offer,
                **({"battery_inventory_request": inventory_offer} if inventory_offer else {}),
                **monthly_peak_offer(
                    installation, live, now, ha_requests and authorized_recorder_peer(request)
                ),
                "settlement_history_pending": settlement_pending,
                "savings_status": {
                    "issue": savings_runtime.issue,
                    "action_required": savings_runtime.attention,
                },
                "instance_id": repository.state["instance_id"],
                "source": source,
                "tariff_script_request": contract_api.tariff_script_request(now)
                if ha_requests and authorized_recorder_peer(request)
                else None,
                "market_price_request": price_request(current_prices(), now)
                if source == "home_assistant" and not contract_api.external_tariff_script
                else None,
                "forecast_quality_request": quality_request,
                "forecast_quality_history_pending": quality_pending,
                "ev": ev.document(
                    now,
                    (setup_catalogue.value or {}).get("timezone", "UTC"),
                    setup_catalogue.value,
                    repository.state["plan"],
                ),
                "solar": capture_solar(now, ha_requests),
                "thermal": thermal.document(now, setup_catalogue.value, repository.state["plan"]),
                "installation": capture_installation(devices, now, ha_requests=ha_requests),
                "bonus_history": capture_bonus_history(pending_history),
            }
            if ha_requests and live:
                document["measurement_health_sources"] = sorted(
                    {
                        entity
                        for entities in configured_availability_sources(
                            installation.current,
                            solar.configuration,
                            demand,
                            setup_catalogue.value,
                            ev.state,
                            thermal.state,
                        ).values()
                        for entity in entities
                    }
                )
            if not ha_requests:
                document = capture_dashboard(document)
        return SnapshotProjection(
            document,
            demand_document,
            demand.consumers.read_view(),
            appliances.read_view(),
            {} if ha_requests else dict(solar.learning),
            repository.state["plan"],
            repository.state["enabled"],
            ha_requests,
            now,
        )

    def capture_installation(devices, now, *, ha_requests):
        """Limit peer settings to grid capabilities and keep the operator's full settings."""
        settings = installation.current
        configuration = (
            {name: getattr(settings, name) for name in HA_GRID_FIELDS}
            if ha_requests and settings is not None
            else installation_document(settings)
        )
        return {
            "configuration": configuration,
            "issue": installation.issue,
            "devices": devices,
            "warnings": installation_warnings(installation, solar),
            "setup_discovery_requested": setup_catalogue.refresh_status()["id"],
            "setup_source_entities": configured_sources(
                live.configuration if live else None, ev.state, thermal.state
            ),
            "source_choices_requested": setup_catalogue.choices.pending(now),
        }

    def capture_bonus_history(pending):
        """Resolve the current bonus history request and the counter's issue priority."""
        return {
            "request": {**pending.document(), "version": pending.version} if pending else None,
            "issue": bonus_counters.issue or (contract_api.history_issue if pending else None),
        }

    def capture_dashboard(document):
        """Add operator state and diagnostics excluded from requests by the HA peer."""
        configuration = live.configuration if live else None
        return {
            **repository.state,
            **document,
            "config_revision": configuration.revision if configuration else "demo-1",
            "measurement_config": configuration_document(configuration) if configuration else None,
            "observations": observation_status(configuration, live.report) if live else None,
            "plan_invalidated": bool(live and repository.state["plan"] is None),
            "planning": {
                "status": planner.status,
                "reason": planner.reason,
                "requested_snapshot_id": planner.latest.snapshot_id if planner.latest else None,
            },
        }

    return snapshot
