"""Compare exact archived forecasts with independently retained completed-hour measurements."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import fsum
from typing import TYPE_CHECKING

from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.forecast_quality.calculation.battery_timing import (
    ENERGY_TOLERANCE_KWH,
    aligned_hours,
)
from open_energy_planner.forecast_quality.calculation.metrics import ForecastComparison, series
from open_energy_planner.forecast_quality.radiation import original_radiation, radiation_view

from ..solar.curtailment import load_feedback
from ..solar.learning import ac_comparison_issue, unrestricted_interval
from ..solar.wire import parse_source

if TYPE_CHECKING:
    from ..storage.adapters.documents import SqlDocuments
    from .history import HistoryArchive

MAX_VIEW_HOURS = 168


@dataclass(frozen=True)
class ForecastEvidenceArchives:
    """Bind the independent archive readers shared by both frozen forecast views."""

    measurements: HistoryArchive
    demand: SqlDocuments
    solar: SqlDocuments
    weather: SqlDocuments | None = None


@dataclass(frozen=True)
class _ComparisonRead:
    """One view's frozen meter bindings, effective window and display names."""

    plan: dict
    archive: HistoryArchive
    sources: list
    window: tuple[datetime, datetime]
    now: datetime
    names: dict | None

    def measured(self, terms):
        """Read the selected terms within these original evidence bounds."""
        return measured(self.archive, self.sources, terms, self.window)


@dataclass(frozen=True)
class _SolarEvidenceSources:
    """The retained and live evidence owners available for the solar view."""

    documents: SqlDocuments
    weather_documents: SqlDocuments | None
    feedback_by_source: dict
    unavailable_sensors: set


@dataclass
class _SolarForecastView:
    """One retained forecast's configuration and lazily shared source caches."""

    forecast: dict
    configuration: dict
    source_models: dict
    inverters: dict
    meter_readings: dict = field(default_factory=dict)
    retained_candidates: tuple | None = None

    def hourly_issues(self, source, siblings, evidence_sources, read):
        """Keep hours with clipping or unproven unrestricted production out of accuracy scores."""
        inverter = self.inverters[source["inverter_id"]]
        feedback = _solar_feedback_for(source, evidence_sources, read.now)
        start, end = read.window
        boundary = source.get("measurement_boundary", "ac")
        actual, _ = self.meter_readings[source["entity_id"]]
        source_definition = parse_source(source) if source.get("curtailment_entity_id") else None
        hourly_issues = {}
        hour = start
        while hour < end:
            if actual.get(hour) is not None:
                clipping_issue = ac_comparison_issue(
                    boundary,
                    inverter["ac_limit_w"],
                    tuple(
                        self.meter_readings[other["entity_id"]][0].get(hour)
                        if other.get("measurement_boundary", "ac") == "ac"
                        else None
                        for other in siblings
                    ),
                )
                if clipping_issue:
                    hourly_issues[hour] = clipping_issue
            if source_definition and not unrestricted_interval(
                source_definition, hour, hour + timedelta(hours=1), feedback
            ):
                hourly_issues[hour] = (
                    "Curtailment feedback does not establish unrestricted production for this hour"
                )
            hour += timedelta(hours=1)
        return hourly_issues


def _read_candidate_records(documents, original_version, *, with_source_models):
    """Read a candidate set once and require each archived version to match its reference."""
    path = "quality-candidates-" + original_version + ".json"
    try:
        references = documents.read(path)["forecasts"]
    except FileNotFoundError:
        return ()
    records = []
    for reference in references:
        candidate_version = reference if isinstance(reference, str) else reference["version"]
        candidate = documents.read("forecast-" + candidate_version + ".json")["forecast"]
        if candidate["version"] != candidate_version:
            raise ValueError("Forecast quality candidate reference mismatch")
        models = {}
        if with_source_models:
            try:
                models = documents.read("quality-source-models-" + candidate_version + ".json")
            except FileNotFoundError:
                pass
            if not isinstance(models, dict):
                raise ValueError("Invalid forecast quality candidate source models")
        records.append((candidate, models))
    return tuple(records)


