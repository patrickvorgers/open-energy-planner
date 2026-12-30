"""Select solar forecasts using frozen matched daily accuracy, independently of prices."""

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from math import fsum
from zoneinfo import ZoneInfo

from open_energy_planner.core.calendar import day_window
from open_energy_planner.core.units import SECONDS_PER_HOUR
from open_energy_planner.forecast_quality.calculation.metrics import integral
from open_energy_planner.forecast_selection.calculation.accuracy import (
    MAX_ACCURACY_LOOKBACK_DAYS,
    MIN_ACCURACY_DAYS,
    comparison_hours,
    mean_absolute_error,
)
from open_energy_planner.history.model import EnergyHistory
from open_energy_planner.prices.model import aware
from open_energy_planner.solar.backtest import (
    BacktestStatus,
    HistoricalForecastAssessment,
    evidence_family,
    scheduled_runs,
)
from open_energy_planner.solar.boosting import SolarBoostedModel
from open_energy_planner.solar.calculation.model import (
    MAX_SOLAR_ENERGY_KWH,
    ForecastSource,
    SolarEnergy,
    SolarForecast,
    horizon,
    identity,
    number,
    version,
)
from open_energy_planner.solar.curtailment import CurtailmentHistory
from open_energy_planner.solar.learning import (
    Calibration,
    ac_comparison_issue,
    learning_interval,
    production_hours,
    unrestricted_interval,
)
from open_energy_planner.solar.model_policy import MIN_ABSOLUTE_GAIN_KWH, MIN_RELATIVE_GAIN
from open_energy_planner.solar.wire import document
from open_energy_planner.storage.document_reference import solar_day_references
from open_energy_planner.weather.run import FORECAST_WEATHER_POLICY

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
SOURCE_POLICY = "matched-local-day-mae-ac-clipping-v3"
DAILY_TOTAL_COMPARISON_DAYS = 7
MIN_UNDERESTIMATED_DAYS = 5
MIN_UNDERESTIMATION_SHARE = 0.15


def _provider_energy(steps, ends, start, end):
    """Integrate native HA energy only where the target is fully covered.

    Provider intake guarantees that intervals are ordered and do not overlap.
    """
    cursor, total = start, 0.0
    for index in range(bisect_right(ends, start), len(steps)):
        step = steps[index]
        if step.start >= end:
            break
        left, right = max(start, step.start), min(end, ends[index])
        if left != cursor:
            return None
        total += step.kwh * (right - left).total_seconds() / (SECONDS_PER_HOUR * step.duration_h)
        cursor = right
    return total if cursor == end else None


def _project_ha_source(source, inverter, providers, targets):
    """Project every complete target up to the earliest provider end."""
    indexed_providers = tuple(
        (
            provider.steps,
            tuple(step.start + timedelta(hours=step.duration_h) for step in provider.steps),
        )
        for provider in providers
    )
    common_end = min(ends[-1] for _steps, ends in indexed_providers)
    energies = []
    for start, duration_h in targets:
        end = start + timedelta(hours=duration_h)
        if end > common_end:
            break
        amounts = [_provider_energy(steps, ends, start, end) for steps, ends in indexed_providers]
        if any(amount is None for amount in amounts):
            return (), "Home Assistant forecast coverage is incomplete"
        ac_kwh = fsum(amounts)
        if ac_kwh > inverter.ac_limit_w / 1000 * duration_h:
            return (), "HA forecast exceeds the configured inverter rating"
        energies.append(
            SolarEnergy(source.source_id, start, duration_h, ac_kwh / inverter.efficiency, ac_kwh)
        )
    if not energies:
        return (), "Home Assistant forecast coverage is incomplete"
    return tuple(energies), None


