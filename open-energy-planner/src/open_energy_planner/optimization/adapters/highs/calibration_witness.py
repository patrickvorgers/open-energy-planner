"""Certify reusable native start vectors under all rows already proved."""

import highspy
import numpy as np


def zero_calibration_seed(native, penalties, penalty, incumbent):
    """Reuse selected holds, setting only their unused preparation slack to zero."""
    columns = np.asarray(incumbent, dtype=float)
    if columns.shape != (native.getNumCol(),) or not np.isfinite(columns).all():
        return None
    if any(missed.evaluate(columns) != 0.0 for missed, _ in penalties):
        return None
    columns = columns.copy()
    for _, timing in penalties:
        columns[int(timing)] = 0.0
    if penalty.evaluate(columns) != 0.0 or not satisfies_current_model(native, columns):
        return None
    return columns.tolist()


def satisfies_current_model(native, columns):
    """Check shape, finite values, integrality, column bounds and every current native row."""
    try:
        columns = np.asarray(columns, dtype=float)
    except (TypeError, ValueError):
        return False
    if columns.shape != (native.getNumCol(),) or not np.isfinite(columns).all():
        return False
    lp = native.getLp()
    status, mip_tolerance = native.getOptionValue("mip_feasibility_tolerance")
    primal_status, primal_tolerance = native.getOptionValue("primal_feasibility_tolerance")
    if status != highspy.HighsStatus.kOk or primal_status != highspy.HighsStatus.kOk:
        return False
    tolerance = min(mip_tolerance, primal_tolerance)
    integrality = np.asarray(lp.integrality_, dtype=int)
    integer_columns = columns[integrality == int(highspy.HighsVarType.kInteger)]
    if not np.all(np.abs(integer_columns - np.rint(integer_columns)) <= tolerance):
        return False
    if not _within_bounds(columns, lp.col_lower_, lp.col_upper_, tolerance):
        return False
    return _satisfies_rows(lp, columns, tolerance)


def _satisfies_rows(lp, columns, tolerance):
    """Recompute the activity of the current native column-oriented matrix."""
    matrix = lp.a_matrix_
    if matrix.format_ != highspy.MatrixFormat.kColwise:
        return False
    by_column = np.repeat(columns, np.diff(matrix.start_))
    activity = np.bincount(
        matrix.index_, weights=np.asarray(matrix.value_) * by_column, minlength=lp.num_row_
    )
    return _within_bounds(activity, lp.row_lower_, lp.row_upper_, tolerance)


def _within_bounds(values, lower, upper, tolerance):
    """Reject invalid numeric activity even in an unbounded row."""
    return bool(
        np.isfinite(values).all()
        and (values >= np.asarray(lower) - tolerance).all()
        and (values <= np.asarray(upper) + tolerance).all()
    )
