"""Lexicographic reserve restoration within the existing isolated native model."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from math import isfinite, nextafter
from time import perf_counter

import highspy

from ....core.units import FULL_SOC_PERCENT
from ....installation.model import InstallationProblem
from ...domain import ReserveProof
from .priority_seed import reserve_checkpoint_seed

RESERVE_PRIORITY_TOLERANCE_KWH = 1e-08
RESERVE_RECOVERY_HYSTERESIS_POINTS = 2.0
RESERVE_SEED_CHECKPOINT_LIMIT = 2
# HiGHS checks its target with a strict comparison. No positive deficit meets this target.
RESERVE_ZERO_OBJECTIVE_TARGET_KWH = nextafter(0.0, 1.0)


def set_time_budget(native, remaining):
    """Set seconds remaining: HiGHS MIP uses a fresh timer per run.

    Its getRunTime() reports cumulative time, but the MIP limit is checked on
    the separate per-run timer. Adding prior runtime would overrun our budget.
    Reject an unsupported native option rather than silently dropping the bound.
    """
    if native.setOptionValue("time_limit", remaining) != highspy.HighsStatus.kOk:
        raise ValueError("Rejected remaining solve time limit")


def _checkpoint_bounds(native):
    """Read finite evidence for this completed native run without copying its vector."""
    info = native.getInfo()
    if not info.valid:
        return None, None
    bound = info.mip_dual_bound
    best = info.objective_function_value
    feasible = info.primal_solution_status == highspy.SolutionStatus.kSolutionStatusFeasible
    return best if feasible and isfinite(best) else None, bound if isfinite(bound) else None


def _prove_reserve_checkpoint(native, shortfall, deadline, *, diagnostics=False, candidate=None):
    """Prove a finite aggregate shortfall or identify why the priority stopped."""
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return None, "reserve_recovery_time_limit", (None, None)
    set_time_budget(native, remaining)
    native.setObjective(sum(shortfall))
    if candidate is not None:
        seed = highspy.HighsSolution()
        seed.col_value, seed.value_valid = candidate, True
        if native.setSolution(seed) != highspy.HighsStatus.kOk:
            native.clearSolver()
    if native.run() == highspy.HighsStatus.kError:
        return None, "reserve_recovery_native_error", (None, None)
    return _checkpoint_result(native, diagnostics)


def _checkpoint_result(native, diagnostics):
    """Interpret the completed native run without accepting an unproved positive deficit."""
    status = native.getModelStatus()
    bounds = _checkpoint_bounds(native) if diagnostics else (None, None)
    if status in (
        highspy.HighsModelStatus.kObjectiveTarget,
        highspy.HighsModelStatus.kTimeLimit,
    ) and _feasible_zero_shortfall(native):
        return 0.0, None, bounds
    if status != highspy.HighsModelStatus.kOptimal:
        if status == highspy.HighsModelStatus.kTimeLimit:
            return None, "reserve_recovery_time_limit", bounds
        reason = "infeasible" if status == highspy.HighsModelStatus.kInfeasible else "unproven"
        return None, "reserve_recovery_" + reason, bounds
    optimum = native.getObjectiveValue()
    if not isfinite(optimum):
        return None, "reserve_recovery_invalid_objective", bounds
    return optimum, None, bounds


def _feasible_zero_shortfall(native):
    """Accept negative roundoff around zero only for a valid primal incumbent."""
    shortfall = native.getObjectiveValue()
    return (
        native.getSolution().value_valid
        and native.getInfo().primal_solution_status
        == highspy.SolutionStatus.kSolutionStatusFeasible
        and -RESERVE_PRIORITY_TOLERANCE_KWH <= shortfall <= 0.0
    )


def _protect_recovered_units(context, problem, units, interval_index):
    """Keep future stocks above the physical reserve after reaching the recovery target.

    The hysteresis energy above the reserve stays available to the normal strategy.
    """
    native = context.native
    participating = {key for key, _target in units}
    for unit in problem.batteries:
        key = "bat:" + unit.device_id
        if key not in participating:
            continue
        floor = unit.battery.minimum_kwh
        for end in context.binding(key).variables["energy"][interval_index + 1 :]:
            native.addConstr(end >= floor - RESERVE_PRIORITY_TOLERANCE_KWH)


def prioritize_reserve(model, problem: InstallationProblem, deadline, *, observe=None):
    """Minimize aggregate unmet reserve at successive original interval ends before money.

    Nonempty reserve_checkpoints restrict priority to those interval ends, so EV
    refinement cannot add new reserve priorities. Empty checkpoints retain every end.

    Opted-in batteries initially below reserve target their configured reserve plus
    a fixed hysteresis band of 2.0 percentage points of capacity, capped by the
    configured maximum state of charge. A calibration charge without a scheduled completion boundary targets full
    capacity. The calibration priority stage handles scheduled holds. Fix each
    proven optimum before advancing and stop once all participating targets
    are restored.
    Shared limits can require choosing which battery recovers first. Monetary
    optimization breaks ties only inside the proven aggregate shortfall profile.
    The same wall-clock budget covers every stage. An unproven priority returns
    no candidate rather than silently trading reserve recovery for money.

    Args:
        model: Built native model owning the HiGHS context and device bindings.
        problem: Typed batteries, intervals and optional original reserve_checkpoints.
        deadline: Absolute perf_counter() timestamp shared with the money solve.
        observe: Optional publisher of bounded reserve proof summaries.

    Returns:
        None if no battery participates or all priorities were proved. Otherwise
        reserve_recovery_time_limit, reserve_recovery_native_error,
        reserve_recovery_infeasible, reserve_recovery_unproven or
        reserve_recovery_invalid_objective. No candidate escapes those failures.

    Raises:
        ValueError: If HiGHS rejects precision/time options or the feasible recovery seed.
    """
    context, native = model.context, model.context.native
    units = _reserve_targets(problem)
    if not units:
        return None
    with _reserve_options(native):
        scope = _RestoreRequest(context, problem, units, deadline, observe)
        columns, issue = _restore_checkpoints(scope)
        if issue is not None:
            return issue
    # Adding the final priority row invalidates HiGHS' automatic incumbent reuse.
    seed = highspy.HighsSolution()
    seed.col_value, seed.value_valid = columns, True
    if native.setSolution(seed) != highspy.HighsStatus.kOk:
        raise ValueError("Rejected feasible reserve recovery seed")
    return None


@contextmanager
def _reserve_options(native):
    """Apply reserve precision temporarily and restore the financial objective and options."""
    objective, sense = native.getObjective()
    gap_status, financial_gap = native.getOptionValue("mip_abs_gap")
    target_status, previous_target = native.getOptionValue("objective_target")
    if (
        gap_status != highspy.HighsStatus.kOk
        or target_status != highspy.HighsStatus.kOk
        or native.setOptionValue("mip_abs_gap", RESERVE_PRIORITY_TOLERANCE_KWH)
        != highspy.HighsStatus.kOk
    ):
        raise ValueError("Rejected reserve priority precision")
    try:
        if (
            native.setOptionValue("objective_target", RESERVE_ZERO_OBJECTIVE_TARGET_KWH)
            != highspy.HighsStatus.kOk
        ):
            raise ValueError("Rejected reserve zero objective target")
        yield
    finally:
        native.setObjective(objective, sense)
        restored_gap = native.setOptionValue("mip_abs_gap", financial_gap)
        restored_target = native.setOptionValue("objective_target", previous_target)
        if restored_gap != highspy.HighsStatus.kOk or restored_target != highspy.HighsStatus.kOk:
            raise ValueError("Rejected original solver options")


def _reserve_recovery_target(battery):
    """Return reserve plus hysteresis, capped by the configured charge ceiling."""
    hysteresis_kwh = battery.capacity_kwh * RESERVE_RECOVERY_HYSTERESIS_POINTS / FULL_SOC_PERCENT
    return min(battery.minimum_kwh + hysteresis_kwh, battery.charging_limit_kwh)


def _reserve_targets(problem):
    """Select opted-in reserve shortfalls and calibration charges without a due date."""
    targets = []
    for unit in problem.batteries:
        battery = unit.battery
        if unit.calibration_charge and unit.calibration_due_at is None:
            target = battery.capacity_kwh
        elif battery.recover_reserve and battery.initial_kwh < battery.minimum_kwh:
            target = _reserve_recovery_target(battery)
        else:
            continue
        targets.append(("bat:" + unit.device_id, target))
    return targets


def _lock_incumbent(native, shortfall, lock):
    """Keep the original-column incumbent only if the new aggregate lock admits it."""
    solution = native.getSolution()
    columns = list(solution.col_value)
    reusable = (
        solution.value_valid
        and native.getInfo().primal_solution_status
        == highspy.SolutionStatus.kSolutionStatusFeasible
        and len(columns) == native.getNumCol()
        and all(isfinite(value) for value in columns)
        and sum(columns[int(deficit)] for deficit in shortfall) <= lock
    )
    return columns, columns if reusable else None


def _incumbent_recovers_units(context, units, interval_index, columns):
    """Check exact zero now and every reserve floor that recovery would add."""
    if columns is None:
        return False
    for key, target in units:
        energy = context.binding(key).variables["energy"]
        if columns[int(energy[interval_index])] < target or any(
            columns[int(end)] < target - RESERVE_PRIORITY_TOLERANCE_KWH
            for end in energy[interval_index + 1 :]
        ):
            return False
    return True


def _checkpoint_start(context, units, interval_index, columns):
    """Extend the feasible incumbent with the uncovered amount for each new deficit."""
    if columns is None:
        return None
    deficits = []
    for key, target in units:
        energy = context.binding(key).variables["energy"][interval_index]
        deficits.append(max(0.0, target - columns[int(energy)]))
    return [*columns, *deficits]


@dataclass(frozen=True)
class _RestoreRequest:
    """Native model, problem and proof scope for reserve checkpoint recovery."""

    context: object
    problem: object
    units: tuple
    deadline: float
    observe: object


def _restore_checkpoints(request):
    """Lock each proved aggregate optimum before progressing to the next original boundary."""
    context, problem, units = request.context, request.problem, request.units
    deadline, observe = request.deadline, request.observe
    native = context.native
    reusable = None
    native_proved = reused = 0

    def candidate_for(checkpoint, interval_index, shortfall, previous):
        """Try the bounded seed before falling back to the preceding incumbent."""
        if checkpoint <= RESERVE_SEED_CHECKPOINT_LIMIT:
            seed = reserve_checkpoint_seed(context, shortfall, deadline)
            if seed is not None:
                return seed
        return _checkpoint_start(context, units, interval_index, previous)

    for checkpoint, interval_index in enumerate(_reserve_checkpoint_indices(problem), start=1):
        shortfall = _add_checkpoint_shortfall(context, units, interval_index)
        if _incumbent_recovers_units(context, units, interval_index, reusable):
            optimum = 0.0
            lock = RESERVE_PRIORITY_TOLERANCE_KWH
            columns, issue, bounds = _reuse_zero_checkpoint(reusable, len(shortfall), deadline)
            reused += int(issue is None)
        else:
            optimum, issue, bounds = _prove_reserve_checkpoint(
                native,
                shortfall,
                deadline,
                diagnostics=observe is not None,
                candidate=candidate_for(checkpoint, interval_index, shortfall, reusable),
            )
            if issue is None:
                lock = max(0, optimum) + RESERVE_PRIORITY_TOLERANCE_KWH
                columns, reusable = _lock_incumbent(native, shortfall, lock)
                native_proved += 1
        if observe is not None:
            observe(ReserveProof(checkpoint, native_proved, reused, issue or "proved", *bounds))
        if issue is not None:
            return None, issue
        native.addConstr(sum(shortfall) <= lock)
        if optimum <= RESERVE_PRIORITY_TOLERANCE_KWH:
            # Recovery cannot be undone. Make the future physical reserve floor explicit for presolve.
            _protect_recovered_units(context, problem, units, interval_index)
            break
    return columns, None


def _reserve_checkpoint_indices(problem):
    """Keep the original ends selected before any dispatch-grid refinement."""
    checkpoints = set(problem.reserve_checkpoints)
    for index, interval in enumerate(problem.intervals):
        if not checkpoints or interval.start + timedelta(hours=interval.duration_h) in checkpoints:
            yield index


def _add_checkpoint_shortfall(context, units, interval_index):
    """Add one deficit column for each participating battery at this boundary."""
    native = context.native
    shortfall = []
    for key, target in units:
        deficit = native.addVariable(lb=0, ub=target)
        native.addConstr(
            deficit >= target - context.binding(key).variables["energy"][interval_index]
        )
        shortfall.append(deficit)
    return shortfall


def _reuse_zero_checkpoint(incumbent, deficit_count, deadline):
    """Extend a proved zero-deficit incumbent while honoring the common deadline."""
    columns = [*incumbent, *([0.0] * deficit_count)]
    if deadline <= perf_counter():
        return columns, "reserve_recovery_time_limit", (None, None)
    return columns, None, (0.0, 0.0)
