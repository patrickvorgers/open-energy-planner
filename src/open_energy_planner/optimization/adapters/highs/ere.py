"""Model estimated ERE revenue without valuing unrelated gross grid imports."""

from dataclasses import replace
from time import perf_counter

import highspy

from open_energy_planner.appliances.ev.ere import solar_surplus
from open_energy_planner.appliances.ev.model import EV_ENERGY_TOLERANCE_KWH
from open_energy_planner.optimization.domain import Status

from .recovery import set_time_budget

TIMING_COMPARISON_SECONDS = 2
MATERIAL_DIFFERENCE_EUR = 0.0001
from open_energy_planner.core.units import WATTS_PER_KW


def _attributable(context, net_import, ac, surplus, maximum, converter_limit):
    """Bound gross import attributed to eligible EV energy beyond available solar."""
    native = context.native
    if maximum <= surplus:
        return 0
    attributable = native.addVariable(lb=0, ub=maximum - surplus)
    if not surplus and not converter_limit:
        native.addConstr(attributable <= net_import)
        native.addConstr(attributable <= ac)
        return attributable
    uses_grid = native.addBinary()
    native.addConstr(attributable <= (maximum - surplus) * uses_grid)
    native.addConstr(attributable <= ac - surplus * uses_grid)
    native.addConstr(attributable <= net_import + converter_limit * (1 - uses_grid))
    return attributable


def _period_credit(context, problem, grid, credit):
    """Cap incremental kWh by both aggregate period ledgers."""
    works = tuple(work for work in problem.ev_work if work.point_id in credit.point_ids)
    charging, imports = [], []
    converter_imports = tuple(
        context.binding("inv:" + unit.inverter_id).variables["import"] for unit in problem.inverters
    )
    converter_limit = sum(unit.ac_limit_w for unit in problem.inverters) / WATTS_PER_KW
    for interval_index, step in enumerate(problem.intervals):
        if not credit.applies(step):
            continue
        ac = sum(
            context.binding("ev:" + work.session_id).ports["ac"][interval_index] for work in works
        )
        if isinstance(ac, (float, int)):
            continue
        maximum = sum(work.maximum_w for work in works) * step.duration_h / WATTS_PER_KW
        charging.append(ac)
        imports.append(
            _attributable(
                context,
                grid[interval_index] - sum(rows[interval_index] for rows in converter_imports),
                ac,
                solar_surplus(problem, step),
                maximum,
                converter_limit * step.duration_h,
            )
        )
    if not charging:
        return 0
    incremental = context.native.addVariable(lb=0)
    context.native.addConstr(incremental <= credit.base_charge - credit.baseline + sum(charging))
    context.native.addConstr(incremental <= credit.base_import - credit.baseline + sum(imports))
    return credit.rate * incremental


def credit_objective(context, problem, grid):
    """Add the optional estimated charging revenue to the final objective."""
    return sum(_period_credit(context, problem, grid, credit) for credit in problem.ere_credits)


def _sessions(plan):
    """Compare service and the actual intervals in which each vehicle charges."""
    sessions = {}
    for interval_index, flow in enumerate(plan.flows):
        for row in flow.ev:
            stored, active = sessions.setdefault(row.session_id, ([], []))
            stored.append(row.stored_kwh)
            if row.ac_kwh > EV_ENERGY_TOLERANCE_KWH:
                active.append(interval_index)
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
        if active != baseline_sessions[identity][1]
    }
    point_ids = {point_id for credit in problem.ere_credits for point_id in credit.point_ids}
    return tuple(
        (identity, status)
        for work in problem.ev_work
        if work.point_id in point_ids
        for identity in (work.session_id,)
        if (
            status := _timing_status(
                original_sessions[identity][1],
                baseline_sessions[identity][1],
                material_tradeoff and differing == {identity},
            )
        )
    )


def _timing_status(selected, baseline, tradeoff):
    """Distinguish a matched schedule from an evidenced tariff/ERE trade-off."""
    if selected == baseline:
        return "same"
    return "changed" if tradeoff else None


def compare_timing(model, result, deadline):
    """Spend only spare solver time on a bounded no-ERE comparison under identical constraints."""
    candidate = result.plan
    remaining = min(TIMING_COMPARISON_SECONDS, deadline - perf_counter())
    if (
        not candidate
        or result.status != Status.OPTIMAL
        or candidate.costs.ere_income <= MATERIAL_DIFFERENCE_EUR
        or remaining <= 0
    ):
        return result
    native = model.context.native
    try:
        # Comparison must prove the tariff-only optimum. The accepted result is already detached.
        if native.setOptionValue("mip_rel_gap", 0) != highspy.HighsStatus.kOk:
            return result
        set_time_budget(native, remaining)
        native.setObjective(model.financial[-1])
        if (
            native.run() == highspy.HighsStatus.kError
            or native.getModelStatus() != highspy.HighsModelStatus.kOptimal
        ):
            return result
        timing = _timing(candidate, model.extract(), model.problem)
    except (RuntimeError, ValueError, TypeError, IndexError, KeyError):
        return result
    return replace(result, plan=replace(candidate, ere_timing=timing))
