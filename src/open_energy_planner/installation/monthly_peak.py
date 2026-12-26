"""Track the measured baseline and forecast quarter peaks in the installation calendar."""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from zoneinfo import ZoneInfo

_LOGGER = logging.getLogger(__name__)

from open_energy_planner.core.units import MINUTES_PER_HOUR, SECONDS_PER_HOUR, SECONDS_PER_MINUTE
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES

QUARTER_SECONDS = FINE_INTERVAL_MINUTES * SECONDS_PER_MINUTE
QUARTER_HOURS = FINE_INTERVAL_MINUTES / MINUTES_PER_HOUR
PEAK_TOLERANCE_KW = 0.001


def local_month(instant, timezone):
    """Return the billing month in the installation timezone."""
    local = instant.astimezone(ZoneInfo(timezone))
    return f"{local.year:04d}-{local.month:02d}"


@dataclass(frozen=True)
class MonthlyPeak:
    """Carry one observed month into a horizon which can cover two billing months."""

    target_kw: float
    timezone: str
    observed_at: datetime
    measured_kw: float | None = None

    def __post_init__(self):
        """Require a positive finite target and a finite nonnegative measurement when available."""
        if not isfinite(self.target_kw) or self.target_kw <= 0:
            raise ValueError("Invalid monthly peak target")
        if self.measured_kw is not None and (
            not isfinite(self.measured_kw) or self.measured_kw < 0
        ):
            raise ValueError("Invalid measured monthly peak")
        if self.observed_at.utcoffset() is None:
            raise ValueError("Monthly peak requires an aware observation")
        ZoneInfo(self.timezone)

    def effective_target(self, month):
        """Use measured headroom only in its own billing month."""
        return max(self.target_kw, self.measurement(month) or 0)

    def measurement(self, month):
        """Expose a measurement only for the month it actually describes."""
        if month == local_month(self.observed_at, self.timezone):
            return self.measured_kw
        return None


def quarters(intervals, timezone):
    """Combine exact command splits into their original clock quarters."""
    buckets = defaultdict(list)
    for index, interval in enumerate(intervals):
        stamp = interval.start.timestamp()
        start = int(stamp // QUARTER_SECONDS) * QUARTER_SECONDS
        hours = interval.duration_h
        # A quarter boundary is always present in the planning grid.
        if stamp + hours * SECONDS_PER_HOUR > start + QUARTER_SECONDS + 0.00001:
            raise ValueError("A monthly peak requires quarter-aligned planning")
        buckets[start].append((index, hours))
    for start, fragments in buckets.items():
        instant = datetime.fromtimestamp(start, ZoneInfo(timezone))
        yield local_month(instant, timezone), instant, fragments


def peak_summary(policy, intervals, flows):
    """Project peak estimates and factual drivers from the validated original flows."""
    peaks = {}
    for month, instant, fragments in quarters(intervals, policy.timezone):
        hours = sum(duration for _, duration in fragments)
        selected = [flows[index] for index, _ in fragments]
        planned = sum(flow.grid_import for flow in selected) / hours
        previous = peaks.get(month)
        limit = policy.effective_target(month)
        at = instant.isoformat()
        changes = [[at, limit]] if previous is None else previous["limit_changes"]
        if planned > changes[-1][1] + PEAK_TOLERANCE_KW:
            changes.append([at, planned])
        if previous is not None and previous["planned_kw"] >= planned:
            continue
        ev_sessions = sorted(
            {ev.session_id for flow in selected for ev in flow.ev if ev.ac_kwh > 0}
        )
        peaks[month] = {
            "month": month,
            "target_kw": policy.target_kw,
            "measured_kw": policy.measurement(month),
            "effective_kw": limit,
            "planned_kw": planned,
            "planned_at": at,
            "exceeds_target": planned > limit + PEAK_TOLERANCE_KW,
            "ev_sessions": ev_sessions,
            "partial_quarter": hours < QUARTER_HOURS - 1e-8,
            "limit_changes": changes,
        }
    return list(peaks.values())


class MonthlyPeakEvidence:
    """Retain the highest valid reading for one meter, location and month."""

    _DOCUMENT = "measured-monthly-peak.json"

    def __init__(self, documents):
        """Read optional previous evidence without assuming any missing value is zero."""
        from .monthly_peak_history import RecordedMonthlyPeak

        self.documents = documents
        self.recorded = RecordedMonthlyPeak(documents)
        self.saved = {}
        self.dirty = False
        try:
            if documents.exists(self._DOCUMENT):
                saved = documents.read(self._DOCUMENT)
                if isinstance(saved, dict):
                    self.saved = saved
        except (ValueError, KeyError, TypeError, OSError):
            _LOGGER.warning("Saved monthly peak evidence is unavailable. Waiting for the meter.")

    @staticmethod
    def _identity(settings, instant, timezone):
        """Separate meters and billing calendars even when settings are edited."""
        return {
            "entity": settings.monthly_peak_entity,
            "timezone": timezone,
            "month": local_month(instant, timezone),
        }

    def _retained(self, identity):
        """Verify the bounded stored record before trusting its measurement."""
        if any(self.saved.get(key) != value for key, value in identity.items()):
            return None
        value = self.saved.get("peak_kw")
        return value if type(value) in (float, int) and isfinite(value) and value >= 0 else None

    @staticmethod
    def _reading(report, identity):
        """Exclude old-month readings, including startup before the meter resets."""
        return next(
            (
                reading.value / 1000
                for reading in report.readings
                if reading.key == "grid.monthly_peak"
                and reading.entity_id == identity["entity"]
                and reading.value >= 0
                and reading.observed_at <= report.captured_at
                and local_month(reading.observed_at, identity["timezone"]) == identity["month"]
            ),
            None,
        )

    def observe(self, settings, report):
        """Write only a new highest reading in its identified calendar month."""
        if settings.monthly_peak_target_kw is None or report.location is None:
            return
        identity = self._identity(settings, report.captured_at, report.location.timezone)
        measured = self._reading(report, identity)
        retained = self._retained(identity)
        if measured is not None and (retained is None or measured > retained):
            self.saved = {**identity, "peak_kw": measured}
            self.dirty = True
        if self.dirty and self._retained(identity) is not None:
            self.documents.write(self._DOCUMENT, self.saved)
            self.dirty = False

    def policy(self, settings, report, now):
        """Combine current and retained evidence for the snapshot's local month."""
        if settings.monthly_peak_target_kw is None or report.location is None:
            return None
        timezone = report.location.timezone
        identity = self._identity(settings, now, timezone)
        measured = max(
            (
                value
                for value in (self._reading(report, identity), self._retained(identity))
                if value is not None
            ),
            default=None,
        )
        if settings.monthly_peak_entity is None:
            measured = self.recorded.measured(now, timezone)
        return MonthlyPeak(settings.monthly_peak_target_kw, timezone, now, measured)
