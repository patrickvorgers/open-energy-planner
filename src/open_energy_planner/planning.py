"""Application planning use case: immutable inputs, independent checks, publication gate."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import Protocol

from open_energy_planner.appliances.ev.fallback import (
    EV_CONTROL_DEFERRED,
    EV_SERVICE_UNPROVEN,
    EVFallbackAttempt,
    uncontrolled_snapshot,
)
from open_energy_planner.appliances.ev.model import delivered_power
from open_energy_planner.core.units import FULL_SOC_PERCENT, SECONDS_PER_MINUTE, WATTS_PER_KW
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.optimization.calculation.consumption import (
    CONSUMPTION_PRIORITY_TOLERANCE_KWH,
    CONSUMPTION_PROOF_GAP_KWH,
    CONSUMPTION_VALIDATION_TOLERANCE_KWH,
    evaluate_consumption,
)

from .background_work import BackgroundWork
from .installation.island import shorter_island_plan
from .installation.model import InstallationProblem
from .installation.soc_limits import soc_command_allowed
from .installation.surplus_following import preserve_surplus_authority
from .installation.validation import DEFAULT_VALIDATION_TOLERANCE, validate
from .notifications.model import NoticeText
from .optimization.domain import (
    DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    FinancialTolerance,
    SolveResult,
    Status,
    Strategy,
)
from .optimization.performance import CalculationTiming
from .runtime.diagnostics.input_expiry import PlanningIntervalElapsed, expired_input_notice
from .runtime.diagnostics.logging import failure_trace, owned_validation_message
from .runtime.diagnostics.planning_notifications import (
    PlanningTask,
    PlanningTaskChange,
    changed_planning_tasks_notice,
    explain_planning_problem,
    planning_diagnostic,
)

_LOGGER = logging.getLogger(__name__)
ROUND_TIMING_MAX_AGE = timedelta(minutes=30)
ISLAND_PUBLICATION_MARGIN_SECONDS = 1

# Fixed reasons from independent installation/EV/thermal validation and command mapping.
VALIDATION_MESSAGES = (
    "Controlled household components overlap",
    "Household component balance differs",
    "Household component coverage missing",
    "Household component identities overlap",
    "Household component replacement differs",
    "AC conservation",
    "Appliance start identities",
    "Appliance time window",
    "Aware appliance start",
    "Battery calibration discharge requires a complete planned hold",
    "Battery calibration forbids active discharge",
    "Battery identities",
    "Battery maximum state of charge",
    "Battery reserve",
    "Battery terminal bounds",
    "Bonus result shape",
    "Bonus settlement",
    "Calibration charge must follow its whole-watt request until full",
    "Clipping requires saturated AC output",
    "Clipping requires saturated storage acceptance",
    "Committed appliance disappeared",
    "Committed appliance start changed",
    "Control group command changed",
    "Converter bounds",
    "DC conservation",
    "Disabled PV produces",
    "EV AC energy",
    "EV command group",
    "EV conversion energy",
    "EV finite nonnegative charge",
    "EV fixed power",
    "EV identities",
    "EV interrupted command group",
    "EV minimum power",
    "EV multiple partial stops",
    "EV partial stop",
    "EV power limit",
    "EV target overcharge",
    "EV time window",
    "Financial totals",
    "Finite battery energy",
    "Fractional device command",
    "Grid bound",
    "Grid direction",
    "Installation plan shape",
    "Inverter identities",
    "Missing bonus evidence",
    "PV and battery command identities collide",
    "PV available energy",
    "PV control permission",
    "PV identities",
    "Stored energy conservation",
    "Thermal AC energy",
    "Thermal command identity collides with another device",
    "Thermal finite physical evidence",
    "Thermal fixed heater power",
    "Thermal heat balance",
    "Thermal heating before readiness",
    "Thermal heating before state admission",
    "Thermal identities",
    "Thermal physical bounds",
    "Thermal physical shortfall",
    "Thermal quarter control",
    "Thermal refined control interval",
    "Thermal unmet draw before state admission",
    "Thermal unmet draw requires exhausted heat",
    "Undeclared PV clipping",
    "Whole-watt calibration charge limit",
    "Whole-watt command",
)


def _published_activity_detail(avoided_expiring_prices):
    """Explain a validated plan that used other prices before the original expired."""
    if avoided_expiring_prices:
        return "A validated plan was published without prices that were close to expiry."
    return "A validated plan was published."


def encode(value):
    """Encode aware snapshot datetimes as ISO strings. Reject unsupported JSON values."""
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Unsupported snapshot value: {type(value).__name__}")


def _omit_default_device_evidence(problem):
    """Omit default device evidence from the original planning document."""
    if problem["connection_phases"] is None:
        problem.pop("connection_phases")
    if not problem["islanded"]:
        problem.pop("islanded")
    if not problem["ev_phase_configured"]:
        problem.pop("ev_phase_configured")
    for battery in problem["batteries"]:
        if not battery["power_schedule_overridden"]:
            battery.pop("power_schedule_overridden")
        if battery["power_schedule"] is None:
            battery.pop("power_schedule")
            battery.pop("schedule_timezone")
    for row in (*problem["inverters"], *problem["ev_work"]):
        if not row["phase"]:
            row.pop("phase")
    for work in problem["ev_work"]:
        if not work["startup_delay_s"]:
            work.pop("startup_delay_s")


class _SnapshotRecordMixin:
    """Serialize an input snapshot and project its optional solver time budget."""

    @property
    def additional_solver_time_s(self):
        """Extend dispatch preparation by the same amount as this round's primary deadline."""
        return (
            self.solver_budget_s or DEFAULT_SOLVER_TIME_LIMIT_SECONDS
        ) - DEFAULT_SOLVER_TIME_LIMIT_SECONDS

    def record(self):
        """Return a detached JSON-compatible representation without mutating the original snapshot."""
        record = asdict(self)
        record.pop("future_expiry_source")
        record.pop("avoided_expiring_prices")
        record.pop("price_cutoff")
        _omit_default_device_evidence(record["problem"])
        for work in record["problem"].get("thermal_work", ()):
            if work["continuation_until"] is None:
                work.pop("continuation_mode")
                work.pop("continuation_until")
        if self.problem.monthly_peak is None:
            record["problem"].pop("monthly_peak")
        for field, absent in (
            ("solver_budget_s", None),
            ("battery_override_boundary", None),
            ("financial_tolerance", None),
            ("island_start_entities", ()),
        ):
            if record[field] == absent:
                record.pop(field)
        if self.grid_mode_boundary is None:
            record.pop("grid_mode_boundary")
            record.pop("island_mode")
        return json.loads(json.dumps(record, default=encode, allow_nan=False))

    @property
    def battery_power_overrides(self):
        """Identify batteries whose normal limits were authorized for this solve."""
        return sorted(
            unit.device_id for unit in self.problem.batteries if unit.power_schedule_overridden
        )

    @property
    def digest(self):
        """Hash the canonical snapshot record to identify its exact planning inputs."""
        body = json.dumps(self.record(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(body.encode()).hexdigest()


@dataclass(frozen=True)
class InputSnapshot(_SnapshotRecordMixin):
    """Freeze physical inputs, strategy, source versions and evidence for one round.

    ``maximum_input_age_s`` bounds measurement admission during calculation.
    ``future_valid_until`` is an optional timezone-aware instant (not necessarily
    UTC) that independently limits published command validity to actual forecast
    or provider expiry. When None, plan end and ``command_deadline`` determine
    that bound. It does not extend measurement admission age.
    The limiting provider is retained for live diagnostics and excluded from
    historical snapshot records and their hashes.
    """

    snapshot_id: str
    config_revision: str
    measured_at: datetime
    measurement_version: str
    forecast_version: str
    price_version: str
    problem: InstallationProblem
    strategy: str = "minimize cost"
    maximum_input_age_s: float = SECONDS_PER_MINUTE
    source: str = "synthetic"
    measurement_evidence: tuple = ()
    source_configuration: tuple = ()
    measurement_issues: tuple = ()
    contract_version: str | None = None
    tariff_evidence: tuple = ()
    avoided_expiring_prices: tuple[str, ...] = ()
    price_cutoff: datetime | None = None
    bonus_evidence: tuple = ()
    site_location: SiteLocation | None = None
    demand_evidence: tuple = ()
    solar_evidence: tuple = ()
    future_valid_until: datetime | None = None
    appliance_revision: str | None = None
    appliance_evidence: tuple = ()
    load_components: tuple = ()
    ev_revision: str | None = None
    ev_evidence: tuple = ()
    ev_connections: tuple = ()
    ev_power_bounds: tuple[tuple[str, float], ...] = ()
    thermal_revision: str | None = None
    thermal_evidence: tuple = ()
    financial_tolerance: FinancialTolerance | None = None
    future_expiry_source: str | None = None
    solver_budget_s: int | None = None
    grid_mode_boundary: str | None = None
    battery_override_boundary: str | None = None
    island_mode: bool = False
    island_start_entities: tuple[str, ...] = ()

    def __post_init__(self):
        """Require explicit versions, aware time, a domain problem and a positive age bound."""
        if self.future_valid_until is not None and self.future_valid_until.utcoffset() is None:
            raise ValueError("Future input expiry requires a timezone")
        if self.measured_at.utcoffset() is None:
            raise ValueError("Snapshot timestamp requires a timezone")
        self._validate_version_references()
        if not isinstance(self.problem, InstallationProblem) or not isinstance(
            self.problem.intervals, tuple
        ):
            raise ValueError("A frozen installation input snapshot is required")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
        if not isfinite(self.maximum_input_age_s) or self.maximum_input_age_s <= 0:
            raise ValueError("Snapshot age bound must be finite and positive")

    def _validate_version_references(self):
        """Keep all required input versions explicit before solving."""
        for revision in (
            self.snapshot_id,
            self.config_revision,
            self.measurement_version,
            self.forecast_version,
            self.price_version,
        ):
            if not isinstance(revision, str) or not revision:
                raise ValueError("Snapshot version references must be explicit")

    @property
    def first_interval_end(self):
        """Return the end of the first physical step, including an appliance or EV split."""
        first = self.problem.intervals[0]
        return first.start + timedelta(hours=first.duration_h)

    def current_at(self, now):
        """Require fresh measurements and a live candidate's first transfer interval still usable.

        Later steps assume the first planned energy transfer occurred. Reject a live
        candidate that finishes after that interval, without shortening an already
        accepted plan's command validity to its first step.
        """
        return self.measured_at <= now and self.admission_time_left_s(now) > 0

    def admission_time_left_s(self, now):
        """Return seconds until the measurements or live control interval expire."""
        age = (now - self.measured_at).total_seconds()
        remaining = self.maximum_input_age_s - age
        if self.source == "home_assistant":
            return min(remaining, (self.first_interval_end - now).total_seconds())
        return remaining


class Solver(Protocol):
    """Define asynchronous solving without leaking native solver objects into orchestration."""

    async def solve(
        self,
        problem: InstallationProblem,
        *,
        strategy=Strategy.COST,
        financial_tolerance: FinancialTolerance | None = None,
        solver_budget_s: float | None = None,
        worker_budget_s: float | None = None,
    ) -> SolveResult:
        """Solve asynchronously using the requested strategy, defaulting to cost.

        The service omits the strategy keyword on the default cost path.
        A captured financial preference applies only during financial search.
        """
        ...


@dataclass(frozen=True)
class PlanningOutcome:
    """Pair a complete validated wire document, if any, with an explicit calculation reason.

    ``result`` retains the solver outcome for calculation history. It is None
    when no solver ran or no result returned. It can remain present after a
    candidate is rejected or its inputs expire, while ``document`` is None.
    """

    document: dict | None
    reason: str
    result: SolveResult | None = None
    fallback_snapshot: InputSnapshot | None = None
    ev_fallback_attempt: EVFallbackAttempt | None = None
    block_text: NoticeText | None = None

    @property
    def timeout_phase(self):
        """Return the worker's last known timeout phase when it reported progress."""
        progress = self.result.timeout_progress if self.result else None
        return progress.phase if progress else None


class CommandMapper:
    """Project independently checked installation flows into per-device command proposals."""

    def build(self, snapshot, result, costs, generated_at):
        """Delegate validated installation flows to a schema-3 command document.

        The caller owns independent physical and financial validation. After checking
        the installation input type, this method delegates conversion and envelope
        construction to ``installation.commands.plan_document``. Fixed battery targets
        convert kWh over interval hours to terminal DC watts, positive for discharge
        and negative for charging. They must be whole watts, while grid following
        has no fixed target. PV permissions and EV/thermal consumption commands are
        mapped by that same delegate. Validity is bounded by the plan horizon,
        publication deadline and available future-input expiry.

        This creates a new document and plan UUID without changing the inputs,
        persisting state or executing physical equipment.

        Args:
            snapshot: InputSnapshot containing the InstallationProblem and frozen
                configuration, measurement, forecast and tariff evidence.
            result: SolveResult containing a non-None InstallationPlan that has
                already passed independent physical and financial validation.
            costs: Independently recomputed Costs in the contract currency, retained
                separately from physical energy and power quantities.
            generated_at: Timezone-aware publication time for the document and its
                bounded command deadline.

        Returns:
            A new plain schema-3 dictionary with typed per-device command proposals,
            original input evidence, strategy and independently recomputed costs.

        Raises:
            TypeError: The snapshot does not contain an InstallationProblem.
            ValueError: Delegated conversion finds a fractional fixed battery target,
                mismatched interval/device counts or colliding command identities.
        """
        if not isinstance(snapshot.problem, InstallationProblem):
            raise TypeError("Device commands require an installation problem")
        from .installation.commands import plan_document

        return plan_document(snapshot, result, costs, generated_at)


_HINT_INTERVAL_FIELDS = ("load_kwh", "pv_kwh", "buy_price", "sell_price")


def _indexed_hint_intervals(intervals):
    """Index the current physical and price inputs by each exact solver slot."""
    return {
        (interval.start, interval.duration_h): (
            index,
            tuple(getattr(interval, key) for key in _HINT_INTERVAL_FIELDS),
            dict(interval.pv_sources),
        )
        for index, interval in enumerate(intervals)
    }


def _matching_battery_directions(snapshot, original, flows):
    """Match complete solver intervals, never compacted commands or stored energy."""
    current = _indexed_hint_intervals(snapshot.problem.intervals)
    devices = {unit.device_id for unit in snapshot.problem.batteries}
    hints = {}
    for interval, flow in zip(original["problem"]["intervals"], flows, strict=True):
        index = _matching_hint_index(current, interval)
        if index is None:
            continue
        for battery in flow["batteries"]:
            hint = _battery_direction(battery, devices)
            if hint is not None:
                identity, direction = hint
                hints[index, identity] = direction
    return tuple((index, identity, direction) for (index, identity), direction in hints.items())


def _matching_hint_index(current, interval):
    """Use a past slot only when its timing, rates, load and PV inputs exactly match."""
    start = datetime.fromisoformat(interval["start"])
    match = current.get((start, interval["duration_h"]))
    if match is None or match[1:] != (
        tuple(interval[key] for key in _HINT_INTERVAL_FIELDS),
        dict(interval["pv_sources"]),
    ):
        return None
    return match[0]


def _battery_direction(battery, devices):
    """Accept an unambiguous flow direction for a current device."""
    identity = battery["device_id"]
    charge, discharge = battery["charge_kwh"], battery["discharge_kwh"]
    if identity not in devices or not all(isfinite(value) for value in (charge, discharge)):
        return None
    if min(charge, discharge) < 0:
        return None
    charging = charge > DEFAULT_VALIDATION_TOLERANCE
    discharging = discharge > DEFAULT_VALIDATION_TOLERANCE
    return (identity, int(charging)) if charging != discharging else None


def _eligible_hint_plan(snapshot, plan):
    """Require the current live source and an eligible, compatible published plan."""
    return (
        snapshot.source == "home_assistant"
        and isinstance(plan, dict)
        and plan.get("solution_status") in (Status.OPTIMAL, Status.FEASIBLE)
        and plan.get("config_revision") == snapshot.config_revision
        and plan.get("strategy") == snapshot.strategy
        and not plan.get("ev_control_deferred")
    )


def _published_battery_directions(snapshot, plan, now):
    """Read optional battery-direction hints only from compatible published live evidence."""
    if not _eligible_hint_plan(snapshot, plan):
        return ()
    try:
        valid_until = datetime.fromisoformat(plan["valid_until"])
        original = plan["input_snapshot"]
        if valid_until <= now or original["source"] != snapshot.source:
            return ()
        revisions = ("contract_version", "ev_revision", "appliance_revision", "thermal_revision")
        if any(original[key] != getattr(snapshot, key) for key in revisions):
            return ()
        return _matching_battery_directions(snapshot, original, plan["expected_flows"])
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError):
        return ()


class PlanningService:
    """Calculate and independently validate complete candidates before wire projection."""

    def __init__(self, solver: Solver, *, validator=None, clock=None, published_plan=None):
        """Bind a domain solver, independent validator and optional deterministic test clock."""
        self.solver = solver
        self.published_plan = published_plan
        self.validator = validator if validator is not None else validate
        self.clock = clock or (lambda: datetime.now(UTC))

    async def _solve(self, snapshot, now):
        """Return the chosen result with the exact fallback input if the worker used it."""
        directions = (
            _published_battery_directions(snapshot, self.published_plan(), now)
            if self.published_plan is not None
            else ()
        )
        hints = {"battery_directions": directions} if directions else {}
        if snapshot.financial_tolerance is not None:
            hints["financial_tolerance"] = snapshot.financial_tolerance
        if snapshot.solver_budget_s is not None:
            hints["solver_budget_s"] = snapshot.solver_budget_s
        solve_with_fallback = getattr(self.solver, "solve_with_ev_fallback", None)
        if solve_with_fallback and snapshot.ev_power_bounds:
            fallback = await asyncio.to_thread(uncontrolled_snapshot, snapshot)
            if fallback is not None:
                return await self._solve_ev(snapshot, fallback, solve_with_fallback, hints)
        if snapshot.strategy == Strategy.COST:
            return await self.solver.solve(snapshot.problem, **hints), None, None, None
        return (
            await self.solver.solve(snapshot.problem, strategy=Strategy.CONSUMPTION, **hints),
            None,
            None,
            None,
        )

    async def _solve_ev(self, snapshot, fallback, solve, hints):
        """Check the speculative candidate before selection and carry its independent evidence."""
        checked = None

        async def check(result):
            """Reject unusable base evidence without delaying or replacing a controlled result."""
            nonlocal checked
            try:
                checked = await self._check_candidate(fallback, result)
            except ValueError:
                return False
            return checked is not None

        result, attempt = await solve(
            snapshot.problem,
            fallback.problem,
            strategy=snapshot.strategy,
            check_fallback=check,
            **hints,
        )
        if attempt and attempt.used:
            return result, fallback, attempt, checked
        return result, None, attempt, None

    async def calculate(self, snapshot: InputSnapshot) -> PlanningOutcome:
        """Reject stale/unsupported input and invalid candidates before returning a full document.

        Recheck input age after solving and validation. Consumption requires a
        proved primary optimum. A feasible financial result is not cost optimal.
        """
        if snapshot.strategy not in tuple(Strategy):
            return PlanningOutcome(None, "unsupported_strategy")
        now = self.clock()
        if not snapshot.current_at(now):
            return PlanningOutcome(
                None, "stale_input", block_text=expired_input_notice(snapshot, now)
            )
        result = None
        fallback = attempt = None
        try:
            solved = await self._solve(snapshot, now)
            result, fallback, attempt, _ = solved
            return await self._admit_result(snapshot, solved)
        except ValueError as error:
            _LOGGER.warning(
                "Calculated plan failed validation (%s). No partial plan will be published. Check the input and solver diagnostics.",
                owned_validation_message(error, VALIDATION_MESSAGES)
                or "unrecognized candidate data",
            )
            _LOGGER.debug(
                "Rejected planning candidate diagnostics (%s).\n%s",
                type(error).__name__,
                failure_trace(error),
            )
        except (TypeError, RuntimeError, IndexError, KeyError):
            _LOGGER.exception(
                "Plan calculation failed unexpectedly. No partial plan will be published. Check the solver diagnostics."
            )
        return PlanningOutcome(
            None,
            EV_SERVICE_UNPROVEN if fallback is not None else "candidate_rejected",
            result,
            ev_fallback_attempt=attempt,
        )

    async def _admit_result(self, snapshot, solved):
        """Start a fresh bounded prefix search only after proved full-horizon infeasibility."""
        result, fallback, attempt, checked = solved
        if snapshot.island_mode and result.status == Status.INFEASIBLE:
            budget = snapshot.solver_budget_s or DEFAULT_SOLVER_TIME_LIMIT_SECONDS
            fresh_seconds = snapshot.admission_time_left_s(self.clock())
            # Leave time for the coordinator's publication checks on the latest inputs.
            budget = min(budget, fresh_seconds - ISLAND_PUBLICATION_MARGIN_SECONDS)
            short = await shorter_island_plan(snapshot, budget, self._try_island_prefix)
            if short is not None:
                return short
        outcome = await self._validate_and_map(fallback or snapshot, result, attempt, checked)
        return replace(outcome, ev_fallback_attempt=attempt)

    async def _try_island_prefix(self, snapshot, remaining):
        """Use the normal solver and check both the candidate and the command projection."""
        now = self.clock()
        if not snapshot.current_at(now):
            return None
        options = {"solver_budget_s": remaining, "worker_budget_s": remaining}
        if snapshot.strategy != Strategy.COST:
            options["strategy"] = snapshot.strategy
        if snapshot.financial_tolerance is not None:
            options["financial_tolerance"] = snapshot.financial_tolerance
        result = await self.solver.solve(snapshot.problem, **options)
        try:
            outcome = await self._validate_and_map(snapshot, result, None, None)
        except ValueError:
            _LOGGER.debug("Island prefix rejected during validation.", exc_info=True)
            return None
        if outcome.document is None:
            return None
        outcome.document["island_horizon_shortened"] = True
        return replace(outcome, fallback_snapshot=snapshot)

    async def _check_candidate(self, snapshot, result):
        """Independently verify physics, costs and the optional consumption optimum."""
        if not _candidate_available(result):
            return None
        costs = await asyncio.to_thread(self.validator, snapshot.problem, result.plan)
        metrics = await asyncio.to_thread(evaluate_consumption, snapshot.problem, result.plan)
        if snapshot.strategy == Strategy.CONSUMPTION and _consumption_proof_rejected(
            result, metrics
        ):
            return None
        return costs, metrics

    async def _validate_and_map(self, snapshot, result, attempt, checked):
        """Project the selected candidate using current command validity and verified costs."""
        if not _candidate_available(result):
            return PlanningOutcome(None, result.stop_reason, result)
        evidence = checked or await self._check_candidate(snapshot, result)
        if evidence is None:
            return PlanningOutcome(None, "consumption_objective_rejected", result)
        costs, metrics = evidence
        document, expiry = await self._map_current_candidate(snapshot, result, costs)
        if document is None:
            return PlanningOutcome(None, "input_expired_during_solve", result, block_text=expiry)
        if snapshot.strategy == Strategy.CONSUMPTION:
            document["consumption_objective"] = {
                **asdict(metrics),
                "corrected_import_kwh": metrics.corrected_import_kwh,
                "proven_optimum_kwh": result.consumption_optimum_kwh,
                "tolerance_kwh": CONSUMPTION_PRIORITY_TOLERANCE_KWH,
                "terminal_method": "initial_stock_grid_replacement",
            }
        if attempt is not None and attempt.used:
            document["ev_control_deferred"] = True
            document["ev_fallback_reason"] = attempt.primary_reason
            return PlanningOutcome(document, EV_CONTROL_DEFERRED, result, snapshot)
        return PlanningOutcome(document, "validated", result)

    async def _map_current_candidate(self, snapshot, result, costs):
        """Only project commands while the independently validated inputs remain current."""
        now = self.clock()
        if not snapshot.current_at(now):
            return None, expired_input_notice(snapshot, now)
        document = await asyncio.to_thread(CommandMapper().build, snapshot, result, costs, now)
        now = self.clock()
        if not snapshot.current_at(now):
            return None, expired_input_notice(snapshot, now)
        return document, None


def _candidate_available(result):
    """Require a solver-success status and the physical candidate it attests to."""
    return result.status in (Status.OPTIMAL, Status.FEASIBLE) and result.plan is not None


def _consumption_proof_rejected(result, metrics):
    """Accept an improvement within the proof gap or equality within numerical precision."""
    optimum = result.consumption_optimum_kwh
    if optimum is None or not isfinite(optimum) or optimum < 0:
        return True
    numerical_allowance = CONSUMPTION_PRIORITY_TOLERANCE_KWH + CONSUMPTION_VALIDATION_TOLERANCE_KWH
    difference = metrics.corrected_import_kwh - optimum
    return not -CONSUMPTION_PROOF_GAP_KWH - numerical_allowance <= difference <= numerical_allowance


class PublicationSuperseded(Exception):
    """Publication revalidation rejected inputs that changed or expired after calculation."""

    def __init__(self, reason="", *, block_text=None):
        """Carry the exact observed cause separately from the stable audit reason."""
        super().__init__(reason)
        self.block_text = block_text


@dataclass(frozen=True)
class _DispatchInterval:
    """Timing context for one interval that still has valid battery dispatch."""

    interval: object
    current: object
    until: datetime


@dataclass
class _DispatchTracker:
    """Advance validated battery energy and limited commands across dispatch intervals."""

    before: dict
    batteries: dict
    energy: dict
    until: datetime
    limited: tuple
    steps: object
    command: object

    def allow_interval(self, interval, flow, current):
        """Validate one interval and advance projections only when its commands fit."""
        window = _DispatchInterval(interval, current, self.until)
        fraction, remaining_start, remaining_end, ends, changed = _interval_energy_change(
            flow, self.before, self.batteries, window
        )
        if not _project_battery_energy(self.energy, self.batteries, changed):
            return False
        if not self._command_allowed(fraction, remaining_start, remaining_end):
            return False
        self.before = ends
        return True

    def _command_allowed(self, fraction, start, end):
        """Require a covering command that respects the current SoC control policy."""
        if not self.limited or fraction <= 0:
            return True
        self.command = _covering_command(self.command, self.steps, start, end)
        return self.command is not None and _limited_commands_allowed(
            self.limited, self.command[2], self.energy
        )


def _interval_energy_change(flow, before, batteries, window):
    """Project one interval's flow onto its remaining valid fraction and tracked batteries."""
    interval = window.interval
    start, end = interval.start, interval.start + timedelta(hours=interval.duration_h)
    remaining_start = max(start, window.current.measured_at)
    remaining_end = min(end, window.until)
    fraction = (
        max(0, (remaining_end - remaining_start).total_seconds()) / (end - start).total_seconds()
    )
    ends = {
        battery_item["device_id"]: battery_item["end_kwh"] for battery_item in flow["batteries"]
    }
    changed = {key: (ends[key] - before[key]) * fraction for key in batteries}
    return fraction, remaining_start, remaining_end, ends, changed


def _dispatch_setup(document, original, current):
    """Build initial projections and limits, or return None when battery identities differ."""
    before = {
        battery_item.device_id: battery_item.battery.initial_kwh
        for battery_item in original.problem.batteries
    }
    batteries = {unit.device_id: unit for unit in current.problem.batteries}
    if before.keys() != batteries.keys():
        return None
    energy = {key: unit.battery.initial_kwh for key, unit in batteries.items()}
    limited = tuple(
        unit for unit in batteries.values() if unit.charge_soc_limits or unit.discharge_soc_limits
    )
    steps = iter(_command_windows(document)) if limited else iter(())
    return _DispatchTracker(
        before=before,
        batteries=batteries,
        energy=energy,
        until=datetime.fromisoformat(document["valid_until"]),
        limited=limited,
        steps=steps,
        command=next(steps, None),
    )


def battery_dispatch_available(document, original, current):
    """Check remaining valid dispatch against measured storage, without treating forecast drift as a fault.

    Use validated internal-energy changes, including losses, only until command expiry.
    Later horizon steps will be reconsidered by subsequent rounds. Physical protection
    and fast grid-following remain owned by HA and equipment.
    """
    tracker = _dispatch_setup(document, original, current)
    if tracker is None:
        return False
    for interval, flow in zip(original.problem.intervals, document["expected_flows"], strict=True):
        if interval.start >= tracker.until:
            break
        if not tracker.allow_interval(interval, flow, current):
            return False
    return True


def _project_battery_energy(energy, batteries, changes):
    """Advance the measured projection while preserving reserve and storage room."""
    for key, unit in batteries.items():
        battery = unit.battery
        before = energy[key]
        floor = min(battery.minimum_kwh, before)
        energy[key] += changes[key]
        if (
            not floor - DEFAULT_VALIDATION_TOLERANCE
            <= energy[key]
            <= battery.capacity_kwh + DEFAULT_VALIDATION_TOLERANCE
        ):
            return False
        maximum_kwh = (
            battery.capacity_kwh if unit.calibration_charge else battery.charging_limit_kwh
        )
        if before > maximum_kwh + DEFAULT_VALIDATION_TOLERANCE:
            if energy[key] > before + DEFAULT_VALIDATION_TOLERANCE:
                return False
        elif energy[key] > maximum_kwh + DEFAULT_VALIDATION_TOLERANCE:
            return False
    return True


def _command_windows(document):
    """Read the actual devices and time coverage of each grouped plan command."""
    for command in document.get("steps", ()):
        yield (
            datetime.fromisoformat(command["start"]),
            datetime.fromisoformat(command["end"]),
            command.get("devices", {}),
        )


def _covering_command(command, steps, start, end):
    """Advance past expired groups and require full coverage of the remaining interval."""
    while command is not None and command[1] <= start:
        command = next(steps, None)
    if command is not None and command[0] <= start and command[1] >= end:
        return command
    return None


def _limited_commands_allowed(units, devices, energy):
    """Check fixed power against the projection and leave permitted following to local control."""
    for unit in units:
        command = devices.get(unit.device_id, {})
        power = command.get("power_w")
        mode = command.get("mode")
        if mode == "follow_grid_target":
            if not unit.can_follow_grid or power is not None:
                return False
            continue
        if (
            mode != "fixed_power"
            or type(power) is not int
            or not soc_command_allowed(
                unit, power, energy[unit.device_id], DEFAULT_VALIDATION_TOLERANCE
            )
        ):
            return False
    return True


def _ev_dispatch_rejection(document, original_problem, original_ev, current):
    """Check remaining authorized EV charge against current session capacity.

    Prorate each interval's maximum possible delivered kWh to its overlap with the window from the
    current measurement to plan expiry. Reject missing sessions with
    `ev_session_unavailable` and insufficient room with `ev_capacity_unavailable`.
    Return None if all sessions can accept the remaining charge.
    """
    current_ev = {work.session_id: work for work in getattr(current.problem, "ev_work", ())}
    until = datetime.fromisoformat(document["valid_until"])
    for work in original_ev:
        fresh = current_ev.get(work.session_id)
        if fresh is None:
            return "ev_session_unavailable"
        charge = sum(
            (
                delivered_power(row["power_w"], work.delivery_points)
                * interval.duration_h
                / WATTS_PER_KW
                if work.startup_delay_s
                else row["stored_kwh"]
            )
            * max(
                0,
                (
                    min(interval.start + timedelta(hours=interval.duration_h), until)
                    - max(interval.start, current.measured_at)
                ).total_seconds(),
            )
            / timedelta(hours=interval.duration_h).total_seconds()
            for interval, flow in zip(
                original_problem.intervals, document["expected_flows"], strict=True
            )
            for row in flow.get("ev", [])
            if row["session_id"] == work.session_id
        )
        if (
            charge
            > fresh.capacity_kwh * (FULL_SOC_PERCENT - fresh.initial_soc) / FULL_SOC_PERCENT
            + DEFAULT_VALIDATION_TOLERANCE
        ):
            return "ev_capacity_unavailable"
    return None


def _unique_device_labels(values):
    """Keep configured device identities in first-seen order without duplicates."""
    return tuple(dict.fromkeys(value for value in values if value))


def _changed_mapping_keys(before, after):
    """Keep changed, added or removed mapping keys in deterministic order."""
    return [
        key
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key) or (key in before) != (key in after)
    ]


