"""Coordinate selected observations and independent future inputs before planning."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Protocol

from open_energy_planner.appliances.ev.fallback import EV_CONTROL_DEFERRED, EV_FALLBACK_REASONS
from open_energy_planner.core.units import (
    FULL_SOC_PERCENT,
    SECONDS_PER_HOUR,
    WATTS_PER_KW,
)
from open_energy_planner.home_assistant.observations import (
    BasisSource,
    InputsUnavailable,
    SnapshotAssembler,
    SourceConfiguration,
)

from .optimization.domain import Strategy
from .planning import PlanningCoordinator
from .planning_policy import FINE_INTERVAL_MINUTES

REPLAN_BOUNDARY_MINUTES = 5
BOUNDARY_START_WINDOW = timedelta(minutes=1)
BOUNDARY_RETRY_REASONS = (
    "stale_input",
    "input_expired_during_solve",
    "publication_inputs_expired",
    EV_CONTROL_DEFERRED,
    *EV_FALLBACK_REASONS,
)
GRID_DEVIATION_W = 1000
BATTERY_DEVIATION_FRACTION = 0.05
THERMAL_DEVIATION_C = 2

_LOGGER = logging.getLogger(__name__)


def _clock_boundary(now, minutes):
    """Return the most recent UTC clock boundary at the given minute spacing."""
    now = now.astimezone(UTC)
    return now.replace(minute=now.minute // minutes * minutes, second=0, microsecond=0)


class ObservationState(Protocol):
    """Define persistence operations required for current-input invalidation and source changes."""

    def invalidate_plan(self) -> None:
        """Revoke the active plan pointer while retaining immutable archived plans."""
        ...

    def store_sources(self, configuration: SourceConfiguration) -> None:
        """Atomically persist source replacement and invalidate the active plan pointer."""
        ...


class LiveInputs:
    """Keep current observations and one pending replan flag until the next admitted round.

    Archived plans retain exact input evidence. Pending deviations do not replace
    the active calculation or retain an obsolete intermediate snapshot.
    """

    def __init__(
        self,
        planner: PlanningCoordinator,
        repository: ObservationState,
        basis_source: BasisSource | None = None,
        clock=None,
        *,
        ev=None,
    ):
        """Coordinate current reports with a nonblocking future-input source and optional test clock."""
        self.planner, self.repository, self.basis_source = planner, repository, basis_source
        self.ev = ev
        self.clock = clock or (lambda: datetime.now(UTC))
        self.assembler = SnapshotAssembler()
        self.configuration = None
        self.report = None
        self.current_snapshot = None
        self.last_submission = None
        self.last_basis = None
        self.replan_requested = False
        self.configuration_issue = lambda: None
        self.requested_strategy = lambda: Strategy.COST
        self.strategy_issue = lambda: None
        self.prepare_snapshot = lambda snapshot, now: snapshot
        self.command_authority_changed = lambda: None

    def invalidate(self, reason):
        """Revoke the current planning generation and persisted publication with a readiness reason."""
        self.current_snapshot = None
        if self.last_submission is not None:
            self.replan_requested = True
        self.planner.invalidate(reason)
        self.repository.invalidate_plan()
        self.command_authority_changed()

    def configure(self, configuration):
        # Do not install an unacknowledged revision or invalidate a still-valid plan
        # when the adapter cannot commit the complete replacement.
        """Persist source replacement before installing its revision and clearing old observations."""
        self.repository.store_sources(configuration)
        self.install_configuration(configuration)

    def install_configuration(self, configuration):
        """Install roles derived from already durable settings, without a second competing settings write."""
        self.configuration = configuration
        self.report = None
        self.current_snapshot = None
        self.last_basis = None
        self.replan_requested = True
        self.planner.invalidate("waiting_for_measurements")
        self.repository.invalidate_plan()
        self.command_authority_changed()
        _LOGGER.info(
            "Measurement configuration loaded (%d selected inputs). Waiting for a fresh Home Assistant capture before planning.",
            len(configuration.bindings),
        )

    def receive(self, report):
        """Accept a strictly newer capture and refresh readiness. Reject reordered reports."""
        self._accept_report(report)
        self.refresh()

    async def receive_async(self, report):
        """Accept a capture under the caller-held state lock and prepare it off-loop."""
        self._accept_report(report)
        await self.refresh_async()

    def _accept_report(self, report):
        """Reject reordered reports before replacing the current capture."""
        if self.report is not None and report.captured_at <= self.report.captured_at:
            raise ValueError("Observation reports must advance capture time")
        first_capture = self.report is None
        self.report = report
        if first_capture:
            _LOGGER.info(
                "Home Assistant observation stream received (%d readings). Checking planning prerequisites.",
                len(report.readings),
            )

    def refresh(self, *, force=False):
        """Validate every capture and latch material changes for the scheduler."""
        self._install(self._prepare(self._capture()), force=force)

    async def run(self, lock, *, sleep=asyncio.sleep):
        """Drive the live schedule independently of API traffic and provider polling."""
        interval = timedelta(minutes=REPLAN_BOUNDARY_MINUTES)
        boundary = self.clock()
        while True:
            boundary = (
                _clock_boundary(max(boundary, self.clock()), REPLAN_BOUNDARY_MINUTES) + interval
            )
            while (now := self.clock()) < boundary:
                await sleep((boundary - now).total_seconds())
            if (
                _clock_boundary(now, FINE_INTERVAL_MINUTES) >= boundary
                or self.planner.reason in BOUNDARY_RETRY_REASONS
            ):
                self.replan_requested = True
            boundary = _clock_boundary(now, REPLAN_BOUNDARY_MINUTES)
            if not self.replan_requested or self.planner.busy:
                continue
            async with lock:
                if self.clock() >= boundary + BOUNDARY_START_WINDOW:
                    continue
                try:
                    await self.refresh_async(boundary=boundary)
                except Exception:
                    _LOGGER.exception("Planning boundary refresh failed")

    async def refresh_async(self, *, force=False, boundary=None):
        """Prepare off-loop, draining cancellation before releasing the caller-held state lock.

        Coordinator mutation and submission remain on the event loop. The state
        lock protects the domain services borrowed by the preparation worker.
        """
        captured = self._capture()
        worker = asyncio.create_task(asyncio.to_thread(self._prepare, captured))
        cancellation = None
        while True:
            try:
                prepared = await asyncio.shield(worker)
                break
            except asyncio.CancelledError as error:
                if worker.cancelled():
                    raise
                cancellation = error
        if not self.planner.closed and (boundary is None or cancellation is None):
            self._install(prepared, force=force, boundary=boundary)
        if cancellation is not None:
            raise cancellation

    def _capture(self):
        """Capture coherent nonblocking source views before yielding the event loop.

        Price caches publish outside the application state lock. Their versions,
        values and expiry must therefore be read on their owning loop, before
        appliance preparation borrows the resulting immutable snapshot.
        """
        now = self.clock()
        try:
            issue = self.strategy_issue() or self.configuration_issue()
            if issue:
                raise InputsUnavailable(issue)
            if self.configuration is None:
                raise InputsUnavailable("sources_not_configured")
            if self.report is None:
                raise InputsUnavailable("waiting_for_measurements")
            self.assembler.expiry(self.configuration, self.report, now)
            basis = (
                self.basis_source.current(self.configuration, now, report=self.report)
                if self.basis_source
                else None
            )
            snapshot = self.assembler.build(self.configuration, self.report, basis, now)
            snapshot = replace(snapshot, strategy=self.requested_strategy())
        except InputsUnavailable as error:
            return error
        return now, basis, snapshot

    def _prepare(self, captured):
        """Prepare appliances on the worker without reading event-loop-owned source caches.

        The async caller retains the application state lock because appliance
        services can update their readiness issues. Return an InputsUnavailable
        value on missing prerequisites, otherwise a (now, basis, snapshot) tuple.
        """
        if isinstance(captured, InputsUnavailable):
            return captured
        now, basis, snapshot = captured
        try:
            prepared = self.prepare_snapshot(snapshot, now)
            if self.ev is not None and self.ev.issue:
                raise InputsUnavailable(self.ev.issue)
            return now, basis, prepared
        except InputsUnavailable as error:
            return error

    def _install(self, prepared, *, force, boundary=None):
        """Recheck freshness and install completed preparation on the coordinator's thread."""
        if isinstance(prepared, InputsUnavailable):
            self.invalidate(str(prepared))
            return
        now, basis, snapshot = prepared
        try:
            current = self.clock()
            self.assembler.expiry(self.configuration, self.report, current)
            if current >= basis.valid_until:
                raise InputsUnavailable("forecast_or_prices_invalid")
        except InputsUnavailable as error:
            self.invalidate(str(error))
            return
        versions = (
            basis.config_revision,
            basis.forecast_version,
            basis.price_version,
            snapshot.appliance_revision,
            snapshot.ev_revision,
            snapshot.thermal_revision,
        )
        self.current_snapshot = snapshot
        elapsed = (now - self.last_submission).total_seconds() if self.last_submission else None
        ev_deviation, new_ev_sessions, stale_id = self._ev_changes(snapshot, now)
        regular = boundary is not None and boundary.minute % FINE_INTERVAL_MINUTES == 0
        self.replan_requested = (
            self.replan_requested
            or regular
            or force
            or versions != self.last_basis
            or bool(new_ev_sessions)
            or ev_deviation
            or self.deviated(snapshot, now)
        )
        if not self._submission_due(force, boundary, current):
            return
        reason = self._submission_reason(regular, force, new_ev_sessions, versions)
        self._submit_prepared(snapshot, now, versions, reason, elapsed)
        if self.ev is not None:
            self.ev.record_submitted_sessions(new_ev_sessions, snapshot.snapshot_id, stale_id)
            self.ev.accept_execution_deviations(now)

    def _ev_changes(self, snapshot, now):
        """Read EV departures from published execution and sessions unclaimed by an active round."""
        published = getattr(self.planner, "published", None)
        ev_deviation = bool(
            self.ev is not None
            and self.ev.execution_deviated(published[1] if published else {}, now)
        )
        active = getattr(self.planner, "active", None)
        stale = active if getattr(self.planner, "reason", None) == "stale_input" else None
        stale_id = stale.snapshot_id if stale is not None else None
        new_ev_sessions = (
            self.ev.unsubmitted_sessions(snapshot.problem, stale_id) if self.ev is not None else {}
        )
        return ev_deviation, new_ev_sessions, stale_id

    def _submission_due(self, force, boundary, current):
        """Admit idle first/forced rounds or pending work inside the current clock window."""
        if boundary is None:
            scheduled = self.last_submission is None
        else:
            scheduled = current < boundary + BOUNDARY_START_WINDOW and self.replan_requested
        return not self.planner.busy and (force or scheduled)

    def _submission_reason(self, regular, force, new_ev_sessions, versions):
        """Describe the admitted round using the existing precedence for overlapping causes."""
        changed = (
            ", ".join(
                label
                for label, previous, current in zip(
                    (
                        "configuration",
                        "demand/solar forecasts",
                        "market prices",
                        "appliance requests",
                        "EV charging",
                        "thermal storage",
                    ),
                    self.last_basis,
                    versions,
                    strict=True,
                )
                if previous != current
            )
            if self.last_basis is not None
            else ""
        )
        if regular:
            return "a new quarter-hour started"
        if force:
            return "an explicit settings or user request"
        if self.last_submission is None:
            return "all required inputs are ready"
        if new_ev_sessions:
            return "a new EV session is ready to plan"
        if changed:
            return f"updated {changed}"
        return "pending measurement or publication updates"

    def _submit_prepared(self, snapshot, now, versions, reason, elapsed):
        """Log and latch the exact prepared evidence before handing it to the coordinator."""
        _LOGGER.info(
            "Planning requested: %s. %s",
            reason,
            f"Previous round was {elapsed:.0f} seconds ago."
            if elapsed is not None
            else "This is the first ready request.",
        )
        _LOGGER.debug(
            "Planning input snapshot %s. Measurement version: %s. Future input versions: %s.",
            snapshot.snapshot_id,
            snapshot.measurement_version,
            versions,
        )
        self.last_submission, self.last_basis = now, versions
        self.replan_requested = False
        self.planner.submit(snapshot)

    def deviated(self, snapshot, now):
        """Compare grid power and device state with the active published trajectory.

        A 1 kW grid difference, five percentage points of battery or EV capacity,
        or a 2 °C temperature difference requests a throttled round. Expected
        storage is interpolated within the active interval.
        """
        published = getattr(self.planner, "published", None)
        if not published:
            return False
        original, document = published
        problem = snapshot.problem
        batteries = {
            battery_item.device_id: battery_item.battery for battery_item in problem.batteries
        }
        before = {
            battery_item.device_id: battery_item.battery.initial_kwh
            for battery_item in original.problem.batteries
        }
        vehicles = {work.session_id: work for work in problem.ev_work}
        vehicle_before = {
            work.session_id: work.initial_soc * work.capacity_kwh / FULL_SOC_PERCENT
            for work in original.problem.ev_work
        }
        thermal = {work.device_id: work for work in problem.thermal_work}
        thermal_before = {work.device_id: work.initial_c for work in original.problem.thermal_work}
        for interval, flow in zip(
            original.problem.intervals, document["expected_flows"], strict=True
        ):
            end = interval.start + timedelta(hours=interval.duration_h)
            ends = {
                battery_item["device_id"]: battery_item["end_kwh"]
                for battery_item in flow["batteries"]
            }
            if interval.start <= now < end:
                fraction = (now - interval.start).total_seconds() / (
                    interval.duration_h * SECONDS_PER_HOUR
                )
                return (
                    _battery_stock_deviated(batteries, before, ends, fraction)
                    or _ev_stock_deviated(vehicles, vehicle_before, flow.get("ev", ()), fraction)
                    or _thermal_stock_deviated(
                        thermal, thermal_before, flow.get("thermal", ()), fraction
                    )
                    or _grid_deviated(self.report.readings, flow, interval.duration_h)
                )
            before = ends
            for row in flow.get("ev", ()):
                vehicle_before[row["session_id"]] += row["stored_kwh"]
            for row in flow.get("thermal", ()):
                thermal_before[row["device_id"]] = row["end_c"]
        return False