def ha_energies(configuration, baseline, predictions, now):
    """Project independent pure-PV AC candidates without spending a shared converter budget.

    Dividing metered AC by declared efficiency gives a standalone-equivalent DC
    input. This does not recover clipped panel DC or hybrid battery routes.
    Shared AC limits apply after model selection. Missing coverage remains absent.
    """
    result, issues = {}, {}
    inverters = {row.inverter_id: row for row in configuration.inverters}
    for source in configuration.sources:
        providers = predictions.get(source.entity_id, ())
        source_id = source.source_id
        if not providers:
            issues[source_id] = "Waiting for a supported Home Assistant solar forecast"
            continue
        if not all(provider.fresh(now) for provider in providers):
            issues[source_id] = (
                "Waiting for an observed successful Home Assistant solar forecast refresh"
            )
            continue
        if source.measurement_boundary != "ac":
            issues[source_id] = "HA production forecasts need an AC production meter"
            continue
        targets = (
            ((row.start, row.duration_h) for row in baseline.energies if row.source_id == source_id)
            if baseline
            else horizon(now)
        )
        energies, issue = _project_ha_source(
            source, inverters[source.inverter_id], providers, targets
        )
        if issue:
            issues[source_id] = issue
        else:
            result[source_id] = energies
    return result, issues


def family(configuration, source, location, *, learned_policy=None):
    """Scope accuracy to metering, geometry and location, independently of prices and strategy."""
    inverter = next(row for row in configuration.inverters if row.inverter_id == source.inverter_id)
    source_definition = asdict(source)
    source_definition.pop("forecast_source")
    source_definition.pop("manual_panel_settings")
    for field in ("unrestricted_history_start", "unrestricted_history_end"):
        source_definition.pop(field)
    if source_definition["learning_start"] is None:
        source_definition.pop("learning_start")

    for group in (source_definition, *source_definition["ha_imports"]):
        for panel in group["panels"]:
            panel.pop("name")
    return version(
        {
            "policy": SOURCE_POLICY,
            "source": source_definition,
            "inverter": inverter.record(),
            "location": asdict(location),
            "weather_policy": FORECAST_WEATHER_POLICY,
            **({"learned_policy": learned_policy} if learned_policy else {}),
        }
    )


@dataclass(frozen=True)
class _ComparisonDay:
    """Keep the original local day and its exact UTC hour window."""

    day: object
    timezone: str
    hours: tuple


@dataclass(frozen=True)
class _SourceMeasurements:
    """Carry one physical source and the shared inverter evidence needed for comparison."""

    source: object
    inverter: object
    siblings: tuple
    meter_hours: dict
    control: object


@dataclass(frozen=True)
class _ComparisonWindow:
    """Define the immutable archive prefix and completed-day review window."""

    prefix: str
    tomorrow: object
    timezone: str
    now: datetime


@dataclass(frozen=True)
class _ForecastEvidence:
    """Keep the offered models, provider revisions and optional capture failure together."""

    models: dict
    provider_revisions: list
    issue: str | None


def _read_comparison(documents, path, source_id, window):
    """Validate retained optional evidence before it can select a source or affect baseline availability."""
    if not documents.exists(path):
        return None
    record = documents.read(path)
    _validate_comparison_header(record, source_id, window)
    _validate_comparison_values(record, len(window.hours))
    return record


def _known_comparison_models(models):
    """Require the physical baseline and only supported comparable forecast families."""
    return (
        isinstance(models, dict)
        and ForecastSource.PVWATTS in models
        and set(models)
        <= {ForecastSource.PVWATTS, ForecastSource.ML, ForecastSource.HOME_ASSISTANT}
    )


def _validate_comparison_header(record, source_id, window):
    """Require the same source, local day, and original capture boundary."""
    if (
        not isinstance(record, dict)
        or record["source_id"] != source_id
        or record["day"] != window.day.isoformat()
        or record["timezone"] != window.timezone
        or record["hours"] != [instant.isoformat() for instant in window.hours]
        or not _known_comparison_models(record["models"])
    ):
        raise ValueError("Invalid retained solar comparison")
    start, _end = day_window(window.day.isoformat(), window.timezone)
    if aware(datetime.fromisoformat(record["captured_at"])) > start:
        raise ValueError("Solar comparison was captured after its day began")