def _appliance_change_labels(original, current):
    """Name changed appliance tasks from confirmed scheduling state."""
    before = {work.task_id: work for work in getattr(original.problem, "appliances", ())}
    after = {work.task_id: work for work in getattr(current.problem, "appliances", ())}
    changed = [
        work.entity_id
        for task_id in _changed_mapping_keys(before, after)
        for work in (before.get(task_id), after.get(task_id))
        if work is not None
    ]
    return _unique_device_labels(changed)


def _ev_point_labels(original, current, point_ids):
    """Resolve changed charging point identities from matching frozen evidence."""
    evidence = {
        row.get("work", {}).get("point_id"): row["energy_entity"]
        for snapshot in (current, original)
        for row in snapshot.ev_evidence
        if row.get("energy_entity") and row.get("work", {}).get("point_id")
    }
    return [evidence.get(point_id, point_id) for point_id in sorted(point_ids)]


def _changed_ev_points(original, current, before, after):
    """Collect charging points whose sessions or connected vehicles changed."""
    changed_points = {
        work.point_id
        for session_id in _changed_mapping_keys(before, after)
        for work in (before.get(session_id), after.get(session_id))
        if work is not None
    }
    before_connections = {row["point_id"]: row.get("vehicle_id") for row in original.ev_connections}
    after_connections = {row["point_id"]: row.get("vehicle_id") for row in current.ev_connections}
    changed_points.update(_changed_mapping_keys(before_connections, after_connections))
    return changed_points


