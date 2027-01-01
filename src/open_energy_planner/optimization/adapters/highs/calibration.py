"""Schedule a battery's predicted full-charge hold ahead of the monetary solve."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from itertools import accumulate
from math import isfinite
from time import perf_counter

import highspy

from open_energy_planner.core.units import WATTS_PER_KW

from .calibration_witness import zero_calibration_seed
from .recovery import set_time_budget

CALIBRATION_PRIORITY_TOLERANCE = 1e-8
CALIBRATION_HOLD_PROBE_LIMIT_S = 10.0
CALIBRATION_HOLD_PROBE_MAX_BUDGET_SHARE = 1 / 3
MIN_HOLD_ENERGY_COEFFICIENT_KWH = 1e-9
# Keep starts near full charge in the model so rounding cannot exclude a boundary.
HOLD_REACHABILITY_MARGIN_KWH = 1e-6


@dataclass(frozen=True)
class _HoldSchedule:
    """Shared context and battery parameters for scheduled full-charge holds."""

    context: object
    unit: object
    variables: dict
    elapsed: tuple
    charge_kw: float


def _hold_options(schedule, group_starts):
    """Build feasible full-charge choices keyed by original interval positions.

    Each option holds the start and release interval positions and a HiGHS binary.
    Omit starts that cannot reach full charge even at continuous maximum power.
    Round release up to the next control boundary, including the horizon end.
    """
    context, unit, variables = schedule.context, schedule.unit, schedule.variables
    elapsed, charge_kw = schedule.elapsed, schedule.charge_kw
    hold = timedelta(hours=unit.calibration_hold_hours)
    last = context.intervals[-1]
    boundaries = (*group_starts, len(context.intervals))
    boundary_times = [context.intervals[index].start for index in group_starts]
    boundary_times.append(last.start + timedelta(hours=last.duration_h))
    options = []
    battery = unit.battery
    required_charge = battery.capacity_kwh - battery.initial_kwh - HOLD_REACHABILITY_MARGIN_KWH
    for group_index, interval_index in enumerate(group_starts):
        release = boundary_times[group_index] + hold
        if release > unit.calibration_due_at:
            break
        if unit.calibration_earliest_at is not None and release < unit.calibration_earliest_at:
            continue
        if elapsed[interval_index] * charge_kw < required_charge:
            continue
        release_index = bisect_left(boundary_times, release)
        if release_index == len(boundary_times):
            break
        full = context.native.addBinary()
        stored = variables["energy"][interval_index - 1] if interval_index else battery.initial_kwh
        context.native.addConstr(stored >= battery.capacity_kwh * full)
        options.append((interval_index, boundaries[release_index], full))
    return options


def _hold_energy_bounds(schedule, options):
    """Tighten the relaxation with the reachable stored energy for every hold choice."""
    context, battery, elapsed = schedule.context, schedule.unit.battery, schedule.elapsed
    energy, charge_kw = schedule.variables["energy"], schedule.charge_kw
    discharge_kw = battery.discharge_limit_w / WATTS_PER_KW / battery.discharge_efficiency
    stored_floor = min(battery.minimum_kwh, battery.initial_kwh)
    windows = [(elapsed[start], elapsed[end], choice) for start, end, choice in options]

    # At most one hold can be selected. Its lower bounds can share one linear row per boundary.
    for boundary, stored in zip(elapsed[1:], energy, strict=True):
        terms = []
        for start, release, choice in windows:
            deficit = max(0.0, (start - boundary) * charge_kw, (boundary - release) * discharge_kw)
            additional = battery.capacity_kwh - deficit - stored_floor
            if additional > MIN_HOLD_ENERGY_COEFFICIENT_KWH:
                terms.append(additional * choice)
        if terms:
            context.native.addConstr(stored >= stored_floor + sum(terms))


def _hold_discharge_limits(schedule, discharge, options, scheduled):
    """Block discharge during the hold and return the per-segment release expressions."""
    context, unit = schedule.context, schedule.unit
    starts = defaultdict(list)
    ends = defaultdict(list)
    for start, end, choice in options:
        starts[start].append(choice)
        ends[end].append(choice)
    holding = released = 0
    releases = []
    for interval_index, step in enumerate(context.intervals):
        if interval_index in starts or interval_index in ends:
            following = context.native.addVariable(lb=0, ub=1)
            context.native.addConstr(
                following
                == holding + sum(starts.get(interval_index, ())) - sum(ends.get(interval_index, ()))
            )
            holding = following
        if interval_index in ends:
            following_release = context.native.addVariable(lb=0, ub=1)
            context.native.addConstr(following_release == released + sum(ends[interval_index]))
            released = following_release
        releases.append(released)
        context.native.addConstr(
            discharge[interval_index]
            <= unit.battery.discharge_limit_w
            * step.duration_h
            / WATTS_PER_KW
            * (scheduled - holding)
        )
    return releases


def add_calibration_constraints(context, binding, unit, groups):
    """Add calibration constraints and return per-segment release expressions.

    For a scheduled calibration, register its missed-hold and preparation penalties
    on the calibration port consumed by prioritize_calibration.
    """
    variables = binding.variables
    if unit.calibration_due_at is not None:
        group_starts = tuple(dict.fromkeys(groups))
        elapsed = tuple(accumulate((step.duration_h for step in context.intervals), initial=0.0))
        battery = unit.battery
        charge_kw = battery.charge_limit_w / WATTS_PER_KW * battery.charge_efficiency
        schedule = _HoldSchedule(context, unit, variables, elapsed, charge_kw)
        options = _hold_options(schedule, group_starts)
        scheduled = context.native.addVariable(lb=0, ub=1)
        context.native.addConstr(scheduled == sum(flag for _, _, flag in options))
        binding.ports["calibration_starts"] = tuple((start, choice) for start, _, choice in options)
        _hold_energy_bounds(schedule, options)
        releases = _hold_discharge_limits(schedule, variables["discharge"], options, scheduled)
        ends = tuple(step.start + timedelta(hours=step.duration_h) for step in context.intervals)
        boundary = bisect_right(ends, unit.calibration_due_at)
        stored = variables["energy"][boundary - 1] if boundary else unit.battery.initial_kwh
        remaining = context.native.addVariable(lb=0, ub=1)
        context.native.addConstr(remaining >= 1 - stored / unit.battery.capacity_kwh - scheduled)
        binding.ports["calibration"] = (1 - scheduled, remaining)
        return releases
    _fix_protected_direction(context, variables, unit, groups)
    return (0,) * len(context.intervals)


def _fix_protected_direction(context, variables, unit, groups):
    """Keep the charge-capable direction wherever existing calibration prohibits discharge.

    A zero discharge bound preserves the existing restriction. The direction
    still permits zero battery power. Scheduled holds retain their own start
    and release expressions.
    """
    protected = []
    for interval_index, step in enumerate(context.intervals):
        if (
            unit.calibration_hold_hours is None
            or unit.calibration_hold_until is None
            or groups[interval_index] == groups[0]
            or step.start < unit.calibration_hold_until
        ):
            protected.append(interval_index)
    discharge = [int(variables["discharge"][interval_index]) for interval_index in protected]
    directions = [int(variables["direction"][interval_index]) for interval_index in protected]
    bounds = [0.0] * len(discharge) + [1.0] * len(directions)
    status = context.native.changeColsBounds(len(bounds), discharge + directions, bounds, bounds)
    if status != highspy.HighsStatus.kOk:
        raise ValueError("Could not fix the protected calibration battery direction")


def extract_starts(context, batteries, values):
    """Detach only selected group starts. The installation validator proves the holds."""
    return tuple(
        (unit.device_id, start)
        for unit in batteries
        if unit.calibration_due_at is not None
        for start, choice in context.binding("bat:" + unit.device_id).ports["calibration_starts"]
        if values[int(choice)] > 0.5
    )


def _configured_penalties(context):
    """Collect the penalties for batteries with a scheduled calibration choice."""
    return [
        binding.ports["calibration"]
        for binding in context.bindings.values()
        if "calibration" in binding.ports
    ]


def prioritize_calibration(model, deadline, *, incumbent=None, retain=None):
    """Prove calibration priority before the monetary solve.

    Temporarily replace the native objective with the calibration penalties,
    use the remaining time budget, and restore the objective on exit. On
    success, constrain the proven penalty and seed the monetary solve.

    Args:
        model: Built HiGHS model with device bindings and calibration ports.
        deadline: Absolute perf_counter timestamp in seconds.
        incumbent: Optional full feasible vector from the final EV proof.
        retain: Optional callback receiving the final feasible calibration vector.

    Returns:
        None when no priority is needed or the penalty optimum is proven.
        Otherwise a stop reason for infeasibility, timeout, native error or missing proof.

    Raises:
        ValueError: HiGHS rejected the feasible calibration seed.
    """
    native = model.context.native
    penalties = _configured_penalties(model.context)
    if not penalties:
        return None
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return "battery_calibration_time_limit"
    penalty = sum(missed * (len(penalties) + 1) + timing for missed, timing in penalties)

    checked = _reuse_zero_plan(native, penalties, penalty, incumbent, deadline)
    if checked is None:
        choices = _provisional_hold_choices(model.context)
        checked = _try_zero_hold_plan(native, penalties, penalty, choices, deadline)
    if checked is not None:
        if retain is not None:
            retain(checked)
        return None
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return "battery_calibration_time_limit"
    return _prove_calibration_penalty(native, penalty, remaining, retain)


def _reuse_zero_plan(native, penalties, penalty, incumbent, deadline):
    """Lock a valid zero penalty from the already proved EV plan where available."""
    if incumbent is None:
        return None
    columns = zero_calibration_seed(native, penalties, penalty, incumbent)
    if columns is None or perf_counter() >= deadline:
        return None
    return columns if _lock_reused_calibration(native, penalty, columns, incumbent) else None


def _provisional_hold_choices(context):
    """Use the latest permitted hold for each scheduled battery in the short feasibility probe."""
    choices = []
    can_reduce_start_search = False
    for binding in context.bindings.values():
        if "calibration" not in binding.ports:
            continue
        starts = binding.ports["calibration_starts"]
        if not starts:
            return ()
        choices.append(int(starts[-1][1]))
        can_reduce_start_search |= len(starts) > 1
    return tuple(choices) if can_reduce_start_search else ()


def _try_zero_hold_plan(native, penalties, penalty, choices, deadline):
    """Keep only a checked zero-penalty lock and return its complete plan to the next solve."""
    budget = min(
        CALIBRATION_HOLD_PROBE_LIMIT_S,
        (deadline - perf_counter()) * CALIBRATION_HOLD_PROBE_MAX_BUDGET_SHARE,
    )
    if not choices or budget <= 0:
        return None
    prior = native.getSolution()
    previous_columns = list(prior.col_value) if prior.value_valid else None
    lock = native.addConstr(penalty <= CALIBRATION_PRIORITY_TOLERANCE)
    plan = _solve_fixed_holds(native, choices, budget)
    checked = zero_calibration_seed(native, penalties, penalty, plan) if plan is not None else None
    if checked is not None and _set_seed(native, checked) == highspy.HighsStatus.kOk:
        return checked
    _restore_after_failed_probe(native, lock, previous_columns)
    return None


def _restore_after_failed_probe(native, lock, previous_columns):
    """Remove a failed zero lock and restore the active native incumbent if there was one."""
    if native.deleteRows(1, [int(lock)]) != highspy.HighsStatus.kOk:
        raise ValueError("Could not remove the provisional calibration lock")
    if (
        previous_columns is not None
        and _set_seed(native, previous_columns) != highspy.HighsStatus.kOk
    ):
        raise ValueError("Could not restore the incumbent after the calibration probe")


def _solve_fixed_holds(native, choices, budget):
    """Temporarily constrain the start quarters and solve for feasibility within the shared budget."""
    bounds = [native.getCol(choice) for choice in choices]
    if any(status != highspy.HighsStatus.kOk for status, *_ in bounds):
        raise ValueError("Could not read the provisional calibration bounds")
    lower = [bound[2] for bound in bounds]
    upper = [bound[3] for bound in bounds]
    if not all(low <= 1 <= high for low, high in zip(lower, upper, strict=True)):
        return None
    objective, sense = native.getObjective()
    fixed = [1.0] * len(choices)
    if native.changeColsBounds(len(choices), choices, fixed, fixed) != highspy.HighsStatus.kOk:
        raise ValueError("Could not set the provisional calibration bounds")
    try:
        set_time_budget(native, budget)
        native.setObjective(native.expr())
        if native.run() == highspy.HighsStatus.kError:
            return None
        solution = native.getSolution()
        return list(solution.col_value) if solution.value_valid else None
    finally:
        native.setObjective(objective, sense)
        if native.changeColsBounds(len(choices), choices, lower, upper) != highspy.HighsStatus.kOk:
            raise ValueError("Could not restore the calibration start bounds")


def _set_seed(native, columns):
    """Offer the complete column vector after changing the native model."""
    seed = highspy.HighsSolution()
    seed.col_value, seed.value_valid = columns, True
    return native.setSolution(seed)


def _lock_reused_calibration(native, penalty, columns, original):
    """Apply the same zero lock, or restore the original EV seed before ordinary proof."""
    lock = native.addConstr(penalty <= CALIBRATION_PRIORITY_TOLERANCE)
    if _set_seed(native, columns) == highspy.HighsStatus.kOk:
        return True
    if (
        native.deleteRows(1, [int(lock)]) != highspy.HighsStatus.kOk
        or _set_seed(native, original) != highspy.HighsStatus.kOk
    ):
        raise ValueError("Could not restore the EV seed after calibration reuse")
    return False


def _prove_calibration_penalty(native, penalty, remaining, retain=None):
    """Lock the proved penalty and seed only after restoring the monetary objective."""
    objective, sense = native.getObjective()
    try:
        set_time_budget(native, remaining)
        native.setObjective(penalty)
        if native.run() == highspy.HighsStatus.kError:
            return "battery_calibration_native_error"
        status = native.getModelStatus()
        if status == highspy.HighsModelStatus.kInfeasible:
            return "battery_calibration_infeasible"
        if status != highspy.HighsModelStatus.kOptimal:
            return (
                "battery_calibration_time_limit"
                if status == highspy.HighsModelStatus.kTimeLimit
                else "battery_calibration_unproven"
            )
        optimum = native.getObjectiveValue()
        if not isfinite(optimum):
            return "battery_calibration_native_error"
        columns = list(native.getSolution().col_value)
        native.addConstr(penalty <= optimum + CALIBRATION_PRIORITY_TOLERANCE)
    finally:
        native.setObjective(objective, sense)
    if _set_seed(native, columns) != highspy.HighsStatus.kOk:
        raise ValueError("Rejected feasible calibration seed")
    if retain is not None:
        retain(columns)
    return None
