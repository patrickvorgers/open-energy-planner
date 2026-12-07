"""Validate compact setup history and estimate a provisional annual household demand."""

from datetime import UTC, datetime
from math import isfinite

from open_energy_planner.core.units import SECONDS_PER_DAY

MIN_ANNUAL_ESTIMATE_DAYS = 7
ANNUALIZATION_DAYS = 365
ESTIMATE_LOOKBACK_DAYS = ANNUALIZATION_DAYS
SUM_ENDPOINTS = 2
REFERENCE_ROLLOVER_GRACE_DAYS = 1


def _setup_endpoint(row):
    """Read one finite cumulative sum at an exact UTC day boundary."""
    if not isinstance(row, list) or len(row) != 2:
        raise ValueError("Invalid setup history endpoint")
    if any(type(value) not in (int, float) or not isfinite(value) for value in row):
        raise ValueError("Invalid setup history endpoint")
    timestamp, cumulative_kwh = row
    if timestamp % SECONDS_PER_DAY:
        raise ValueError("Invalid setup history endpoint")
    return timestamp, cumulative_kwh


def _setup_points(points):
    """Validate the two chronological endpoints of one bounded meter history."""
    if not isinstance(points, list) or len(points) != SUM_ENDPOINTS:
        raise ValueError("Invalid setup history points")
    start, first_kwh = _setup_endpoint(points[0])
    end, last_kwh = _setup_endpoint(points[1])
    if end <= start:
        raise ValueError("Invalid setup history endpoint")
    if end - start > ESTIMATE_LOOKBACK_DAYS * SECONDS_PER_DAY:
        raise ValueError("Setup history exceeds one year")
    return {start: first_kwh, end: last_kwh}


def _setup_channel(item):
    """Read the exact compact history envelope before admitting its requested meter."""
    if not isinstance(item, dict) or set(item) != {"entity_id", "points"}:
        raise ValueError("Invalid setup history channel")
    return item["entity_id"], item["points"]


def _setup_channels(terms, history):
    """Require one channel for each requested meter before estimating total household use."""
    if not isinstance(history, list):
        raise TypeError("Invalid setup history")
    remaining = {term["entity_id"] for term in (terms or ())}
    series = {}
    for item in history:
        entity_id, points = _setup_channel(item)
        if entity_id not in remaining:
            raise ValueError("Unexpected setup history channel")
        series[entity_id] = _setup_points(points)
        remaining.remove(entity_id)
    return {} if remaining else series


def _shared_period(series, now):
    """Admit a recent shared UTC reference period of at least one week."""
    today = int((now or datetime.now(UTC)).timestamp()) // SECONDS_PER_DAY * SECONDS_PER_DAY
    start, end = next(iter(series.values()))
    if any(tuple(points) != (start, end) for points in series.values()):
        return None
    # A still-fresh catalogue can cross UTC midnight before its next refresh.
    if not (
        today - (ESTIMATE_LOOKBACK_DAYS + REFERENCE_ROLLOVER_GRACE_DAYS) * SECONDS_PER_DAY
        <= start
        < end
        <= today
    ):
        return None
    days = int((end - start) / SECONDS_PER_DAY)
    if days < MIN_ANNUAL_ESTIMATE_DAYS:
        return None
    return start, end, days


def _annual_kwh(terms, series, period):
    """Scale the signed balance only when every meter and the result are usable."""
    start, end, days = period
    deltas = {entity: points[end] - points[start] for entity, points in series.items()}
    if any(not isfinite(delta) or delta < 0 for delta in deltas.values()):
        return None
    household_kwh = sum(deltas[term["entity_id"]] * term["sign"] for term in terms)
    if not isfinite(household_kwh) or household_kwh < 0:
        return None
    annual_kwh = round(household_kwh / days * ANNUALIZATION_DAYS, 1)
    return annual_kwh if isfinite(annual_kwh) else None


def annual_estimate(terms, history, *, now=None):
    """Scale import+PV+discharge-export-charge from two common cumulative-sum endpoints.

    A complete 365-day period supplies measured consumption. Shorter periods are
    annualized. All meters must describe the same period. Corrections inside it
    are included in each end-minus-start difference. Negative period deltas are
    unusable. Detailed hourly forecasting remains a separate post-save workflow.
    """
    series = _setup_channels(terms, history)
    if not series:
        return None
    period = _shared_period(series, now)
    if period is None:
        return None
    annual_kwh = _annual_kwh(terms, series, period)
    if annual_kwh is None:
        return None
    start, end, days = period
    return {
        "annual_kwh": annual_kwh,
        "days": days,
        "start": start,
        "end": end,
        "extrapolated": days < ANNUALIZATION_DAYS,
    }
