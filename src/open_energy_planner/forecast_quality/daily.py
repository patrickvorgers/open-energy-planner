"""Freeze one pre-midnight forecast context per HA calendar day in the shared database."""

import logging
from bisect import bisect_left, bisect_right
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import groupby
from math import fsum
from zoneinfo import ZoneInfo

from open_energy_planner.core.calendar import calendar_day, day_window
from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.forecast_quality.bindings import bindings_and_names
from open_energy_planner.forecast_quality.policy import RECORDER_DELAY_MINUTES
from open_energy_planner.storage.document_reference import forecast_evidence_references

DAILY_CAPTURE_POLL_SECONDS = 5
MAX_CAPTURE_GAP_SECONDS = DAILY_CAPTURE_POLL_SECONDS * 2
DAY_PAGE_SIZE = 20
INDEX_NAME = "quality-days.json"
_LOGGER = logging.getLogger(__name__)


def _expected_sources(demand, solar_sources, names, comparison_names):
    """Describe configured sources, including those without an accepted forecast."""
    expected = []
    if demand.configuration is not None:
        expected.append({"id": "household", "title": "Household consumption"})
    expected.extend(
        {"id": row["entity_id"], "title": names.get(row["entity_id"], row["entity_id"])}
        for row in demand.consumers.selected
    )
    for source in solar_sources:
        title = names.get(source.entity_id, source.source_id)
        comparison_names[source.source_id] = title
        expected.append({"id": source.source_id, "title": title})
    return expected


def _matching_forecast(forecast, configuration):
    """Only freeze a reference that belongs to the accepted configuration."""
    if forecast is None or configuration is None:
        return None
    if forecast.configuration_version != configuration.version:
        return None
    return {
        "forecast_version": forecast.version,
        "configuration_version": forecast.configuration_version,
        "model": forecast.model,
        "issued_at": forecast.issued_at.isoformat(),
    }


def _original_input_snapshot(demand, solar, solar_sources):
    """Preserve the accepted version for each family and the PV source identities."""
    household = _matching_forecast(demand.forecast, demand.configuration)
    production = _matching_forecast(solar.forecast, solar.configuration)
    if production is not None:
        production["source_ids"] = [source.source_id for source in solar_sources]
    return {
        "demand_evidence": [household] if household is not None else [],
        "solar_evidence": [production] if production is not None else [],
    }


def forecast_context(demand, solar, catalogue, original):
    """Capture only original forecast references and source identities, independently of solver success."""
    sources, names = bindings_and_names(
        demand.configuration, solar.configuration, demand.consumers.selected, catalogue
    )
    solar_sources = solar.configuration.sources if solar.configuration else ()
    comparison_names = dict((original or {}).get("comparison_names", {}))
    expected = _expected_sources(demand, solar_sources, names, comparison_names)
    context = {
        "forecast_quality_sources": sources,
        "forecast_quality_names": names,
        "display_sources": {source.source_id: source.entity_id for source in solar_sources},
        "forecast_quality_controlled": (original or {}).get("forecast_quality_controlled", []),
        "comparison_names": comparison_names,
        "input_snapshot": _original_input_snapshot(demand, solar, solar_sources),
        "expected_sources": expected,
    }
    return deepcopy(context)


def _capture_day(previous, now, day, timezone):
    """Freeze only a continuously observed transition and pre-midnight forecast references."""
    start, end = day_window(day, timezone)
    complete_capture = (
        previous["at"] < start <= now
        and (now - previous["at"]).total_seconds() <= MAX_CAPTURE_GAP_SECONDS
    )
    frozen = deepcopy(previous["context"]) if complete_capture else None
    if frozen is not None:
        for entries in frozen["input_snapshot"].values():
            entries[:] = [
                entry for entry in entries if datetime.fromisoformat(entry["issued_at"]) <= start
            ]
    record = {
        "day": day,
        "timezone": timezone,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "captured_at": now.isoformat(),
        "observed_at": previous["at"].isoformat(),
        "context": frozen,
        "capture_issue": None
        if complete_capture
        else "Midnight was not continuously observed. No daily forecast was recorded",
    }
    return {**record, "version": digest(record)}


def _usable_daily_capture(record):
    """Require a completed midnight watch and at least one original forecast reference."""
    if record.get("capture_issue"):
        return False
    context = record.get("context") or {}
    evidence = context.get("input_snapshot", {})
    return any(evidence.get(family + "_evidence") for family in ("demand", "solar"))


def _report_daily_capture(events, identity, usable):
    """Report the same archived result to Activity and availability."""
    from ..activities.events import Health, Outcome

    events.finish_thread(
        identity,
        Outcome.COMPLETED if usable else Outcome.FAILED,
        "The daily forecast baseline was archived."
        if usable
        else "No usable original daily forecast evidence was recorded. Check Forecast quality coverage.",
        usable=usable,
    )
    events.availability_thread(
        "forecast-quality",
        Health.AVAILABLE if usable else Health.UNAVAILABLE,
        "Daily baseline archived." if usable else "No complete daily baseline was recorded.",
    )


