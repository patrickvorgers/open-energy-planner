"""Coordinate selected observations and independent future inputs before planning."""

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Protocol

from open_energy_planner.appliances.ev.fallback import EV_CONTROL_DEFERRED, EV_FALLBACK_REASONS
from open_energy_planner.home_assistant.observations import (
    BasisSource,
    InputsUnavailable,
    PlanningBasis,
    SnapshotAssembler,
    SourceConfiguration,
    report_capture_is_fresh,
)

from .home_assistant.observed_trajectory import trajectory_deviates
from .installation.model import island_problem
from .installation.power_schedule import battery_override_key
from .optimization.domain import Strategy
from .planning import InputSnapshot, PlanningCoordinator
from .planning_policy import FINE_INTERVAL_MINUTES
from .runtime.diagnostics.logging import failure_trace

MEASUREMENT_BLOCKERS = frozenset(
    {
        "required_measurement_unavailable",
        "required_measurement_expired",
        "report_expired",
        "island_mode_unconfirmed",
        "island_mode_changed",
        "battery_power_override_changed",
        "island_permissions_changed",
    }
)
REPLAN_BOUNDARY_MINUTES = 5
BOUNDARY_START_WINDOW = timedelta(minutes=1)
MINIMUM_PRICE_PUBLICATION_MARGIN = timedelta(seconds=30)
BOUNDARY_RETRY_REASONS = (
    "stale_input",
    "input_expired_during_solve",
    "publication_inputs_expired",
    EV_CONTROL_DEFERRED,
    *EV_FALLBACK_REASONS,
)

_LOGGER = logging.getLogger(__name__)
_INPUT_VERSION_LABELS = (
    "configuration",
    "demand/solar forecasts",
    "market prices",
    "appliance requests",
    "EV charging",
    "thermal storage",
)


