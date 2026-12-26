"""Request and retain measured quarter-hour grid import for the current month."""

import logging
from datetime import UTC, datetime
from math import isfinite
from zoneinfo import ZoneInfo

from aiohttp import web

from open_energy_planner.storage.writes import complete_write

from .monthly_peak import QUARTER_HOURS, QUARTER_SECONDS, local_month

_LOGGER = logging.getLogger(__name__)

MAX_QUARTERS = 96
DOCUMENT = "recorded-monthly-peak.json"


def _grid_meters(catalogue):
    """Use the accepted Energy import membership, deduplicated and ordered."""
    data = catalogue.value if catalogue else None
    return sorted(
        set((data or {}).get("suggestions", {}).get("settlement", {}).get("imports") or ())
    )


class RecordedMonthlyPeak:
    """Keep a single month's rolling maximum and scanned cursor, without raw meter history."""

    def __init__(self, documents):
        """Load the retained measurement without making the capability mandatory."""
        self.documents = documents
        self.catalogue = None
        self.saved = {}
        try:
            if documents.exists(DOCUMENT):
                saved = documents.read(DOCUMENT)
                if isinstance(saved, dict):
                    self.saved = saved
        except (ValueError, KeyError, TypeError, OSError):
            _LOGGER.warning(
                "Saved grid quarter history is unavailable. Waiting for new measurements."
            )

    def _identity(self, now, timezone):
        """Bind cached evidence to the exact grid meters and local month."""
        return {
            "imports": _grid_meters(self.catalogue),
            "timezone": timezone,
            "month": local_month(now, timezone),
        }

    def _matching(self, identity):
        """Expose a prior record only for the same source membership and month."""
        return (
            self.saved
            if all(self.saved.get(key) == value for key, value in identity.items())
            else {}
        )

    def request(self, settings, now, timezone):
        """Offer at most one day of complete quarters, leaving time for Recorder to finalize."""
        if (
            settings is None
            or settings.monthly_peak_target_kw is None
            or settings.monthly_peak_entity
        ):
            return None
        identity = self._identity(now, timezone)
        if not identity["imports"]:
            return None
        local = now.astimezone(ZoneInfo(timezone))
        first = int(local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
        saved_start = self._matching(identity).get("until")
        start = saved_start if type(saved_start) is int and saved_start >= first else first
        complete = (int(now.timestamp()) - 300) // QUARTER_SECONDS * QUARTER_SECONDS
        end = min(complete, start + MAX_QUARTERS * QUARTER_SECONDS)
        if end <= start:
            return None
        return {**identity, "start": start, "end": end}

    def measured(self, now, timezone):
        """Return the maximum proved by available quarters, leaving absent data unknown."""
        return self._matching(self._identity(now, timezone)).get("peak_kw")

    def accept(self, expected, report):
        """Check source, cursor and complete quarter values before saving the maximum."""
        start, end = report["start"], report["end"]
        if any(
            report.get(field) != expected[field]
            for field in ("imports", "timezone", "month", "start")
        ):
            raise ValueError("Grid peak history request changed")
        if type(end) is not int or not start < end <= expected["end"] or end % QUARTER_SECONDS:
            raise ValueError("Invalid grid peak history window")
        values = report["quarter_kwh"]
        if not isinstance(values, list) or len(values) != (end - start) // QUARTER_SECONDS:
            raise ValueError("Invalid grid peak history coverage")
        identity = {field: expected[field] for field in ("imports", "timezone", "month")}
        previous = self._matching(identity).get("peak_kw")
        measured = [_quarter_kw(value) for value in values if value is not None]
        if previous is not None:
            measured.append(previous)
        saved = {**identity, "until": end, "peak_kw": max(measured, default=None)}
        self.documents.write(DOCUMENT, saved)
        self.saved = saved


def _quarter_kw(value):
    """Convert measured grid import to average power at a complete quarter boundary."""
    if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 1_000_000:
        raise ValueError("Invalid grid import energy")
    return value / QUARTER_HOURS


def register_peak_history(request):
    """Expose the optional recorder handoff on the normal authenticated peer connection."""
    history = request.store.monthly_peak.recorded
    history.catalogue = request.membership

    async def receive_peak_history(http_request):
        """Reject expired windows and store evidence off loop without holding the HTTP read open."""
        async with request.lock:
            now = datetime.now(UTC)
            live_report = request.live.report if request.live else None
            if live_report is None or live_report.location is None:
                raise web.HTTPConflict(text="Grid peak history request is unavailable")
            expected = history.request(request.store.current, now, live_report.location.timezone)
            if expected is None:
                raise web.HTTPConflict(text="Grid peak history request changed")
            try:
                cancellation = await complete_write(
                    history.accept, expected, await http_request.json()
                )
            except (TypeError, KeyError, ValueError):
                raise web.HTTPBadRequest(text="Invalid grid peak history") from None
            if cancellation is not None:
                raise cancellation
        return web.json_response({"accepted": True})

    request.app.router.add_post("/v1/ha/monthly-peak", receive_peak_history)
