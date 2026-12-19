"""Detach a fully proved priority candidate when the financial budget is exhausted."""

from time import perf_counter

import highspy
import numpy as np

from ...domain import SolvePhase, SolveProgress, SolveResult, Status

# Match the feasibility precision configured for the native priority solves.
_FEASIBILITY_TOLERANCE = 1e-8


def proved_plan_at_deadline(model, build_seconds, solving, consumption_optimum, observer):
    """Reuse only a complete candidate satisfying all final priority locks."""
    plan = None
    if satisfies_locked_model(model.context.native, model.context.native.getSolution()):
        if observer is not None:
            observer(SolveProgress(SolvePhase.RESULT_ASSEMBLY))
        plan = model.extract()
    return SolveResult(
        Status.FEASIBLE if plan is not None else Status.NO_CANDIDATE,
        plan,
        "time_limit",
        build_seconds,
        perf_counter() - solving,
        None,
        consumption_optimum if plan is not None else None,
    )


def satisfies_locked_model(native, solution):
    """Verify the seed even when a priority stage cleared HiGHS solution status."""
    if not solution.value_valid:
        return False
    model = native.getLp()
    values = np.asarray(solution.col_value)
    if values.shape != (model.num_col_,) or not _within_bounds(
        values, model.col_lower_, model.col_upper_
    ):
        return False
    integrality = np.asarray(model.integrality_, dtype=int)
    integer = values[integrality == int(highspy.HighsVarType.kInteger)] if integrality.size else ()
    if np.any(np.abs(integer - np.rint(integer)) > _FEASIBILITY_TOLERANCE):
        return False
    matrix = model.a_matrix_
    activity = _row_activity(matrix, values, model.num_row_)

    return _within_bounds(activity, model.row_lower_, model.row_upper_)


def _row_activity(matrix, values, row_count):
    """Use the original matrix layout without changing the model or the seed."""
    repeats = np.diff(matrix.start_)
    if matrix.format_ == highspy.MatrixFormat.kRowwise:
        rows = np.repeat(np.arange(row_count), repeats)
        terms = values[matrix.index_]
    else:
        rows = matrix.index_
        terms = np.repeat(values, repeats)
    return np.bincount(rows, weights=terms * matrix.value_, minlength=row_count)


def _within_bounds(values, lower, upper):
    """Reject nonfinite values and material violations of original model bounds."""
    tolerance = _FEASIBILITY_TOLERANCE
    return bool(
        np.isfinite(values).all()
        and (values >= np.asarray(lower) - tolerance).all()
        and (values <= np.asarray(upper) + tolerance).all()
    )
