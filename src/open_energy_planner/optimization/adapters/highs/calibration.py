"""Schedule a battery's predicted full-charge hold ahead of the monetary solve."""

from bisect import bisect_left
from collections import defaultdict
from datetime import timedelta
from math import isfinite
from time import perf_counter

import highspy

from open_energy_planner.core.units import SECONDS_PER_HOUR, WATTS_PER_KW

from .recovery import set_time_budget

CALIBRATION_PRIORITY_TOLERANCE = 1e-8
CALIBRATION_PROBE_SECONDS = 1.0
CALIBRATION_COST_SEED_SECONDS = 0.6


def _hold_options(context, unit, variables, group_starts):
    """Build feasible full-charge choices keyed by original interval positions.

    Each option holds the start and release interval positions, a HiGHS binary,
    and lateness as a fraction of the available horizon in elapsed seconds.
    Round release up to the next control boundary, including the horizon end.
    """
    hold = timedelta(hours=unit.calibration_hold_hours)
    last = context.intervals[-1]
    boundaries = (*group_starts, len(context.intervals))
    boundary_times = [context.intervals[index].start for index in group_starts]
    boundary_times.append(last.start + timedelta(hours=last.duration_h))
    deadline = max(unit.calibration_due_at, boundary_times[0])
    horizon_seconds = max(1, (boundary_times[-1] - boundary_times[0]).total_seconds())
    options = []
    battery = unit.battery
    minimum_charge_seconds = (
        max(0, battery.capacity_kwh - battery.initial_kwh)
        * WATTS_PER_KW
        / (battery.charge_limit_w * battery.charge_efficiency)
        * SECONDS_PER_HOUR
        if battery.charge_limit_w
        else (0 if battery.initial_kwh >= battery.capacity_kwh else float("inf"))
    )
    for group_index, interval_index in enumerate(group_starts):
        start = boundary_times[group_index]
        if (start - boundary_times[0]).total_seconds() + 1e-6 < minimum_charge_seconds:
            continue
        release = start + hold
        if unit.calibration_earliest_at is not None and release < unit.calibration_earliest_at:
            continue
        release_index = bisect_left(boundary_times, release)
        if release_index == len(boundary_times):
            break
        full = context.native.addBinary()
        stored = (
            variables["energy"][interval_index - 1] if interval_index else unit.battery.initial_kwh
        )
        context.native.addConstr(stored >= unit.battery.capacity_kwh * full)
        delay = max(0, (release - deadline).total_seconds()) / horizon_seconds
        options.append((interval_index, boundaries[release_index], full, delay))
    return options


