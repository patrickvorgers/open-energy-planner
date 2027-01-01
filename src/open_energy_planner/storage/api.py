"""Serve authenticated capacity history and own its cancellable daily sampling worker."""

import asyncio
import logging
from calendar import monthrange
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web

from open_energy_planner.runtime.diagnostics.logging import BackgroundLog, request_error_message
from open_energy_planner.storage.writes import complete_write

from .adapters import usage as storage_capacity
from .adapters.usage_history import DAILY_SAMPLE_HOUR, StorageHistory

SAMPLE_POLL_SECONDS = 60
CALENDAR_PERIOD_MONTHS = {"month": 1, "quarter": 3, "year": 12}
HISTORY_PERIODS = {"week", "all", *CALENDAR_PERIOD_MONTHS}
DAYS_PER_WEEK = 7
INVALID_PERIOD = "Choose a supported database history period."
INVALID_HISTORY_RANGE = "Choose increasing calendar dates no later than today."
_LOGGER = logging.getLogger(__name__)


def period_start(day, period):
    """Use inclusive installation calendar dates, clamping calendar month ends."""
    if period == "all":
        return None
    if period == "week":
        return day - timedelta(days=DAYS_PER_WEEK - 1)
    months = CALENDAR_PERIOD_MONTHS[period]
    month_index = day.year * 12 + day.month - 1 - months
    year, month = divmod(month_index, 12)
    return day.replace(year=year, month=month + 1, day=min(day.day, monthrange(year, month + 1)[1]))


def _history_request(query):
    """Validate a preset or custom calendar range before consulting the installation timezone."""
    period = query.get("period", "month")
    custom = "start" in query or "end" in query
    if period not in HISTORY_PERIODS and not (custom and period == "custom"):
        raise ValueError(INVALID_PERIOD)
    return period, _custom_history_dates(query) if custom else None


def _custom_history_dates(query):
    """Require both canonical ISO dates in increasing order."""
    try:
        start_value, end_value = query["start"], query["end"]
        start, end = date.fromisoformat(start_value), date.fromisoformat(end_value)
        if start.isoformat() != start_value or end.isoformat() != end_value or start > end:
            raise ValueError
    except (ValueError, KeyError):
        raise ValueError(INVALID_HISTORY_RANGE) from None
    return start, end


def _history_window(period, requested_days, today):
    """Resolve preset or explicit dates against the installation's current date."""
    if requested_days is None:
        return period, period_start(today, period), today
    start, end = requested_days
    if end > today:
        raise ValueError(INVALID_HISTORY_RANGE)
    return "custom", start, end


STORAGE_CAPACITY = web.AppKey("storage_capacity", Callable)
STORAGE_HISTORY = web.AppKey("storage_history", Callable)


async def _history_projection(history, period, requested_days, zone):
    """Read the chart window, its latest measurement and the full selectable calendar."""
    local_zone = await asyncio.to_thread(ZoneInfo, zone)
    today = datetime.now(UTC).astimezone(local_zone).date()
    period, start, end = _history_window(period, requested_days, today)
    start_day, end_day = start.isoformat() if start else None, end.isoformat()
    rows = await asyncio.to_thread(history.read, start_day, end_day)
    latest = rows[-1] if rows else await asyncio.to_thread(history.latest, end_day)
    today_day = today.isoformat()
    return {
        "period": period,
        "start": start_day if start_day else (rows[0]["day"] if rows else today_day),
        "end": end_day,
        "calendar": {
            "min_day": await asyncio.to_thread(history.first_day, today_day),
            "max_day": today_day,
        },
        "timezone": zone,
        "sample_hour": DAILY_SAMPLE_HOUR,
        "samples": rows,
        "latest": latest,
    }


def register(app, engine, timezone):
    """Compose read-only HTTP routes and daily collection around the app-owned database."""
    history = StorageHistory(engine)

    def measure():
        """Pair capacity with its UTC completion time before returning to the HTTP event loop."""
        usage = storage_capacity.storage_usage(engine)
        return usage, datetime.now(UTC).isoformat(timespec="microseconds")

    async def read_capacity():
        """Measure live capacity off the event loop without retaining an extra history point."""
        usage, observed_at = await asyncio.to_thread(measure)
        return {**asdict(usage), "status": usage.status, "observed_at": observed_at}

    async def capacity(_request):
        """Serve the live capacity snapshot through the app UI."""
        return web.json_response(await read_capacity(), headers={"Cache-Control": "no-store"})

    async def read_history(period, requested_days=None):
        """Read growth for the selected period using the installation calendar."""
        zone = timezone()
        if zone:
            return await _history_projection(history, period, requested_days, zone)
        return {
            "period": period,
            "start": None,
            "end": None,
            "timezone": None,
            "sample_hour": DAILY_SAMPLE_HOUR,
            "samples": [],
            "latest": None,
        }

    async def observations(request):
        """Return a bounded calendar window without exposing connection credentials or paths."""
        try:
            period, requested_days = _history_request(request.query)
            document = await read_history(period, requested_days)
            return web.json_response(document, headers={"Cache-Control": "no-store"})
        except (OSError, ValueError, TypeError, KeyError) as error:
            message = request_error_message(
                error,
                logger=_LOGGER,
                operation="Read database growth",
                safe_messages=(INVALID_PERIOD, INVALID_HISTORY_RANGE),
                fallback="Database history unavailable. Check the database connection and refresh.",
            )
            return web.json_response(
                {"error": message},
                status=400 if message in (INVALID_PERIOD, INVALID_HISTORY_RANGE) else 503,
                headers={"Cache-Control": "no-store"},
            )

    async def lifecycle(_app):
        """Drain a running SQL write before the shared repository closes during shutdown or migration."""

        async def collect():
            """Refresh on startup, then retry durable writes without exposing private errors."""
            diagnostics = BackgroundLog(_LOGGER, "Daily database measurement")
            startup = True
            while True:
                try:
                    zone = timezone()
                    if startup and zone:
                        cancellation = await complete_write(
                            history.refresh, lambda: datetime.now(UTC), zone
                        )
                        startup = False
                    else:
                        cancellation = await complete_write(
                            history.sample, lambda: datetime.now(UTC), zone
                        )
                    if cancellation is not None:
                        raise cancellation
                    diagnostics.success("Daily database measurement worker is available.")
                except (OSError, ValueError, TypeError, KeyError):
                    stopping = asyncio.current_task().cancelling()
                    diagnostics.exception(
                        "Database growth history may have a gap. Live capacity and planning remain available.",
                        retry_seconds=None if stopping else SAMPLE_POLL_SECONDS,
                    )
                    if stopping:
                        raise asyncio.CancelledError from None
                await asyncio.sleep(SAMPLE_POLL_SECONDS)

        worker = asyncio.create_task(collect())
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    app[STORAGE_CAPACITY] = read_capacity
    app[STORAGE_HISTORY] = read_history
    app.router.add_get("/v1/storage", capacity)
    app.router.add_get("/v1/storage/history", observations)
    app.cleanup_ctx.append(lifecycle)
