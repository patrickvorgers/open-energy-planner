"""Run a battery scenario against a detached original plan without publishing it."""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.installation.commands import simulation_document
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.highs.installation import InstallationModelFactory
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
        if (
            any(
                instant.utcoffset() is None or instant.timestamp() % QUARTER.total_seconds()
                for instant in (self.start, self.end)
            )
            or self.start >= self.end
        ):
            raise ValueError("Select an increasing range of whole planning quarters.")
        if self.device_id is not None and (
            not isinstance(self.device_id, str) or not self.device_id
        ):
            raise ValueError("Select a battery from this plan.")
        if not isinstance(self.action, str):
            raise TypeError("Choose a supported battery action.")
        if self.action in FORCED:
            if (
                self.device_id is None
                or type(self.power_w) is not int
                or self.power_w <= 0
                or self.end - self.start != QUARTER
            ):
                raise ValueError("Choose one battery, one quarter and a positive whole-watt power.")
        elif self.action not in EXCLUSIONS or self.power_w is not None:
            raise ValueError("Choose a supported battery action.")


def _lock(native, expression, value):
    """Check inactive constants and otherwise pin the native expression."""
    if isinstance(expression, (float, int)):
        if abs(expression - value) > 1e-8:
            raise ValueError("Saved interval is incompatible with the simulation.")
    else:
        native.addConstr(expression == value)


def _lock_rows(context, index, rows, prefix, identity, names, *, ports=False):
    """Preserve each recorded device flow in the prefix on its original energy boundary."""
    for row in rows:
        binding = context.binding(prefix + row[identity])
        variables = binding.ports if ports else binding.variables
        for variable, field in names:
            _lock(context.native, variables[variable][index], row[field])


def _lock_interval(context, index, flow):
    """Keep energy, prices and device decisions before the editable range fixed."""
    grid = context.binding("grid").variables
    for direction in ("import", "export"):
        _lock(context.native, grid[direction][index], flow["grid_" + direction])
    _lock_rows(
        context,
        index,
        flow["batteries"],
        "bat:",
        "device_id",
        (
            ("charge", "charge_kwh"),
            ("discharge", "discharge_kwh"),
            ("energy", "end_kwh"),
        ),
    )
    _lock_rows(
        context,
        index,
        flow["inverters"],
        "inv:",
        "inverter_id",
        (
            ("import", "import_kwh"),
            ("export", "export_kwh"),
            ("clip", "clipping"),
        ),
    )
    _lock_rows(
        context,
        index,
        flow["solar"],
        "pv:",
        "source_id",
        (
            ("used", "used_kwh"),
            ("on", "enabled"),
        ),
    )
    _lock_rows(
        context,
        index,
        flow.get("ev", ()),
        "ev:",
        "session_id",
        (
            ("ac", "ac_kwh"),
            ("stored", "stored_kwh"),
            ("power", "power_w"),
        ),
        ports=True,
    )
    _lock_rows(
        context,
        index,
        flow.get("thermal", ()),
        "thermal:",
        "device_id",
        (
            ("ac", "ac_kwh"),
            ("end_c", "end_c"),
            ("power", "power_w"),
            ("unmet_draw", "unmet_draw_kwh"),
        ),
        ports=True,
    )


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


def _apply_action(context, interval, index, scenario, devices):
    """Use physical terminal energy for each retained billing segment."""
    for device_id in devices:
        variables = context.binding("bat:" + device_id).variables
        if scenario.action in EXCLUSIONS:
            for direction in EXCLUSIONS[scenario.action]:
                _lock(context.native, variables[direction][index], 0)
        else:
            opposite = "discharge" if scenario.action == "charge" else "charge"
            _lock(context.native, variables[opposite][index], 0)
            target_kwh = scenario.power_w * interval.duration_h / WATTS_PER_KW
            _lock(context.native, variables[scenario.action][index], target_kwh)


@dataclass(frozen=True)
class ScenarioFactory:
    """Keep native scenario constraints local to this isolated HiGHS build."""

    original: dict
    scenario: Scenario

    def build(self, problem: InstallationProblem):
        """Compose the ordinary model, pin the original prefix, and restrict the selection."""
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
                    interval,
                    index,
                    scenario,
                    (scenario.device_id,) if scenario.device_id else devices,
                )
        return model


def _check_archive(problem, original, scenario):
    """Reject controls outside coverage and archives that cannot reproduce their original prefix."""
    start, last = problem.intervals[0].start, problem.intervals[-1]
    end = last.start + timedelta(hours=last.duration_h)
    if (
        scenario.start < start
        or scenario.end > end
        or not any(interval.start == scenario.start for interval in problem.intervals)
    ):
        raise ValueError("Choose complete quarters within the original plan.")
    if (
        not problem.batteries
        or scenario.device_id is not None
        and scenario.device_id not in {unit.device_id for unit in problem.batteries}
    ):
        raise ValueError("Select a battery from this plan.")
    if any(
        unit.calibration_due_at or unit.calibration_hold_until for unit in problem.batteries
    ) or any(work.buffer for work in problem.thermal_work):
        raise ValueError(
            "This plan has a calibration or thermal buffer that cannot yet be replayed."
        )
    if original.get("ev_control_deferred"):
        raise ValueError("This plan deferred vehicle control and cannot be simulated.")


def solve_scenario(original, scenario):
    """Return a validated, non-executable chart projection or a typed unavailable result."""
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
        "plan": simulation_document(original, problem, result.plan, asdict(costs)),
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
