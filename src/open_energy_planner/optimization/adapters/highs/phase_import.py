"""Bound predicted AC import per phase while preserving the common grid bus."""

from dataclasses import dataclass

from open_energy_planner.appliances.ev.model import EV_ENERGY_TOLERANCE_KWH
from open_energy_planner.core.electrical import (
    PHASES,
    ev_works_without_phase_room,
    phase_share,
)
from open_energy_planner.core.units import WATTS_PER_KW


@dataclass(frozen=True)
class PhaseImportBudget:
    """Hold the independent phase constraints and the residual aggregate bound."""

    limit_w: float
    phases: tuple[str, ...]
    export_ceiling_w: float


def phase_import_budget(problem):
    """Prepare only distinct phase bounds and reserve an aggregate guard for unmapped draws."""
    limit_w = problem.phase_import_limit_w
    if limit_w is None:
        return None
    assignments = {inverter.phase for inverter in problem.inverters}
    assignments.update(work.phase for work in problem.ev_work)
    # All phases share the balanced load. An occupied phase adds nonnegative
    # consumption, so its bound also covers phases with only the balanced draw.
    phases = tuple(phase for phase in PHASES if phase in assignments) or PHASES[:1]
    # Summing the phase bounds already covers total charging when all draws
    # are mapped. Otherwise AC conservation bounds the gross draw by aggregate
    # import plus all converter AC exports, even with flexible heat/cycles.
    export_ceiling_w = (
        sum(inverter.conversion_limit(charging=False) for inverter in problem.inverters)
        if "" in assignments
        else 0
    )
    return PhaseImportBudget(limit_w, phases, export_ceiling_w)


def add_phase_import(context, problem, interval_index, background_kwh, budget):
    """Add independent phase bounds without creating new native variables."""
    step = context.intervals[interval_index]
    factor = step.duration_h / WATTS_PER_KW
    converters = _converter_inputs(context, problem, interval_index)
    vehicles = tuple(
        (work.phase, context.binding("ev:" + work.session_id).ports["ac"][interval_index])
        for work in problem.ev_work
    )
    _limit_each_phase(
        context, background_kwh / problem.connection_phases, budget, factor, converters, vehicles
    )
    if budget.export_ceiling_w:
        _limit_total_charging(
            context, problem, background_kwh, factor, converters, vehicles, budget
        )
    _reserve_for_pending_ev(context, problem, interval_index, budget, converters)


def _reserve_for_pending_ev(context, problem, interval_index, budget, converters):
    """Release mapped AC charging when the EV target is already reached."""
    directions = tuple(
        direction for phase, _, direction in converters if phase and not isinstance(direction, int)
    )
    if not directions:
        return
    step = context.intervals[interval_index]
    for work in ev_works_without_phase_room(problem, step, budget.limit_w):
        stored = context.binding("ev:" + work.session_id).ports["stored"]
        target = work.required_kwh - EV_ENERGY_TOLERANCE_KWH
        if target > 0:
            previous_delivery = sum(stored[:interval_index])
            for direction in directions:
                context.native.addConstr(previous_delivery >= target * direction)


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


def _limit_each_phase(context, balanced_kwh, budget, factor, converters, vehicles):
    """Cap each distinct phase with a symbolic load or a violated constant bound."""
    phase_limit_kwh = budget.limit_w * factor
    draws = vehicles + tuple((assignment, energy) for assignment, energy, _ in converters)
    for phase in budget.phases:
        load = balanced_kwh + sum(
            share * energy
            for assignment, energy in draws
            if (share := phase_share(assignment, phase))
        )
        if isinstance(load, (int, float)):
            if load <= phase_limit_kwh:
                continue
            load = load + 0 * context.binding("grid").variables["import"][0]
        context.native.addConstr(load <= phase_limit_kwh)


def _limit_total_charging(context, problem, background_kwh, factor, converters, vehicles, budget):
    """Guard total headroom for mapped batteries when some device spread is unknown."""
    limit = problem.grid_import_limit_w * factor
    load = background_kwh + sum(energy for _, energy in vehicles)
    load += sum(energy for _, energy, _ in converters)
    relaxation = budget.export_ceiling_w * factor
    for assignment, _, direction in converters:
        if assignment and not isinstance(direction, int):
            context.native.addConstr(load <= limit + relaxation * (1 - direction))
