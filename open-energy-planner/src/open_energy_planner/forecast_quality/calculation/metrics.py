"""Evaluate original forecast coverage and accuracy without storage or platform access."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import fsum, sqrt

from open_energy_planner.core.units import SECONDS_PER_HOUR
from open_energy_planner.forecast_quality.policy import (
    FORECAST_MODELS,
    HOUR,
    RECORDER_DELAY_MINUTES,
)


def integral(steps, start, end):
    """Integrate original forecast energy in kWh over the aware interval [start, end).

    Steps must be supplied chronologically, with aware ISO start timestamps,
    duration_h in hours and kwh in kWh. Missing or overlapping original coverage returns None rather than
    filling or double-counting energy.
    """
    cursor, total = start, 0.0
    for row in steps:
        left = datetime.fromisoformat(row["start"])
        right = left + timedelta(hours=row["duration_h"])
        left, right = max(start, left), min(end, right)
        if left >= right:
            continue
        if left != cursor:
            return None
        total += (
            row["kwh"] * (right - left).total_seconds() / (SECONDS_PER_HOUR * row["duration_h"])
        )
        cursor = right
    return total if cursor == end else None


@dataclass(frozen=True)
class ForecastComparison:
    """One source's measurements and eligibility for all its archived forecasts.

    The aware window starts on a UTC hour. Include each complete hour that
    starts before the end boundary, and withhold recent hours using now.
    An optional receipt identifies the retained measurements' last update.
    Source-wide exclusions take precedence over hourly exclusions. The
    optional clipping threshold excludes observations at or above it.
    """

    identity: str
    title: str
    actual: dict
    window: tuple[datetime, datetime]
    now: datetime
    receipt: str | None = None
    issue: str | None = None
    hourly_issues: dict | None = None
    maximum_comparable_kwh: float | None = None
    charge_timing_adjusted: frozenset[datetime] = frozenset()

    def hourly_issue(self, prediction, observation, issued, start):
        """Return the first applicable reason an hour cannot be scored.

        Original coverage, issue time, observed coverage and AC clipping take
        precedence over the supplied comparison exclusion.
        """
        declared_issue = self.issue or (self.hourly_issues or {}).get(start)
        if prediction is None:
            return "Original forecast does not cover this complete hour"
        if issued > start:
            return "Forecast was issued after this hour started"
        if observation is None:
            return "Completed-hour measurement unavailable"
        maximum = self.maximum_comparable_kwh
        if maximum is not None and observation >= maximum:
            return "Clipped AC production cannot establish available PV"
        return declared_issue


def _accuracy(errors):
    """Summarize eligible errors and observed energy supplied in kWh.

    Errors are prediction minus observation. Empty input yields unavailable
    metrics. WAPE is unavailable without positive total observed energy.
    """
    if not errors:
        return {
            "mae_kwh": None,
            "bias_kwh": None,
            "rmse_kwh": None,
            "wape_percent": None,
        }
    absolute = fsum(abs(error) for error, _value in errors)
    measured_total = fsum(value for _error, value in errors)
    return {
        "mae_kwh": absolute / len(errors),
        "bias_kwh": fsum(error for error, _value in errors) / len(errors),
        "rmse_kwh": sqrt(fsum(error * error for error, _value in errors) / len(errors)),
        "wape_percent": absolute / measured_total * 100 if measured_total > 0 else None,
    }


def series(forecast, steps, comparison: ForecastComparison):
    """Score complete hours forecast before their start using comparable measurements.

    The original model/version document supplies the aware ISO issue time.
    Steps carry an aware ISO start, duration in hours and energy in kWh.
    The returned rows expose predicted and measured energy and their
    difference in kWh. Positive bias means overprediction. MAE, bias and
    RMSE use kWh. WAPE is a percentage. All metrics are unavailable without
    eligible hours. WAPE also requires positive total measured energy.
    """
    start, end = comparison.window
    issued = datetime.fromisoformat(forecast["issued_at"])
    completed = comparison.now - timedelta(minutes=RECORDER_DELAY_MINUTES)
    rows, errors = [], []
    cursor = start
    while cursor < end:
        prediction = integral(steps, cursor, cursor + HOUR)
        observation = comparison.actual.get(cursor) if cursor + HOUR <= completed else None
        reason = comparison.hourly_issue(prediction, observation, issued, cursor)
        error = prediction - observation if reason is None else None
        if error is not None:
            errors.append((error, observation))
        rows.append(
            {
                "start": cursor.isoformat(),
                "end": (cursor + HOUR).isoformat(),
                "predicted_kwh": prediction,
                "measured_kwh": observation,
                "error_kwh": error,
                "evaluation_issue": reason,
            }
        )
        if observation is not None and cursor in comparison.charge_timing_adjusted:
            rows[-1]["measurement_basis"] = "estimated_battery_charge_timing"
        cursor += HOUR
    coverage = {
        "hours": len(rows),
        "measured_hours": sum(row["measured_kwh"] is not None for row in rows),
        "paired_hours": len(errors),
    }
    estimated_hours = sum("measurement_basis" in row for row in rows)
    if estimated_hours:
        coverage["estimated_measurement_hours"] = estimated_hours
    return {
        "id": comparison.identity,
        "title": comparison.title,
        "model": forecast["model"],
        "model_label": FORECAST_MODELS.get(forecast["model"], forecast["model"]),
        "forecast_version": forecast["version"],
        "issued_at": forecast["issued_at"],
        "last_received_at": comparison.receipt,
        "comparison_issue": comparison.issue,
        "rows": rows,
        "coverage": coverage,
        "metrics": _accuracy(errors),
    }
