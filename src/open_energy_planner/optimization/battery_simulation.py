"""Run a battery scenario against a detached original plan without publishing it."""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.installation.commands import simulation_document
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.process.worker import configure_worker_threads
from open_energy_planner.optimization.domain import FinancialTolerance, SolveOptions
from open_energy_planner.runtime.diagnostics.solver_replay import restore_problem

SIMULATION_SOLVER_SECONDS = 20
SIMULATION_WORKER_SECONDS = 30
EXCLUSIONS = {
    "skip_charge": ("charge",),
    "skip_discharge": ("discharge",),
    "idle": ("charge", "discharge"),
}
FORCED = {"charge", "discharge"}
QUARTER = timedelta(minutes=15)


@dataclass(frozen=True)
class Scenario:
    """Apply one command at the battery DC terminals over whole control quarters."""

    start: datetime
    end: datetime
    device_id: str | None
    action: str
    power_w: int | None = None

    def __post_init__(self):
        """Refuse ambiguous scopes, watt values and partial control quarters."""
        _require_quarter_range(self.start, self.end)
        _require_battery_identity(self.device_id)
        if not isinstance(self.action, str):
            raise TypeError("Choose a supported battery action.")
        if self.action in FORCED:
            self._require_fixed_power()
        elif self.action not in EXCLUSIONS or self.power_w is not None:
            raise ValueError("Choose a supported battery action.")

    def _require_fixed_power(self):
        """Keep exact directional power unambiguous in both identity and duration."""
        if self.device_id is None or self.end - self.start != QUARTER:
            raise ValueError("Choose one battery and one quarter for an exact power.")
        if type(self.power_w) is not int or self.power_w <= 0:
            raise ValueError("Enter a positive whole-watt battery power.")


def _require_quarter_range(start, end):
    """Check time ordering and absolute control boundaries, independent of DST."""
    boundaries = (start, end)
    if start >= end or any(not _quarter_boundary(instant) for instant in boundaries):
        raise ValueError("Select an increasing range of whole planning quarters.")


def _quarter_boundary(instant):
    """Return whether an aware timestamp begins an absolute control quarter."""
    return instant.utcoffset() is not None and instant.timestamp() % QUARTER.total_seconds() == 0


def _require_battery_identity(device_id):
    """Reserve null for the explicit all-batteries choice."""
    if device_id is not None and (not isinstance(device_id, str) or not device_id):
        raise ValueError("Select a battery from this plan.")


def _lock(native, expression, value):
    """Check inactive constants and otherwise pin the native expression."""
    if isinstance(expression, (float, int)):
        if abs(expression - value) > 1e-8:
            raise ValueError("Saved interval is incompatible with the simulation.")
    else:
        native.addConstr(expression == value)


@dataclass(frozen=True)
class FlowColumns:
    """Map one archived device collection to the corresponding native binding."""

    collection: str
    prefix: str
    identity: str
    names: tuple[tuple[str, str], ...]
    ports: bool = False


_PREFIX_FLOWS = (
    FlowColumns(
        "batteries",
        "bat:",
        "device_id",
        (
            ("charge", "charge_kwh"),
            ("discharge", "discharge_kwh"),
            ("energy", "end_kwh"),
        ),
    ),
    FlowColumns(
        "inverters",
        "inv:",
        "inverter_id",
        (
            ("import", "import_kwh"),
            ("export", "export_kwh"),
            ("clip", "clipping"),
        ),
    ),
    FlowColumns("solar", "pv:", "source_id", (("used", "used_kwh"), ("on", "enabled"))),
    FlowColumns(
        "ev",
        "ev:",
        "session_id",
        (
            ("ac", "ac_kwh"),
            ("stored", "stored_kwh"),
            ("power", "power_w"),
        ),
        ports=True,
    ),
    FlowColumns(
        "thermal",
        "thermal:",
        "device_id",
        (
            ("ac", "ac_kwh"),
            ("end_c", "end_c"),
            ("power", "power_w"),
            ("unmet_draw", "unmet_draw_kwh"),
        ),
        ports=True,
    ),
)


def _lock_rows(context, index, rows, columns):
    """Preserve each recorded device flow in the prefix on its original energy boundary."""
    for row in rows:
        binding = context.binding(columns.prefix + row[columns.identity])
        variables = binding.ports if columns.ports else binding.variables
        for variable, field in columns.names:
            _lock(context.native, variables[variable][index], row[field])


def _lock_interval(context, index, flow):
    """Keep energy, prices and device decisions before the editable range fixed."""
    grid = context.binding("grid").variables
    for direction in ("import", "export"):
        _lock(context.native, grid[direction][index], flow["grid_" + direction])
    for columns in _PREFIX_FLOWS:
        _lock_rows(context, index, flow.get(columns.collection, ()), columns)


