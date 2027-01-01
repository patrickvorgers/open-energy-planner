"""Native on/off heat storage with proven draw, comfort and ending-stock priorities."""

from datetime import timedelta
from math import exp, expm1, isfinite
from time import perf_counter

import highspy

from open_energy_planner.appliances.thermal.model import ThermalFlow, active_hours
from open_energy_planner.core.units import SECONDS_PER_MINUTE, WATTS_PER_KW

from ....planning_policy import FINE_INTERVAL_MINUTES
from .recovery import set_time_budget
from .thermal_buffer import buffer_flow, declare_buffer

THERMAL_PRIORITY_TOLERANCE_KWH = 1e-7
THERMAL_TIME_TOLERANCE_SECONDS = 1e-6


def declare(context, problem):
    """Declare quarter-shared heaters and exact lumped temperatures for constant segment heat rates.

    Each segment assumes constant electrical input and served thermal draw.
    Unavailable heat remains an explicit unmet part of the declared draw.
    Unmet draw requires an exhausted ending store, never discretionary rejection.
    A zero-heating lower envelope rules out exhaustion before adding its binary.
    Exact exponential loss integration weights both by the same heating factor.
    Physical losses and draw begin at state_at. Heater permission begins at ready_at.
    """
    for work in problem.thermal_work:
        _declare_store(context, work, problem.intervals)


def _declare_store(context, work, intervals):
    """Allocate one store, bind its segment flows, then add its terminal temperature bound."""
    if len(work.demand_kwh) != len(intervals):
        raise ValueError("Thermal demand interval count")
    binding = context.register("thermal:" + work.device_id)
    temperatures = context.variables(binding, "temperature", lb=0, ub=work.maximum_c)
    deficits = context.variables(
        binding, "shortfall", lb=0, ub=work.capacity_kwh_per_c * work.minimum_c
    )
    if work.buffer is None:
        previous, ac, power, _on, unmet = _declare_segments(
            context.native, work, intervals, binding
        )
        binding.ports.update(ac=ac, power=power, unmet_draw=unmet)
    else:
        previous = declare_buffer(context, binding, work, intervals)
    native = context.native
    terminal_deficit = native.addVariable(lb=0, ub=work.capacity_kwh_per_c * work.terminal_c)
    native.addConstr(terminal_deficit >= work.capacity_kwh_per_c * (work.terminal_c - previous))
    binding.ports.update(
        end_c=temperatures,
        shortfall=deficits,
        terminal_shortfall=terminal_deficit,
    )


def _declare_segments(native, work, intervals, binding):
    """Add chronological heat balance and comfort bounds using the current store's variables."""
    temperatures = binding.variables["temperature"]
    deficits = binding.variables["shortfall"]
    controls, ac_rows, power_rows, on_rows, unmet_rows = {}, [], [], [], []
    previous = work.initial_c
    passive_temperature = work.initial_c
    for interval_index, step in enumerate(intervals):
        hours = active_hours(work, step)
        ambient = work.ambient_for(interval_index)
        unmet_draw = 0
        if hours:
            on, power = _heater_command(native, work, step, controls)
            ac = power * hours / WATTS_PER_KW
            demand = work.demand_kwh[interval_index]
            exponent = work.loss_w_per_c / WATTS_PER_KW * hours / work.capacity_kwh_per_c
            decay = exp(-exponent)
            heating_factor = -expm1(-exponent) / exponent if exponent else 1.0
            passive_temperature = max(
                0,
                ambient
                + (passive_temperature - ambient) * decay
                - demand * heating_factor / work.capacity_kwh_per_c,
            )
            if (
                demand > 0
                and passive_temperature * work.capacity_kwh_per_c <= THERMAL_PRIORITY_TOLERANCE_KWH
            ):
                unmet_draw = _declare_exhaustion(
                    native, demand, temperatures[interval_index], work.maximum_c
                )
            expected_temperature = (
                ambient
                + (previous - ambient) * decay
                + (work.efficiency * ac - demand + unmet_draw)
                * heating_factor
                / work.capacity_kwh_per_c
            )
        else:
            on, power, ac = 0, 0, 0
            expected_temperature = previous
        native.addConstr(temperatures[interval_index] == expected_temperature)
        native.addConstr(
            deficits[interval_index]
            >= work.capacity_kwh_per_c * (work.minimum_c - temperatures[interval_index])
        )
        ac_rows.append(ac)
        power_rows.append(power)
        on_rows.append(on)
        unmet_rows.append(unmet_draw)
        previous = temperatures[interval_index]
    return previous, tuple(ac_rows), tuple(power_rows), tuple(on_rows), tuple(unmet_rows)


def _heater_command(native, work, step, controls):
    """Create at most one enabled heater binary per active UTC quarter."""
    end = step.start + timedelta(hours=step.duration_h)
    active_start = max(step.start, work.state_at or step.start)
    if active_start < work.ready_at:
        return 0, 0
    quarter_seconds = FINE_INTERVAL_MINUTES * SECONDS_PER_MINUTE
    quarter = int(active_start.timestamp()) // quarter_seconds
    if end.timestamp() > (quarter + 1) * quarter_seconds + THERMAL_TIME_TOLERANCE_SECONDS:
        raise ValueError("Thermal control intervals are not exactly refined")
    if quarter not in controls:
        controls[quarter] = native.addBinary()
    on = controls[quarter]
    return on, work.heater_w * on


def _declare_exhaustion(native, demand, temperature, maximum_c):
    """Allow unmet draw only when the ending heat inventory is exhausted."""
    unmet_draw = native.addVariable(lb=0, ub=demand)
    exhausted = native.addBinary()
    native.addConstr(unmet_draw <= demand * exhausted)
    native.addConstr(temperature <= maximum_c * (1 - exhausted))
    return unmet_draw