def _validate_comparison_values(record, hours):
    """Check each model's exact coverage and the retained provider revisions."""
    for values in record["models"].values():
        if not isinstance(values, list) or len(values) != hours:
            raise ValueError("Invalid retained solar comparison coverage")
        for value in values:
            number(value, 0, MAX_SOLAR_ENERGY_KWH)
    revisions = record.get("ha_configuration_versions", [])
    if not isinstance(revisions, list):
        raise TypeError("Invalid retained solar provider revisions")
    for revision in revisions:
        identity(revision)


def _production_control_issue(source, hours, control):
    """Identify excluded learning dates separately from unavailable unrestricted production."""
    if not all(learning_interval(source, instant, instant + HOUR) for instant in hours):
        return "outside_learning_period"
    if not all(
        unrestricted_interval(source, instant, instant + HOUR, control) for instant in hours
    ):
        return "restricted_or_unverified_production"
    return None


def _captured_forecast_issue(record, models, provider_revisions):
    """Explain why one immutable day cannot represent the current forecast family."""
    if record is None:
        return "missing_capture"
    if not set(models) <= set(record["models"]):
        return "missing_models"
    if (
        ForecastSource.HOME_ASSISTANT in models
        and record.get("ha_configuration_versions", []) != provider_revisions
    ):
        return "ha_configuration_changed"
    return None


def _shared_inverter_issue(hours, measurements):
    """Screen common AC hours for loss of production or incomplete sibling evidence."""
    sibling_hours = [
        measurements.meter_hours.get(other.entity_id, {})
        if other.measurement_boundary == "ac"
        else {}
        for other in measurements.siblings
    ]
    return any(
        ac_comparison_issue(
            measurements.source.measurement_boundary,
            measurements.inverter.ac_limit_w,
            tuple(readings.get(instant) for readings in sibling_hours),
        )
        for instant in hours
    )


def _hourly_comparison_scores(cohorts, models):
    """Rank each model on the same latest three measured days."""
    hourly_cohorts = cohorts[:MIN_ACCURACY_DAYS]
    if len(hourly_cohorts) < MIN_ACCURACY_DAYS:
        return {}
    actual = [observed for _record, values in hourly_cohorts for observed in values]
    return {
        model: mean_absolute_error(
            [
                predicted
                for record, _values in hourly_cohorts
                for predicted in record["models"][model]
            ],
            actual,
        )
        for model in models
    }


def _score_comparisons(documents, window, measurements, forecasts):
    """Return matched days, hourly kWh errors, exclusions and any evidence issue.

    Skip days with incomplete or ineligible readings. Unreadable evidence
    stops the scan and suppresses scoring if the hourly cohort is incomplete.
    """
    issue = forecasts.issue
    cohorts, exclusions = [], []
    for day in _completed_comparison_days(window):
        if issue:
            break
        try:
            path = window.prefix + day.day.isoformat() + ".json"
            record = _read_comparison(documents, path, measurements.source.source_id, day)
        except (OSError, ValueError, TypeError, KeyError):
            exclusions.append({"day": day.day.isoformat(), "reason": "unreadable_capture"})
            cohorts, issue = _before_unreadable_capture(cohorts)
            break
        values, reason = _assess_comparison_day(record, day.hours, measurements, forecasts)
        if reason is not None:
            exclusions.append({"day": day.day.isoformat(), "reason": reason})
            continue
        cohorts.append((record, values))
        if len(cohorts) == DAILY_TOTAL_COMPARISON_DAYS:
            break
    scores = _hourly_comparison_scores(cohorts, forecasts.models) if issue is None else {}
    return cohorts, scores, exclusions, issue


def _completed_comparison_days(window):
    """Visit previously completed local days in the established newest-first order."""
    for day_index in range(1, MAX_ACCURACY_LOOKBACK_DAYS + 1):
        day = window.tomorrow - day_index * DAY
        hours, end = comparison_hours(day, window.timezone)
        if end <= window.now:
            yield _ComparisonDay(day, window.timezone, hours)


def _before_unreadable_capture(cohorts):
    """Keep an already complete hourly cohort or report that evidence is unavailable."""
    if len(cohorts) >= MIN_ACCURACY_DAYS:
        return cohorts, None
    return [], "Stored solar accuracy evidence is unreadable. Automatic comparison is unavailable"