def _lock_starts(context, plan, start, problem):
    """Retain a started cycle and forbid inserting an appliance start in history."""
    scheduled = {
        row["task_id"]: datetime.fromisoformat(row["start"]) for row in plan["appliance_schedule"]
    }
    for work in problem.appliances:
        binding = context.binding("task:" + work.task_id)
        archived = scheduled.get(work.task_id)
        for instant, variable in zip(
            binding.ports["starts"], binding.variables["start"], strict=True
        ):
            if instant < start:
                _lock(context.native, variable, instant == archived)


def _apply_action(context, index, scenario, devices):
    """Use physical terminal energy for each retained billing segment."""
    for device_id in devices:
        variables = context.binding("bat:" + device_id).variables
        if scenario.action in EXCLUSIONS:
            for direction in EXCLUSIONS[scenario.action]:
                _lock(context.native, variables[direction][index], 0)
        else:
            opposite = "discharge" if scenario.action == "charge" else "charge"
            _lock(context.native, variables[opposite][index], 0)
            target_kwh = scenario.power_w * context.intervals[index].duration_h / WATTS_PER_KW
            _lock(context.native, variables[scenario.action][index], target_kwh)


@dataclass(frozen=True)
class ScenarioFactory:
    """Keep native scenario constraints local to this isolated HiGHS build."""

    original: dict
    scenario: Scenario

    def build(self, problem: InstallationProblem):
        """Compose the ordinary model, pin the original prefix, and restrict the selection."""
        from open_energy_planner.optimization.adapters.highs.installation import (
            InstallationModelFactory,
        )

        model = InstallationModelFactory().build(problem)
        scenario = self.scenario
        devices = tuple(unit.device_id for unit in problem.batteries)
        _lock_starts(model.context, self.original, scenario.start, problem)
        for index, (interval, flow) in enumerate(
            zip(problem.intervals, self.original["expected_flows"], strict=True)
        ):
            if interval.start < scenario.start:
                _lock_interval(model.context, index, flow)
            elif interval.start < scenario.end:
                _apply_action(
                    model.context,
                    index,
                    scenario,
                    (scenario.device_id,) if scenario.device_id else devices,
                )
        return model


def _check_archive(problem, original, scenario):
    """Reject controls outside coverage and archives that cannot reproduce their original prefix."""
    _check_archive_range(problem.intervals, scenario)
    devices = {unit.device_id for unit in problem.batteries}
    if not devices or (scenario.device_id is not None and scenario.device_id not in devices):
        raise ValueError("Select a battery from this plan.")
    _require_replayable_dispatch(problem, original)


def _check_archive_range(intervals, scenario):
    """Accept only a complete retained quarter range without splitting existing billing segments."""
    boundaries = {interval.start for interval in intervals}
    last = intervals[-1]
    boundaries.add(last.start + timedelta(hours=last.duration_h))
    if scenario.start not in boundaries or scenario.end not in boundaries:
        raise ValueError("Choose complete quarters within the original plan.")


def _require_replayable_dispatch(problem, original):
    """Refuse archived service state whose prefix cannot be fixed by the replay model."""
    if any(unit.calibration_due_at or unit.calibration_hold_until for unit in problem.batteries):
        raise ValueError("This plan has a calibration that cannot yet be replayed.")
    if any(work.buffer for work in problem.thermal_work):
        raise ValueError("This plan has a thermal buffer that cannot yet be replayed.")
    if original.get("ev_control_deferred"):
        raise ValueError("This plan deferred vehicle control and cannot be simulated.")


def solve_scenario(original, scenario):
    """Return a validated, non-executable chart projection or a typed unavailable result."""
    from open_energy_planner.optimization.adapters.highs import HighsSolver

    problem = restore_problem(original["input_snapshot"]["problem"])
    _check_archive(problem, original, scenario)
    margin = original["input_snapshot"].get("financial_tolerance")
    options = SolveOptions(
        time_limit_s=SIMULATION_SOLVER_SECONDS,
        strategy=original["strategy"],
        financial_tolerance=FinancialTolerance(**margin) if margin is not None else None,
    )
    result = HighsSolver(factory=ScenarioFactory(original, scenario)).solve(problem, options)
    if result.plan is None:
        return {"status": result.status.value}
    costs = validate(problem, result.plan)
    initial = {unit.device_id: unit.battery.initial_kwh for unit in problem.batteries}
    inventory = sum(curve.value(initial[curve.device_id]) for curve in problem.terminal_valuations)
    return {
        "status": result.status.value,
        "economics": {
            "original": original["independent_costs"]["objective"] + inventory,
            "alternative": costs.objective + inventory,
        },
        "plan": simulation_document(
            original, problem, result.plan, asdict(costs), status=result.status
        ),
    }


def run_simulation(payload, sender):
    """Keep one bounded HiGHS simulation in a separate native worker."""
    try:
        configure_worker_threads()
        sender.send(solve_scenario(*payload))
    except (ValueError, KeyError, TypeError, IndexError):
        sender.send({"status": "unavailable"})
    finally:
        sender.close()
