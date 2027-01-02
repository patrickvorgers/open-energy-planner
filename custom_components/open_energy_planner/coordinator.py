"""Own local command validity and independent HA data exchange."""

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus
from time import monotonic
from uuid import uuid4

from aiohttp import ClientError, ClientResponseError, ServerFingerprintMismatch
from homeassistant.components import persistent_notification
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    RESTART_EXIT_CODE,
)
from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .appliance_history import RETRY_SECONDS, synchronize
from .appliance_live import ApplianceLiveReports
from .catalogue_discovery import CatalogueDiscovery
from .client import (
    AuthenticationError,
    ForecastHistoryStaleError,
    InstallationMismatchError,
    ReleaseMismatchError,
    SupersededInstallationExchangeError,
)
from .command_projection import command_event, guard_local_commands
from .const import DOMAIN, RELEASE, projection_id, release_number
from .history import HistoryBridge
from .market_prices import MarketPriceBridge
from .monthly_peak import MonthlyPeakBridge
from .observation_bridge import ObservationBridge
from .observation_push import ObservationPush
from .plan_status_watch import watch_plan_status
from .protocol import RevokedPlan, Schedule, identifier, timestamp
from .service_projection import service_devices, service_grid_configuration
from .settlement import SettlementBridge, SettlementCaptureError
from .snapshot_notifications import select_snapshot_notification
from .solar_forecasts import SolarForecastBridge
from .tariff_scripts import TariffScriptBridge

CATALOGUE_RETRY_MINUTES = 5
CATALOGUE_CONFIRM_SECONDS = 60
SOLAR_FORECAST_REFRESH_MINUTES = 5
PLAN_WATCH_RETRY_SECONDS = 5
SERVICE_REQUEST_INTERVAL_SECONDS = 15
STARTUP_MEASUREMENT_GRACE_SECONDS = 60
HISTORY_FAILURE_WARNING_SECONDS = 300
FORECAST_HISTORY_ENDPOINT = "/v1/forecast-quality/history"
HISTORY_ERROR_REASONS = {
    ForecastHistoryStaleError: "request changed",
    SettlementCaptureError: "Recorder evidence unavailable",
}
PLAN_CONNECTION_ISSUES = {
    "installation_identity_changed",
    "release_mismatch",
    "supervisor_reconnecting",
    "authentication_failed",
    "identity_changed",
    "synchronization_failed",
}


_LOGGER = logging.getLogger(__name__)


def _measurement_notice_issues(observations, running, grace_until):
    """Offer measurement recovery advice only after the Core startup grace."""
    if not running or monotonic() < grace_until:
        return []
    return (observations or {}).get("issues", [])


def _plan_status_fields(status):
    """Validate the authoritative status fields before any local state changes."""
    if status.get("release") != RELEASE:
        raise ReleaseMismatchError("Plan status release mismatch")
    enabled = status.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("Invalid plan enable state")
    revision = identifier(status.get("config_revision"))
    measurements_required = status.get("measurements_required")
    if type(measurements_required) is not bool:
        raise ValueError("Invalid measurement requirement")
    plan_id = status.get("plan_id")
    if plan_id is not None:
        identifier(plan_id)
    suspended = _plan_status_suspension(status, enabled and plan_id is None)
    _validate_command_retention(status, enabled and plan_id is None and not suspended)
    return enabled, revision, measurements_required, plan_id, suspended


def _validate_command_retention(status, allowed):
    """Permit retention only when the app is enabled and no offer is available."""
    retain = status.get("retain_local_commands", False)
    if type(retain) is not bool or (retain and not allowed):
        raise ValueError("Invalid local command retention")


def _plan_status_suspension(status, allowed):
    """Admit temporary suspension only while enabled and without an authorized plan."""
    suspended = status.get("command_suspended", False)
    if type(suspended) is not bool or (suspended and not allowed):
        raise ValueError("Invalid temporary command suspension")
    return suspended


def _expected_command_devices(plan, devices, ev_points):
    """Build the permitted plan membership from installation capabilities and frozen work."""
    expected = {
        device_item["id"]: device_item["kind"]
        for device_item in devices
        if device_item.get("configured", True)
        and (device_item["kind"] == "battery" or device_item.get("can_curtail", True))
    }
    ev_points = {point["id"]: point for point in ev_points}
    for work in plan.get("ev_context", {}).get("work", []):
        point = ev_points.get(work["point_id"])
        if not point or point["control"] == "read_only":
            raise ValueError("Plan uses an unconfigured charge point")
        expected[work["point_id"]] = "ev"
    # The immutable plan owns thermal membership. Protocol parsing
    # validates its complete context. Optional metadata faults or
    # changed bindings suppress only each heater's local guard.
    for heater in plan.get("thermal_context", {}).get("devices", []):
        expected[heater["id"]] = "thermal"
    return expected


