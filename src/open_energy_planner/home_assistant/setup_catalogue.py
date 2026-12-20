"""Admit HA setup discovery and reconcile current domain ownership without platform installation."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from aiohttp import web

from open_energy_planner.demand.calculation.model import EnergyTerm
from open_energy_planner.home_assistant.catalogue import (
    BATTERY_ENERGY_FIELDS,
    MAX_CATALOGUE_REQUEST_BYTES,
    MAX_ENTITY_ID_LENGTH,
)
from open_energy_planner.home_assistant.names import source_names
from open_energy_planner.home_assistant.solar_panels import (
    PanelSettings,
    PanelState,
    automatic_panel_settings,
    follow_panels,
    panel_settings,
)
from open_energy_planner.installation.api import catalogue as installation_catalogue
from open_energy_planner.installation.storage import sources
from open_energy_planner.notifications.model import NoticeText, Notification, Severity
from open_energy_planner.storage.writes import complete_write

if TYPE_CHECKING:
    from asyncio import Lock

    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.contracts.storage import ContractStore
    from open_energy_planner.demand.runtime import DemandRuntime
    from open_energy_planner.home_assistant.catalogue import HACatalogue
    from open_energy_planner.home_assistant.observations import SourceConfiguration
    from open_energy_planner.installation.storage import InstallationStore
    from open_energy_planner.planning import InputSnapshot
    from open_energy_planner.solar.runtime import SolarRuntime


PANEL_CHANGE_NOTICE_MINUTES = 5
_LOGGER = logging.getLogger(__name__)


def panel_summary(source):
    """Describe the accepted physical planes without exposing provider credentials or location."""
    return ", ".join(
        f"{panel.capacity_w:g} Wp at {panel.azimuth:g}° with {panel.tilt:g}° tilt"
        for panel in source.geometry
    )


def _matches_retained_battery(battery, hint):
    """Match the Energy meter or use legacy sensor matching for an unbound battery."""
    if hint["energy_entity"] == battery.energy_entity:
        return True
    if battery.energy_entity is not None:
        return False
    return hint["soc_entity"] == battery.soc_entity or hint["power_entity"] == battery.power_entity


def _retained_batteries(batteries, hints):
    """Bind retained settings to current Energy meters before applying supplied battery properties."""
    retained = []
    for battery in batteries:
        hint = next(
            (
                battery_item
                for battery_item in hints["batteries"]
                if _matches_retained_battery(battery, battery_item)
            ),
            None,
        )
        if hint:
            fields = {"energy_entity": hint["energy_entity"]}
            if "capacity_kwh" in hint and all(
                hint.get(key) is not None for key in BATTERY_ENERGY_FIELDS
            ):
                fields.update({key: hint[key] for key in BATTERY_ENERGY_FIELDS})
                fields["power_inverted"] = False
            retained.append(replace(battery, **fields))
    return retained


def _confirmable_source(identity, available):
    """Check that the configured source has a supported current descriptor."""
    if not isinstance(identity, str) or len(identity) > MAX_ENTITY_ID_LENGTH:
        return False
    return (
        identity.partition(".")[0] in ("sensor", "binary_sensor", "water_heater", "climate")
        and identity in available
    )


class _DiscoveryInputs(Protocol):
    """The observation capability borrowed from the app's composition root."""

    configuration: SourceConfiguration | None
    current_snapshot: InputSnapshot | None
    configuration_issue: Callable[[], str | None]

    def install_configuration(self, configuration: SourceConfiguration) -> None:
        """Install the source bindings after their configuration was stored."""

    def invalidate(self, reason: str) -> None:
        """Revoke planning readiness when source ownership changes."""

    async def refresh_async(self) -> None:
        """Refresh readiness after applying confirmed source ownership."""