def _assess_comparison_day(record, hours, measurements, forecasts):
    """Accept an original forecast only with complete, unrestricted meter evidence."""
    source = measurements.source
    reason = _captured_forecast_issue(record, forecasts.models, forecasts.provider_revisions)
    if reason is None:
        reason = _production_control_issue(source, hours, measurements.control)
    if reason is not None:
        return None, reason
    actual = measurements.meter_hours.get(source.entity_id, {})
    values = [actual.get(instant) for instant in hours]
    if any(value is None for value in values):
        return None, "missing_measurements"
    if _shared_inverter_issue(hours, measurements):
        return None, "inverter_limit_evidence"
    return values, None


def _daily_total_evidence(cohorts, models):
    """Summarize signed and absolute daily errors on identical completed days."""
    measured = [fsum(values) for _record, values in cohorts]
    errors = {}
    for model in models:
        daily = [
            fsum(record["models"][model]) - actual
            for (record, _values), actual in zip(cohorts, measured, strict=True)
        ]
        errors[model] = {
            "bias_kwh": fsum(daily),
            "absolute_error_kwh": fsum(abs(error) for error in daily),
            "materially_underestimated_days": sum(
                actual > 0 and error <= -actual * MIN_UNDERESTIMATION_SHARE
                for error, actual in zip(daily, measured, strict=True)
            ),
        }
    return fsum(measured), errors


def _persistent_ml_underestimate(cohorts, measured, errors):
    """Require repeated material underestimation and a better physical daily forecast."""
    ml = errors.get(ForecastSource.ML)
    if len(cohorts) < DAILY_TOTAL_COMPARISON_DAYS or measured <= 0 or ml is None:
        return False
    return (
        ml["materially_underestimated_days"] >= MIN_UNDERESTIMATED_DAYS
        and ml["bias_kwh"] <= -measured * MIN_UNDERESTIMATION_SHARE
        and errors[ForecastSource.PVWATTS]["absolute_error_kwh"] < ml["absolute_error_kwh"]
    )


def _daily_total_comparison(cohorts, models, *, automatic_ml):
    """Provide diagnostic evidence and apply the daily safeguard only to Automatic ML."""
    measured, errors = _daily_total_evidence(cohorts, models)
    return {
        "days": [record["day"] for record, _values in cohorts],
        "required_days": DAILY_TOTAL_COMPARISON_DAYS,
        "measured_kwh": measured,
        "models": errors,
        "ml_held": automatic_ml and _persistent_ml_underestimate(cohorts, measured, errors),
    }


def _source_models(source_id, baseline, candidate, ha):
    """Collect same-boundary forecast alternatives for one independently metered source."""
    models = {
        ForecastSource.PVWATTS: tuple(
            row for row in baseline.energies if row.source_id == source_id
        )
    }
    if candidate is not None:
        models[ForecastSource.ML] = tuple(
            row for row in candidate.energies if row.source_id == source_id
        )
    if source_id in ha:
        models[ForecastSource.HOME_ASSISTANT] = ha[source_id]
    return models


def _ml_gain_insufficient(scores):
    """Require both a measured cohort and material absolute and relative ML improvement."""
    return not scores or scores[ForecastSource.PVWATTS] - scores[ForecastSource.ML] < max(
        MIN_ABSOLUTE_GAIN_KWH, scores[ForecastSource.PVWATTS] * MIN_RELATIVE_GAIN
    )


def _non_ml_fallback(preference, scores):
    """Automatic may retain another measured source, while explicit ML falls back to PVWatts."""
    eligible_scores = {
        model: error for model, error in scores.items() if model != ForecastSource.ML
    }
    if preference == ForecastSource.AUTOMATIC and eligible_scores:
        return min(eligible_scores, key=eligible_scores.get)
    return ForecastSource.PVWATTS


def _apply_ml_gate(preference, chosen, scores, *, enforce_ml_policy):
    """Fall back from ML when matched hourly errors do not meet its improvement threshold."""
    if not enforce_ml_policy or not _allows_hourly_ml_gate(preference, chosen):
        return chosen, None
    if not _ml_gain_insufficient(scores):
        return chosen, None
    chosen = _non_ml_fallback(preference, scores)
    if chosen != ForecastSource.PVWATTS:
        return chosen, None
    if not scores:
        return chosen, "ML is collecting matched forecast accuracy. PVWatts remains active."
    return chosen, "ML has not improved forecast accuracy enough. PVWatts remains active."


