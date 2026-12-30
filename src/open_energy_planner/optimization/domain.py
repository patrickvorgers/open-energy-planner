"""Solver-neutral interval, battery, strategy and result contracts for current installation planning."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite
from sys import float_info
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from open_energy_planner.installation.model import InstallationPlan

DEFAULT_POWER_LIMIT_W = 4000
DEFAULT_SOLVER_TIME_LIMIT_SECONDS = 120
MAX_SOLVER_TIME_LIMIT_SECONDS = 240
DEFAULT_REPLAY_TIME_LIMIT_SECONDS = 2


def validate_solver_budget(value):
    """Return a whole-second primary budget within the supported settings range."""
    if type(value) is not int or not (
        DEFAULT_SOLVER_TIME_LIMIT_SECONDS <= value <= MAX_SOLVER_TIME_LIMIT_SECONDS
    ):
        raise ValueError("Invalid solver budget")
    return value


class Strategy(StrEnum):
    """Choose the persistent planning objective without changing device physics."""

    COST = "minimize cost"
    CONSUMPTION = "minimize consumption"


def nonnegative(name: str, value: float) -> None:
    """Reject non-finite or negative physical quantities and monetary bounds."""
    if not isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative")


def _has_identity(value):
    """Check identifiers attached to immutable interval evidence."""
    return isinstance(value, str) and bool(value)


@dataclass(frozen=True, slots=True)
class Interval:
    """Represent one forecast interval: duration in hours, energy in kWh, prices per kWh."""

    start: datetime
    duration_h: float
    buy_price: float
    sell_price: float
    load_kwh: float = 0
    pv_kwh: float = 0
    control_group: str | None = None
    pv_sources: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        """Require aware time, positive duration and finite prices. Allow negative prices."""
        if self.start.utcoffset() is None:
            raise ValueError("Intervals require timezone-aware timestamps")
        if not isfinite(self.duration_h) or self.duration_h <= 0:
            raise ValueError("Interval duration must be finite and positive")
        if not all(isfinite(price) for price in (self.buy_price, self.sell_price)):
            raise ValueError("Prices must be finite. Negative prices are permitted")
        nonnegative("load", self.load_kwh)
        nonnegative("PV", self.pv_kwh)
        self._validate_pv_sources()
        if self.control_group is not None and not _has_identity(self.control_group):
            raise ValueError("Invalid control group")

    def _validate_pv_sources(self):
        """Keep per-source PV measurements immutable and keyed by an explicit identity."""
        if not isinstance(self.pv_sources, tuple):
            raise TypeError("Per-source PV energy must be immutable")
        for identity, energy in self.pv_sources:
            if not _has_identity(identity):
                raise ValueError("Invalid PV source identity")
            nonnegative("PV source", energy)


@dataclass(frozen=True, slots=True)
class Battery:
    """Describe internal energy bounds and terminal power limits for one battery.

    Efficiencies convert terminal charge/discharge to internal energy. Wear is
    charged per internal kWh discharged, never again on charging.
    """

    capacity_kwh: float
    initial_kwh: float
    minimum_kwh: float = 0
    charge_limit_w: float = DEFAULT_POWER_LIMIT_W
    discharge_limit_w: float = DEFAULT_POWER_LIMIT_W
    charge_efficiency: float = 1
    discharge_efficiency: float = 1
    wear_cost_per_kwh: float = 0
    recover_reserve: bool = False
    maximum_kwh: float | None = None

    def __post_init__(self) -> None:
        """Validate energy bounds, nonnegative ratings/fees and efficiencies in (0, 1]."""
        self._validate_bounds()
        if type(self.recover_reserve) is not bool:
            raise TypeError("Reserve recovery must be boolean")
        self._validate_efficiencies()

    def _validate_bounds(self) -> None:
        """Require nonnegative ratings and ordered energy bounds within physical capacity."""
        for name in (
            "capacity_kwh",
            "initial_kwh",
            "minimum_kwh",
            "charge_limit_w",
            "discharge_limit_w",
            "wear_cost_per_kwh",
        ):
            nonnegative(name, getattr(self, name))
        maximum_kwh = self.charging_limit_kwh
        nonnegative("maximum_kwh", maximum_kwh)
        if (
            self.capacity_kwh <= 0
            or self.minimum_kwh > maximum_kwh
            or maximum_kwh > self.capacity_kwh
            or self.initial_kwh > self.capacity_kwh
        ):
            raise ValueError("Invalid battery energy bounds")

    def _validate_efficiencies(self) -> None:
        """Keep both conversion efficiencies finite and inside (0, 1]."""
        for efficiency in (self.charge_efficiency, self.discharge_efficiency):
            if not isfinite(efficiency) or not 0 < efficiency <= 1:
                raise ValueError("Efficiency must lie in (0, 1]")

    @property
    def charging_limit_kwh(self) -> float:
        """Return the configured charge ceiling or the physical capacity when unset."""
        return self.capacity_kwh if self.maximum_kwh is None else self.maximum_kwh


@dataclass(frozen=True, slots=True)
class Costs:
    """Separate currency-valued grid cash flow, wear, switching and terminal battery value.

    Cash cost is imports minus exports and bonuses plus wear. The minimized
    objective subtracts terminal value and estimated ERE income from cash cost
    and adds the charge-point switching penalty. Switching cost stays out of
    cash cost so measured savings keep their grid-cash meaning.
    """

    import_cost: float
    export_income: float
    bonus_income: float
    wear_cost: float
    cash_cost: float
    terminal_value: float
    objective: float
    ere_income: float = 0
    ev_switch_cost: float = 0


class Status(StrEnum):
    """Expose solver outcome without leaking native HiGHS status types."""

    OPTIMAL = "optimal"
    FEASIBLE = "feasible"
    INFEASIBLE = "infeasible"
    UNBOUNDED = "unbounded"
    NO_CANDIDATE = "no_candidate"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SolveSample:
    """Observe a finite incumbent in the final financial search.

    Elapsed seconds count from the worker solve start. Objective and lower bound
    use contract currency, including terminal inventory valuation. A missing
    finite native bound stays None. An incumbent may be retained from an earlier
    service stage, now observed under the final financial objective.
    """

    elapsed_seconds: float
    objective: float
    best_bound: float | None


class SolvePhase(StrEnum):
    """Identify the last reported phase of one solver worker without retaining a plan."""

    WORKER_STARTUP = "worker_startup"
    MODEL_BUILD = "model_build"
    RESERVE = "reserve"
    THERMAL = "thermal"
    APPLIANCES = "appliances"
    EV = "ev"
    CALIBRATION = "calibration"
    CONSUMPTION = "consumption"
    FINANCIAL = "financial"
    RESULT_ASSEMBLY = "result_assembly"
    ERE_COMPARISON = "ere_comparison"
    RESULT_RETURN = "result_return"


@dataclass(frozen=True, slots=True)
class SolveProgress:
    """Report a reached phase and whether a native financial candidate was observed."""

    phase: SolvePhase
    financial_candidate_seen: bool = False


@dataclass(frozen=True, slots=True)
class ReserveProof:
    """Keep summary evidence for the last original reserve checkpoint, in kWh."""

    checkpoint: int
    native_proved: int
    reused: int
    status: str
    best_feasible_shortfall_kwh: float | None
    dual_bound_kwh: float | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ReserveProofProgress(SolveProgress):
    """Transport only the current summary over the solver's existing progress channel."""

    evidence: ReserveProof


