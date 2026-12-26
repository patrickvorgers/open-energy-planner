"""Improve monthly peaks within a bounded share of the native planning budget."""

from math import isfinite
from time import perf_counter

import highspy

from open_energy_planner.installation.monthly_peak import PEAK_TOLERANCE_KW, quarters

from .priority_candidate import satisfies_locked_model
from .recovery import set_time_budget

PEAK_SEARCH_MAX_SECONDS = 2.0
PEAK_SEARCH_BUDGET_SHARE = 0.2
PEAK_PROOF_GAP_KW = PEAK_TOLERANCE_KW / 10


def _peak_variables(model, policy, seed):
    """Build monthly excess variables and extend any feasible service-stage incumbent."""
    context = model.context
    native = context.native
    imports = context.binding("grid").variables["import"]
    increases, warm_excess = {}, {}
    for month, _, fragments in quarters(model.problem.intervals, policy.timezone):
        if month not in increases:
            increases[month] = native.addVariable(lb=0)
            warm_excess[month] = 0.0
        hours = sum(duration for _, duration in fragments)
        limit = policy.effective_target(month)
        native.addConstr(
            sum(imports[index] for index, _ in fragments) <= hours * (limit + increases[month])
        )
        if seed:
            grid_kw = sum(seed[int(imports[index])] for index, _ in fragments) / hours
            warm_excess[month] = max(warm_excess[month], grid_kw - limit)
    return sum(increases.values()), list(warm_excess.values())


def _feasible_columns(native):
    """Return only a usable native incumbent."""
    solution = native.getSolution()
    if (
        solution.value_valid
        and native.getInfo().primal_solution_status
        == highspy.SolutionStatus.kSolutionStatusFeasible
    ):
        return list(solution.col_value)
    return []


def _install_seed(native, columns):
    """Offer a complete feasible solution without making it a further constraint."""
    solution = highspy.HighsSolution()
    solution.col_value, solution.value_valid = columns, True
    native.setSolution(solution)


def prioritize_monthly_peak(model, policy, deadline):
    """Keep the best feasible peak found so normal financial planning can continue."""
    native = model.context.native
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return
    solution = native.getSolution()
    original = list(solution.col_value) if satisfies_locked_model(native, solution) else []
    expression, excess = _peak_variables(model, policy, original)
    incumbent = [*original, *excess] if original else []
    best = sum(excess) if original else float("inf")
    objective, sense = native.getObjective()
    _, original_gap = native.getOptionValue("mip_abs_gap")
    _, original_target = native.getOptionValue("objective_target")
    try:
        native.setOptionValue("mip_abs_gap", PEAK_PROOF_GAP_KW)
        native.setOptionValue("objective_target", PEAK_PROOF_GAP_KW)
        set_time_budget(native, min(PEAK_SEARCH_MAX_SECONDS, remaining * PEAK_SEARCH_BUDGET_SHARE))
        native.setObjective(expression)
        if incumbent:
            _install_seed(native, incumbent)
        if native.run() != highspy.HighsStatus.kError and (columns := _feasible_columns(native)):
            candidate = native.getObjectiveValue()
            if isfinite(candidate) and candidate <= best:
                incumbent, best = columns, max(0, candidate)
    finally:
        native.setObjective(objective, sense)
        native.setOptionValue("mip_abs_gap", original_gap)
        native.setOptionValue("objective_target", original_target)
    if incumbent:
        native.addConstr(expression <= best + PEAK_PROOF_GAP_KW)
        _install_seed(native, incumbent)
