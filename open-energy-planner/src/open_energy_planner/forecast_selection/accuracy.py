"""Retain pre-midnight forecasts and select demand models from matched measured local days."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from math import fsum, isclose
from zoneinfo import ZoneInfo

from open_energy_planner.demand.calculation.model import digest, quantity
from open_energy_planner.forecast_selection.calculation.accuracy import (
    MIN_ABSOLUTE_ACCURACY_GAIN_KWH,
    MIN_ACCURACY_DAYS,
    MIN_RELATIVE_ACCURACY_GAIN,
    comparison_hours,
    daily_energy_error,
    improves,
    mean_absolute_error,
)
from open_energy_planner.forecast_selection.daily_capture import DailyCaptureArchive

DAILY_ACCURACY_POLICY = "matched-local-day-demand-v1"
DEVICE_ACCURACY_POLICY = "matched-local-day-device-replay-v1"
DEVICE_ERROR_TIE_TOLERANCE_KWH = 1e-9


@dataclass(frozen=True)
class DailyComparison:
    """Bind the daily archive identity to the forecasts and measurements compared."""

    identity: str
    timezone: str
    forecasts: Mapping[str, dict]
    actual: Mapping[datetime, float]
    now: datetime
    excluded_dates: Collection[str] = ()
    replays: Sequence[dict] | None = None


@dataclass(frozen=True)
class _ComparisonDay:
    """Identify the measured local-day cohorts that may count toward promotion."""

    today: date
    timezone: str
    measurements: Mapping[datetime, float]
    model_names: Collection[str]
    excluded_dates: Collection[str]


def _best_device_model(model_names, windows):
    """Rank paired hourly totals and daily errors without switching on floating-point noise."""
    hourly = {
        name: fsum(window["hours"] * window["mae_kwh"][name] for window in windows)
        for name in model_names
    }
    best_hourly = min(hourly.values())
    daily = {
        name: fsum(window["daily_energy_error_kwh"][name] for window in windows)
        for name, error in hourly.items()
        if isclose(error, best_hourly, rel_tol=0, abs_tol=DEVICE_ERROR_TIE_TOLERANCE_KWH)
    }
    best_daily = min(daily.values())
    return min(
        (
            name
            for name, error in daily.items()
            if isclose(error, best_daily, rel_tol=0, abs_tol=DEVICE_ERROR_TIE_TOLERANCE_KWH)
        ),
        key=lambda name: (name != "baseline", name),
    )


def _score_live_window(day, record, values, *, include_replay_metadata):
    """Validate hourly observations and score a completed, matched live day.

    Keep both archive digests and add replay metadata only for device selection.
    """
    for value in values:
        quantity(value)
    scores = {
        name: mean_absolute_error(predicted, values)
        for name, predicted in record["predictions"].items()
    }
    return {
        "day": day.isoformat(),
        **({"source": "live", "hours": len(values)} if include_replay_metadata else {}),
        "mae_kwh": scores,
        "actual_version": digest(values),
        "forecast_version": digest(record),
        "daily_energy_error_kwh": {
            name: daily_energy_error(predicted, values)
            for name, predicted in record["predictions"].items()
        },
    }


def _live_windows(captures, evidence, result, *, device_selection):
    """Score only fully measured days with the same model set."""
    windows = []
    for day, hours, record in captures:
        if set(record["predictions"]) != evidence.model_names:
            continue
        if reason := _control_exclusion(day.isoformat(), evidence.excluded_dates):
            result["excluded_reason"] = reason
            continue
        values = [evidence.measurements.get(hour) for hour in hours]
        if any(value is None for value in values):
            continue
        windows.append(
            _score_live_window(day, record, values, include_replay_metadata=device_selection)
        )
        if not device_selection and len(windows) == MIN_ACCURACY_DAYS:
            break
    return windows


def _control_exclusion(day, excluded_dates):
    """Apply the same control-history rule to live and replay evidence."""
    if "*" in excluded_dates:
        return "control_history_unavailable"
    if day in excluded_dates:
        return "controlled_use"
    return None


def _matches_measured_day(window, actual, day, timezone):
    """Require unchanged energy measurements for every hour in the retained local day."""
    hours, _ = comparison_hours(day, timezone)
    measured = [actual.get(hour) for hour in hours]
    # Drop a corrected day while its replacement score is computed off the live path.
    return (
        window["hours"] == len(hours)
        and all(value is not None for value in measured)
        and digest(measured) == window["actual_version"]
    )


def _matching_replays(replays, live_days, evidence):
    """Yield historical days with current measurements and matching local-hour coverage."""
    from .device_history import REPLAY_HISTORY_DAYS

    for window in replays:
        day_text = window["day"]
        day = date.fromisoformat(day_text)
        if not 0 < (evidence.today - day).days <= REPLAY_HISTORY_DAYS or day_text in live_days:
            continue
        if _control_exclusion(day_text, evidence.excluded_dates):
            continue
        if set(window["mae_kwh"]) != evidence.model_names:
            continue
        if _matches_measured_day(window, evidence.measurements, day, evidence.timezone):
            yield window


def _apply_device_replay(result, windows, replays, evidence):
    """Rank device models from the live cohort and admissible historical days.

    Record replay season counts while giving a completed live day precedence.
    """
    from .device_history import REPLAY_SEASONS, replay_season

    live_days = {window["day"] for window in windows}
    windows.extend(_matching_replays(replays, live_days, evidence))
    windows.sort(key=lambda window: window["day"], reverse=True)
    seasons = dict.fromkeys(REPLAY_SEASONS, 0)
    for window in windows:
        if window["source"] == "historical_replay":
            seasons[replay_season(date.fromisoformat(window["day"]))] += 1
    result.update(completed_windows=len(windows), windows=windows, historical_seasons=seasons)
    if windows and len(evidence.model_names) > 1:
        result.update(
            selected=_best_device_model(evidence.model_names, windows), status="accuracy_validated"
        )


def _base_selection(forecasts, timezone, *, device_selection, archive_available):
    """Describe available evidence without exposing household thresholds on device selections."""
    result = {
        "policy": DEVICE_ACCURACY_POLICY if device_selection else DAILY_ACCURACY_POLICY,
        "selected": "baseline",
        "status": "collecting_forward_accuracy"
        if len(forecasts) > 1
        else "training_history_required",
        "completed_windows": 0,
    }
    if not archive_available or not device_selection:
        result.update(
            required_windows=MIN_ACCURACY_DAYS,
            required_relative_benefit_percent=MIN_RELATIVE_ACCURACY_GAIN * 100,
            required_absolute_benefit_kwh=MIN_ABSOLUTE_ACCURACY_GAIN_KWH,
        )
    return {**result, "windows": [], "timezone": timezone}


def _apply_household_scores(result, windows, forecasts):
    """Apply the per-day improvement threshold before comparing eligible models."""
    result.update(completed_windows=len(windows), windows=windows)
    if len(windows) != MIN_ACCURACY_DAYS or len(forecasts) < 2:
        return
    eligible = [
        name
        for name in forecasts
        if name != "baseline"
        and all(
            improves(window["mae_kwh"][name], window["mae_kwh"]["baseline"]) for window in windows
        )
    ]
    if eligible:
        result.update(
            selected=min(
                eligible, key=lambda name: fsum(window["mae_kwh"][name] for window in windows)
            ),
            status="accuracy_validated",
        )
    else:
        result["status"] = "no_consistent_accuracy_benefit"


def choose_daily(documents, comparison: DailyComparison):
    """Rank device models from matched replay and live days, or apply the household gate.

    Forecasts map model roles to original forecast documents. Baseline is always
    required. Refresh tomorrow's pending capture until midnight. Freeze it on
    the next observation, including after restart, without reconstructing a
    missed midnight. All models use the same days and measurements. Excluded
    local dates represent controlled use and cannot prove spontaneous behavior.
    Archive corruption keeps the baseline and remains untouched for diagnosis.
    """
    forecasts, timezone, now = comparison.forecasts, comparison.timezone, comparison.now
    device_selection = comparison.replays is not None
    result = _base_selection(
        forecasts,
        timezone,
        device_selection=device_selection,
        archive_available=documents is not None,
    )
    if documents is None:
        return {**result, "status": "forward_archive_required"}

    family = digest([DAILY_ACCURACY_POLICY, comparison.identity, timezone, sorted(forecasts)])
    archive = DailyCaptureArchive(documents, family, timezone)
    today = now.astimezone(ZoneInfo(timezone)).date()
    evidence = _ComparisonDay(
        today, timezone, comparison.actual, forecasts.keys(), comparison.excluded_dates
    )
    try:
        if pending_until := archive.update_pending(forecasts, now, today):
            result["pending_until"] = pending_until
        windows = _live_windows(
            archive.retained(today, now, all_days=device_selection),
            evidence,
            result,
            device_selection=device_selection,
        )
        if device_selection:
            _apply_device_replay(result, windows, comparison.replays, evidence)
        else:
            _apply_household_scores(result, windows, forecasts)
    except (OSError, ValueError, TypeError, KeyError):
        return {**result, "selected": "baseline", "status": "comparison_evidence_unreadable"}
    return result