def _clock_boundary(now, minutes):
    """Return the most recent UTC clock boundary at the given minute spacing."""
    now = now.astimezone(UTC)
    return now.replace(minute=now.minute // minutes * minutes, second=0, microsecond=0)


def _battery_override_states(report):
    """Project accepted override readings by their exact measurement role."""
    return (
        {}
        if report is None
        else {
            reading.key: {"entity_id": reading.entity_id, "active": reading.value == 1}
            for reading in report.readings
            if battery_override_key(reading.key)
        }
    )


def _active_overrides(states):
    """An unavailable override has the same planning effect as off."""
    return {key for key, state in states.items() if state["active"]}


def _battery_override_changed(previous, current):
    """Treat a coalesced transition and an effective state change as new command authority."""
    return (
        previous.battery_override_boundary != current.battery_override_boundary
        or _active_overrides(_battery_override_states(previous))
        != _active_overrides(_battery_override_states(current))
    )


class ObservationState(Protocol):
    """Define persistence operations required for current-input invalidation and source changes."""

    def invalidate_plan(self) -> None:
        """Revoke the active plan pointer while retaining immutable archived plans."""
        ...

    def store_sources(self, configuration: SourceConfiguration) -> None:
        """Atomically persist source replacement and invalidate the active plan pointer."""
        ...


@dataclass(frozen=True)
class _PreparedObservation:
    """Keep the original capture time, planning basis and prepared snapshot together."""

    now: datetime
    basis: PlanningBasis
    snapshot: InputSnapshot

    @cached_property
    def versions(self):
        """Identify every input that can request a new planning round."""
        return (
            self.basis.config_revision,
            self.basis.forecast_version,
            self.basis.price_version,
            self.snapshot.appliance_revision,
            self.snapshot.ev_revision,
            self.snapshot.thermal_revision,
        )


@dataclass(frozen=True)
class _EVChanges:
    """Keep EV execution deviation, unclaimed sessions and stale snapshot identity together."""

    deviation: bool
    new_sessions: dict
    stale_id: str | None


def _ev_changes(planner, ev, snapshot, now):
    """Read EV departures from published execution and sessions unclaimed by an active round."""
    published = getattr(planner, "published", None)
    deviation = bool(
        ev is not None and ev.execution_deviated(published[1] if published else {}, now)
    )
    active = getattr(planner, "active", None)
    stale = active if getattr(planner, "reason", None) == "stale_input" else None
    stale_id = stale.snapshot_id if stale is not None else None
    new_sessions = ev.unsubmitted_sessions(snapshot.problem, stale_id) if ev is not None else {}
    return _EVChanges(deviation, new_sessions, stale_id)


def _scheduled_submission_due(*, last_submission, replan_requested, boundary, current):
    """Return whether the scheduled window admits a round."""
    if boundary is None:
        return last_submission is None
    return current < boundary + BOUNDARY_START_WINDOW and replan_requested


def _submission_due(planner, *, force, measurement_replan_pending, scheduled):
    """Admit idle first, forced or recovered rounds independently of the scheduled window."""
    return not planner.busy and (force or measurement_replan_pending or scheduled)


def _changed_input_labels(previous, versions):
    """Describe which admitted input versions differ from the last submitted round."""
    if previous is None:
        return ""
    return ", ".join(
        label
        for label, old, new in zip(_INPUT_VERSION_LABELS, previous, versions, strict=True)
        if old != new
    )


def _submission_reason(
    *,
    measurement_replan_pending,
    regular,
    force,
    first_submission,
    new_ev_sessions,
    previous_versions,
    versions,
):
    """Describe the admitted round using the existing precedence for overlapping causes."""
    if measurement_replan_pending:
        return "required Home Assistant measurements recovered"
    changed = _changed_input_labels(previous_versions, versions)
    if regular:
        return "a new quarter-hour started"
    if force:
        return "an explicit settings or user request"
    if first_submission:
        return "all required inputs are ready"
    if new_ev_sessions:
        return "a new EV session is ready to plan"
    if changed:
        return f"updated {changed}"
    return "pending measurement or publication updates"


def _log_submission(observation, reason, elapsed):
    """Log the admitted round and its exact prepared evidence before submission."""
    snapshot, versions = observation.snapshot, observation.versions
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


def _log_recovery_failure(message, error):
    """Log a contained measurement recovery failure with its trace."""
    _LOGGER.error("%s (%s).\n%s", message, type(error).__name__, failure_trace(error))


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
        self.island_mode_configured = False
        self.report = None
        self.island_observation = None
        self.current_snapshot = None
        self.last_submission = None
        self.last_basis = None
        self.replan_requested = False
        self.installation_saved_at: datetime | None = None
        self._measurement_replan_pending = False
        self._measurement_recovery = asyncio.Event()
        self.configuration_issue = lambda: None
        self.requested_strategy = lambda: Strategy.COST
        self.financial_tolerance = lambda: None
        self.solver_budget = lambda: None
        self.estimate_round_duration = lambda _snapshot, _now: timedelta(0)
        self.strategy_issue = lambda: None
        self.island_start_entities = lambda: ()
        self.prepare_snapshot = lambda snapshot, now: snapshot
        self.command_authority_changed = lambda: None
        self.command_offer_withheld = False

    @property
    def prioritizing_first_plan(self):
        """Report whether a submitted first calculation still owns the planner."""
        return self.planner.busy and not self.planner.first_plan_published

    @property
    def background_work(self):
        """Share the planning-owned admission gate with live domain workers."""
        return self.planner.background_work

    def invalidate(self, reason, *, block_text=None, retains_commands=False):
        """Invalidate planning inputs and revoke execution only when its authority was lost."""
        self.current_snapshot = None
        self._measurement_recovery.clear()
        if reason in MEASUREMENT_BLOCKERS:
            self._measurement_replan_pending = True
        if self.last_submission is not None:
            self.replan_requested = True
        self.planner.invalidate(reason, block_text=block_text)
        self.command_offer_withheld = retains_commands
        if not retains_commands:
            self.repository.invalidate_plan()
        self.command_authority_changed()

    def configure(self, configuration):
        # Do not install an unacknowledged revision or invalidate a still-valid plan
        # when the adapter cannot commit the complete replacement.
        """Persist source replacement before installing its revision and clearing old observations."""
        self.repository.store_sources(configuration)
        self.install_configuration(configuration)

    def install_configuration(self, configuration, *, installation_saved=False):
        """Install roles derived from already durable settings, without a second competing settings write."""
        self.configuration = configuration
        self.installation_saved_at = self.clock() if installation_saved else None
        self.island_mode_configured = any(
            spec.key == "grid.island_mode" for spec in configuration.bindings
        )
        self.report = None
        self.island_observation = None
        self.current_snapshot = None
        self.last_basis = None
        self._measurement_replan_pending = False
        self._measurement_recovery.clear()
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
        previous = self.report
        first_capture = previous is None
        self.report = report
        if previous is not None and _battery_override_changed(previous, report):
            self.invalidate("battery_power_override_changed")
        self._accept_island_mode(report)
        if first_capture:
            _LOGGER.info(
                "Home Assistant observation stream received (%d readings). Checking planning prerequisites.",
                len(report.readings),
            )

    def _accept_island_mode(self, report):
        """Revoke publication on a newly confirmed grid transition."""
        reading = next((item for item in report.readings if item.key == "grid.island_mode"), None)
        if reading is None:
            return
        previous = self.island_observation
        self.island_observation = reading
        if previous is not None and (previous.value, previous.observed_at) != (
            reading.value,
            reading.observed_at,
        ):
            self.invalidate("island_mode_changed")

    def refresh(self, *, force=False):
        """Validate every capture and latch material changes for the scheduler."""
        captured = self._capture_refresh()
        if captured is not None:
            self._install(self._prepare(captured), force=force)

    async def run(self, lock, *, sleep=asyncio.sleep):
        """Drive the live schedule independently of API traffic and provider polling."""
        interval = timedelta(minutes=REPLAN_BOUNDARY_MINUTES)
        boundary = self.clock()
        while True:
            boundary = (
                _clock_boundary(max(boundary, self.clock()), REPLAN_BOUNDARY_MINUTES) + interval
            )
            now = await self._wait_until(boundary, sleep)
            if self._periodic_round_due(now, boundary):
                self.replan_requested = True
            boundary = _clock_boundary(now, REPLAN_BOUNDARY_MINUTES)
            if self.replan_requested and not self.planner.busy:
                await self._run_scheduled_refresh(lock, boundary, sleep)

    async def _run_scheduled_refresh(self, lock, boundary, sleep):
        """Give a short physical interval one early retry within the clock block."""
        retry_at = await self._refresh_at_boundary(lock, boundary)
        if retry_at is None or retry_at >= boundary + timedelta(minutes=REPLAN_BOUNDARY_MINUTES):
            return
        await self._wait_until(retry_at, sleep)
        if self.replan_requested and not self.planner.busy:
            await self._refresh_at_boundary(lock, retry_at)

    async def run_measurement_recovery(self, lock):
        """Recheck recovered inputs when the previous calculation has finished draining."""
        while True:
            await self._measurement_recovery.wait()
            task = self.planner.task
            if task is not None:
                await asyncio.wait((task,))
                if not task.cancelled() and (error := task.exception()) is not None:
                    _log_recovery_failure("Previous planning task failed while draining", error)
            async with lock:
                if not self._measurement_recovery.is_set():
                    continue
                self._measurement_recovery.clear()
                try:
                    await self.refresh_async(commit_on_cancel=False)
                except Exception as error:  # noqa: BLE001 - Contain worker preparation failures.
                    _log_recovery_failure("Planning measurement recovery refresh failed", error)

    async def _wait_until(self, boundary, sleep):
        """Wait for the captured UTC boundary without assuming one sleep reaches it."""
        while (now := self.clock()) < boundary:
            await sleep((boundary - now).total_seconds())
        return now

    def _periodic_round_due(self, now, boundary):
        """Latch quarter-hour rounds and retry eligible expired or deferred inputs."""
        return (
            _clock_boundary(now, FINE_INTERVAL_MINUTES) >= boundary
            or self.planner.reason in BOUNDARY_RETRY_REASONS
        )

    async def _refresh_at_boundary(self, lock, boundary):
        """Prepare only inside the admitted clock window after acquiring the app lock."""
        async with lock:
            if self.clock() >= boundary + BOUNDARY_START_WINDOW:
                return
            try:
                return await self.refresh_async(boundary=boundary, commit_on_cancel=False)
            except Exception:
                _LOGGER.exception("Planning boundary refresh failed")

    async def refresh_async(
        self, *, force=False, boundary=None, commit_on_cancel=True, price_cutoff=None
    ):
        """Prepare off-loop, draining cancellation before releasing the caller-held state lock.

        Coordinator mutation and submission remain on the event loop. The state
        lock protects the domain services borrowed by the preparation worker.
        Scheduled and recovery work skip installation when cancelled.
        """
        captured = self._capture_refresh(price_cutoff=price_cutoff)
        if captured is None:
            return None
        prepared, cancellation = await self._prepare_async(captured)
        retry_at = None
        if not self.planner.closed and (cancellation is None or commit_on_cancel):
            retry_at = self._install(prepared, force=force, boundary=boundary)
        if cancellation is not None:
            raise cancellation
        return retry_at

    def _capture_refresh(self, *, price_cutoff=None):
        """Defer new work if only the next solve's tariff margin prevents a usable capture."""
        captured = self._capture(price_cutoff=price_cutoff)
        if (
            price_cutoff is None
            and isinstance(captured, InputsUnavailable)
            and str(captured) == "tariff_coverage_gap"
            and self._active_round_has_prices()
        ):
            self.replan_requested = True
            return None
        return captured

    def _active_round_has_prices(self):
        """Keep the original candidate eligible while its pricing can still be revalidated."""
        if not self.planner.busy:
            return False
        active = self.planner.active
        if active is None or active.price_cutoff is None or not active.current_at(self.clock()):
            return False
        return not isinstance(self._capture(price_cutoff=active.price_cutoff), InputsUnavailable)

    def _capture(self, *, price_cutoff=None):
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
            self.assembler.expiry(
                self.configuration, self.report, now, island_mode=self._in_island_mode
            )
            basis = self._current_basis(now, price_cutoff=price_cutoff)
            snapshot = self.assembler.build(
                self.configuration, self.report, basis, now, island_mode=self._in_island_mode
            )
            snapshot = self._apply_grid_mode(snapshot)
            snapshot = replace(
                snapshot,
                strategy=self.requested_strategy(),
                financial_tolerance=self.financial_tolerance(),
                solver_budget_s=self.solver_budget(),
            )
        except InputsUnavailable as error:
            return error
        return now, basis, snapshot

    def _current_basis(self, now, *, price_cutoff=None):
        """Pass grid authority and any frozen publication cutoff to the basis source."""
        if self.basis_source is None:
            return None
        options = {"island_mode": True} if self._in_island_mode else {}
        if price_cutoff is not None:
            options["price_cutoff"] = price_cutoff
        return self.basis_source.current(self.configuration, now, report=self.report, **options)

    @property
    def _in_island_mode(self):
        """Use only the last confirmed state to waive islanded grid measurements."""
        return self.island_observation is not None and self.island_observation.value == 1

    def battery_power_override_status(self):
        """Expose available override states without treating unavailable as an active override."""
        report = self.report
        if report is None or not report_capture_is_fresh(report.captured_at, self.clock()):
            return {}
        return _battery_override_states(report)

    def grid_mode_status(self):
        """Project the last confirmed state and whether the current capture includes the sensor."""
        if not self.island_mode_configured:
            return None
        return {
            "confirmed": self._in_island_mode if self.island_observation is not None else None,
            "available": self.report is not None
            and self.island_observation in self.report.readings,
        }

    def _apply_grid_mode(self, snapshot):
        """Freeze grid authority and effective limits without changing installed limits."""
        if not self.island_mode_configured:
            return snapshot
        if self.island_observation is None:
            raise InputsUnavailable("island_mode_unconfirmed")
        boundary = self.island_observation.observed_at.isoformat()
        if not self.island_observation.value:
            return replace(snapshot, grid_mode_boundary=boundary)
        permissions = self.island_start_entities()
        previous = self.current_snapshot
        if previous is not None and previous.island_start_entities != permissions:
            self.invalidate("island_permissions_changed")
        return replace(
            snapshot,
            problem=island_problem(snapshot.problem),
            grid_mode_boundary=boundary,
            island_mode=True,
            island_start_entities=permissions,
        )

    async def _prepare_async(self, captured):
        """Drain appliance preparation before the caller can release its state lock."""
        worker = asyncio.create_task(asyncio.to_thread(self._prepare, captured))
        cancellation = None
        while True:
            try:
                return await asyncio.shield(worker), cancellation
            except asyncio.CancelledError as error:
                if worker.cancelled():
                    raise
                cancellation = error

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
            self.invalidate(
                str(prepared),
                block_text=prepared.block_text,
                retains_commands=prepared.retains_commands,
            )
            return
        observation = _PreparedObservation(*prepared)
        force = force or self.installation_saved_at is not None
        current = self._revalidate(observation.basis)
        if current is None:
            return
        now, snapshot = observation.now, observation.snapshot
        versions = observation.versions
        self.current_snapshot = snapshot
        elapsed = (now - self.last_submission).total_seconds() if self.last_submission else None
        changes = _ev_changes(self.planner, self.ev, snapshot, now)
        regular = boundary is not None and boundary.minute % FINE_INTERVAL_MINUTES == 0
        self.replan_requested = self._replan_needed(observation, regular, force, changes)
        self._mark_measurement_recovery()
        scheduled = _scheduled_submission_due(
            last_submission=self.last_submission,
            replan_requested=self.replan_requested,
            boundary=boundary,
            current=current,
        )
        if not _submission_due(
            self.planner,
            force=force,
            measurement_replan_pending=self._measurement_replan_pending,
            scheduled=scheduled,
        ):
            return
        retry_at = self._short_interval_retry(snapshot, current, boundary, force=force)
        if retry_at is not None:
            return retry_at
        new_ev_sessions, stale_id = changes.new_sessions, changes.stale_id
        reason = _submission_reason(
            measurement_replan_pending=self._measurement_replan_pending,
            regular=regular,
            force=force,
            first_submission=self.last_submission is None,
            new_ev_sessions=new_ev_sessions,
            previous_versions=self.last_basis,
            versions=versions,
        )
        self._submit_prepared(observation, reason, elapsed)
        if self.ev is not None:
            self.ev.record_submitted_sessions(new_ev_sessions, snapshot.snapshot_id, stale_id)
            self.ev.accept_execution_deviations(now)

    def price_publication_deadline(self, now):
        """Reserve recent comparable solve time, or thirty seconds during startup."""
        snapshot = self.current_snapshot
        estimate = self.estimate_round_duration(snapshot, now) if snapshot else timedelta(0)
        return now + max(MINIMUM_PRICE_PUBLICATION_MARGIN, estimate)

    def _short_interval_retry(self, snapshot, current, boundary, *, force):
        """Avoid starting scheduled work that is likely to outlast the first physical step."""
        if boundary is None or force or self._measurement_replan_pending:
            return None
        remaining = snapshot.first_interval_end - current
        estimate = self.estimate_round_duration(snapshot, current)
        if remaining <= estimate:
            return max(current, snapshot.first_interval_end)
        return None

    def _mark_measurement_recovery(self):
        """Dismiss the measurement blocker after complete inputs have passed validation."""
        if not self._measurement_replan_pending and self.installation_saved_at is None:
            return
        self.planner.mark_measurements_recovered()
        if self.planner.busy:
            self._measurement_recovery.set()

    def _revalidate(self, basis):
        """Check observation and forecast expiry again before installing completed preparation."""
        try:
            current = self.clock()
            self.assembler.expiry(
                self.configuration, self.report, current, island_mode=self._in_island_mode
            )
            basis.require_fresh(current)
        except InputsUnavailable as error:
            self.invalidate(
                str(error), block_text=error.block_text, retains_commands=error.retains_commands
            )
            return None
        return current

    def _replan_needed(self, observation, regular, force, changes):
        """Keep pending work and request a new round for admitted input or execution changes."""
        if self.replan_requested or regular or force:
            return True
        return (
            observation.versions != self.last_basis
            or bool(changes.new_sessions)
            or changes.deviation
            or self.deviated(observation.snapshot, observation.now)
        )

    def _submit_prepared(self, observation, reason, elapsed):
        """Log and latch the exact prepared evidence before handing it to the coordinator."""
        _log_submission(observation, reason, elapsed)
        self.last_submission, self.last_basis = observation.now, observation.versions
        self.replan_requested = False
        self.installation_saved_at = None
        self._measurement_replan_pending = False
        self._measurement_recovery.clear()
        self.planner.submit(observation.snapshot)

    def deviated(self, snapshot, now):
        """Compare grid power and device state with the active published trajectory.

        A 1 kW grid difference, five percentage points of battery or EV capacity,
        or a 2 °C temperature difference requests a throttled round. Expected
        storage is interpolated within the active interval.
        """
        published = getattr(self.planner, "published", None)
        if not published:
            return False
        startup_allowance = self.ev.startup_grid_allowance(published[1], now) if self.ev else 0
        return trajectory_deviates(
            published, snapshot, self.report, now, startup_allowance=startup_allowance
        )
