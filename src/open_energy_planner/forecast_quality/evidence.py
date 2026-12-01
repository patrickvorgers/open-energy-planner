"""Compare exact archived forecasts with independently retained completed-hour measurements."""

from datetime import UTC, datetime, timedelta
from math import fsum

from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.forecast_quality.calculation.metrics import series
from open_energy_planner.forecast_quality.radiation import original_radiation, radiation_view

from ..solar.curtailment import load_feedback
from ..solar.learning import ac_comparison_issue, unrestricted_interval
from ..solar.wire import parse_source

ENERGY_TOLERANCE_KWH = 1e-7
MAX_VIEW_HOURS = 168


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
    documents,
    original,
    identity,
    title,
    actual,
    start,
    end,
    now,
    *,
    receipt=None,
    issue=None,
    field=None,
    maximum=None,
    hourly_issues=None,
    retained_candidates=None,
):
    """Project same-issue retained candidates on one source's original measurement boundary."""
    if retained_candidates is None:
        retained_candidates = _read_candidate_records(
            documents, original["version"], with_source_models=bool(field)
        )
    result = []
    for candidate, models in retained_candidates:
        if models:
            candidate = {**candidate, "model": models.get(identity, candidate["model"])}
        steps = _candidate_steps(candidate, original, identity, field)
        if not steps:
            continue
        result.append(
            series(
                identity,
                title,
                candidate,
                steps,
                actual,
                start,
                end,
                now,
                receipt=receipt,
                issue=issue,
                maximum_comparable_kwh=maximum,
                hourly_issues=hourly_issues,
            )
        )
    return result


def _available_alternatives(*args, **kwargs):
    """Leave the primary comparison available when its candidates cannot be read."""
    try:
        return alternatives(*args, **kwargs)
    except (OSError, KeyError, TypeError, ValueError):
        return []


def measured(archive, sources, terms, start, end):
    """Require every frozen source identity and signed channel. Missing channels never become zero."""
    by_entity = {row["entity_id"]: row for row in sources}
    channels, receipts = [], []
    for term in terms:
        source = by_entity.get(term["entity_id"])
        if source is None:
            return {}, None
        values, receipt = archive.read(source, start, end)
        channels.append((term["sign"], values))
        if receipt:
            receipts.append(receipt)
    if not channels:
        return {}, None
    complete = set.intersection(*(set(values) for _sign, values in channels))
    result = {}
    for instant in complete:
        value = fsum(sign * values[instant] for sign, values in channels)
        if value >= -ENERGY_TOLERANCE_KWH:
            result[instant] = max(0, value)
    return result, max(receipts) if receipts else None