@dataclass(eq=False, repr=False, kw_only=True)
class SetupDiscovery:
    """Reconcile authenticated HA metadata under the caller's shared configuration lock."""

    catalogue: HACatalogue
    installation: InstallationStore
    demand: DemandRuntime
    solar: SolarRuntime
    lock: Lock
    live: _DiscoveryInputs | None
    persist: Callable[..., Awaitable[None]]
    required: bool
    contracts: ContractStore | None
    appliances: ApplianceService | None
    source_entities: Callable[[], list[str]]
    panel_changes: dict = field(default_factory=dict, init=False)

    def panel_settings(self):
        """Present last-known ownership separately from whether fresh metadata is currently readable."""
        now = datetime.now(UTC)
        current = self.catalogue.current(now)
        sources = (
            {source.entity_id: source for source in self.solar.configuration.sources}
            if self.solar.configuration
            else {}
        )
        entities = set(sources)
        if current["data"]:
            entities.update(current["data"]["suggestions"]["solar_sources"])
        result = {}
        for entity in sorted(entities):
            source = sources.get(entity)
            settings = panel_settings(current, entity, source)
            if source and follow_panels(source, settings) != source:
                settings = PanelSettings(PanelState.UNAVAILABLE, source.ha_imports)
            result[entity] = settings.document()
            if settings.state == PanelState.MANUAL_OVERRIDE:
                result[entity]["automatic"] = automatic_panel_settings(
                    current, entity, source
                ).document()
        return result

    def panel_notifications(self):
        """Show current synchronization outages and short acknowledged ownership-change notices."""
        now = datetime.now(UTC)
        settings = self.panel_settings()
        self.panel_changes = {
            entity: (until, notice)
            for entity, (until, notice) in self.panel_changes.items()
            if entity in settings and now < until
        }
        names = source_names(self.catalogue.value)
        result = [notice for until, notice in self.panel_changes.values()]
        for entity, status in settings.items():
            if status["state"] == PanelState.UNAVAILABLE:
                result.append(
                    Notification(
                        "solar-panels:unavailable:" + entity,
                        "solar_panel_settings_unavailable",
                        NoticeText(
                            "Panel settings unavailable: " + names.get(entity, "Solar production"),
                            (
                                "Panel settings could not be refreshed. Last accepted settings are retained. "
                                if self.solar.configuration
                                and any(
                                    source.entity_id == entity
                                    for source in self.solar.configuration.sources
                                )
                                else "No panel settings have been accepted yet. Waiting for complete Home Assistant settings. "
                            )
                            + "Home Assistant remains in control. The connection is retried on the next configuration refresh.",
                            "View panel settings",
                            "/setup",
                        ),
                    )
                )
        return tuple(result)

    def record_panel_changes(self, before, after):
        """Announce accepted transitions only after the shared store acknowledges the new configuration."""
        now = datetime.now(UTC)
        names = source_names(self.catalogue.value)
        previous = {source.entity_id: source for source in before.sources}
        for source in after.sources:
            old = previous[source.entity_id]
            if (old.panels, old.ha_imports) == (source.panels, source.ha_imports):
                continue
            if source.ha_imports:
                message = "Home Assistant panel settings are now followed. "
                if not old.ha_imports:
                    message += "Previous manual settings: " + panel_summary(old) + ". "
                message += "Current settings: " + panel_summary(source) + "."
                code = "solar_panel_settings_following"
            else:
                message = (
                    "The solar forecast link was removed in Home Assistant. "
                    "The last accepted panel settings are retained. You can now edit them manually."
                )
                code = "solar_panel_settings_manual"
            self.panel_changes[source.entity_id] = (
                now + timedelta(minutes=PANEL_CHANGE_NOTICE_MINUTES),
                Notification(
                    "solar-panels:changed:" + source.source_id,
                    code,
                    NoticeText(
                        "Panel settings changed: "
                        + names.get(source.entity_id, "Solar production"),
                        message,
                        "View panel settings",
                        "/setup",
                        Severity.INFO,
                    ),
                    auto_clear_minutes=PANEL_CHANGE_NOTICE_MINUTES,
                ),
            )
            _LOGGER.info(
                "Solar panel settings synchronized (%s). Forecast inputs were updated.", code
            )

    async def reconcile(self):
        """Archive source removals and balance updates without inventing device ratings.

        Apply the discovered HA timezone to demand configuration and bonus clocks.
        Persist affected settings. Changed bonus clocks receive a new recorded_at.
        Original contract revisions and plans remain immutable."""
        hints = self.catalogue.value["suggestions"]
        if hints["energy_status"] != "ready":
            return
        await self._reconcile_contract_timezone()
        await self._reconcile_solar(hints)
        await self._reconcile_installation(hints)
        await self._reconcile_demand(hints)

    async def _reconcile_contract_timezone(self):
        """Persist a new bonus-clock revision when Home Assistant timezone changes."""
        if self.contracts and self.contracts.current:
            current = self.contracts.current
            bonuses = tuple(
                replace(rule, timezone=self.catalogue.value["timezone"]) for rule in current.bonuses
            )
            if bonuses != current.bonuses:
                await self.persist(
                    self.contracts.save,
                    replace(current, recorded_at=datetime.now(UTC), bonuses=bonuses),
                )

    async def _reconcile_solar(self, hints):
        """Retain Energy-owned production sources and record panel changes after commit."""
        current = self.solar.store.current
        if not current:
            return
        retained = tuple(
            follow_panels(
                source_item,
                panel_settings(
                    self.catalogue.current(datetime.now(UTC)),
                    source_item.entity_id,
                    source_item,
                ),
            )
            for source_item in current.sources
            if source_item.entity_id in hints["solar_sources"]
        )
        inverter_ids = {source_item.inverter_id for source_item in retained}
        candidate = replace(
            current,
            sources=retained,
            inverters=tuple(
                inverter for inverter in current.inverters if inverter.inverter_id in inverter_ids
            ),
        )
        if candidate == current:
            return
        try:
            await self.persist(self.solar.save_configuration, candidate, contract_input=False)
        finally:
            # A drained write can become authoritative before cancellation propagates.
            if self.solar.configuration == candidate:
                self.record_panel_changes(current, candidate)

    async def _reconcile_installation(self, hints):
        """Retain current grid and battery bindings, then install their acknowledged revision."""
        if self.installation.current:
            current = self.installation.current
            retained = _retained_batteries(current.batteries, hints)
            grid_fields = {}
            if hints.get("grid_power_entities"):
                grid_fields = {
                    "grid_power_entity": hints["grid_power_entities"][0],
                    "additional_grid_power_entities": tuple(hints["grid_power_entities"][1:]),
                    "grid_power_inverted": False,
                    "grid_export_entity": hints["grid_export"],
                    "additional_grid_export_entities": tuple(
                        hints.get("settlement", {}).get("exports", [])[1:]
                    ),
                }
            candidate = replace(
                current,
                **grid_fields,
                batteries=tuple(retained),
                inverters=tuple(
                    inverter
                    for inverter in current.inverters
                    if any(
                        battery_settings.inverter_id == inverter.inverter_id
                        for battery_settings in retained
                    )
                ),
            )
            if candidate != current:
                await self.persist(
                    self.installation.save,
                    candidate,
                    lambda value: self.live.install_configuration(sources(value)),
                )

    async def _reconcile_demand(self, hints):
        """Keep household balance and timezone synchronized with the accepted Energy catalogue."""
        if self.demand.store.current:
            candidate = replace(
                self.demand.store.current,
                terms=tuple(EnergyTerm(**energy_term) for energy_term in hints["terms"]),
                timezone=self.catalogue.value["timezone"],
            )
            if candidate != self.demand.store.current:
                await self.persist(self.demand.save_configuration, candidate, contract_input=False)

    async def discovery(self, request):
        """Accept metadata and compact Recorder endpoints from the integration, never HA credentials or raw state history."""
        if self.live is None:
            raise web.HTTPConflict(text="Setup discovery requires Home Assistant mode")
        try:
            body = await request.clone(client_max_size=MAX_CATALOGUE_REQUEST_BYTES).json()
            async with self.lock:
                if isinstance(body, dict) and set(body) == {"confirmed_revision"}:
                    self._confirm_catalogue(body)
                    return web.json_response({"accepted": True})
                if isinstance(body, dict) and set(body) == {"refresh_failed"}:
                    self.catalogue.fail_refresh(body["refresh_failed"])
                    return web.json_response({"accepted": True})
                body = self.catalogue.receive_page(body, datetime.now(UTC))
                if body is None:
                    return web.json_response({"accepted": False})
                result = await self._apply_catalogue(body)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid setup discovery") from None
        return web.json_response(result)

    def _confirm_catalogue(self, body):
        """Accept an unchanged revision only while all configured sources still have metadata."""
        identities = self.source_entities()
        available = {
            entity["entity_id"] for entity in (self.catalogue.value or {}).get("entities", ())
        }
        if not isinstance(identities, list) or not all(
            _confirmable_source(identity, available) for identity in identities
        ):
            raise ValueError("Current sources require fresh discovery")
        self.catalogue.confirm(body["confirmed_revision"], datetime.now(UTC))

    async def _apply_catalogue(self, body):
        """Apply a complete catalogue while the caller holds the setup lock.

        Reset learned-demand selection when the consumer configuration version
        changes. Reconcile persisted settings before refreshing live state and
        returning the revision and any provisionable devices. Defer cancellation
        reported by the completed appliance write until after the live refresh.
        """
        self.catalogue.receive(body, datetime.now(UTC))
        consumer_version = self.demand.consumers.version
        self.demand.consumers.sync(body)
        if self.demand.consumers.version != consumer_version:
            self.demand.select_learned(False)
            self.demand.candidate = None
            self.demand.candidate_features = "consumers:" + self.demand.consumers.version
        cancellation = None
        if self.appliances is not None:
            cancellation = await complete_write(self.appliances.sync_sources)
        issue = self.live.configuration_issue()
        if issue:
            self.live.invalidate(issue)
        await self.reconcile()
        await self.live.refresh_async()
        if cancellation:
            raise cancellation
        return {
            "accepted": True,
            "configuration_issue": self.live.configuration_issue(),
            "config_revision": self.live.configuration.revision
            if self.live.configuration
            else "demo-1",
            "devices": self.catalogue.devices(
                installation_catalogue(self.installation, self.solar, self.live.current_snapshot)
            )
            if self.required or self.installation.current is not None
            else None,
        }