def _ev_change_labels(original, current):
    """Name changed EV sessions, charging limits and connected vehicles."""
    before = {work.session_id: work for work in getattr(original.problem, "ev_work", ())}
    after = {work.session_id: work for work in getattr(current.problem, "ev_work", ())}
    limits = _changed_mapping_keys(dict(original.ev_power_bounds), dict(current.ev_power_bounds))
    changed_points = _changed_ev_points(original, current, before, after)
    return _unique_device_labels((*limits, *_ev_point_labels(original, current, changed_points)))


def _thermal_evidence_labels(snapshot):
    """Map configured heating identities to their evidence entity in one snapshot."""
    labels = {}
    for row in snapshot.thermal_evidence:
        configuration = row.get("configuration", {})
        identity = configuration.get("id")
        label = configuration.get("energy_entity") or configuration.get("climate_entity")
        if identity and label:
            labels[identity] = label
    return labels


def _thermal_change_labels(original, current):
    """Name changed heating stores and rooms from work and frozen configuration evidence."""
    before = {work.device_id: work for work in getattr(original.problem, "thermal_work", ())}
    after = {work.device_id: work for work in getattr(current.problem, "thermal_work", ())}
    changed = _changed_mapping_keys(before, after)
    evidence = _thermal_evidence_labels(original) | _thermal_evidence_labels(current)
    return _unique_device_labels(evidence.get(device_id, device_id) for device_id in changed)