def _solar_hourly_issues(source, inverter, siblings, meter_readings, feedback, start, end):
    """Keep hours with clipping or unproven unrestricted production out of accuracy scores."""
    boundary = source.get("measurement_boundary", "ac")
    actual, _ = meter_readings[source["entity_id"]]
    source_definition = parse_source(source) if source.get("curtailment_entity_id") else None
    hourly_issues = {}
    hour = start
    while hour < end:
        if actual.get(hour) is not None:
            clipping_issue = ac_comparison_issue(
                boundary,
                inverter["ac_limit_w"],
                tuple(
                    meter_readings[other["entity_id"]][0].get(hour)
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


def _append_device_evidence(
    rows, version, plan, archive, demand_documents, sources, start, end, now, names
):
    """Append original device comparisons to rows in archived component order.

    A missing component reference adds no rows. Malformed or missing retained
    component documents propagate to the household evidence handler. Controlled
    devices retain their display series but are excluded from accuracy scoring.
    """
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
        actual, receipt = measured(archive, sources, [{"entity_id": entity, "sign": 1}], start, end)
        controlled = entity in plan.get("forecast_quality_controlled", [])
        issue = (
            "Controlled operation changes consumption timing. This comparison does not score model accuracy"
            if controlled
            else None
        )
        row = series(
            entity,
            (names or {}).get(entity, plan.get("forecast_quality_names", {}).get(entity, entity)),
            device["forecast"],
            device["forecast"]["steps"],
            actual,
            start,
            end,
            now,
            receipt=receipt,
            issue=issue,
        )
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


def _append_demand_evidence(
    result, entries, plan, archive, demand_documents, sources, start, end, now, names
):
    """Resolve retained household and device comparisons in original source order."""
    for entry in entries:
        version = entry["forecast_version"]
        try:
            forecast, terms, title = _read_original_household_forecast(
                entry, version, demand_documents
            )
            actual, receipt = measured(archive, sources, terms, start, end)
            controlled = bool(plan.get("forecast_quality_controlled"))
            issue = (
                "Controlled EV/appliance schedules alter household timing. This comparison does not score model accuracy"
                if controlled
                else None
            )
            household = series(
                "household",
                title,
                forecast,
                forecast["steps"],
                actual,
                start,
                end,
                now,
                receipt=receipt,
                issue=issue,
            )
            household["scope"] = "household"
            household["alternatives"] = _available_alternatives(
                demand_documents,
                forecast,
                "household",
                title,
                actual,
                start,
                end,
                now,
                receipt=receipt,
                issue=issue,
            )
            result["series"].append(household)
            _append_device_evidence(
                result["series"],
                version,
                plan,
                archive,
                demand_documents,
                sources,
                start,
                end,
                now,
                names,
            )
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            result["issues"].append("Original household or component forecast evidence unavailable")


def _solar_feedback_for(source, feedback_by_source, unavailable_sensors, solar_documents, now):
    """Prefer current feedback and use the archive only for bindings without a live result."""
    sensor = source.get("curtailment_entity_id")
    if not sensor or sensor in unavailable_sensors:
        return None
    key = source["source_id"], source["entity_id"], sensor
    if key in feedback_by_source:
        return feedback_by_source[key]
    try:
        return load_feedback(solar_documents, sensor, now)
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _read_inverter_meters(source, configured_sources, meter_readings, archive, sources, start, end):
    """Return configured inverter siblings and populate missing meter readings.

    The mutable cache is shared across sources for one comparison window.
    Each cache entry stores the measurements with their receipt timestamp.
    """
    siblings = [
        other for other in configured_sources if other["inverter_id"] == source["inverter_id"]
    ]
    for other in siblings:
        entity = other["entity_id"]
        if entity not in meter_readings:
            meter_readings[entity] = measured(
                archive, sources, [{"entity_id": entity, "sign": 1}], start, end
            )
    return siblings


def _original_radiation_view(weather_documents, forecast, start, end, now):
    """Project irradiance from the forecast's original weather evidence.

    Unavailable or invalid retained evidence yields an empty view with an
    owned reason.
    """
    try:
        radiation = original_radiation(weather_documents, forecast, start, end)
        radiation_issue = None
    except (OSError, KeyError, TypeError, ValueError):
        radiation, radiation_issue = {}, "Original irradiance forecast unavailable"
    return radiation_view(radiation, {}, start, end, now, issue=radiation_issue)


def _solar_source_evidence(
    source,
    plan,
    archive,
    solar_documents,
    sources,
    window,
    now,
    names,
    forecast,
    configuration,
    source_models,
    retained_candidates,
    inverters,
    meter_readings,
    feedback_by_source,
    unavailable_sensors,
    weather_documents,
):
    """Build an original comparison for one configured solar source.

    Use forecast energy at the source's AC or DC meter boundary, populate the
    shared inverter meter cache and flag ineligible hours. Attach alternatives
    and original irradiance. The caller handles invalid retained source evidence.
    """
    start, end = window
    identity = source["source_id"]
    boundary = source.get("measurement_boundary", "ac")
    field = "ac_kwh" if boundary == "ac" else "dc_kwh"
    steps = [
        {"start": row["start"], "duration_h": row["duration_h"], "kwh": row[field]}
        for row in forecast["energies"]
        if row["source_id"] == identity
    ]
    siblings = _read_inverter_meters(
        source, configuration["sources"], meter_readings, archive, sources, start, end
    )
    actual, receipt = meter_readings[source["entity_id"]]
    inverter = inverters[source["inverter_id"]]
    feedback = _solar_feedback_for(
        source, feedback_by_source, unavailable_sensors, solar_documents, now
    )
    hourly_issues = _solar_hourly_issues(
        source, inverter, siblings, meter_readings, feedback, start, end
    )
    row = series(
        identity,
        (names or {}).get(
            source["entity_id"],
            plan.get("comparison_names", {}).get(identity, identity),
        ),
        {
            **forecast,
            "model": source_models.get(identity, forecast["model"]),
        },
        steps,
        actual,
        start,
        end,
        now,
        receipt=receipt,
        hourly_issues=hourly_issues,
    )
    row["measurement_boundary"] = boundary.upper()

    row["alternatives"] = _available_alternatives(
        solar_documents,
        {**forecast, "model": row["model"]},
        identity,
        row["title"],
        actual,
        start,
        end,
        now,
        receipt=receipt,
        field=field,
        hourly_issues=hourly_issues,
        retained_candidates=retained_candidates,
    )
    row["scope"] = "solar"
    row["weather_location"] = forecast.get("location")
    row["radiation"] = _original_radiation_view(weather_documents, forecast, start, end, now)
    return row


def _append_solar_evidence(
    result,
    entries,
    plan,
    archive,
    solar_documents,
    sources,
    window,
    now,
    names,
    feedback_by_source,
    unavailable_sensors,
    weather_documents,
):
    """Read original solar series, comparable meter hours and their irradiance evidence."""
    for entry in entries:
        try:
            forecast = solar_documents.read("forecast-" + entry["forecast_version"] + ".json")[
                "forecast"
            ]
            if forecast["version"] != entry["forecast_version"]:
                raise ValueError("Original solar forecast reference mismatch")
            configuration = solar_documents.read(
                "configuration-" + entry["configuration_version"] + ".json"
            )
            models_path = "quality-source-models-" + entry["forecast_version"] + ".json"
            source_models = (
                solar_documents.read(models_path) if solar_documents.exists(models_path) else {}
            )
            inverters = {row["inverter_id"]: row for row in configuration["inverters"]}
            meter_readings = {}
            retained_candidates = None
            for source in configuration["sources"]:
                identity = source["source_id"]
                if identity not in entry["source_ids"]:
                    continue
                if retained_candidates is None:
                    retained_candidates = _available_solar_candidates(
                        solar_documents, forecast["version"]
                    )
                row = _solar_source_evidence(
                    source,
                    plan,
                    archive,
                    solar_documents,
                    sources,
                    window,
                    now,
                    names,
                    forecast,
                    configuration,
                    source_models,
                    retained_candidates,
                    inverters,
                    meter_readings,
                    feedback_by_source,
                    unavailable_sensors,
                    weather_documents,
                )
                result["series"].append(row)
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
    archive,
    demand_documents,
    solar_documents,
    now,
    *,
    window=None,
    names=None,
    solar_feedback=None,
    weather_documents=None,
):
    """Resolve frozen forecasts and HA evidence without rerunning models or inferring historic knowledge.

    Args:
        plan: Original plan or frozen daily context with retained source bindings.
        archive: Independent cumulative hourly measurement archive in kWh.
        demand_documents: Original demand forecast and configuration documents.
        solar_documents: Original PV forecast and configuration documents.
        weather_documents: Original normalized weather evidence for irradiance.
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
    start, end = _evidence_window(intervals, window)
    _append_demand_evidence(
        result,
        snapshot.get("demand_evidence", []),
        plan,
        archive,
        demand_documents,
        sources,
        start,
        end,
        now,
        names,
    )
    _append_solar_evidence(
        result,
        snapshot.get("solar_evidence", []),
        plan,
        archive,
        solar_documents,
        sources,
        (start, end),
        now,
        names,
        feedback_by_source,
        unavailable_sensors,
        weather_documents,
    )
    result["evidence_version"] = digest(result["series"])
    return result