def _hold_discharge_limits(context, unit, discharge, options, scheduled):
    """Block discharge during the hold and return the per-segment release expressions."""
    starts = defaultdict(list)
    ends = defaultdict(list)
    for start, end, choice, _ in options:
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

    For a scheduled calibration, register its missed-hold and timing penalties
    on the calibration port consumed by prioritize_calibration.
    """
    variables = binding.variables
    discharge = variables["discharge"]
    if unit.calibration_due_at is not None:
        group_starts = tuple(dict.fromkeys(groups))
        options = _hold_options(context, unit, variables, group_starts)
        scheduled = context.native.addVariable(lb=0, ub=1)
        context.native.addConstr(scheduled == sum(flag for _, _, flag, _ in options))
        binding.ports["calibration_starts"] = tuple(
            (start, choice) for start, _, choice, _ in options
        )
        binding.ports["calibration_probe"] = _probe_choices(context, unit, options)
        releases = _hold_discharge_limits(context, unit, discharge, options, scheduled)
        remaining = context.native.addVariable(lb=0, ub=1)
        context.native.addConstr(
            remaining >= 1 - variables["energy"][-1] / unit.battery.capacity_kwh - scheduled
        )
        binding.ports["calibration"] = (
            1 - scheduled,
            sum(flag * delay for _, _, flag, delay in options) + remaining,
        )
        return releases
    for interval_index, step in enumerate(context.intervals):
        if (
            unit.calibration_hold_hours is None
            or unit.calibration_hold_until is None
            or groups[interval_index] == groups[0]
            or step.start < unit.calibration_hold_until
        ):
            context.native.addConstr(discharge[interval_index] == 0)
    return (0,) * len(context.intervals)


def _probe_choices(context, unit, options):
    """Rank on-time starts by prefill price and the value of battery use during the hold."""
    intervals = context.intervals
    demand = max(0, unit.battery.capacity_kwh - unit.battery.initial_kwh)
    demand /= unit.battery.charge_efficiency
    ranked = []
    for start, end, choice, delay in options:
        if delay:
            continue
        slots = sorted((step.buy_price, step.duration_h) for step in intervals[:start])
        remaining, prefill = demand, 0.0
        for price, duration in slots:
            charge = min(remaining, duration * unit.battery.charge_limit_w / WATTS_PER_KW)
            prefill += charge * price
            remaining -= charge
            if remaining <= 1e-9:
                break
        lost_use = sum(max(0, step.buy_price) * step.load_kwh for step in intervals[start:end])
        ranked.append((prefill + lost_use, start, choice))
    ranked.sort(key=lambda row: row[:2])
    if not ranked:
        return ()
    best = [ranked[0]]
    price_rises = [
        row
        for row in ranked
        if row[1] and (intervals[row[1]].buy_price > intervals[row[1] - 1].buy_price)
    ]
    best.extend(price_rises[:2])
    best.append(min(ranked, key=lambda row: row[1]))
    return tuple(dict.fromkeys(int(row[2]) for row in best))


def _zero_penalty_witness(model, bindings, penalty, financial, deadline):
    """Prove a zero calibration penalty with bounded fixed-start feasibility solves."""
    if len(bindings) != 1:
        return None
    binding = bindings[0]
    choices = tuple(int(choice) for _, choice in binding.ports["calibration_starts"])
    native = model.context.native
    probe_deadline = min(deadline, perf_counter() + CALIBRATION_PROBE_SECONDS)
    for selected in binding.ports["calibration_probe"]:
        remaining = probe_deadline - perf_counter()
        if remaining <= 0:
            break
        try:
            for choice in choices:
                value = int(choice == selected)
                if native.changeColBounds(choice, value, value) != highspy.HighsStatus.kOk:
                    raise ValueError("Rejected calibration probe bounds")
            set_time_budget(native, min(remaining, 0.35))
            if native.run() != highspy.HighsStatus.kError:
                candidate = native.getSolution()
                if (
                    candidate.value_valid
                    and abs(native.getObjectiveValue()) <= CALIBRATION_PRIORITY_TOLERANCE
                ):
                    native.addConstr(penalty <= CALIBRATION_PRIORITY_TOLERANCE)
                    return _cost_seed(native, financial, candidate, deadline)
        finally:
            for choice in choices:
                if native.changeColBounds(choice, 0, 1) != highspy.HighsStatus.kOk:
                    raise ValueError("Rejected restored calibration bounds")
    return None


def _cost_seed(native, financial, witness, deadline):
    """Use spare time to improve the feasible incumbent while its hold is fixed."""
    columns = list(witness.col_value)
    remaining = min(CALIBRATION_COST_SEED_SECONDS, (deadline - perf_counter()) / 10)
    if remaining <= 0:
        return columns
    native.setObjective(*financial)
    set_time_budget(native, remaining)
    if native.run() != highspy.HighsStatus.kError:
        candidate = native.getSolution()
        if candidate.value_valid:
            return list(candidate.col_value)
    return columns


def extract_starts(context, batteries, values):
    """Detach only selected group starts. The installation validator proves the holds."""
    return tuple(
        (unit.device_id, start)
        for unit in batteries
        if unit.calibration_due_at is not None
        for start, choice in context.binding("bat:" + unit.device_id).ports["calibration_starts"]
        if values[int(choice)] > 0.5
    )


def prioritize_calibration(model, deadline):
    """Prove calibration priority before the monetary solve.

    Temporarily replace the native objective with the calibration penalties,
    use the remaining time budget, and restore the objective on exit. On
    success, constrain the proven penalty and seed the monetary solve.

    Args:
        model: Built HiGHS model with device bindings and calibration ports.
        deadline: Absolute perf_counter timestamp in seconds.

    Returns:
        None when no priority is needed or the penalty optimum is proven.
        Otherwise battery_calibration_time_limit, battery_calibration_native_error
        or battery_calibration_unproven.

    Raises:
        ValueError: HiGHS rejected the feasible calibration seed.
    """
    native = model.context.native
    bindings = [
        binding for binding in model.context.bindings.values() if "calibration" in binding.ports
    ]
    if not bindings:
        return None
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return "battery_calibration_time_limit"
    objective, sense = native.getObjective()
    penalty = sum(
        missed * (len(bindings) + 1) + timing
        for missed, timing in (binding.ports["calibration"] for binding in bindings)
    )
    try:
        native.setObjective(penalty)
        columns = _zero_penalty_witness(model, bindings, penalty, (objective, sense), deadline)
        if columns is None:
            remaining = deadline - perf_counter()
            if remaining <= 0:
                return "battery_calibration_time_limit"
            set_time_budget(native, remaining)
            if native.run() == highspy.HighsStatus.kError:
                return "battery_calibration_native_error"
            status = native.getModelStatus()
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
    seed = highspy.HighsSolution()
    seed.col_value, seed.value_valid = columns, True
    if native.setSolution(seed) != highspy.HighsStatus.kOk:
        raise ValueError("Rejected feasible calibration seed")
    return None