def _changed_planning_tasks(original, current):
    """Identify changed scheduling revisions and concrete configured devices when known."""
    has_ev_inputs = getattr(original.problem, "ev_work", ()) or original.ev_power_bounds
    checks = (
        (
            original.appliance_revision != current.appliance_revision,
            PlanningTask.APPLIANCE,
            _appliance_change_labels,
        ),
        (
            has_ev_inputs and original.ev_revision != current.ev_revision,
            PlanningTask.EV,
            _ev_change_labels,
        ),
        (
            original.thermal_revision != current.thermal_revision,
            PlanningTask.HEATING,
            _thermal_change_labels,
        ),
    )
    return tuple(
        PlanningTaskChange(task, label_devices(original, current))
        for changed, task, label_devices in checks
        if changed
    )


def _planning_failure_reason(snapshot, outcome):
    """Distinguish a proven island constraint failure from other calculation failures."""
    if snapshot.island_mode and outcome.result and outcome.result.status == Status.INFEASIBLE:
        return "island_plan_infeasible"
    return outcome.reason or "no_usable_plan"


def _battery_schedule_zones(snapshot):
    """Bind the time zones used to apply the local daily windows in the solver."""
    return {
        unit.device_id: unit.schedule_timezone
        for unit in snapshot.problem.batteries
        if unit.power_schedule is not None
    }