def _battery_stock_deviated(batteries, before, ends, fraction):
    """Compare each battery with its interpolated, published energy in kWh."""
    for key, battery in batteries.items():
        if key not in before or key not in ends:
            return True
        expected = before[key] + fraction * (ends[key] - before[key])
        if abs(battery.initial_kwh - expected) >= BATTERY_DEVIATION_FRACTION * battery.capacity_kwh:
            return True
    return False


def _ev_stock_deviated(vehicles, vehicle_before, flows, fraction):
    """Compare each observed EV session with the published energy added so far."""
    for row in flows:
        identity = row["session_id"]
        vehicle = vehicles.get(identity)
        if vehicle is not None:
            expected = vehicle_before[identity] + fraction * row["stored_kwh"]
            actual = vehicle.initial_soc * vehicle.capacity_kwh / FULL_SOC_PERCENT
            if abs(actual - expected) >= BATTERY_DEVIATION_FRACTION * vehicle.capacity_kwh:
                return True
    return False


def _thermal_stock_deviated(thermal, thermal_before, flows, fraction):
    """Compare observed temperatures with the published trajectory in degrees Celsius."""
    for row in flows:
        identity = row["device_id"]
        if identity in thermal and identity in thermal_before:
            expected = thermal_before[identity] + fraction * (
                row["end_c"] - thermal_before[identity]
            )
            if abs(thermal[identity].initial_c - expected) >= THERMAL_DEVIATION_C:
                return True
    return False


def _grid_deviated(readings, flow, duration_h):
    """Compare signed grid W with the published interval's mean power."""
    grid_readings = [
        reading_item.value
        for reading_item in readings
        if reading_item.key == "grid.power" or reading_item.key.startswith("grid.power.")
    ]
    imported = flow.get("grid_import", flow.get("grid_to_load", 0) + flow.get("grid_to_battery", 0))
    exported = flow.get("grid_export", flow.get("pv_to_grid", 0) + flow.get("battery_to_grid", 0))
    expected_w = (imported - exported) / duration_h * WATTS_PER_KW
    return bool(grid_readings) and abs(sum(grid_readings) - expected_w) >= GRID_DEVIATION_W
