"""Find priority seeds without restricting the primary planning model."""

from dataclasses import dataclass
from math import isfinite
from time import perf_counter

import highspy

from open_energy_planner.appliances.ev.model import EV_ENERGY_TOLERANCE_KWH

from .priority_candidate import satisfies_locked_model

RESERVE_SEED_SECONDS = 3.0
EV_SEED_SECONDS = 2.0
RELAXATION_SECONDS = 1.0
BOUND_TOLERANCE_KWH = 1e-8
RESERVE_SEED_BOUND_SLACK_KWH = 1e-9


def reserve_checkpoint_seed(context, shortfall, deadline):
    """Find a bounded reserve start when flexible calibration choices are present."""
    if deadline - perf_counter() <= RESERVE_SEED_SECONDS:
        return None
    hold_choices = _optional_holds(context)
    if not hold_choices:
        return None

    native = context.native
    seed_deadline = min(deadline, perf_counter() + RESERVE_SEED_SECONDS)
    native.setObjective(sum(shortfall))
    auxiliary = _relaxed_model(native, seed_deadline)
    if auxiliary is None:
        return None
    bound = auxiliary.getObjectiveValue()
    solution = _candidate_without_holds(
        _HoldCandidateRequest(native, shortfall, hold_choices, bound, seed_deadline)
    )
    if solution is None or not satisfies_locked_model(native, solution):
        return None
    value = sum(solution.col_value[int(deficit)] for deficit in shortfall)
    return list(solution.col_value) if abs(value - bound) <= BOUND_TOLERANCE_KWH else None


def ev_target_seed(context, expression, target, deadline):
    """Offer only a complete solution that attains the full departure-group target."""
    if target <= EV_ENERGY_TOLERANCE_KWH or deadline - perf_counter() <= EV_SEED_SECONDS:
        return None
    hold_choices = _optional_holds(context)
    if not hold_choices:
        return None

    seed_deadline = min(deadline, perf_counter() + EV_SEED_SECONDS)
    native = context.native
    model = _copy_model(native)
    if model is None:
        return None
    model.addConstr(sum(hold_choices) <= 0)
    model.addConstr(expression >= target)
    model.setObjective(highspy.highs_linear_expression())
    if not _run_with_budget(model, seed_deadline - perf_counter()):
        return None
    solution = model.getSolution()
    if not satisfies_locked_model(native, solution):
        return None
    value = expression.evaluate(solution.col_value)
    return list(solution.col_value) if value >= target - EV_ENERGY_TOLERANCE_KWH else None


def _optional_holds(context):
    """Find only future optional selections, leaving measured holds in force."""
    return [
        choice
        for binding in context.bindings.values()
        for _, choice in binding.ports.get("calibration_starts", ())
    ]


def _copy_model(native):
    """Copy the existing columns, discrete choices and locks without changing them."""
    model = highspy.Highs()
    ok = highspy.HighsStatus.kOk
    if (
        model.setOptionValue("output_flag", False) != ok
        or model.setOptionValue("threads", 1) != ok
        or model.passModel(native.getModel()) != ok
    ):
        return None
    return model


def _relaxed_model(native, deadline):
    """Get a nearby objective for the auxiliary search from a quiet model copy."""
    model = _copy_model(native)
    if model is None or model.setOptionValue("solve_relaxation", True) != highspy.HighsStatus.kOk:
        return None
    seconds = min(RELAXATION_SECONDS, deadline - perf_counter())
    if (
        not _run_with_budget(model, seconds)
        or model.getModelStatus() != highspy.HighsModelStatus.kOptimal
    ):
        return None
    return model


@dataclass(frozen=True)
class _HoldCandidateRequest:
    """Relaxed model and bounds used to seek a candidate without optional holds."""

    native: object
    shortfall: object
    hold_choices: object
    bound: float
    deadline: float


def _candidate_without_holds(request):
    """Try a feasible solution at the relaxed objective with optional holds fixed off."""
    native = request.native
    shortfall = request.shortfall
    hold_choices = request.hold_choices
    bound = request.bound
    deadline = request.deadline
    if not isfinite(bound) or deadline <= perf_counter():
        return None
    model = _copy_model(native)
    if model is None:
        return None
    ok = highspy.HighsStatus.kOk
    if model.setOptionValue("mip_feasibility_tolerance", BOUND_TOLERANCE_KWH) != ok:
        return None
    for choice in hold_choices:
        if model.changeColBounds(int(choice), 0, 0) != ok:
            return None
    columns = model.getVariables()
    model.addConstr(
        sum(columns[int(deficit)] for deficit in shortfall)
        <= max(0, bound) + RESERVE_SEED_BOUND_SLACK_KWH
    )
    model.setObjective(highspy.highs_linear_expression())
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
