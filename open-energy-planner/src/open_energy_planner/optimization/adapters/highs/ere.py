"""Model estimated ERE revenue without valuing unrelated gross grid imports."""

from dataclasses import dataclass, replace
from time import perf_counter

import highspy

from open_energy_planner.appliances.ev.ere import solar_surplus
from open_energy_planner.appliances.ev.model import EV_ENERGY_TOLERANCE_KWH
from open_energy_planner.optimization.domain import Status

from .recovery import set_time_budget

TIMING_COMPARISON_SECONDS = 2
MATERIAL_DIFFERENCE_EUR = 0.0001
from open_energy_planner.core.units import WATTS_PER_KW


@dataclass(frozen=True)
class AttributionLimits:
    """The interval's independent EV, solar and converter energy bounds."""

    maximum_kwh: float
    surplus_kwh: float
    converter_kwh: float


def _attributable(context, net_import, ac, limits):
    """Bound gross import attributed to eligible EV energy beyond available solar."""
    native = context.native
    grid_charge_limit = limits.maximum_kwh - limits.surplus_kwh
    if grid_charge_limit <= 0:
        return 0
    attributable = native.addVariable(lb=0, ub=grid_charge_limit)
    if not limits.surplus_kwh and not limits.converter_kwh:
        native.addConstr(attributable <= net_import)
        native.addConstr(attributable <= ac)
        return attributable
    uses_grid = native.addBinary()
    native.addConstr(attributable <= grid_charge_limit * uses_grid)
    native.addConstr(attributable <= ac - limits.surplus_kwh * uses_grid)
    native.addConstr(attributable <= net_import + limits.converter_kwh * (1 - uses_grid))
    return attributable


def _period_credit(context, problem, grid, credit):
    """Cap incremental kWh by both aggregate period ledgers."""
    works = tuple(work for work in problem.ev_work if work.point_id in credit.point_ids)
    charging, imports = [], []
    maximum_kw = sum(work.maximum_w for work in works) / WATTS_PER_KW
    intervals = [
        (index, step) for index, step in enumerate(problem.intervals) if credit.applies(step)
    ]
    maximum_kwh = maximum_kw * sum(step.duration_h for _index, step in intervals)
    cap_can_bind = credit.base_import < credit.base_charge + maximum_kwh
    converter_imports = tuple(
        context.binding("inv:" + unit.inverter_id).variables["import"] for unit in problem.inverters
    )
    converter_limit = sum(unit.ac_limit_w for unit in problem.inverters) / WATTS_PER_KW
    for interval_index, step in intervals:
        ac = sum(
            context.binding("ev:" + work.session_id).ports["ac"][interval_index] for work in works
        )
        if isinstance(ac, (float, int)):
            continue
        charging.append(ac)
        if not cap_can_bind:
            continue
        limits = AttributionLimits(
            maximum_kw * step.duration_h,
            solar_surplus(problem, step),
            converter_limit * step.duration_h,
        )
        imports.append(
            _attributable(
                context,
                grid[interval_index] - sum(rows[interval_index] for rows in converter_imports),
                ac,
                limits,
            )
        )
    if not cap_can_bind or not charging:
        return credit.rate * sum(charging)
    incremental = context.native.addVariable(lb=0)
    context.native.addConstr(incremental <= credit.base_charge - credit.baseline + sum(charging))
    context.native.addConstr(incremental <= credit.base_import - credit.baseline + sum(imports))
    return credit.rate * incremental


def credit_objective(context, problem, grid):
    """Add the optional estimated charging revenue to the final objective."""
    return sum(_period_credit(context, problem, grid, credit) for credit in problem.ere_credits)


def _sessions(plan):
    """Record delivered energy and AC energy by interval for each session."""
    sessions = {}
    for interval_index, flow in enumerate(plan.flows):
        for row in flow.ev:
            stored, active = sessions.setdefault(row.session_id, ([], {}))
            stored.append(row.stored_kwh)
            if row.ac_kwh > EV_ENERGY_TOLERANCE_KWH:
                active[interval_index] = row.ac_kwh
    return {identity: (sum(stored), active) for identity, (stored, active) in sessions.items()}


def _timing(original, baseline, problem):
    """Report a change only when the compared schedules trade tariff cost for more ERE."""
    original_sessions, baseline_sessions = _sessions(original), _sessions(baseline)
    same_service = all(
        abs(energy - baseline_sessions[identity][0]) <= 10 * EV_ENERGY_TOLERANCE_KWH
        for identity, (energy, _active) in original_sessions.items()
    )
    material_tradeoff = (
        original.costs.cash_cost
        - original.costs.terminal_value
        - (baseline.costs.cash_cost - baseline.costs.terminal_value)
        > MATERIAL_DIFFERENCE_EUR
        and baseline.costs.objective - original.costs.objective > MATERIAL_DIFFERENCE_EUR
    )
    if not same_service:
        return ()
    differing = {
        identity
        for identity, (_energy, active) in original_sessions.items()
        if _energy_shifted(active, baseline_sessions[identity][1])
    }
    point_ids = {point_id for credit in problem.ere_credits for point_id in credit.point_ids}
    return tuple(
        (identity, status)
        for work in problem.ev_work
        if work.point_id in point_ids
        for identity in (work.session_id,)
        if (
            status := _timing_status(
                identity in differing,
                material_tradeoff and differing == {identity},
            )
        )
    )


def _energy_shifted(selected, baseline):
    """Detect moved AC energy even when the same intervals still contain charging."""
    return any(
        abs(selected.get(interval, 0) - baseline.get(interval, 0)) > EV_ENERGY_TOLERANCE_KWH
        for interval in selected.keys() | baseline.keys()
    )


def _timing_status(schedule_differs, tradeoff):
    """Distinguish a matched schedule from an evidenced tariff/ERE trade-off."""
    if not schedule_differs:
        return "same"
    return "changed" if tradeoff else None


def _prove_baseline(model, remaining):
    """Use the same locked service and physical constraints with only the ERE term removed."""
    native = model.context.native
    for option in ("mip_abs_gap", "mip_rel_gap"):
        if native.setOptionValue(option, 0) != highspy.HighsStatus.kOk:
            return None
    set_time_budget(native, remaining)
    native.setObjective(model.financial[-1])
    if native.run() == highspy.HighsStatus.kError:
        return None
    if native.getModelStatus() == highspy.HighsModelStatus.kOptimal:
        return model.extract()
    return None


def compare_timing(model, result, deadline, solving):
    """Spend only spare solver time on a bounded no-ERE comparison."""
    candidate = result.plan
    if result.status != Status.OPTIMAL or candidate is None:
        return result
    remaining = min(TIMING_COMPARISON_SECONDS, deadline - perf_counter())
    if candidate.costs.ere_income <= MATERIAL_DIFFERENCE_EUR or remaining <= 0:
        return result
    timing = ()
    try:
        baseline = _prove_baseline(model, remaining)
        if baseline is not None:
            timing = _timing(candidate, baseline, model.problem)
    except (RuntimeError, ValueError, TypeError, IndexError, KeyError):
        # The validated tariff receipt is optional evidence. Retain the detached ERE candidate.
        pass
    return replace(
        result, plan=replace(candidate, ere_timing=timing), solve_seconds=perf_counter() - solving
    )