class DailyForecastArchive:
    """Own immutable midnight baselines independently of plan publication.

    One capture task calls observe in a worker thread outside the app state lock.
    It exclusively owns previous and pending. Concurrent API reads use committed
    documents. Baselines use the last pre-midnight observation. Startup during a
    day cannot reconstruct an unrecorded midnight. Baseline and index commit together.
    """

    def __init__(self, documents):
        """Borrow the active demand namespace without restoring an unobserved midnight across restart."""
        self.documents = documents
        self.previous = None
        self.pending = None
        self.events = None

    def _persist(self):
        """Publish actual daily archive work, never the midnight watcher's idle polls."""
        if self.pending is None or self.events is None:
            return self._write_pending()
        usable = _usable_daily_capture(self.pending)
        with self.events.thread_attempt(
            "forecast-quality",
            "quality",
            "Archive daily forecast",
            failure="Daily forecast retention failed. Planning continues independently.",
            context={"start": self.pending.get("start"), "end": self.pending.get("end")},
        ) as identity:
            self._write_pending()
            _report_daily_capture(self.events, identity, usable)

    def _write_pending(self):
        """Retry the same captured baseline after a transient failure, without replacing its original context."""
        if self.pending is None:
            return
        record = self.pending
        name = "quality-day-" + record["day"] + ".json"
        created = False
        with self.documents.transaction():
            if not self.documents.exists(name):
                snapshot = (record["context"] or {}).get("input_snapshot", {})
                self.documents.write(
                    name, record, references=forecast_evidence_references(snapshot)
                )
                index = self.documents.read(INDEX_NAME) if self.documents.exists(INDEX_NAME) else []
                self.documents.write(INDEX_NAME, sorted(set(index) | {record["day"]}, reverse=True))
                created = True
        if created:
            _LOGGER.info(
                "Daily forecast evidence archived for %s. Midnight capture: %s.",
                record["day"],
                "complete"
                if not record.get("capture_issue")
                else "incomplete. Review forecast quality coverage",
            )
        self.pending = None

    def observe(self, now, timezone, context):
        """Freeze on a closely observed calendar transition, never from a later intraday forecast."""
        self._persist()
        zone = ZoneInfo(timezone)
        day = now.astimezone(zone).date().isoformat()
        previous = self.previous
        if previous is not None and now < previous["at"]:
            return
        if (
            previous is not None
            and previous["timezone"] == timezone
            and previous["at"].astimezone(zone).date().isoformat() != day
        ):
            self.pending = _capture_day(previous, now, day, timezone)
            self._persist()
        self.previous = {"at": now, "timezone": timezone, "context": deepcopy(context)}

    def read(self, day, timezone):
        """Return the original baseline or an explicit absence, without writing historical forecasts."""
        start, end = day_window(day, timezone)
        name = "quality-day-" + day + ".json"
        if self.documents.exists(name):
            return self.documents.read(name)
        return {
            "day": day,
            "timezone": timezone,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "captured_at": None,
            "context": None,
            "capture_issue": "No midnight forecast was recorded for this day",
        }

    def page(self, now, timezone, before=None):
        """List retained days newest first, including today's honest pending or missing baseline."""
        today = now.astimezone(ZoneInfo(timezone)).date().isoformat()
        index = self.documents.read(INDEX_NAME) if self.documents.exists(INDEX_NAME) else []
        days = sorted(set(index) | {today}, reverse=True)
        if before is not None:
            calendar_day(before)
            days = [day for day in days if day < before]
        selected = days[:DAY_PAGE_SIZE]
        return {
            "days": selected,
            "next_before": selected[-1] if len(days) > len(selected) else None,
            "timezone": timezone,
        }


def controlled_consumers(plans, start, end):
    """Reuse atomic publication history to exclude consumers controlled during the day.

    Publication timestamps, rather than calculation start times, assign controls
    across midnight and restarts. Read failures propagate instead of granting a
    score. Include the plan already active at the day boundary conservatively.
    """
    from ..savings.storage.adapters.sqlalchemy import SettlementStore

    return plans.controlled_entities(
        activation["plan_id"]
        for activation in SettlementStore(plans.engine).activations(start, end)
        if activation["plan_id"] is not None and activation["enabled"]
    )


def _control_day_groups(days, timezone):
    """Keep gaps between requested collections of local days out of the SQL range."""
    intervals = enumerate(days)
    for _, group in groupby(intervals, key=lambda item: item[1].toordinal() - item[0]):
        yield tuple((day.isoformat(), *day_window(day.isoformat(), timezone)) for _, day in group)