def _available_solar_candidates(documents, original_version):
    """Keep the original solar issue available if its shared candidates cannot be read."""
    try:
        return _read_candidate_records(documents, original_version, with_source_models=True)
    except (OSError, KeyError, TypeError, ValueError):
        return ()


def _candidate_steps(candidate, original, identity, field):
    """Use only forecasts from the frozen issue and configuration for this source."""
    if (
        candidate["configuration_version"] != original["configuration_version"]
        or candidate["issued_at"] != original["issued_at"]
        or candidate["model"] == original["model"]
    ):
        return ()
    if not field:
        return candidate["steps"]
    return [
        {"start": item["start"], "duration_h": item["duration_h"], "kwh": item[field]}
        for item in candidate["energies"]
        if item["source_id"] == identity
    ]


def alternatives(
    documents, original, comparison: ForecastComparison, *, field=None, retained_candidates=None
):
    """Project same-issue retained candidates on one source's original measurement boundary."""
    if retained_candidates is None:
        retained_candidates = _read_candidate_records(
            documents, original["version"], with_source_models=bool(field)
        )
    identity = comparison.identity
    result = []
    for candidate, models in retained_candidates:
        if models:
            candidate = {**candidate, "model": models.get(identity, candidate["model"])}
        steps = _candidate_steps(candidate, original, identity, field)
        if not steps:
            continue
        result.append(series(candidate, steps, comparison))
    return result


def _available_alternatives(*args, **kwargs):
    """Leave the primary comparison available when its candidates cannot be read."""
    try:
        return alternatives(*args, **kwargs)
    except (OSError, KeyError, TypeError, ValueError):
        return []


def measured(archive, sources, terms, window):
    """Require every frozen source identity and signed channel. Missing channels never become zero."""
    actual, receipt, _adjusted = _measured_balance(archive, sources, terms, window)
    return actual, receipt


def _measured_balance(archive, sources, terms, window, *, align_charge=False):
    """Build a complete signed balance and optionally align corroborated late charge jumps."""
    start, end = window
    hour = timedelta(hours=1)
    read_start, read_end = (start - hour, end + hour) if align_charge else window
    by_entity = {row["entity_id"]: row for row in sources}
    if not terms or any(term["entity_id"] not in by_entity for term in terms):
        return {}, None, frozenset()
    channels, receipts, charge_timing = _balance_channels(
        archive,
        by_entity,
        terms,
        (read_start, read_end),
        receipt_before=end if align_charge else None,
    )
    complete = set.intersection(*(set(values) for _sign, values in channels))
    raw = {
        instant: fsum(sign * values[instant] for sign, values in channels) for instant in complete
    }
    adjusted = aligned_hours(raw, charge_timing)
    result = {
        instant: max(0, adjusted.get(instant, value))
        for instant, value in raw.items()
        if start <= instant < end and adjusted.get(instant, value) >= -ENERGY_TOLERANCE_KWH
    }
    return result, max(receipts) if receipts else None, frozenset(adjusted)


def _balance_channels(archive, by_entity, terms, window, *, receipt_before):
    """Read each signed source once and include optional timing only for subtractive meters."""
    channels, receipts, charge_timing = [], [], []
    for term in terms:
        source = by_entity[term["entity_id"]]
        sign = term["sign"]
        if receipt_before is None:
            values, receipt = archive.read(source, *window)
        elif sign == -1:
            values, receipt, shifts = archive.read_with_charge_timing(
                source, *window, receipt_before=receipt_before
            )
            charge_timing.append(shifts)
        else:
            values, receipt = archive.read(source, *window, receipt_before=receipt_before)
        channels.append((sign, values))
        if receipt:
            receipts.append(receipt)
    return channels, receipts, charge_timing


