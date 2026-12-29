"""Identify conservative household-only corrections for late battery charge counters."""

from collections import Counter
from math import isfinite

from open_energy_planner.core.units import SECONDS_PER_HOUR
from open_energy_planner.forecast_quality.policy import HOUR
from open_energy_planner.history.model import MAX_CUMULATIVE_ENERGY_KWH

from .calculation.battery_timing import supported_shift


def boundary_shifts(rows, hourly_sums, direction):
    """Return supported shifts and the boundaries that could be evaluated.

    Each wire row carries the boundary timestamp, the short-term sums and
    physical states at the end of the last and first buckets, and the three
    consecutive five-minute power means in W. Positive direction means charging.
    """
    if not isinstance(rows, list) or len(rows) > len(hourly_sums):
        return {}, frozenset()
    valid = [row for row in rows if _valid_boundary_row(row)]
    occurrences = Counter(row[0] for row in valid)
    starts = {instant.timestamp(): instant for instant in hourly_sums}
    shifts, evaluated = {}, set()
    for stamp, *values in valid:
        if occurrences[stamp] != 1 or stamp not in starts:
            continue
        start = starts[stamp]
        previous = hourly_sums.get(start - HOUR)
        current = hourly_sums[start]
        if previous is None:
            continue
        evaluated.add(start)
        amount = supported_shift(values, previous, current, direction)
        if amount:
            shifts[start] = [previous, current, amount]
    return shifts, frozenset(evaluated)


def _valid_boundary_row(row):
    """Require a complete short-term observation on an exact UTC hour."""
    if not isinstance(row, list) or len(row) != 8:
        return False
    stamp, *values = row
    if type(stamp) not in (int, float) or stamp < 0 or stamp % SECONDS_PER_HOUR:
        return False
    return all(_bounded(item) for item in values)


def _bounded(value):
    """Exclude invalid JSON numbers, booleans and implausibly large wire values."""
    return (
        type(value) in (int, float) and abs(value) <= MAX_CUMULATIVE_ENERGY_KWH and isfinite(value)
    )
