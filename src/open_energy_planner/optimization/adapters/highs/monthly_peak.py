"""Minimize new monthly peaks after proving the requested device service."""

from math import isfinite
from time import perf_counter

import highspy

from open_energy_planner.installation.monthly_peak import PEAK_TOLERANCE_KW, quarters

from .recovery import set_time_budget


def prioritize_monthly_peak(model, policy, deadline):
    """Lock the smallest aggregate increase above the effective monthly targets."""
    context = model.context
    native = context.native
    imports = context.binding("grid").variables["import"]
    increases = {}
    for month, _, fragments in quarters(model.problem.intervals, policy.timezone):
        if month not in increases:
            increases[month] = native.addVariable(lb=0)
        hours = sum(duration for _, duration in fragments)
        native.addConstr(
            sum(imports[index] for index, _ in fragments)
            <= hours * (policy.effective_target(month) + increases[month])
        )
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return "monthly_peak_time_limit"
    expression = sum(increases.values())
    objective, sense = native.getObjective()
    _, original_gap = native.getOptionValue("mip_abs_gap")
    native.setOptionValue("mip_abs_gap", PEAK_TOLERANCE_KW / 10)
    try:
        set_time_budget(native, remaining)
        native.setObjective(expression)
        if native.run() == highspy.HighsStatus.kError:
            return "monthly_peak_native_error"
        if native.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return "monthly_peak_unproven"
        optimum = native.getObjectiveValue()
        if not isfinite(optimum):
            return "monthly_peak_invalid_objective"
        columns = list(native.getSolution().col_value)
        native.addConstr(expression <= max(0, optimum) + PEAK_TOLERANCE_KW / 10)
    finally:
        native.setObjective(objective, sense)
        native.setOptionValue("mip_abs_gap", original_gap)
    seed = highspy.HighsSolution()
    seed.col_value, seed.value_valid = columns, True
    if native.setSolution(seed) != highspy.HighsStatus.kOk:
        return "monthly_peak_native_error"
    return None