def _authority_boundary_changed(original, current):
    """Reject a candidate prepared for a different configuration, strategy or grid transition."""
    if (original.config_revision, original.strategy) != (current.config_revision, current.strategy):
        return "configuration_changed"
    if original.grid_mode_boundary != current.grid_mode_boundary:
        return "island_mode_changed"
    if (
        original.battery_override_boundary != current.battery_override_boundary
        or original.battery_power_overrides != current.battery_power_overrides
    ):
        return "battery_power_override_changed"
    if _battery_schedule_zones(original) != _battery_schedule_zones(current):
        return "configuration_changed"
    if original.island_start_entities != current.island_start_entities:
        return "island_permissions_changed"
    return None


def _planning_work_changed(original, current):
    """Treat a new problem type conservatively even without a task-specific change."""
    return type(original.problem) is not type(current.problem) or bool(
        _changed_planning_tasks(original, current)
    )


def _discard_detail(error, reason):
    """Keep the changed-work explanation for logs and skipped activity records."""
    if reason == "planning_work_changed" and error.block_text is not None:
        return error.block_text.message
    return None


@dataclass(frozen=True)
class _RoundActivityResult:
    """Carry one finished attempt's outcome and changed-work explanation to activity reporting."""

    outcome: PlanningOutcome
    calculation_reason: str
    superseded: bool
    discard_detail: str | None = None