class PlanCoordinator:
    """Own HA enable intent, the command projection and independent data exchange timers."""

    def __init__(self, hass, entry, client):
        """Initialize entry-local state, storage, listeners and the synchronization lock."""
        self.hass, self.entry, self.client = hass, entry, client
        self.schedule = Schedule()
        self.pending_command_ack = None
        self.store = Store(hass, 1, f"{DOMAIN}.{projection_id(entry)}")
        self.listeners = []
        self.projection = self.schedule.project(dt_util.utcnow())
        self.boundary_cancel = None
        self.plan_watch_task = None
        self.startup_cancel = None
        self.measurement_grace_until = 0.0
        self.history_failures = {}
        self.settlement_history_start = None
        self.shutdown_cancel = None
        self.lock = asyncio.Lock()
        self.services_lock = asyncio.Lock()
        self.observations_lock = asyncio.Lock()
        self.service_cancel = None
        self.observation_task = None
        self.pending_enabled = None
        self.issue = None
        self.notification_message = None
        self.marketplace_app_version = None
        self.release_mismatch_app_version = None
        self.planning_status = None
        self.closed = False
        self.observation_bridge = None
        self.observation_generation = 0
        self.observation_push = ObservationPush(
            self._subscribe_observation_sources, self.sync_observations
        )
        self.observations = None
        self.service_diagnostics = {}
        self.devices = None
        self.consumer_forecasts = {}
        self.appliances = {}
        self.measurement_health_sources = ()
        self.appliance_history_attempts = {}
        self.appliance_history_task = None
        self.appliance_raw_history_future = None
        self.appliance_observer_session = str(uuid4())
        self.appliance_history_cancel = None
        self.appliance_live = None
        self.solar_feedback_task = None
        self.solar_feedback_attempts = {}
        self.solar_feedback_reads = {}
        self.ev = {}
        self.ev_intent_generation = 0
        self.ev_writes_pending = 0
        self.ev_sessions = {}
        self.ev_continuation_blocks = {}
        self.ev_startup = {}
        self.ev_watch = ()
        self.ev_cancel = None
        self.thermal = {}
        self.thermal_watch = ()
        self.thermal_cancel = None
        self.thermal_report_cancel = None
        self.grid_configuration = None
        self.catalogue_sent = None
        self.catalogue_request = None
        self.catalogue_discovery = CatalogueDiscovery(hass)
        self.catalogue_context = None
        self.choice_requests = set()
        self.catalogue_failed_at = None
        self.catalogue_confirmed_at = None
        self.catalogue_bindings_rejected = False
        self.solar_forecast_sent = None
        self.solar_forecast_attempted_at = None
        self.solar_forecast_generation = None
        self.history_bridge = HistoryBridge(hass)
        self.settlement_bridge = SettlementBridge(hass)
        self.monthly_peak_bridge = MonthlyPeakBridge(hass)
        self.demand_history_bridge = HistoryBridge(hass)
        self.forecast_history_bridge = HistoryBridge(hass)
        self.solar_history_bridge = HistoryBridge(hass)
        self.solar_forecast_bridge = SolarForecastBridge(hass)
        self.market_prices = MarketPriceBridge(hass)
        self.tariff_scripts = TariffScriptBridge(hass)

    async def load(self):
        """Restore enable/resume intent without blindly restoring a previously accepted plan."""
        saved = await self.store.async_load()
        if saved:
            self.schedule.enabled = saved.get("enabled", True)
            value = saved.get("resume_after")
            self.schedule.resume_after = timestamp(value) if value else None
        # Never blindly restore a plan: fetching and validating app state comes first.
        self.refresh()

    async def save(self):
        """Persist user intent and its resume boundary, excluding plans and transient measurements."""
        await self.store.async_save(
            {
                "enabled": self.schedule.enabled,
                "resume_after": self.schedule.resume_after.isoformat()
                if self.schedule.resume_after
                else None,
            }
        )

    @callback
    def subscribe(self, listener):
        """Register a projection listener and return its lifecycle unsubscribe callback."""
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    @callback
    def refresh(self, now=None):
        """Project current commands and schedule their next boundary without recalculating a plan.

        All virtual entities read the same projection. Emit a command event only when
        it changes, and replace the existing boundary timer rather than accumulating timers.
        """
        if self.closed:
            return
        now = now or dt_util.utcnow()
        previous = self.projection
        self.projection = self.schedule.project(now)
        guard_local_commands(self)
        self._publish_projection(previous)
        if self.boundary_cancel:
            self.boundary_cancel()
            self.boundary_cancel = None
        from .ev import next_continuation_boundary
        from .thermal import next_thermal_boundary

        boundaries = (
            self.schedule.next_refresh_boundary(now),
            next_thermal_boundary(self, now),
            next_continuation_boundary(self, now),
        )
        boundary = min((value for value in boundaries if value is not None), default=None)
        if boundary:
            self.boundary_cancel = async_track_point_in_utc_time(self.hass, self.refresh, boundary)
        self.watch_thermal()

    @callback
    def withdraw_ev_commands(self, point_ids):
        """Withdraw only the selected EV grants without projecting new commands."""
        previous = self.projection
        command = previous.command
        if command is None:
            return
        devices = tuple(
            replace(target, power_w=None)
            if target.kind == "ev" and target.device_id in point_ids
            else target
            for target in command.devices
        )
        self.projection = replace(previous, command=replace(command, devices=devices))
        self._publish_projection(previous)

    @callback
    def _publish_projection(self, previous):
        """Update native entities and emit a command event when the projection changed."""
        from .ev import record_requested_charging

        record_requested_charging(self, dt_util.utcnow())
        # All entity properties read this one immutable projection before any write.
        for listener in tuple(self.listeners):
            listener()
        if self.projection != previous:
            self.hass.bus.async_fire(f"{DOMAIN}_command", command_event(self))

    @callback
    def watch_thermal(self):
        """Refresh local heater guards on source changes. Command deadlines remain independent."""
        climates = self.thermal.get("climate_bindings", [])
        water = {row["buffer"]["temperature_entity"] for row in climates if "buffer" in row}
        states = (
            water
            | {row["climate_entity"] for row in climates}
            | {
                device[field]
                for device in self.thermal.get("devices", [])
                for field in ("temperature_entity", "power_entity")
            }
        )
        watches = (tuple(sorted(states)), tuple(sorted(water)))
        if watches == self.thermal_watch:
            return
        self.thermal_watch = watches
        if self.thermal_cancel:
            self.thermal_cancel()
        if self.thermal_report_cancel:
            self.thermal_report_cancel()

        @callback
        def changed(_event):
            """Refresh on a state change or a new report from a buffer thermometer."""
            self.refresh()

        self.thermal_cancel = (
            async_track_state_change_event(self.hass, states, changed) if states else None
        )
        self.thermal_report_cancel = (
            async_track_state_report_event(self.hass, water, changed) if water else None
        )

    async def set_enabled(self, value):
        """Apply explicit local intent immediately, persist it and synchronize with the app."""
        now = dt_util.utcnow()
        if value == self.schedule.enabled and self.pending_enabled is None:
            return
        if value:
            self.schedule.resume(now)
        else:
            self.schedule.pause(now)
        self.pending_enabled = value
        self.refresh()
        await self.save()
        await self.sync_plan()

    async def _publish_catalogue(self, now, *, force=False):
        """Publish one captured generation through the existing bounded transfer and acknowledge it.

        The caller owns the synchronization lock and failure recovery. Changes during
        preparation or HTTP transfer leave discovery dirty and locally unconfirmed.
        """
        if not self._catalogue_writable():
            return
        catalogue = await self.catalogue_discovery.capture(force=force, now=now)
        if not self._catalogue_writable() or catalogue is None:
            return
        generation = self.catalogue_discovery.captured_generation
        prepared = await self._prepare_current_catalogue(catalogue, generation)
        if prepared is None:
            return
        command_revision = self.schedule.config_revision
        membership = await self._send_catalogue_pages(prepared.pages)
        if membership is None or self.closed:
            return
        membership = self._current_catalogue_membership(membership, command_revision)
        if generation != self.catalogue_discovery.generation:
            self.catalogue_confirmed_at = None
            return membership
        self.catalogue_discovery.acknowledge(catalogue)
        self.catalogue_context = prepared
        self.catalogue_confirmed_at = now
        self.solar_forecast_sent = None
        self.solar_forecast_attempted_at = None
        return membership

    async def _prepare_current_catalogue(self, catalogue, generation):
        """Return prepared pages only while the captured source generation is writable."""
        from .catalogue_transfer import prepare_catalogue

        prepared = await self.hass.async_add_executor_job(prepare_catalogue, catalogue)
        if not self._catalogue_writable():
            return None
        if generation != self.catalogue_discovery.generation:
            self.catalogue_confirmed_at = None
            return None
        return prepared

    def _current_catalogue_membership(self, membership, requested_revision):
        """Keep a binding rejection if the current authority was requested or evaluated."""
        if not membership.get("configuration_issue"):
            return membership
        current = self.schedule.config_revision
        if current == requested_revision or current == membership["config_revision"]:
            return membership
        return {**membership, "configuration_issue": None}

    def _catalogue_writable(self):
        """Permit transfers only while the entry and its source bindings are usable."""
        return not self.closed and not self.catalogue_bindings_rejected

    async def _send_catalogue_pages(self, pages):
        """Send prepared pages in order and require acceptance of the completed snapshot."""
        for page in pages:
            if not self._catalogue_writable():
                return
            membership = await self.client.request("POST", "/v1/ha/catalogue", page)
        if membership.get("accepted") is not True:
            raise ValueError("Catalogue snapshot was not accepted")
        return membership

    async def _confirm_catalogue(self, now):
        """Confirm healthy watched metadata even when independent command transport fails.

        The app also checks current source bindings before advancing freshness.
        Changed watches and rejected bindings never authorize this fallback.
        """
        if not self._catalogue_confirmation_due(now):
            return
        generation = self.catalogue_discovery.generation
        try:
            await self.client.request(
                "POST",
                "/v1/ha/catalogue",
                {"confirmed_revision": self.catalogue_context.revision},
            )
            if self.closed:
                return
            if generation != self.catalogue_discovery.generation:
                self.catalogue_confirmed_at = None
                return await self._publish_catalogue(now)
            self.catalogue_confirmed_at = now
        except (
            AuthenticationError,
            InstallationMismatchError,
            ReleaseMismatchError,
            ServerFingerprintMismatch,
        ):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            if not self.closed:
                self.catalogue_discovery.repair()
                self.catalogue_failed_at = None
            _LOGGER.debug("Setup catalogue confirmation failed", exc_info=True)

    def _catalogue_confirmation_due(self, now):
        """Only a healthy, previously accepted catalogue can renew its freshness."""
        if not self._catalogue_writable() or self.catalogue_context is None:
            return False
        if not self.catalogue_discovery.healthy:
            return False
        return (
            self.catalogue_confirmed_at is None
            or now - self.catalogue_confirmed_at >= timedelta(seconds=CATALOGUE_CONFIRM_SECONDS)
        )

    async def write_ev(self, operation, body):
        """Withhold EV permission throughout uncertain intent and reconcile only from fresh state."""
        self.ev_writes_pending += 1
        self.ev_intent_generation += 1
        self.ev = {**self.ev, "revision": None}
        try:
            self.refresh()
            response = await self.client.request("POST", "/v1/ev/" + operation, body)
        finally:
            self.ev_writes_pending -= 1
            self.ev_intent_generation += 1
            self.ev = {**self.ev, "revision": None}
            self.refresh()
        await self.sync()
        return response

    async def sync(self, _now=None):
        """Reconcile once and run optional service work independently of the command lane."""

        async def sync_current():
            """Resolve source bindings before sending the first current capture."""
            reconciled = await self.sync_plan()
            observed = self.observation_task is None and await self.sync_observations()
            if reconciled and observed:
                await self.sync_plan()

        await asyncio.gather(sync_current(), self.sync_services())

    async def sync_plan(self, _now=None):
        """Accept only the app's current authorized command version and report reconciliation."""
        if self.closed:
            return False
        async with self.lock:
            if self.closed:
                return False
            try:
                return await self._sync_current_plan()
            except SupersededInstallationExchangeError:
                return False
            except (
                InstallationMismatchError,
                ReleaseMismatchError,
                AuthenticationError,
                ServerFingerprintMismatch,
            ) as error:
                self._connection_failure(error)
            except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
                if not self.issue:
                    _LOGGER.warning(
                        "EMS synchronization failed. Keeping only locally valid commands"
                    )
                self.issue = "synchronization_failed"
                # A temporary outage is not itself an action-required notification.
            finally:
                self.refresh()
            return False

    async def _sync_current_plan(self):
        """Reconcile one frozen local intent while the caller owns the command lock."""
        if self.observation_bridge and not self._capture_required_sources():
            self.revoke_observation_authority()
        generation = (self.schedule.resume_after, self.ev_intent_generation)
        if self.pending_enabled is not None:
            return await self._publish_pending_plan_intent(generation)
        return await self._reconcile_current_status(generation)

    async def _reconcile_current_status(self, generation):
        """Read current authority and treat a superseded command exchange as revocation."""
        status = await self.client.plan_status()
        if not self._same_intent(generation):
            return False
        authorization = await self._apply_plan_status(status)
        if status.get("command_suspended") is True:
            return True
        try:
            return await self._reconcile_authorized_plan(status, authorization, generation)
        except RevokedPlan:
            return False
        except ClientResponseError as error:
            if error.status != HTTPStatus.CONFLICT:
                raise
            latest = await self.client.plan_status()
            if self._same_intent(generation):
                await self._apply_plan_status(latest)
            return False

    async def _publish_pending_plan_intent(self, generation):
        """Clear pending enable intent only after its own successful receipt."""
        await self.client.enabled(self.pending_enabled, self.schedule.resume_after.isoformat())
        if not self._same_intent(generation):
            return False
        self.pending_enabled = None
        return True

    async def _sync_plan_measurements(self, revision, measurements_required, generation):
        """Refresh local input bindings for the authorized revision without accepting older intent."""
        if measurements_required and (
            self.observation_bridge is None or self.observation_bridge.revision != revision
        ):
            self.schedule.invalidate()
            self.refresh()
            reply = await self.client.measurement_config(revision)
            if not self._same_intent(generation):
                return False
            configuration = reply["measurement_config"]
            if configuration["revision"] != revision:
                raise ValueError("Measurement configuration revision mismatch")
            self._configure_measurements(configuration)
        elif not measurements_required and self.observation_bridge is not None:
            self._configure_measurements(None)
        return True

    async def _reconcile_authorized_plan(self, status, authorization, generation):
        """Keep authorized commands or install the current acknowledged candidate."""
        enabled, revision, measurements_required, plan_id = authorization
        if not await self._sync_plan_measurements(revision, measurements_required, generation):
            return False
        if plan_id is None:
            return not enabled or self.schedule.enabled
        if not self.schedule.enabled or not self._plan_sources_ready(measurements_required):
            self.revoke_observation_authority()
            return False
        observation_generation = self.observation_generation
        if self.schedule.plan and self.schedule.plan.plan_id == plan_id:
            return await self._confirm_existing_plan(
                status, authorization, generation, observation_generation
            )
        return await self._install_received_plan(
            status, authorization, generation, observation_generation
        )

    def _plan_sources_ready(self, measurements_required):
        """Check required observations without capturing for a plan that needs none."""
        return not measurements_required or self._capture_required_sources()

    async def _confirm_existing_plan(
        self, status, authorization, generation, observation_generation
    ):
        """Keep an installed plan only while its acknowledgement and local evidence are current."""
        _, _, measurements_required, plan_id = authorization
        if status.get("acknowledged_plan") != plan_id:
            await self.client.acknowledge(plan_id)
        if not self._same_observation_authority(generation, observation_generation):
            return False
        if not self._plan_sources_ready(measurements_required):
            self.revoke_observation_authority()
            return False
        self.schedule.suspended = False
        return self.schedule.plan is not None

    async def _install_received_plan(
        self, status, authorization, generation, observation_generation
    ):
        """Confirm the candidate and current command authority before replacing the installed plan."""
        _, _, measurements_required, plan_id = authorization
        if status.get("acknowledged_plan") == plan_id and self.pending_command_ack != plan_id:
            return False
        reply = await self.client.plan(plan_id)
        if not self._same_observation_authority(generation, observation_generation):
            return False
        if reply.get("plan") is None:
            return False
        candidate, plan = self._validated_plan_candidate(reply, plan_id)
        if not self._accepts_command_boundary(candidate, plan):
            return False
        self.pending_command_ack = plan_id
        if not await self._confirm_received_plan(
            status, authorization, generation, observation_generation
        ):
            return False
        if not self._plan_sources_ready(measurements_required):
            self.revoke_observation_authority()
            return False
        self.schedule.install_candidate(candidate, plan, dt_util.utcnow())
        self.pending_command_ack = None
        self.schedule.suspended = False
        return True

    def _accepts_command_boundary(self, candidate, plan):
        """Check local grid mode, battery overrides and resume authority before acknowledgement."""
        bridge = self.observation_bridge
        if bridge and not (bridge.admits_grid_mode(plan) and bridge.admits_battery_overrides(plan)):
            return False
        return not self.schedule.resume_after or candidate.generated_at > self.schedule.resume_after

    async def _confirm_received_plan(
        self, status, authorization, generation, observation_generation
    ):
        """Read back current authorization after acknowledging a validated candidate."""
        _, revision, measurements_required, plan_id = authorization
        if status.get("acknowledged_plan") != plan_id:
            await self.client.acknowledge(plan_id)
        if not self._same_intent(generation):
            return False
        latest = await self.client.plan_status()
        if not self._same_observation_authority(generation, observation_generation):
            return False
        current = await self._apply_plan_status(latest)
        return (
            current == (True, revision, measurements_required, plan_id)
            and latest.get("acknowledged_plan") == plan_id
        )

    def _validated_plan_candidate(self, reply, plan_id):
        """Validate the requested plan identity, admitted devices and command document."""
        plan = reply["plan"]
        if not isinstance(plan, dict) or plan.get("plan_id") != plan_id:
            raise ValueError("Command plan identity mismatch")
        self._validate_command_plan(plan, reply.get("devices"), reply.get("ev_points", []))
        candidate = self.schedule.validate_candidate(plan, dt_util.utcnow())
        if any(
            device.kind == "battery" and device.dispatch is None
            for step in candidate.steps
            for device in step.command.devices
        ):
            raise ValueError("Current battery commands require explicit dispatch")
        return candidate, plan

    async def _apply_plan_status(self, status):
        """Apply durable enable intent and fail closed independently of publication acceptance."""
        enabled, revision, measurements_required, plan_id, suspended = _plan_status_fields(status)

        if revision != self.schedule.config_revision:
            self.pending_command_ack = None
            self.schedule.invalidate("configuration_changed")
            self.schedule.config_revision = revision
            self.refresh()
        self.planning_status = status.get("planning")
        self._clear_plan_connection_issue()
        if not enabled and self.schedule.enabled:
            self.schedule.pause(dt_util.utcnow())
            self.schedule.invalidate()
            self.refresh()
            await self.save()
        elif enabled and not self.schedule.enabled:
            self.pending_enabled = False
        self._apply_command_availability(status, plan_id, suspended)
        return enabled, revision, measurements_required, plan_id

    def _apply_command_availability(self, status, plan_id, suspended):
        """Keep the active schedule unless the app withdraws command authority."""
        if suspended:
            self.schedule.suspended = True
            self.refresh()
        elif status.get("retain_local_commands"):
            self.schedule.suspended = False
        elif plan_id is None:
            self.pending_command_ack = None
            reason = (self.planning_status or {}).get("reason")
            self.schedule.invalidate(reason or "command_withdrawn")
            self.refresh()

    def _same_intent(self, generation):
        """Reject observations from a request that outlived a newer local action."""
        return not self.closed and generation == (
            self.schedule.resume_after,
            self.ev_intent_generation,
        )

    def _same_observation_authority(self, generation, observation_generation):
        """An observation change can invalidate commands without changing user intent."""
        return (
            self._same_intent(generation) and observation_generation == self.observation_generation
        )

    def _connection_failure(self, error):
        """Apply existing identity, authentication and paired-build recovery behavior."""
        if self.closed:
            return
        if isinstance(error, InstallationMismatchError):
            self.revoke_observation_authority()
            self.pending_enabled = None
            self.action_required(
                "installation_identity_changed",
                "This Home Assistant connection belongs to a different OEP installation. "
                "Existing commands have been withdrawn. Verify the current app connection to resume.",
            )
        elif isinstance(error, ReleaseMismatchError):
            self._handle_release_mismatch(error.app_version)
        elif isinstance(error, AuthenticationError):
            if self.entry.data.get("supervisor"):
                self.issue = "supervisor_reconnecting"
                return
            if self.entry.data.get("fingerprint"):
                self.entry.async_start_reauth(self.hass)
            self.action_required(
                "authentication_failed",
                "Open the app to check its Home Assistant connection and approve re-pairing when requested. "
                "Existing commands remain usable only within their normal validity.",
            )
        elif isinstance(error, ServerFingerprintMismatch):
            self.action_required(
                "identity_changed",
                "The app certificate differs from the confirmed identity. "
                "Restore the original app identity or explicitly pair again. "
                "The saved certificate pin has not been replaced.",
            )

    def _handle_release_mismatch(self, app_version):
        """Withdraw command authority and report the applicable update recovery."""
        self.revoke_observation_authority()
        self.release_mismatch_app_version = app_version
        if app_version and app_version == self.marketplace_app_version:
            self.show_marketplace_update_for(app_version)
            if self.notification_message is None:
                self.issue = "release_mismatch"
            return
        version_advice = f"Install integration version {app_version}. " if app_version else ""
        if (
            app_version
            and release_number(RELEASE)
            and release_number(app_version) < release_number(RELEASE)
        ):
            version_advice = f"Update the planner app to version {RELEASE}. "
        self.action_required(
            "release_mismatch",
            version_advice
            + "Update the app and integration together to the same version and build. "
            "If Marketplace does not offer the integration update, open Open Energy Planner "
            "under Settings > Marketplace and choose Refresh information from its menu. "
            "For an administrator-managed installation, use its original update channel. "
            "Commands have been withdrawn until the loaded versions match.",
        )

    def show_marketplace_update_for(self, version):
        """Let the specific HA update notice own recovery advice for this release."""
        self.marketplace_app_version = version
        if (
            version
            and self.issue == "release_mismatch"
            and self.release_mismatch_app_version == version
        ):
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}.{self.entry.entry_id}")
            self.notification_message = None

    def _clear_plan_connection_issue(self):
        """Only a validated status response clears an earlier command transport issue."""
        if self.issue in PLAN_CONNECTION_ISSUES:
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}.{self.entry.entry_id}")
            self.issue = None
            self.notification_message = None

    def _capture_required_sources(self):
        """Check required local inputs without depending on the app connection."""
        bridge = self.observation_bridge
        now = dt_util.utcnow()
        if bridge.observe_grid_mode(bridge.island_entity, now):
            self.revoke_observation_authority()
            return False
        ready, _report = bridge.capture(now)
        return ready and (bridge.island_entity is None or bridge.island_reading is not None)

    def _validate_command_plan(self, plan, devices, ev_points):
        """Reject commands that exceed independently reported installation capabilities."""
        if devices is None:
            return
        expected = _expected_command_devices(plan, devices, ev_points)
        followers = {
            device_item["id"]
            for device_item in devices
            if device_item.get("can_follow_grid") is True
        }
        if plan.get("device_commands") is not True or any(
            {key: value.get("kind") for key, value in step.get("devices", {}).items()} != expected
            for step in plan.get("steps", [])
        ):
            raise ValueError("Plan does not match configured device capabilities")
        if any(
            value.get("mode") in ("follow_grid_target", "follow_solar_surplus", "dynamic_power")
            and key not in followers
            for step in plan.get("steps", [])
            for key, value in step.get("devices", {}).items()
        ):
            raise ValueError("Plan uses an unconfigured grid-following capability")

    def _configure_measurements(self, configuration):
        """Install the current revision of app-owned HA source bindings."""
        bridge = (
            ObservationBridge(self.hass.states, configuration)
            if configuration is not None
            else None
        )
        self.revoke_observation_authority()
        self.observation_bridge = bridge
        self.observations = None
        self.observation_push.configure(bridge)

    def _subscribe_observation_sources(self, entity_ids, notify):
        """Watch only the selected HA state events and withdraw known unsafe commands immediately."""

        @callback
        def state_changed(event):
            """Apply local source validity before queueing the independent network report."""
            if self.closed or self.observation_bridge is None:
                return
            entity_id, now = event.data["entity_id"], dt_util.utcnow()
            if self.observation_bridge.source_changed(entity_id, event.data.get("new_state"), now):
                self.revoke_observation_authority()
            notify()

        return async_track_state_change_event(self.hass, entity_ids, state_changed)

    @callback
    def revoke_observation_authority(self):
        """Withdraw commands and prevent in-flight validation from bypassing a local source fault."""
        self.observation_generation += 1
        self.pending_command_ack = None
        self.schedule.invalidate("measurement_authority_changed")
        self.refresh()

    async def sync_observations(self, _now=None):
        """Send one normalized current capture without waiting for plans or history."""
        if self.closed or self.observations_lock.locked() or self.observation_bridge is None:
            return False
        async with self.observations_lock:
            bridge = self.observation_bridge
            ready, report = bridge.capture(
                dt_util.utcnow(),
                location={
                    "latitude": self.hass.config.latitude,
                    "longitude": self.hass.config.longitude,
                    "timezone": self.hass.config.time_zone,
                },
            )
            if not ready:
                self.revoke_observation_authority()
            if self.measurement_health_sources:
                from .measurement_sources import measurement_health

                report["measurement_health"] = measurement_health(
                    self.hass.states, self.measurement_health_sources
                )
            return await self._send_current_observations(bridge, report)

    async def _send_current_observations(self, bridge, report):
        """Apply transport and receipt failures only to the appropriate authority."""
        try:
            receipt = await self.client.observations(report)
            return self._accept_observation_receipt(bridge, receipt)
        except SupersededInstallationExchangeError:
            return False
        except (InstallationMismatchError, ReleaseMismatchError) as error:
            self._connection_failure(error)
            return False
        except ClientResponseError as error:
            if error.status == HTTPStatus.CONFLICT and self._owns_observations(bridge):
                self.revoke_observation_authority()
            return False
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            _LOGGER.debug("Current observations transfer did not complete", exc_info=True)
            return False

    def _owns_observations(self, bridge):
        """Admit an observation result only for the open and current bridge."""
        return not self.closed and bridge is self.observation_bridge

    def _accept_observation_receipt(self, bridge, receipt):
        """Only accept diagnostics belonging to the current local observation bridge."""
        if not self._owns_observations(bridge):
            return False
        if receipt.get("accepted") is not True or receipt.get("config_revision") != bridge.revision:
            self.revoke_observation_authority()
            return False
        self.observations = receipt.get("observations")
        self._update_snapshot_notification(self.service_diagnostics)
        return True

    def _configure_catalogue_sources(self, entities):
        """Reconfigure source identity evidence and reset backoff after recovery."""
        try:
            self.catalogue_discovery.configure(entities)
        except (ValueError, TypeError):
            if not self.catalogue_bindings_rejected:
                self.catalogue_discovery.repair()
                _LOGGER.warning(
                    "Home Assistant source bindings cannot be used for metadata refresh. "
                    "Previous metadata is retained without freshness confirmation. "
                    "Check the configured source identities in settings"
                )
            self.catalogue_bindings_rejected = True
        else:
            if self.catalogue_bindings_rejected:
                self.catalogue_failed_at = None
                _LOGGER.info("Home Assistant source bindings accepted. Metadata refresh can resume")
            self.catalogue_bindings_rejected = False

    async def _sync_service_catalogue(self, data, now):
        """Refresh Energy metadata while preserving rejection, retry and close behaviour."""
        if data.get("source") == "home_assistant":
            self._configure_catalogue_sources(
                data.get("installation", {}).get("setup_source_entities", [])
            )
        catalogue_request = data.get("installation", {}).get("setup_discovery_requested")
        forced_catalogue = self.catalogue_sent is None or (
            catalogue_request and catalogue_request != self.catalogue_request
        )
        if data.get("source") != "home_assistant" or self.catalogue_bindings_rejected:
            return True
        if not forced_catalogue and self._catalogue_retry_pending(now):
            return True
        return await self._refresh_service_catalogue(
            data, now, catalogue_request, bool(forced_catalogue)
        )

    def _catalogue_retry_pending(self, now):
        """Keep ordinary refreshes on their existing failure backoff."""
        return self.catalogue_failed_at is not None and (
            now - self.catalogue_failed_at < timedelta(minutes=CATALOGUE_RETRY_MINUTES)
        )

    async def _refresh_service_catalogue(self, data, now, catalogue_request, force):
        """Publish or renew metadata and record the outcome of this refresh attempt."""
        try:
            membership = await self._publish_catalogue(now, force=force)
            if membership is None:
                membership = await self._confirm_catalogue(now)
            if self.closed:
                return False
            if membership is not None:
                self._apply_catalogue_membership(data, membership)
            self.catalogue_failed_at = None
        except (
            AuthenticationError,
            InstallationMismatchError,
            ReleaseMismatchError,
            ServerFingerprintMismatch,
        ):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            self.catalogue_discovery.repair()
            self.catalogue_failed_at = now
            _LOGGER.debug("Setup catalogue refresh failed", exc_info=True)
            if catalogue_request:
                await self._report_catalogue_refresh_failure(catalogue_request)
        finally:
            self.catalogue_sent, self.catalogue_request = now, catalogue_request
        return True

    def _apply_catalogue_membership(self, data, membership):
        """Apply any returned membership and withdraw authority on a binding rejection."""
        if membership.get("devices") is not None:
            data["installation"]["devices"] = membership["devices"]
        if membership.get("configuration_issue"):
            self.revoke_observation_authority()
            self.planning_status = {
                "status": "not_ready",
                "reason": membership["configuration_issue"],
            }

    async def _report_catalogue_refresh_failure(self, catalogue_request):
        """Report the failed explicit refresh when the app is still reachable."""
        try:
            await self.client.request(
                "POST",
                "/v1/ha/catalogue",
                {"refresh_failed": catalogue_request},
            )
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            _LOGGER.debug("Source refresh outcome could not be confirmed")

    async def _sync_quality_and_settlement(self, data, intent_at_request, ev_intent_at_request):
        """Publish received control decisions before capturing quality or settlement evidence."""
        if data.get("background_paused"):
            return True
        for request_key, pending_key, bridge, endpoint, label in (
            (
                "forecast_quality_request",
                "forecast_quality_history_pending",
                self.forecast_history_bridge,
                FORECAST_HISTORY_ENDPOINT,
                "Forecast quality",
            ),
            (
                "settlement_request",
                "settlement_history_pending",
                self.settlement_bridge,
                "/v1/settlement",
                "Settlement",
            ),
            (
                "monthly_peak_request",
                "monthly_peak_history_pending",
                self.monthly_peak_bridge,
                "/v1/ha/monthly-peak",
                "Monthly peak",
            ),
        ):
            transferred = await self._sync_history_offer(
                data.get(request_key), data.get(pending_key), bridge, (endpoint, label)
            )
            if transferred and not self._same_service_intent(
                intent_at_request, ev_intent_at_request
            ):
                return False
        if inventory := data.get("battery_inventory_request"):
            await self._transfer_service_history(
                self.settlement_bridge,
                "/v1/settlement",
                inventory,
                "Battery inventory",
            )
            return self._same_service_intent(intent_at_request, ev_intent_at_request)
        return True

    async def _sync_history_offer(self, offer, pending, bridge, target):
        """Apply one peer offer without treating an idle optional report as a failure."""
        endpoint, label = target
        if not offer:
            if pending is False:
                self.history_failures.pop(endpoint, None)
            elif endpoint != "/v1/ha/monthly-peak" or pending:
                self._record_history_failure(endpoint, label)
            return False
        if endpoint == "/v1/settlement":
            self._observe_settlement_start(endpoint, offer)
        self.refresh()
        await self._transfer_service_history(bridge, endpoint, offer, label)
        return True

    def _observe_settlement_start(self, endpoint, pending):
        """End a prior failure episode when the app advances the settlement window."""
        start = pending.get("start") if isinstance(pending, dict) else None
        if isinstance(start, str) and start != self.settlement_history_start:
            self.history_failures.pop(endpoint, None)
            self.settlement_history_start = start

    async def _transfer_service_history(self, bridge, endpoint, pending, label):
        """Transfer one optional history without allowing a failed read to withdraw controls."""
        history_key = "battery_inventory" if "battery_inventory" in pending else endpoint
        try:
            historical = await bridge.capture(pending)
            if not self.closed and historical is not None:
                await self.client.request("POST", endpoint, historical)
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as error:
            error_type = type(error)
            self._record_history_failure(
                history_key, label, HISTORY_ERROR_REASONS.get(error_type, error_type.__name__)
            )
        else:
            self._finish_history_transfer(endpoint, history_key, label, historical)

    def _finish_history_transfer(self, endpoint, history_key, label, historical):
        """Preserve Recorder evidence failures independently for each optional capture."""
        if historical is None:
            self._record_history_failure(history_key, label)
        elif "error" in historical:
            self._record_history_failure(history_key, label, "Recorder evidence unavailable")
        elif endpoint != FORECAST_HISTORY_ENDPOINT:
            self.history_failures.pop(history_key, None)

    def _record_history_failure(self, endpoint, label, reason=None):
        """Report a sustained failure even while the bridge is waiting to retry."""
        now = monotonic()
        first, warned, previous = self.history_failures.get(endpoint, (now, False, None))
        reason = reason or previous
        if reason is None:
            return
        if not warned and now - first >= HISTORY_FAILURE_WARNING_SECONDS:
            _LOGGER.warning(
                "%s history is still unavailable (%s). Check app connectivity and Savings or forecast diagnostics.",
                label,
                reason,
            )
            warned = True
        else:
            _LOGGER.debug("%s history transfer will be refreshed (%s).", label, reason)
        self.history_failures[endpoint] = first, warned, reason

    def _same_service_intent(self, resume_after, ev_generation):
        """Detect withdrawal or a local intent change while independent service work awaited."""
        return not self.closed and (
            self.schedule.resume_after == resume_after
            and self.ev_intent_generation == ev_generation
        )

    async def _sync_diagnostic_history(self, domain, bridge, endpoint, pending):
        """Transfer one history and apply only the admitted diagnostic result."""
        try:
            historical = await bridge.capture(pending)
            if self.closed or historical is None:
                return
            receipt = await self.client.request("POST", endpoint, historical)
            self._accept_history_diagnostics(domain, receipt)
        except (InstallationMismatchError, ReleaseMismatchError, AuthenticationError):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            _LOGGER.debug("Optional history transfer did not complete", exc_info=True)

    def _accept_history_diagnostics(self, domain, receipt):
        """Apply an admitted diagnostic receipt with the bonus issue taking precedence."""
        diagnostics = receipt.get("diagnostics")
        if domain == "bonus_history" and "issue" in receipt:
            diagnostics = {"issue": receipt["issue"]}
        if not self.closed and isinstance(diagnostics, dict):
            self.service_diagnostics[domain] = diagnostics
            self._update_snapshot_notification(self.service_diagnostics)

    async def _sync_service_histories(self, data, intent_at_request, ev_intent_at_request):
        """Transfer optional Recorder histories without taking command authority."""
        if not await self._sync_quality_and_settlement(
            data, intent_at_request, ev_intent_at_request
        ):
            return
        for domain, bridge, endpoint in (
            (
                "bonus_history",
                self.history_bridge,
                "/v1/history",
            ),
            (
                "demand",
                self.demand_history_bridge,
                "/v1/demand/history",
            ),
            (
                "solar",
                self.solar_history_bridge,
                "/v1/solar/history",
            ),
        ):
            if self.closed:
                return
            pending = data.get(domain, {}).get("request")
            if pending:
                await self._sync_diagnostic_history(domain, bridge, endpoint, pending)

    async def _sync_thermal_projection(self, projection, intent_at_request, ev_intent_at_request):
        """Apply optional heating state and reject observation replies after authority changes."""
        from .thermal import receive as receive_thermal

        try:
            self.thermal = receive_thermal(projection)
            self.refresh()
            if self.thermal["devices"] or self.thermal.get("climate_bindings"):
                return await self._sync_thermal_observations(
                    (intent_at_request, ev_intent_at_request)
                )
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            # Preserve registry membership while revoking the execution identity.
            self.thermal = {**self.thermal, "revision": None}
            _LOGGER.warning("Invalid thermal projection. Heating commands withdrawn")
        return True

    async def _sync_thermal_observations(self, generation):
        """Update heating evidence only from an observation accepted for the current intent."""
        from .thermal import capture, receive

        try:
            reply = await self.client.request(
                "POST", "/v1/thermal/observations", capture(self, self.thermal, dt_util.utcnow())
            )
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, TimeoutError):
            # A transport outage retains only locally fresh, guarded permissions.
            _LOGGER.debug("Thermal observations transfer failed", exc_info=True)
            return True
        if not self._same_intent(generation):
            return False
        self.thermal = receive(reply)
        return True

    async def _sync_service_solar_forecasts(self, now):
        """Refresh forecasts when due and stop the service pass if capture outlives HA unload."""
        if not self._solar_forecast_due(now):
            return True
        generation = self.solar_forecast_bridge.generation
        self.solar_forecast_attempted_at = now
        self.solar_forecast_generation = generation
        try:
            predictions = await self.solar_forecast_bridge.capture(
                self.catalogue_context.snapshot["suggestions"].get("solar_configurations", []),
                now,
            )
            if self.closed:
                return False
            if self.catalogue_discovery.healthy:
                await self.client.request("POST", "/v1/solar/ha-forecasts", predictions)
                self.solar_forecast_sent = now
                self.solar_forecast_generation = generation
        except (InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            _LOGGER.debug("Solar forecast refresh failed", exc_info=True)
        return True

    def _solar_forecast_due(self, now):
        """Reuse accepted Energy metadata until watched forecasts change or need refreshing."""
        if self.catalogue_context is None or not self.catalogue_discovery.healthy:
            return False
        return (
            self.solar_forecast_attempted_at is None
            or self.solar_forecast_generation != self.solar_forecast_bridge.generation
            or now - self.solar_forecast_attempted_at
            >= timedelta(minutes=SOLAR_FORECAST_REFRESH_MINUTES)
        )

    async def _sync_service_ev(self, data, ev_intent_at_request):
        """Accept an observation reply only under the EV intent that requested it."""
        if self.ev_intent_generation != ev_intent_at_request:
            return False
        if "ev" not in data:
            return True
        from .ev import capture, watch_inputs

        if not self._accept_service_ev_projection(data["ev"]):
            return True
        watch_inputs(self)
        if not (self.ev["vehicles"] or self.ev["points"]):
            return True
        reply = await self.client.request(
            "POST", "/v1/ev/observations", capture(self, self.ev, dt_util.utcnow())
        )
        if self.closed or self.ev_intent_generation != ev_intent_at_request:
            return False
        self._accept_service_ev_projection(reply)
        return True

    def _accept_service_ev_projection(self, projection):
        """Withdraw only EV authority for a malformed response and retain registered devices."""
        from .ev import receive

        try:
            self.ev = receive(projection)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.ev = {**self.ev, "revision": None}
            self.refresh()
            _LOGGER.warning("Invalid EV projection. Charging commands withdrawn")
            return False
        return True

    def _accept_optional_service_projections(self, data):
        """Apply optional forecasts and tasks with independent failure boundaries."""
        from .consumer_sensors import validate as validate_consumers

        try:
            self.consumer_forecasts = validate_consumers(data.get("consumers", {}))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.consumer_forecasts = {}
            _LOGGER.warning("Invalid optional consumer forecasts. Continuing plan synchronization")
        try:
            from .appliances import receive

            receive(self, data.get("appliances", {}))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.appliances = {}
            _LOGGER.warning("Invalid optional appliance projection. Commands withdrawn")

    async def sync_services(self, _now=None):
        """Service setup, optional virtual projections and Recorder away from plan reconciliation."""
        if self.closed or self.services_lock.locked():
            return
        async with self.services_lock:
            try:
                await self._exchange_services()
            except (
                InstallationMismatchError,
                ReleaseMismatchError,
                AuthenticationError,
                ServerFingerprintMismatch,
            ) as error:
                self._connection_failure(error)
            except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
                _LOGGER.debug("Non-command synchronization did not complete", exc_info=True)
            finally:
                self.refresh()

    async def _exchange_services(self):
        """Apply one admitted service response and retain the original local intent boundaries."""
        intent_at_request = self.schedule.resume_after
        ev_intent_at_request = self.ev_intent_generation
        data = await self.client.service_requests()
        if self.closed:
            return
        if data.get("release") != RELEASE:
            raise ReleaseMismatchError("HA data requests release mismatch")
        if not await self._refresh_requested_source_choices(data):
            return
        self.measurement_health_sources = tuple(data.get("measurement_health_sources") or ())
        self.market_prices.start(data.get("market_price_request"), self.client)
        tariff_work = data.get("tariff_script_request")
        self.tariff_scripts.start_watch(tariff_work, self.client)
        self.tariff_scripts.start(tariff_work, self.client)
        if not await self._sync_service_projections(data, intent_at_request, ev_intent_at_request):
            return
        self._publish_service_diagnostics(data)
        self.refresh()
        from .solar_feedback import synchronize as synchronize_solar_feedback

        await synchronize_solar_feedback(self, data)
        if self._same_service_intent(intent_at_request, ev_intent_at_request):
            await self._sync_service_histories(data, intent_at_request, ev_intent_at_request)

    async def _refresh_requested_source_choices(self, data):
        """Refresh only configured HA choices before sending the service projections."""
        if data.get("source") == "home_assistant":
            from .source_choices import refresh_choices

            await refresh_choices(
                self, data.get("installation", {}).get("source_choices_requested", [])
            )
        return not self.closed

    async def _sync_service_projections(self, data, intent_at_request, ev_intent_at_request):
        """Apply metadata and virtual projections in their existing dependency order."""
        now = dt_util.utcnow()
        if not await self._sync_service_catalogue(data, now):
            return False
        if not await self._sync_service_solar_forecasts(now):
            return False
        if not await self._sync_service_ev(data, ev_intent_at_request):
            return False
        installation = data.get("installation", {})
        self.devices = service_devices(installation.get("devices"))
        self._accept_optional_service_projections(data)
        if not await self._sync_thermal_projection(
            data.get("thermal"), intent_at_request, ev_intent_at_request
        ):
            return False
        self.grid_configuration = service_grid_configuration(installation.get("configuration"))
        return True

    def _publish_service_diagnostics(self, data):
        """Publish only the service data owned by Home Assistant diagnostics."""
        keys = ("installation", "bonus_history", "demand", "solar", "savings_status")
        self.service_diagnostics = {key: data[key] for key in keys if key in data}
        self._update_snapshot_notification(self.service_diagnostics)

    def _update_snapshot_notification(self, data):
        """Apply the selected recovery advice or clear it after recovery."""
        if self.issue in PLAN_CONNECTION_ISSUES:
            return
        issues = _measurement_notice_issues(
            self.observations, self.hass.is_running, self.measurement_grace_until
        )
        required_sources = (
            {
                (binding.key, binding.entity_id)
                for binding in self.observation_bridge.bindings
                if binding.required
            }
            if self.observation_bridge
            else set()
        )
        notification = select_snapshot_notification(
            data, self.planning_status, issues, required_sources
        )
        if notification is not None:
            self.action_required(*notification)
            return
        if self.issue:
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}.{self.entry.entry_id}")
        self.issue = None
        self.notification_message = None

    def action_required(self, reason, message):
        """Refresh changed recovery advice while deduplicating identical persistent messages."""
        if self.notification_message != message:
            _LOGGER.error("EMS requires attention: %s", reason)
            persistent_notification.async_create(
                self.hass,
                message,
                title="Open Energy Planner requires attention",
                notification_id=f"{DOMAIN}.{self.entry.entry_id}",
            )
            self.notification_message = message
        self.issue = reason

    async def _wait_for_plan_status(self, cursor):
        """Follow the currently configured authenticated connection through reconnects."""
        return await self.client.watch_plan_status(cursor)

    async def _report_lifecycle(self, state, *, core_started=False):
        """Send an advisory hint with a short bound during Core startup or shutdown."""
        if self.closed or self.client.instance_mismatch:
            return
        payload = {"state": state}
        if core_started:
            payload["core_started"] = True
        try:
            async with asyncio.timeout(2):
                await self.client.request("POST", "/v1/ha/lifecycle", payload)
        except (ClientError, TimeoutError, ValueError):
            _LOGGER.debug("Home Assistant lifecycle hint did not reach OEP: %s", state)

    def start(self):
        """Start the plan watch, source reports and independent service timers."""

        async def started(_event):
            """Replace early placeholder metadata without waiting for the normal catalogue refresh period."""
            self.startup_cancel = None
            self.measurement_grace_until = monotonic() + STARTUP_MEASUREMENT_GRACE_SECONDS
            self.catalogue_sent = None
            await asyncio.gather(
                self._report_lifecycle("started", core_started=True), self.sync_services()
            )

        async def stopping(_event):
            """Report the Core exit reason before its shared HTTP session closes."""
            self.shutdown_cancel = None
            state = "restarting" if self.hass.exit_code == RESTART_EXIT_CODE else "stopping"
            await self._report_lifecycle(state)

        self.shutdown_cancel = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping)
        if not self.hass.is_running:
            self.startup_cancel = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, started
            )
        else:
            self.hass.async_create_background_task(
                self._report_lifecycle("started"), "OEP Home Assistant ready hint"
            )

        async def refresh_history(now):
            """Refresh learning independently from forecast and physical command exchanges."""
            await synchronize(self, now)

        self.appliance_history_cancel = async_track_time_interval(
            self.hass, refresh_history, timedelta(seconds=RETRY_SECONDS)
        )
        self.hass.async_create_background_task(synchronize(self), "OEP appliance history startup")
        self.appliance_live = ApplianceLiveReports(self)
        self.appliance_live.start()
        self.plan_watch_task = self.hass.async_create_background_task(
            watch_plan_status(
                self._wait_for_plan_status,
                self.sync_plan,
                has_pending_intent=lambda: self.pending_enabled is not None,
                retry_seconds=PLAN_WATCH_RETRY_SECONDS,
            ),
            "OEP plan status watch",
        )
        self.service_cancel = async_track_time_interval(
            self.hass, self.sync_services, timedelta(seconds=SERVICE_REQUEST_INTERVAL_SECONDS)
        )
        self.observation_task = self.hass.async_create_background_task(
            self.observation_push.run(), "OEP current observation reports"
        )

    async def close(self):
        """Reject new exchanges, drain active synchronization and release listeners before HA unload."""
        self.closed = True
        self.observation_push.close()
        exchange_tasks = tuple(
            task for task in (self.plan_watch_task, self.observation_task) if task is not None
        )
        for task in exchange_tasks:
            task.cancel()
        await asyncio.gather(*exchange_tasks, return_exceptions=True)
        self.catalogue_discovery.close()
        await self.market_prices.close()
        await self.tariff_scripts.close()
        await self._cancel_optional_transfer(self.solar_feedback_task)
        pending_feedback_reads = tuple(self.solar_feedback_reads.values())
        for task in pending_feedback_reads:
            task.cancel()
        await asyncio.gather(*pending_feedback_reads, return_exceptions=True)
        if self.appliance_live is not None:
            await self.appliance_live.close()
        if self.appliance_history_cancel:
            self.appliance_history_cancel()
        try:
            await self._cancel_optional_transfer(self.appliance_history_task)
        except ValueError:
            _LOGGER.debug("Malformed optional appliance history result discarded during unload")
        self._cancel_subscriptions()
        async with self.services_lock, self.observations_lock, self.lock:
            self.solar_forecast_bridge.close()
            await self.save()

    @staticmethod
    async def _cancel_optional_transfer(task):
        """Drain optional work, accepting the known shutdown and connection outcomes."""
        if not task:
            return
        task.cancel()
        try:
            await task
        except (
            asyncio.CancelledError,
            AuthenticationError,
            ClientError,
            InstallationMismatchError,
            ReleaseMismatchError,
            TimeoutError,
        ):
            return

    def _cancel_subscriptions(self):
        """Release timers and source subscriptions before taking the final locks."""
        for attribute in (
            "boundary_cancel",
            "service_cancel",
            "startup_cancel",
            "shutdown_cancel",
            "ev_cancel",
            "thermal_cancel",
            "thermal_report_cancel",
        ):
            cancel = getattr(self, attribute)
            if cancel:
                cancel()
