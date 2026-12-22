"""Bound predicted AC import per phase while preserving the common grid bus."""

from open_energy_planner.core.electrical import (
    BATTERY_PHASE_MARGIN_A,
    PHASES,
    fixed_ev_phase_unavailable,
    phase_share,
)
from open_energy_planner.core.units import WATTS_PER_KW


def add_phase_import(context, problem, interval_index, background_kwh):
    """Add phase caps and battery headroom only for an active mapped connection."""
    limit_w = problem.phase_import_limit_w
    if limit_w is None:
        return
    step = context.intervals[interval_index]
    factor = step.duration_h / WATTS_PER_KW
    converters = _converter_inputs(context, problem, interval_index)
    vehicles = tuple(
        (work.phase, context.binding("ev:" + work.session_id).ports["ac"][interval_index])
        for work in problem.ev_work
    )
    _limit_each_phase(context, problem, background_kwh, factor, limit_w, converters, vehicles)
    _limit_total_charging(context, problem, background_kwh, factor, converters, vehicles)
    if fixed_ev_phase_unavailable(problem, step, limit_w):
        for assignment, energy, _ in converters:
            if assignment:
                context.native.addConstr(energy == 0)


def _converter_inputs(context, problem, interval_index):
    """Pull AC-side import and its direction switch from each registered converter."""
    rows = []
    for inverter in problem.inverters:
        variables = context.binding("inv:" + inverter.inverter_id).variables
        rows.append(
            (
                inverter.phase,
                variables["import"][interval_index],
                variables["direction"][interval_index],
            )
        )
    return tuple(rows)


def _limit_each_phase(context, problem, background_kwh, factor, limit_w, converters, vehicles):
    """Reserve one ampere on a phase whenever a mapped converter draws there."""
    phase_count = problem.connection_phases
    margin = problem.phase_voltage_v * BATTERY_PHASE_MARGIN_A * factor
    for phase in PHASES[:phase_count]:
        load = background_kwh / phase_count
        load += sum(phase_share(assignment, phase) * energy for assignment, energy in vehicles)
        load += sum(phase_share(assignment, phase) * energy for assignment, energy, _ in converters)
        # A purely numeric phase can still be infeasible.
        context.native.addConstr(
            load + 0 * context.binding("grid").variables["import"][0] <= limit_w * factor
        )
        for assignment, _, direction in converters:
            if phase_share(assignment, phase) and not isinstance(direction, int):
                context.native.addConstr(load + margin * direction <= limit_w * factor)


def _limit_total_charging(context, problem, background_kwh, factor, converters, vehicles):
    """Keep mapped battery charging within the total load headroom without assuming PV offsets."""
    limit = problem.grid_import_limit_w * factor
    load = background_kwh + sum(energy for _, energy in vehicles)
    load += sum(energy for _, energy, _ in converters)
    upper = background_kwh + factor * (
        sum(work.maximum_w for work in problem.ev_work)
        + sum(inverter.conversion_limit(charging=True) for inverter in problem.inverters)
    )
    relaxation = max(0, upper - limit)
    for assignment, _, direction in converters:
        if assignment and not isinstance(direction, int):
            context.native.addConstr(load <= limit + relaxation * (1 - direction))