def energy(context, problem, interval_index):
    """Expose each heater's AC intake once to the shared electrical bus."""
    return sum(
        context.binding("thermal:" + work.device_id).ports["ac"][interval_index]
        for work in problem.thermal_work
    )


def extract(context, problem, interval_index, values):
    """Detach actual temperatures and physical deficits rather than exposing native slack."""

    def value(expression):
        """Resolve a model expression or an inactive segment's numeric constant."""
        if isinstance(expression, (int, float)):
            return float(expression)
        if isinstance(expression, highspy.highs_var):
            return float(values[int(expression)])
        return float(expression.evaluate(values))

    flows = []
    for work in problem.thermal_work:
        ports = context.binding("thermal:" + work.device_id).ports
        end_temperature = value(ports["end_c"][interval_index])
        power = value(ports["power"][interval_index])
        flows.append(
            ThermalFlow(
                work.device_id,
                value(ports["ac"][interval_index]),
                end_temperature,
                max(0.0, work.minimum_c - end_temperature) * work.capacity_kwh_per_c,
                power,
                value(ports["unmet_draw"][interval_index]),
                buffer_flow(ports, interval_index, value) if work.buffer is not None else None,
            )
        )
    return tuple(flows)


def _thermal_priority_expressions(model, problem, works):
    """Build unmet draw, integrated comfort and ending-stock deficits in priority order."""
    unmet_draw = sum(
        model.context.binding("thermal:" + work.device_id).ports["unmet_draw"][interval_index]
        for work in works
        for interval_index in range(len(problem.intervals))
    )
    comfort = sum(
        model.context.binding("thermal:" + work.device_id).ports["shortfall"][interval_index]
        * step.duration_h
        for work in works
        for interval_index, step in enumerate(problem.intervals)
    )
    ending = sum(
        model.context.binding("thermal:" + work.device_id).ports["terminal_shortfall"]
        for work in works
    )
    return unmet_draw, comfort, ending


def _lock_thermal_priority(native, expression, deadline):
    """Lock one proved thermal deficit and seed its incumbent for the next priority."""
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return "thermal_service_time_limit"
    native.setObjective(expression)
    set_time_budget(native, remaining)
    if native.run() == highspy.HighsStatus.kError:
        return "thermal_service_error"
    optimum = native.getObjectiveValue()
    solution = native.getSolution()
    issue = _thermal_priority_issue(native, optimum, solution)
    if issue is not None:
        return issue
    native.addConstr(expression <= max(0.0, optimum) + THERMAL_PRIORITY_TOLERANCE_KWH)
    seed = highspy.HighsSolution()
    seed.col_value, seed.value_valid = list(solution.col_value), True
    if native.setSolution(seed) != highspy.HighsStatus.kOk:
        raise ValueError("Thermal priority incumbent was rejected")
    return None


def _thermal_priority_issue(native, optimum, solution):
    """Require a feasible finite incumbent and prove any remaining positive deficit."""
    if native.getModelStatus() == highspy.HighsModelStatus.kInfeasible:
        return "thermal_service_infeasible"
    feasible = (
        solution.value_valid
        and native.getInfo().primal_solution_status
        == highspy.SolutionStatus.kSolutionStatusFeasible
    )
    if not feasible or not isfinite(optimum):
        return "thermal_service_unproven"
    if (
        native.getModelStatus() != highspy.HighsModelStatus.kOptimal
        and optimum > THERMAL_PRIORITY_TOLERANCE_KWH
    ):
        return (
            "thermal_service_time_limit"
            if native.getModelStatus() == highspy.HighsModelStatus.kTimeLimit
            else "thermal_service_unproven"
        )
    return None


def prioritize_service(model, problem, deadline):
    """Prove least unmet draw, integrated comfort deficit and final stock deficit before money.

    Every run consumes the existing absolute solver deadline. Positive optima
    require native proof. A feasible zero deficit is already globally optimal
    within the absolute tolerance because every deficit has a zero lower bound.
    Restore native precision, objective target and financial objective on exit.
    """
    works = problem.thermal_work
    if not works:
        return None
    native = model.context.native
    objective, sense = native.getObjective()
    priority_options = {
        "mip_abs_gap": THERMAL_PRIORITY_TOLERANCE_KWH / 10,
        "mip_rel_gap": 0.0,
        "objective_target": -highspy.kHighsInf,
    }
    saved_options = _thermal_priority_options(native, priority_options)
    try:
        _set_thermal_priority_options(
            native, priority_options, "Thermal priority option was rejected"
        )
        for expression in _thermal_priority_expressions(model, problem, works):
            if isinstance(expression, (int, float)):
                continue
            issue = _lock_thermal_priority(native, expression, deadline)
            if issue is not None:
                return issue
    finally:
        native.setObjective(objective, sense)
        _set_thermal_priority_options(
            native, saved_options, "Thermal priority option could not be restored"
        )
    return None


def _thermal_priority_options(native, options):
    """Read all previous native values before changing any thermal priority setting."""
    saved = {}
    for option in options:
        status, previous = native.getOptionValue(option)
        if status != highspy.HighsStatus.kOk:
            raise ValueError("Thermal priority option is unavailable")
        saved[option] = previous
    return saved


def _set_thermal_priority_options(native, options, error):
    """Apply or restore the exact native options in their original order."""
    for option, value in options.items():
        if native.setOptionValue(option, value) != highspy.HighsStatus.kOk:
            raise ValueError(error)