def _append_device_evidence(rows, version, demand_documents, read):
    """Append original device comparisons to rows in archived component order.

    A missing component reference adds no rows. Malformed or missing retained
    component documents propagate to the household evidence handler. Controlled
    devices retain their display series but are excluded from accuracy scoring.
    """
    plan = read.plan
    component_path = "quality-components-" + version + ".json"
    if not demand_documents.exists(component_path):
        return
    reference = demand_documents.read(component_path)
    components = (
        reference["components"]
        if "components" in reference
        else demand_documents.read("consumer-forecast-" + reference["version"] + ".json")[
            "components"
        ]
    )
    for device in components["devices"]:
        entity = device["entity_id"]
        actual, receipt = read.measured([{"entity_id": entity, "sign": 1}])
        controlled = entity in plan.get("forecast_quality_controlled", [])
        issue = (
            "Controlled operation changes consumption timing. This comparison does not score model accuracy"
            if controlled
            else None
        )
        comparison = ForecastComparison(
            entity,
            (read.names or {}).get(
                entity, plan.get("forecast_quality_names", {}).get(entity, entity)
            ),
            actual,
            read.window,
            read.now,
            receipt=receipt,
            issue=issue,
        )
        row = series(device["forecast"], device["forecast"]["steps"], comparison)
        row.update(
            scope="devices",
            weather_sensitive=device["weather_sensitive"],
            weather_features_used=device["weather_features_used"],
            composition_selected=reference["selected"],
            controlled=controlled,
        )
        rows.append(row)


def _household_measurements(configuration, excluded_devices):
    """Build fresh signed meter terms for household or residual consumption.

    When the original forecast excluded devices, subtract the configured
    exclusion meters and use the residual household label.
    """
    terms = [{"entity_id": row["entity_id"], "sign": row["sign"]} for row in configuration["terms"]]
    if not excluded_devices:
        return terms, "Household consumption"
    terms.extend({"entity_id": row["entity_id"], "sign": -1} for row in configuration["exclusions"])
    return terms, "Residual household consumption"


def _read_original_household_forecast(entry, version, documents):
    """Resolve the exact household forecast and measurement terms captured together."""
    prefix = "consumer-forecast-" if entry["model"] == "consumer-composite-v1" else "forecast-"
    forecast = documents.read(prefix + version + ".json")["forecast"]
    if forecast["version"] != version:
        raise ValueError("Original demand forecast reference mismatch")
    configuration = documents.read("configuration-" + entry["configuration_version"] + ".json")
    terms, title = _household_measurements(configuration, forecast.get("excluded_devices"))
    return forecast, terms, title


def _append_demand_evidence(result, entries, demand_documents, read):
    """Resolve retained household and device comparisons in original source order."""
    plan = read.plan
    for entry in entries:
        version = entry["forecast_version"]
        try:
            forecast, terms, title = _read_original_household_forecast(
                entry, version, demand_documents
            )
            actual, receipt, adjusted = _measured_balance(
                read.archive, read.sources, terms, read.window, align_charge=True
            )
            controlled = bool(plan.get("forecast_quality_controlled"))
            issue = (
                "Controlled EV/appliance schedules alter household timing. This comparison does not score model accuracy"
                if controlled
                else None
            )
            comparison = ForecastComparison(
                "household",
                title,
                actual,
                read.window,
                read.now,
                receipt=receipt,
                issue=issue,
                charge_timing_adjusted=adjusted,
            )
            household = series(forecast, forecast["steps"], comparison)
            household["scope"] = "household"
            household["alternatives"] = _available_alternatives(
                demand_documents, forecast, comparison
            )
            result["series"].append(household)
            _append_device_evidence(result["series"], version, demand_documents, read)
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            result["issues"].append("Original household or component forecast evidence unavailable")