def _controlled_plan_days(activations, windows):
    """Partition ordered updates, including the enabled plan active at each start."""
    timestamps = tuple(datetime.fromisoformat(row["activated_at"]) for row in activations)
    for day, start, end in windows:
        preceding_or_at_start = bisect_right(timestamps, start)
        first = max(0, preceding_or_at_start - 1)
        stop = bisect_left(timestamps, end)
        identities = {
            row["plan_id"] for row in activations[first:stop] if row["plan_id"] and row["enabled"]
        }
        yield day, tuple(sorted(identities))


def controlled_consumer_days(plans, days, timezone):
    """Map controlled consumers to requested sorted local dates using one read per contiguous range."""
    from ..savings.storage.adapters.sqlalchemy import SettlementStore

    archive, controls, result = SettlementStore(plans.engine), {}, {}
    for windows in _control_day_groups(days, timezone):
        activations = archive.activations(windows[0][1], windows[-1][2])
        for day, identities in _controlled_plan_days(activations, windows):
            if identities not in controls:
                controls[identities] = plans.controlled_entities(identities)
            for entity in controls[identities]:
                result.setdefault(entity, []).append(day)
    return result


def daily_evidence(
    record,
    archives,
    now,
    controlled=(),
    *,
    names=None,
    solar_feedback=None,
):
    """Score a frozen whole day only after all measurements arrive. Partial totals never imply a daily score."""
    from .evidence import evidence

    start, end = (datetime.fromisoformat(record[key]) for key in ("start", "end"))
    context = deepcopy(record.get("context"))
    result = {
        **{
            key: record.get(key)
            for key in ("day", "timezone", "start", "end", "captured_at", "version")
        },
        "as_of": now.isoformat(),
        "series": [],
        "issues": [],
    }
    if context is None:
        result["issues"].append(record["capture_issue"])
        return result
    context["forecast_quality_controlled"] = sorted(
        set(context.get("forecast_quality_controlled", [])) | set(controlled)
    )
    original = evidence(
        context,
        archives,
        now,
        window=(start, end),
        names=names,
        solar_feedback=solar_feedback,
    )
    result.update(series=original["series"], issues=original["issues"])
    resolved = {source["id"] for source in result["series"]}
    result["issues"].extend(
        "Midnight forecast unavailable for " + source["title"]
        for source in context.get("expected_sources", [])
        if source["id"] not in resolved
    )
    boundary_issue = (
        "Hourly Recorder evidence cannot exactly resolve this local calendar-day boundary"
        if start.minute or end.minute
        else None
    )
    if boundary_issue:
        result["issues"].append(boundary_issue)
    if not result["series"]:
        result["issues"].append("No usable energy forecasts were available at midnight")
    completed = now >= end + timedelta(minutes=RECORDER_DELAY_MINUTES)
    for source in [
        candidate
        for original in result["series"]
        for candidate in (original, *original.get("alternatives", ()))
    ]:
        _score_daily_source(source, completed=completed, boundary_issue=boundary_issue)
    return result


def _score_daily_source(source, *, completed, boundary_issue):
    """Score a source for the whole day and withhold errors when the evidence is incomplete."""
    rows = source["rows"]
    predicted = _complete_daily_total(rows, "predicted_kwh")
    actual = _complete_daily_total(rows, "measured_kwh")
    eligible = completed and bool(rows) and all(row["error_kwh"] is not None for row in rows)
    issue = _daily_evaluation_issue(source, completed, eligible, boundary_issue)
    error = predicted - actual if eligible else None
    source["daily"] = {
        "predicted_kwh": predicted,
        "measured_kwh": actual,
        "error_kwh": error,
        "absolute_error_kwh": abs(error) if error is not None else None,
        "relative_error_percent": abs(error) / actual * 100
        if error is not None and actual > 0
        else None,
        "evaluation_issue": issue,
    }
    if not eligible:
        _withhold_hourly_scores(source, issue)


def _withhold_hourly_scores(source, issue):
    """Withhold hourly errors while preserving earlier and more specific reasons."""
    source["metrics"] = dict.fromkeys(source["metrics"])
    for row in source["rows"]:
        row["error_kwh"] = None
        row["evaluation_issue"] = row["evaluation_issue"] or issue


def _complete_daily_total(rows, field):
    """Sum each side independently when every hourly value for that side is present."""
    if not rows or any(row[field] is None for row in rows):
        return None
    return fsum(row[field] for row in rows)


def _daily_evaluation_issue(source, completed, eligible, boundary_issue):
    """Expose the first reason that prevents a daily comparison."""
    if not completed:
        return "Daily evaluation waits for the completed day and Recorder delay"
    if eligible:
        return None
    return (
        boundary_issue
        or source["comparison_issue"]
        or next(
            (row["evaluation_issue"] for row in source["rows"] if row["evaluation_issue"]),
            "Complete comparable daily evidence unavailable",
        )
    )
