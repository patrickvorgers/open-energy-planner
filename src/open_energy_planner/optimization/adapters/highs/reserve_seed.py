"""Find a first-checkpoint seed without restricting the primary planning model."""

from math import isfinite
from time import perf_counter

import highspy

from .priority_candidate import satisfies_locked_model

SEED_SECONDS = 3.0
RELAXATION_SECONDS = 1.0
BOUND_TOLERANCE_KWH = 1e-8


def first_checkpoint_seed(context, problem, shortfall, deadline):
    """Search a short auxiliary model only when EV service and a hold both compete."""
    remaining = deadline - perf_counter()
    if not problem.ev_work or remaining <= SEED_SECONDS:
        return None
    hold_choices = [
        choice
        for binding in context.bindings.values()
        for _, choice in binding.ports.get("calibration_starts", ())
    ]
    if not hold_choices:
        return None

    native = context.native
    seed_deadline = min(deadline, perf_counter() + SEED_SECONDS)
    native.setObjective(sum(shortfall))
    auxiliary = _relaxed_model(native, seed_deadline)
    if auxiliary is None:
        return None
    bound = auxiliary.getObjectiveValue()
    solution = _candidate_without_holds(auxiliary, shortfall, hold_choices, bound, seed_deadline)
    if solution is None or not satisfies_locked_model(native, solution):
        return None
    value = sum(solution.col_value[int(deficit)] for deficit in shortfall)
    return list(solution.col_value) if abs(value - bound) <= BOUND_TOLERANCE_KWH else None


def _relaxed_model(native, deadline):
    """Get a nearby objective for the auxiliary search from a quiet model copy."""
    model = highspy.Highs()
    ok = highspy.HighsStatus.kOk
    for name, value in (("output_flag", False), ("threads", 1), ("solve_relaxation", True)):
        if model.setOptionValue(name, value) != ok:
            return None
    if model.passModel(native.getModel()) != ok:
        return None
    seconds = min(RELAXATION_SECONDS, deadline - perf_counter())
    if (
        not _run_with_budget(model, seconds)
        or model.getModelStatus() != highspy.HighsModelStatus.kOptimal
    ):
        return None
    return model


def _candidate_without_holds(model, shortfall, hold_choices, bound, deadline):
    """Try a feasible solution at the relaxed objective, omitting only optional holds in the copy."""
    ok = highspy.HighsStatus.kOk
    if not isfinite(bound):
        return None
    model.addConstr(sum(hold_choices) <= 0)
    model.addConstr(sum(shortfall) <= bound)
    model.setObjective(highspy.highs_linear_expression())
    if model.setOptionValue("solve_relaxation", False) != ok:
        return None
    if not _run_with_budget(model, deadline - perf_counter()):
        return None
    return model.getSolution()


def _run_with_budget(model, remaining):
    """Leave the full proof authoritative even if the bounded helper cannot run."""
    return (
        remaining > 0
        and model.setOptionValue("time_limit", remaining) == highspy.HighsStatus.kOk
        and model.run() != highspy.HighsStatus.kError
    )