def _solar_feedback_for(source, evidence_sources, now):
    """Prefer current feedback and use the archive only for bindings without a live result."""
    sensor = source.get("curtailment_entity_id")
    if not sensor or sensor in evidence_sources.unavailable_sensors:
        return None
    key = source["source_id"], source["entity_id"], sensor
    if key in evidence_sources.feedback_by_source:
        return evidence_sources.feedback_by_source[key]
    try:
        return load_feedback(evidence_sources.documents, sensor, now)
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _read_inverter_meters(source, forecast_view, read):
    """Populate missing inverter sibling meter receipts for the same forecast and window."""
    siblings = [
        other
        for other in forecast_view.configuration["sources"]
        if other["inverter_id"] == source["inverter_id"]
    ]
    for other in siblings:
        entity = other["entity_id"]
        if entity not in forecast_view.meter_readings:
            forecast_view.meter_readings[entity] = read.measured([{"entity_id": entity, "sign": 1}])
    return siblings


def _original_radiation_view(weather_documents, forecast, read):
    """Project irradiance from the forecast's original weather evidence.

    Unavailable or invalid retained evidence yields an empty view with an
    owned reason.
    """
    start, end = read.window
    try:
        radiation = original_radiation(weather_documents, forecast, start, end)
        radiation_issue = None
    except (OSError, KeyError, TypeError, ValueError):
        radiation, radiation_issue = {}, "Original irradiance forecast unavailable"
    return radiation_view(radiation, {}, read.window, read.now, issue=radiation_issue)


def _solar_source_title(source, read, source_index):
    """Resolve current names, literal archived labels and marked indexed fallbacks."""
    current = (read.names or {}).get(source["entity_id"])
    if current is not None:
        return current, False
    identity = source["source_id"]
    archived = read.plan.get("comparison_names", {}).get(identity)
    if archived is not None:
        return archived, False
    if identity in read.plan.get("comparison_generated_names", ()):
        return f"Solar {source_index + 1}", True
    return identity, False


def _solar_source_evidence(source, read, evidence_sources, forecast_view, source_index):
    """Build an original comparison for one configured solar source.

    Use forecast energy at the source's AC or DC meter boundary, populate the
    shared inverter meter cache and flag ineligible hours. Attach alternatives
    and original irradiance. The caller handles invalid retained source evidence.
    """
    forecast = forecast_view.forecast
    identity = source["source_id"]
    boundary = source.get("measurement_boundary", "ac")
    field = "ac_kwh" if boundary == "ac" else "dc_kwh"
    steps = [
        {"start": row["start"], "duration_h": row["duration_h"], "kwh": row[field]}
        for row in forecast["energies"]
        if row["source_id"] == identity
    ]
    siblings = _read_inverter_meters(source, forecast_view, read)
    actual, receipt = forecast_view.meter_readings[source["entity_id"]]
    hourly_issues = forecast_view.hourly_issues(source, siblings, evidence_sources, read)
    title, generated_title = _solar_source_title(source, read, source_index)
    comparison = ForecastComparison(
        identity,
        title,
        actual,
        read.window,
        read.now,
        receipt=receipt,
        hourly_issues=hourly_issues,
    )
    original = {
        **forecast,
        "model": forecast_view.source_models.get(identity, forecast["model"]),
    }
    row = series(original, steps, comparison)
    row["measurement_boundary"] = boundary.upper()
    if generated_title:
        row["generated_name"] = True
    row["alternatives"] = _available_alternatives(
        evidence_sources.documents,
        original,
        comparison,
        field=field,
        retained_candidates=forecast_view.retained_candidates,
    )
    row["scope"] = "solar"
    row["weather_location"] = forecast.get("location")
    row["radiation"] = _original_radiation_view(evidence_sources.weather_documents, forecast, read)
    return row


def _read_solar_forecast_view(documents, entry):
    """Resolve the accepted forecast, configuration and source model labels once."""
    version = entry["forecast_version"]
    forecast = documents.read("forecast-" + version + ".json")["forecast"]
    if forecast["version"] != version:
        raise ValueError("Original solar forecast reference mismatch")
    configuration = documents.read("configuration-" + entry["configuration_version"] + ".json")
    models_path = "quality-source-models-" + version + ".json"
    source_models = documents.read(models_path) if documents.exists(models_path) else {}
    inverters = {row["inverter_id"]: row for row in configuration["inverters"]}
    return _SolarForecastView(forecast, configuration, source_models, inverters)