def _allows_hourly_ml_gate(preference, chosen):
    """Keep the established automatic and explicit ML fallback scope."""
    return chosen in (ForecastSource.PVWATTS, ForecastSource.ML) and preference in (
        ForecastSource.AUTOMATIC,
        ForecastSource.ML,
    )


def _awaiting_curtailment_feedback(source, control, now):
    """Require linked control evidence through the start of the active hour."""
    return bool(source.curtailment_entity_id) and (
        control is None or control.checked_until < now.replace(minute=0, second=0, microsecond=0)
    )


@dataclass(frozen=True)
class _SourceRanking:
    """Bind the ranking to one source and the captured availability inputs."""

    source: object
    models: dict
    control: object
    now: datetime
    enforce_ml_policy: bool


def _select_model(ranking, scores):
    """Return an available model and its optional learning diagnostic.

    PVWatts is required as the fallback when the preferred model is unavailable.
    When the ML policy applies, a nonempty score set must include the matched
    PVWatts and ML errors. Stale curtailment feedback takes precedence over an
    ML diagnostic when PVWatts is selected.
    """
    preference = ranking.source.forecast_source
    chosen = preference
    if preference == ForecastSource.AUTOMATIC:
        chosen = min(scores, key=scores.get) if scores else ForecastSource.PVWATTS
    if chosen not in ranking.models:
        chosen = ForecastSource.PVWATTS
    chosen, learning_issue = _apply_ml_gate(
        preference, chosen, scores, enforce_ml_policy=ranking.enforce_ml_policy
    )
    if chosen == ForecastSource.PVWATTS and _awaiting_curtailment_feedback(
        ranking.source, ranking.control, ranking.now
    ):
        learning_issue = "Curtailment feedback is still being collected. Check the linked sensor and its Recorder history. Background checks continue while PVWatts remains available."
    return chosen, learning_issue


@dataclass(frozen=True)
class _NextDayCapture:
    """Map one captured local day to the source measurement boundary used by its forecast."""

    body: dict
    field: str
    hours: tuple


def _save_comparison_capture(documents, prefix, capture, models):
    """Freeze a local day only once, when all currently available models cover it."""
    for model, energies in models.items():
        steps = [
            {
                "start": row.start.isoformat(),
                "duration_h": row.duration_h,
                "kwh": getattr(row, capture.field),
            }
            for row in energies
        ]
        values = [integral(steps, instant, instant + HOUR) for instant in capture.hours]
        if all(value is not None for value in values):
            capture.body["models"][model] = values
    target = prefix + capture.body["day"] + ".json"
    evidence_issue = None
    try:
        if (
            set(capture.body["models"]) == set(models)
            and not documents.exists(target)
            and ForecastSource.PVWATTS in capture.body["models"]
        ):
            documents.write(target, capture.body, references=solar_day_references(capture.body))
    except OSError:
        evidence_issue = "Solar accuracy evidence could not be saved"
    return evidence_issue


@dataclass(frozen=True)
class _HistoricalScope:
    """Identify the physical source and forecast policy eligible for historical comparison."""

    configuration: object
    source: object
    location: object
    model_policy: str | None
    now: datetime


def _historical_scores(assessment, scope):
    """Compare eligible replay scores for exactly the current source and forecast schedule."""
    if not (
        isinstance(assessment, HistoricalForecastAssessment)
        and assessment.status == BacktestStatus.ELIGIBLE
        and assessment.created_at <= scope.now
        and assessment.run_initializations == scheduled_runs(scope.now)
        and assessment.source_family
        == evidence_family(scope.configuration, scope.source, scope.location, scope.model_policy)
        and assessment.model_policy == scope.model_policy
    ):
        return None
    return {
        ForecastSource.PVWATTS: fsum(score.baseline_mae_kwh for score in assessment.per_origin)
        / len(assessment.per_origin),
        ForecastSource.ML: fsum(score.service_mae_kwh for score in assessment.per_origin)
        / len(assessment.per_origin),
    }