def _publication_window_rejection(document, now, original, current):
    """Bind a candidate to its exact snapshot before testing unexpired dispatch."""
    if document["input_snapshot_id"] != original.snapshot_id:
        return "candidate_input_mismatch"
    if not original.current_at(now) or not current.current_at(now):
        return "publication_inputs_expired"
    if not battery_dispatch_available(document, original, current):
        return "battery_dispatch_unavailable"
    if any(
        not work.initially_heating and work.ready_at <= now
        for work in getattr(original.problem, "thermal_work", ())
    ):
        return "thermal_dispatch_window_elapsed"
    return None


class PlanningCoordinator:
    """Finish valid calculations while coalescing ordinary updates into the next round.

    ``block_reason`` retains the current blocker during recovery calculation.
    ``blocked_since`` is the aware start of the current process-local blocked episode.
    It remains set while calculating and clears only after successful publication.
    It is None before the first blocker and resets with the process.
    """

    def __init__(
        self,
        service: PlanningService,
        publish: Callable[[dict], Awaitable[None]],
        *,
        clock=None,
        explain=None,
        record_calculation=None,
    ):
        """Create a coordinator with an async publication callback.

        ``clock`` supplies timezone-aware instants for diagnostic elapsed seconds.
        It defaults to the current UTC time. Injected clocks must remain aware.
        ``explain`` supplies module-owned diagnostic text without changing admission.
        ``record_calculation`` is awaited once per attempted round in the finally
        block after publication disposition, as ``(snapshot, outcome, started,
        finished, reason)``. The timestamps are aware instants. ``outcome`` is
        None if calculation did not return. ``reason`` is ``published``, an
        outcome or supersession reason, or ``planning_error``. Callback exceptions
        are logged and contained. A slow callback delays the next round, so the
        callback must enqueue optional persistence rather than wait for storage.
        """
        self.service, self.publish = service, publish
        self.clock = clock or (lambda: datetime.now(UTC))
        self.explain = explain or explain_planning_problem
        self.record_calculation = record_calculation
        self.events = None
        self.latest = None
        self.active = None
        self.published = None
        self.task = None
        self.first_plan_published = False
        self.background_work = BackgroundWork()
        self.timeout_phase = None
        self.closed = False
        self.status, self.reason = "not_ready", None
        self.blocked_since = None
        self.block_reason = None
        self.block_text = None
        self.interval_misses = 0
        self._round_timing = None

    @staticmethod
    def _timing_key(snapshot):
        """Compare rounds with the same configured strategy, budget and device work revisions."""
        return (
            snapshot.config_revision,
            snapshot.strategy,
            snapshot.solver_budget_s,
            snapshot.appliance_revision,
            snapshot.ev_revision,
            snapshot.thermal_revision,
        )

    def estimate_round_duration(self, snapshot, now):
        """Use only the last recent round that produced a usable solver candidate."""
        if self._round_timing is not None:
            key, finished, duration = self._round_timing
            if (
                key == self._timing_key(snapshot)
                and timedelta(0) <= now - finished < ROUND_TIMING_MAX_AGE
            ):
                return duration
        return timedelta(0)

    def _remember_round_timing(self, snapshot, outcome, reason, calculation_started):
        """Keep measured time through validation and publication, even for an expired candidate."""
        if outcome is None or outcome.result is None or not _candidate_available(outcome.result):
            return
        if reason == "published" or (
            reason in {"input_expired_during_solve", "publication_inputs_expired"}
            and isinstance(self.block_text, PlanningIntervalElapsed)
        ):
            finished = self.clock()
            self._round_timing = (
                self._timing_key(snapshot),
                finished,
                finished - calculation_started,
            )

    def _set_status(self, status, reason=None, *, block_text=None):
        """Overwrite status and reason, logging changed blockers once.

        The first blocker starts an episode. Later reasons retain that start.
        Calculating keeps the episode open. Only ready logs elapsed seconds and
        clears it after successful publication. Diagnostic state is not persisted.
        """
        now = self.clock()
        text = None
        if status in {"not_ready", "failed"} and reason:
            text = self._retain_blocker(reason, now, block_text)
            self.interval_misses = (
                self.interval_misses + 1 if isinstance(block_text, PlanningIntervalElapsed) else 0
            )
        elif status == "ready":
            self.interval_misses = 0
            if self.block_reason:
                self._clear_blocker(now)
        self.status, self.reason = status, reason
        if self.events and status != "calculating":
            self._report_availability(status, reason, text)

    def _retain_blocker(self, reason, now, block_text):
        """Keep the episode's first instant and use the latest known explanation for this reason."""
        evidence = block_text or self._block_explanation(reason)
        previous = self.block_reason
        if evidence is not None or reason != previous:
            self.block_text = evidence
        text = self.block_text or explain_planning_problem(reason)
        if reason == previous:
            return text
        self.blocked_since = self.blocked_since or now
        _LOGGER.info(
            "Planning blocked: %s (previous: %s). %s",
            reason,
            previous or "none",
            planning_diagnostic(reason, text),
        )
        self.block_reason = reason
        return text

    def _block_explanation(self, reason):
        """Retain frozen expiry evidence while the same reason still blocks planning."""
        if (
            reason == self.block_reason
            and self.block_text is not None
            and self.block_text.expired_at is not None
        ):
            return self.block_text
        return self.explain(reason)

    def _clear_blocker(self, now):
        """Close the retained blocker episode after a successful publication."""
        _LOGGER.info(
            "Planning resumed after %.1f seconds. Previous blocker: %s",
            max(0, (now - self.blocked_since).total_seconds()),
            self.block_reason,
        )
        self.block_reason = self.blocked_since = self.block_text = None

    def _report_availability(self, status, reason, text):
        """Project the coordinator's status and safe explanation to the activity stream."""
        from .activities.events import Health

        if status == "ready":
            health = Health.AVAILABLE
            default = "A validated plan is available."
        else:
            health = Health.UNKNOWN
            default = (
                "Waiting for a validated plan. Existing commands retain their original validity."
            )
            if status == "not_ready" and reason:
                health = Health.UNAVAILABLE
            elif status == "failed":
                health = Health.DEGRADED
        message = planning_diagnostic(reason, text) if text is not None else default
        self.events.availability("planning", health, message)

    @property
    def busy(self):
        """Report whether a submitted round is running or still being recorded."""
        return self.task is not None and not self.task.done()

    def submit(self, snapshot: InputSnapshot):
        """Replace the latest requested snapshot and start a worker task only when needed."""
        if self.closed:
            raise RuntimeError("Planning coordinator is closed")
        self.latest = snapshot
        if not self.busy:
            self.background_work.planning.set()
            self.task = asyncio.create_task(self._run())

    def invalidate(self, reason, *, block_text=None):
        """Revoke the current generation and keep the supplied not-ready reason authoritative."""
        self.latest = None
        self.published = None
        self._set_status("not_ready", reason, block_text=block_text)

    def mark_measurements_recovered(self):
        """Replace an obsolete blocker with progress while no valid plan is available."""
        if self.status == "not_ready":
            self._set_status("calculating")

    def publication_rejection(self, document, now, current):
        """Keep snapshot evidence and reject hard changes or infeasible unexpired dispatch only."""
        original = self.active
        if original is None or current is None or self.closed:
            return "inputs_unavailable"
        if reason := _authority_boundary_changed(original, current):
            return reason
        original_ev = getattr(original.problem, "ev_work", ())
        if _planning_work_changed(original, current):
            return "planning_work_changed"
        reason = _publication_window_rejection(document, now, original, current)
        if reason is not None:
            return reason
        return _ev_dispatch_rejection(document, original.problem, original_ev, current)

    def publication_error(self, document, now, current):
        """Identify the rejected snapshot using the same clock as publication admission."""
        preserve_surplus_authority(document, self.active, current)
        reason = self.publication_rejection(document, now, current)
        if reason is None:
            return None
        text = None
        if reason == "publication_inputs_expired":
            expired = self.active if not self.active.current_at(now) else current
            text = expired_input_notice(expired, now)
        elif reason == "planning_work_changed":
            text = changed_planning_tasks_notice(_changed_planning_tasks(self.active, current))
        return PublicationSuperseded(reason, block_text=text)

    async def _run(self):
        """Drain coalesced inputs until the active round settles or the coordinator closes."""
        try:
            while not self.closed and self.latest is not None:
                if await self._run_round(self.latest):
                    return
        finally:
            self.background_work.planning.clear()

    async def _run_round(self, snapshot):
        """Complete and audit one attempt. Return whether the coordinator should stop draining."""
        self.active = snapshot
        self.timeout_phase = None
        self._set_status("calculating")
        started = monotonic()
        calculation_started = self.clock()
        outcome = None
        calculation_reason = "planning_error"
        superseded = False
        discard_detail = None
        activity = None
        _LOGGER.debug(
            "Planning calculation started. Snapshot: %s. Strategy: %s. Intervals: %d.",
            snapshot.snapshot_id,
            snapshot.strategy,
            len(snapshot.problem.intervals),
        )
        try:
            activity = await self._begin_round_activity(snapshot)
            outcome = await self.service.calculate(snapshot)
            calculation_reason = outcome.reason
            calculation_reason, stop = await self._apply_calculated_outcome(
                snapshot, outcome, started
            )
            if stop is not None:
                return stop
        except PublicationSuperseded as error:
            superseded = True
            calculation_reason = str(error) or "inputs_changed"
            discard_detail = _discard_detail(error, calculation_reason)
            self._discard_superseded_round(snapshot, error)
        except asyncio.CancelledError:
            calculation_reason = "interrupted"
            raise
        except Exception:
            calculation_reason = "planning_error"
            _LOGGER.exception("Planning round failed. No partial plan published")
            if not self.closed and snapshot is self.latest:
                self._set_status("failed", "planning_error")
        finally:
            self._remember_round_timing(snapshot, outcome, calculation_reason, calculation_started)
            result = _RoundActivityResult(outcome, calculation_reason, superseded, discard_detail)
            await self._finish_round_activity(activity, result, snapshot.avoided_expiring_prices)
            await self._record_round(snapshot, outcome, calculation_started, calculation_reason)
        return snapshot is self.latest

    async def _apply_calculated_outcome(self, snapshot, outcome, started):
        """Publish a validated document or retain failure for the owning snapshot.

        Return the audit reason and an explicit drain decision only when the
        outcome already determines it. Otherwise re-evaluate after auditing.
        """
        if self.closed:
            return outcome.reason, True
        if outcome.document is None:
            if snapshot is not self.latest:
                return outcome.reason, False
            self.timeout_phase = outcome.timeout_phase
            reason = _planning_failure_reason(snapshot, outcome)
            self._set_status("failed", reason, block_text=outcome.block_text)
            return reason, None
        await self._publish_round(snapshot, outcome, started)
        if self.closed or self.latest is None:
            return "published", False
        self._set_status("ready", outcome.reason)
        return "published", None

    def _discard_superseded_round(self, snapshot, error):
        """Clear authority only if the discarded candidate still owns the latest input."""
        reason = str(error) or "inputs_changed"
        detail = _discard_detail(error, reason)
        detail = f" {detail}" if detail else ""
        _LOGGER.info(
            "Plan discarded before publication (%s).%s No partial plan was activated. %s",
            reason,
            detail,
            "Rechecking the latest inputs."
            if snapshot is not self.latest and self.latest is not None
            else "Waiting for the next valid input refresh.",
        )
        if snapshot is self.latest:
            self.invalidate(str(error) or "publication_inputs_expired", block_text=error.block_text)

    async def _begin_round_activity(self, snapshot):
        """Start optional progress reporting with the captured calculation horizon."""
        if not self.events:
            return None
        intervals = snapshot.problem.intervals
        context = (
            {
                "start": intervals[0].start.isoformat(),
                "end": (
                    intervals[-1].start + timedelta(hours=intervals[-1].duration_h)
                ).isoformat(),
            }
            if intervals
            else None
        )
        return await self.events.start(
            "planning", "planning", "Calculate energy plan", context=context
        )

    async def _publish_round(self, snapshot, outcome, started):
        """Validate the exact candidate basis and publish only after the current authority check."""
        self.active = outcome.fallback_snapshot or snapshot
        error = self.publication_error(outcome.document, self.service.clock(), self.latest)
        if error is not None:
            raise error
        await self.publish(outcome.document)
        self.published = (self.active, outcome.document)
        self.first_plan_published = True
        _LOGGER.info(
            "Plan published in %.2f seconds. Strategy: %s. Validated forecast intervals: %d.",
            monotonic() - started,
            snapshot.strategy,
            len(self.active.problem.intervals),
        )
        _LOGGER.debug(
            "Published plan %s from input snapshot %s. Valid until %s.",
            outcome.document.get("plan_id"),
            snapshot.snapshot_id,
            outcome.document.get("valid_until"),
        )

    async def _finish_round_activity(self, activity, result, avoided_expiring_prices=()):
        """Finish active progress reporting in publication, interruption and shutdown precedence."""
        if not activity:
            return

        outcome = result.outcome
        published = result.calculation_reason == "published"
        state, detail = self._round_activity_result(result)
        if published:
            detail = _published_activity_detail(avoided_expiring_prices)
        await self.events.finish(
            activity,
            state,
            detail,
            usable=published,
            context={
                "plan_id": outcome.document.get("plan_id"),
                "plan_generated_at": outcome.document.get("generated_at"),
                "plan_strategy": outcome.document.get("strategy"),
            }
            if published
            else None,
        )

    def _round_activity_result(self, result):
        """Classify unfinished rounds while preserving the original command lease."""
        from .activities.events import Outcome

        detail = "No plan was activated. Existing commands retain their original validity."
        if result.calculation_reason == "published":
            return Outcome.COMPLETED, detail
        if result.calculation_reason == "interrupted":
            return Outcome.INTERRUPTED, detail
        if self.closed:
            return Outcome.CANCELLED, detail
        if result.superseded:
            return (
                Outcome.SKIPPED,
                f"{result.discard_detail} {detail}" if result.discard_detail else detail,
            )
        return Outcome.FAILED, detail

    async def _record_round(self, snapshot, outcome, calculation_started, calculation_reason):
        """Record the final attempt after activity completion, containing audit writer failures."""
        if self.record_calculation is not None:
            try:
                await self.record_calculation(
                    snapshot,
                    outcome,
                    CalculationTiming(calculation_started, self.clock(), calculation_reason),
                )
            except Exception:
                _LOGGER.exception("Calculation history unavailable. Planning is unaffected")

    async def wait(self):
        """Wait for the current coordinator task when a round has been started."""
        if self.task:
            await self.task

    async def close(self):
        """Prevent further submission and await completion without publishing a closed result."""
        self.closed = True
        stop = getattr(getattr(self.service, "solver", None), "request_stop", None)
        if stop is not None:
            stop()
        await self.wait()
