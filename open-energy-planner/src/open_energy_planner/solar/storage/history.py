"""Preserve Solar's existing wire names and durable history cohorts using the shared importer."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta

from open_energy_planner.history.importer import (
    ALIGNMENT_POLICY,
    HISTORY_EPOCH,
    MAX_ALIGNMENT_SECONDS,
    MAX_REQUEST_DAYS,
    HistoryContinuityError,
    HistoryImport,
)
from open_energy_planner.history.importer import (
    CumulativeHistory as SolarEnergyHistory,
)
from open_energy_planner.history.importer import (
    EnergyEndpoint as SolarEnergyHour,
)
from open_energy_planner.history.importer import (
    HistoryReport as SolarHistoryReport,
)
from open_energy_planner.history.importer import (
    parse_report as parse_history_report,
)
from open_energy_planner.history.storage import history_version

DISCOVERY_BASIS = "solar_history_range"
CHUNK_BASIS = "solar_history_chunk"


@dataclass(frozen=True)
class HourSignatureCapture:
    """Inputs for fingerprinting completed UTC days of one meter history."""

    documents: object
    entity: str
    learning_start: str | None
    history: object
    cutoff: datetime | None
    end: datetime


__all__ = [
    "ALIGNMENT_POLICY",
    "HISTORY_EPOCH",
    "MAX_ALIGNMENT_SECONDS",
    "MAX_REQUEST_DAYS",
    "HistoryContinuityError",
    "SolarEnergyHistory",
    "SolarEnergyHour",
    "SolarHistoryImport",
    "SolarHistoryReport",
    "parse_report",
]


def parse_report(body):
    """Read the unchanged Solar protocol without altering retained chunk identities."""
    if (
        isinstance(body, dict)
        and body.get("basis") == CHUNK_BASIS
        and "unit" in body
        and body["unit"] != "kWh"
    ):
        raise ValueError("Unsupported solar history unit")
    return parse_history_report(body, discovery_basis=DISCOVERY_BASIS, chunk_basis=CHUNK_BASIS)


def remember_hour_signatures(capture):
    """Fingerprint completed UTC days without retaining their Recorder hours."""
    documents = capture.documents
    name = (
        "meter-fit-evidence-" + history_version([capture.entity, capture.learning_start]) + ".json"
    )
    previous = documents.read(name) if documents.exists(name) else {}
    first = _first_complete_day(capture.cutoff)
    last = capture.end.date().isoformat()
    observed = _day_signatures(capture.history, first, last)
    changed = any(
        observed.get(day) != signature for day, signature in previous.items() if first <= day < last
    )
    retained = {day: signature for day, signature in previous.items() if not first <= day < last}
    combined = {**retained, **observed}
    if combined != previous:
        documents.write(name, combined)
    return changed


def _first_complete_day(cutoff):
    """Exclude the first partial UTC day from correction comparisons."""
    if cutoff is None:
        return ""
    return (cutoff.date() + timedelta(days=cutoff.time() != time.min)).isoformat()


def _day_signatures(history, first, last):
    """Hash completed metering hours and the contiguous preceding midnight endpoint."""
    days = {}
    previous = None
    for hour in history.hours if history else ():
        day = hour.start.date().isoformat()
        if first <= day < last:
            rows = days.setdefault(day, [])
            if _has_midnight_predecessor(hour, previous):
                rows.append((-1, previous.total_kwh))
            rows.append((hour.start.hour, hour.total_kwh))
        previous = hour
    return {day: history_version(rows) for day, rows in days.items()}


def _has_midnight_predecessor(hour, previous):
    """Include the endpoint that supplies midnight's one-hour cumulative difference."""
    return (
        hour.start.hour == 0
        and previous is not None
        and hour.start - previous.start == timedelta(hours=1)
    )


class SolarHistoryImport(HistoryImport):
    """Retain Solar-specific protocol tags while sharing the existing bounded import lifecycle."""

    def __init__(self, store, *, live=False):
        """Borrow the original Solar store and its serialized archive transactions."""
        super().__init__(store, discovery_basis=DISCOVERY_BASIS, chunk_basis=CHUNK_BASIS, live=live)