@dataclass(frozen=True, slots=True)
class SolveResult:
    """Return an optional candidate, termination reason, timings and objective bound.

    A feasible candidate is not necessarily optimal. Build/solve times are seconds.
    The best bound uses the same currency-valued objective as the candidate.
    Optimal means within the configured native tolerances, not an exact proof
    of equality between the financial candidate and its best bound.
    consumption_optimum_kwh is the feasible grid-side import bound proved within 1 Wh,
    or None when no consumption optimum is reported. It is not a monetary bound.

    Progress and financial_started_seconds use seconds from the worker solve
    start. first_candidate_seconds is None unless a callback observed a finite
    incumbent in the financial stage. It does not establish when that incumbent
    was originally discovered or independently validated. time_limit_seconds is
    the shared preparation/service/search budget, not a per-stage allocation.
    started_at is the UTC solve-start instant. CalculationHistory adds the
    coordinator-to-worker start offset to progress and first-candidate times.
    """

    status: Status
    plan: InstallationPlan | None
    stop_reason: str
    build_seconds: float
    solve_seconds: float
    best_bound: float | None
    consumption_optimum_kwh: float | None = None
    progress: tuple[SolveSample, ...] = ()
    financial_started_seconds: float | None = None
    first_candidate_seconds: float | None = None
    time_limit_seconds: float | None = None
    started_at: datetime | None = None
    timeout_progress: SolveProgress | None = None
    reserve_proof: ReserveProof | None = None
    capture_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FinancialCandidateProgress(SolveProgress):
    """Transfer a complete detached financial candidate to the parent watchdog."""

    candidate: SolveResult


def _validated_margin(value, maximum):
    """Reject booleans, nonnumbers and magnitudes that cannot reach the solver."""
    if type(value) not in (int, float) or not 0 <= value <= maximum:
        raise ValueError("Invalid financial tolerance")
    return float(value)


@dataclass(frozen=True, slots=True)
class FinancialTolerance:
    """Allowed financial objective gap in plan currency and percent."""

    absolute: float
    relative_percent: float

    def __post_init__(self):
        """Require finite nonnegative margins and a percentage from 0 to 100."""
        object.__setattr__(self, "absolute", _validated_margin(self.absolute, float_info.max))
        object.__setattr__(self, "relative_percent", _validated_margin(self.relative_percent, 100))


DEFAULT_FINANCIAL_TOLERANCE = FinancialTolerance(0.25, 0.5)


@dataclass(frozen=True, slots=True)
class SolveOptions:
    """Choose a strategy and bound model construction plus every native priority/financial stage by seconds."""

    time_limit_s: float = DEFAULT_SOLVER_TIME_LIMIT_SECONDS
    strategy: Strategy = Strategy.COST
    battery_directions: tuple[tuple[int, str, int], ...] = ()
    financial_tolerance: FinancialTolerance | None = None

    def __post_init__(self) -> None:
        """Require positive finite seconds and coerce strategy through Strategy. Unknown values raise ValueError."""
        if not isfinite(self.time_limit_s) or self.time_limit_s <= 0:
            raise ValueError("Time limit must be finite and positive")
        object.__setattr__(self, "strategy", Strategy(self.strategy))