def _capture_context(configuration, baseline, candidate, now):
    """Prepare the immutable next-day capture fields shared by all configured sources."""
    timezone = baseline.location.timezone
    tomorrow = now.astimezone(ZoneInfo(timezone)).date() + DAY
    future_hours, _end = comparison_hours(tomorrow, timezone)
    return (
        tomorrow,
        future_hours,
        {
            "captured_at": now.isoformat(),
            "day": tomorrow.isoformat(),
            "timezone": timezone,
            "hours": [instant.isoformat() for instant in future_hours],
            "configuration_version": configuration.version,
            "baseline_version": baseline.version,
            "ml_version": candidate.version if candidate else None,
        },
    )


def _choose_effective_source(ranking, scores, cohorts):
    """Apply the per-model policy and the safeguard for Automatic daily totals."""
    chosen, learning_issue = _select_model(ranking, scores)
    daily_totals = _daily_total_comparison(
        cohorts,
        ranking.models,
        automatic_ml=ranking.source.forecast_source == ForecastSource.AUTOMATIC
        and chosen == ForecastSource.ML,
    )
    if daily_totals["ml_held"]:
        chosen = ForecastSource.PVWATTS
        learning_issue = (
            "PVWatts is active because machine learning repeatedly underestimated daily production."
        )
    return chosen, learning_issue, daily_totals


def _admit_historical_scores(comparisons, ranking, assessment, scope):
    """Use matched historical replay only if no valid captured ranking is available."""
    _cohorts, scores, _exclusions, issue = comparisons
    if scores or issue is not None or ForecastSource.ML not in ranking.models:
        return scores, "captured_forecasts"
    historical = _historical_scores(assessment, scope)
    if historical is None:
        return scores, "captured_forecasts"
    return historical, "historical_forecast_backtest"


def _comparison_status(daily_totals, admission_basis, exclusions, history):
    """Expose the matched days required by the selected source of admission evidence."""
    comparison_days = daily_totals["days"][:MIN_ACCURACY_DAYS]
    return {
        "complete_days": len(comparison_days),
        "required_days": 0
        if admission_basis == "historical_forecast_backtest"
        else MIN_ACCURACY_DAYS,
        "admission_basis": admission_basis,
        "comparison_days": comparison_days,
        "hourly_comparison_required_days": MIN_ACCURACY_DAYS,
        "comparison_exclusions": exclusions,
        "daily_total_comparison": daily_totals,
        "history_version": version(document(history)) if history else None,
    }


def _requested_source_issue(preference, chosen):
    """Report an unavailable explicit choice without adding a warning in Automatic mode."""
    if preference != ForecastSource.AUTOMATIC and chosen != preference:
        return "Selected forecast unavailable. PVWatts is active"
    return None


@dataclass(frozen=True)
class SourceAlternatives:
    """Hold the available forecasts and fitted source set from the same captured worker."""

    baseline: SolarForecast
    candidate: SolarForecast | None
    calibrations: Sequence[Calibration | SolarBoostedModel]
    ha: Mapping[str, Sequence[SolarEnergy]]


@dataclass(frozen=True)
class SourceEvidence:
    """Bind the matching cutoff, meter evidence and provider revisions for source decisions."""

    histories: Mapping[str, EnergyHistory]
    now: datetime
    ha_references: Mapping[str, Sequence[str]] | None = None
    ha_configuration_versions: Mapping[str, Sequence[str]] | None = None
    ml_policies: Mapping[str, str] | None = None
    historical_assessments: Mapping[str, HistoricalForecastAssessment | None] | None = None
    feedback: Mapping[str, CurtailmentHistory] | None = None