def _append_solar_evidence(result, entries, read, evidence_sources):
    """Read original solar series, comparable meter hours and their irradiance evidence."""
    documents = evidence_sources.documents
    for entry in entries:
        try:
            view = _read_solar_forecast_view(documents, entry)
            for source_index, source in enumerate(view.configuration["sources"]):
                if source["source_id"] not in entry["source_ids"]:
                    continue
                if view.retained_candidates is None:
                    view.retained_candidates = _available_solar_candidates(
                        documents, view.forecast["version"]
                    )
                result["series"].append(
                    _solar_source_evidence(source, read, evidence_sources, view, source_index)
                )
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            result["issues"].append("Original solar forecast evidence unavailable")


def _evidence_window(intervals, window):
    """Use the frozen day bounds or align a retained plan to its bounded UTC hours."""
    if window is not None:
        return window
    start = (
        datetime.fromisoformat(intervals[0]["start"])
        .astimezone(UTC)
        .replace(minute=0, second=0, microsecond=0)
    )
    last = intervals[-1]
    finish = datetime.fromisoformat(last["start"]) + timedelta(hours=last["duration_h"])
    end = min(
        finish.replace(minute=0, second=0, microsecond=0),
        start + timedelta(hours=MAX_VIEW_HOURS),
    )
    return start, end


def _unavailable_feedback_sensors(feedback_by_source, now):
    """Reject feedback that lacks its captured sensor identity or is newer than the evaluation."""
    return {
        binding[2]
        for binding, history in feedback_by_source.items()
        if history is None or history.entity_id != binding[2] or history.checked_until > now
    }


def evidence(
    plan,
    archives: ForecastEvidenceArchives,
    now,
    *,
    window=None,
    names=None,
    solar_feedback=None,
):
    """Resolve frozen forecasts and HA evidence without rerunning models or inferring historic knowledge.

    Args:
        plan: Original plan or frozen daily context with retained source bindings.
        archives: Independent completed-hour meter, demand, solar and optional
            weather archives used by plan and daily comparisons.
        now: Aware evaluation time, reduced by the Recorder completion delay.
        window: Optional aware UTC (start, end) datetimes replacing interval-derived
            bounds and MAX_VIEW_HOURS. Callers must bound this window. Whole UTC
            hours align with measurements. Fractional-hour day edges lack actuals.
        names: Current Energy names keyed by the archived meter identity. Only
            labels change. Removed sources retain their captured name.
        solar_feedback: Immutable runtime snapshots keyed by source, production
            meter and feedback sensor. An active unavailable snapshot stays closed.

    Returns:
        Series, issues and evidence version. Daily contexts need no problem intervals
        and return None for their absent plan_id and generated_at.
    """
    feedback_by_source = solar_feedback or {}
    unavailable_sensors = _unavailable_feedback_sensors(feedback_by_source, now)
    result = {
        "plan_id": plan.get("plan_id"),
        "generated_at": plan.get("generated_at"),
        "as_of": now.isoformat(),
        "series": [],
        "issues": [],
    }
    snapshot = plan.get("input_snapshot", {})
    intervals = snapshot.get("problem", {}).get("intervals", [])
    sources = plan.get("forecast_quality_sources")
    if (not intervals and window is None) or sources is None:
        return {
            **result,
            "issues": ["This original plan predates retained forecast-quality source bindings"],
        }
    read = _ComparisonRead(
        plan, archives.measurements, sources, _evidence_window(intervals, window), now, names
    )
    _append_demand_evidence(result, snapshot.get("demand_evidence", []), archives.demand, read)
    solar = _SolarEvidenceSources(
        archives.solar, archives.weather, feedback_by_source, unavailable_sensors
    )
    _append_solar_evidence(result, snapshot.get("solar_evidence", []), read, solar)
    result["evidence_version"] = digest(result["series"])
    return result