def choose_sources(store, configuration, forecasts, evidence):
    """Freeze next-day forecasts before outcomes, then rank identical completed days by hourly MAE.

    At most one immutable capture per source/day is retained. Candidates cannot
    gain an advantage from a shorter horizon, missing hours or later revisions.
    All available candidates share three complete days for hourly accuracy and
    seven for the Automatic daily-total safeguard.
    Old raw Recorder data cannot reconstruct forecasts that were never captured.

    Args:
        store: Active solar archive. The single model worker owns these writes.
        configuration: Typed physical sources, geometry and converter limits.
        forecasts: Original physical, fitted and normalized HA alternatives.
        evidence: Aware capture/evaluation time, completed Recorder statistics and original
            source revisions. When HA participates, only matching revisions enter the common cohort.

    Returns:
        Selected source IDs mapped to concrete model/energy pairs and per-source
        status with mean absolute hourly kWh errors. Historical comparison read or
        validation failures set a comparison issue and disable Automatic ranking,
        preserving the baseline. Optional accuracy failures do not block manual
        selection. Physical eligibility and current availability remain mandatory.
        Damaged evidence is retained unchanged. Other invariant failures propagate.
    """
    baseline, candidate = forecasts.baseline, forecasts.candidate
    now = evidence.now
    meter_hours = {
        entity: production_hours(history, now) for entity, history in evidence.histories.items()
    }
    inverters = {inverter.inverter_id: inverter for inverter in configuration.inverters}
    fitted = {row.source_id for row in forecasts.calibrations}
    tomorrow, future_hours, capture_context = _capture_context(
        configuration, baseline, candidate, now
    )

    def captured_comparisons(source, models, policy, control):
        """Freeze this source's next day and compare only earlier eligible days."""
        source_id = source.source_id
        siblings = tuple(
            other for other in configuration.sources if other.inverter_id == source.inverter_id
        )
        field = "ac_kwh" if source.measurement_boundary == "ac" else "dc_kwh"
        identity = family(
            configuration,
            source,
            baseline.location,
            learned_policy=policy,
        )
        prefix = "source-day-" + identity + "-"
        provider_revisions = sorted(
            (evidence.ha_configuration_versions or {}).get(source.entity_id, [])
        )
        capture = _NextDayCapture(
            {
                **capture_context,
                "models": {},
                "source_id": source_id,
                "ha_versions": (evidence.ha_references or {}).get(source.entity_id, []),
                "ha_configuration_versions": provider_revisions,
            },
            field,
            future_hours,
        )
        issue = _save_comparison_capture(store.documents, prefix, capture, models)
        history = evidence.histories.get(source.entity_id)
        measurements = _SourceMeasurements(
            source, inverters[source.inverter_id], siblings, meter_hours, control
        )
        comparisons = _score_comparisons(
            store.documents,
            _ComparisonWindow(prefix, tomorrow, baseline.location.timezone, now),
            measurements,
            _ForecastEvidence(models, provider_revisions, issue),
        )
        return history, comparisons

    def select(source):
        """Choose one available model and publish the evidence for that decision."""
        source_id = source.source_id
        models = _source_models(
            source_id, baseline, candidate if source_id in fitted else None, forecasts.ha
        )
        policy = (evidence.ml_policies or {}).get(source_id)
        control = (evidence.feedback or {}).get(source.curtailment_entity_id)
        history, comparisons = captured_comparisons(source, models, policy, control)
        cohorts, _scores, exclusions, issue = comparisons
        ranking = _SourceRanking(
            source, models, control, now, source_id in (evidence.ml_policies or {})
        )
        scores, admission_basis = _admit_historical_scores(
            comparisons,
            ranking,
            (evidence.historical_assessments or {}).get(source_id),
            _HistoricalScope(configuration, source, baseline.location, policy, now),
        )
        preference = source.forecast_source
        chosen, learning_issue, daily_totals = _choose_effective_source(ranking, scores, cohorts)
        status = {
            "requested": preference,
            "active": chosen,
            "mae_kwh": scores,
            **_comparison_status(daily_totals, admission_basis, exclusions, history),
            "issue": issue or learning_issue or _requested_source_issue(preference, chosen),
            "policy": SOURCE_POLICY,
        }
        return (chosen, models[chosen]), status

    selected, statuses = {}, {}
    for source in configuration.sources:
        selected[source.source_id], statuses[source.source_id] = select(source)
    return selected, statuses
