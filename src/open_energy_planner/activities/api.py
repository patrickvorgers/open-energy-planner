"""Authenticated activity history and cursor-based live subscriptions."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web

from ..storage.adapters.activities import ActivityStore
from .events import Events, Outcome

EVENTS = web.AppKey("events", Events)
ACTIVITY_DAY = web.AppKey("activity_day", Callable)


def _history_before(value):
    """Normalize the exclusive page cursor without losing tied execution identities."""
    if not value:
        return value
    stamp, identity = value.split("|", 1)
    parsed = datetime.fromisoformat(stamp)
    if (
        parsed.utcoffset() is None
        or len(identity) != 32
        or any(character not in "0123456789abcdef" for character in identity)
    ):
        raise ValueError("Invalid cursor")
    return parsed.astimezone(UTC).isoformat(), identity


def _history_window(day, limit, now, zone):
    """Convert both local midnights separately so daylight-saving days keep their actual length."""
    selected = date.fromisoformat(day) if day is not None else now.astimezone(zone).date()
    limit = int(limit)
    if not 1 <= limit <= 100:
        raise ValueError("Invalid page size")
    start = datetime.combine(selected, time(), zone).astimezone(UTC)
    end = datetime.combine(selected + timedelta(days=1), time(), zone).astimezone(UTC)
    return selected, start, end, limit


def register(app, engine, notifications, timezone):
    """Compose global state after the archive lifecycle and before all domain workers."""
    store = ActivityStore(engine)
    events = Events(store)
    app[EVENTS] = events
    subscribed = asyncio.Event()
    subscribers = 0
    closing = False

    async def shutdown(_app):
        """Release long polls before HTTP shutdown waits for active handlers."""
        nonlocal closing
        closing = True
        events.publish("shutdown", {})

    app.on_shutdown.append(shutdown)

    async def lifecycle(_app):
        """Recover unfinished work before workers start. Stop after all producers have drained."""
        events.loop = asyncio.get_running_loop()
        try:
            events.failed, events.sequence = await asyncio.to_thread(store.restart, events.clock())
        except (OSError, ValueError, KeyError, TypeError):
            events.history_available = False
            events.lost_updates = 1

        async def notices():
            """Bridge existing read-only business sources without deriving notifications from history."""
            while True:
                await subscribed.wait()
                events.notices(notifications.document())
                await asyncio.sleep(1)

        task = asyncio.create_task(notices())

        async def retention():
            """Keep physical retention bounded even without new work or connected users."""
            while True:
                await asyncio.sleep(3600)
                await events.prune()

        pruning = asyncio.create_task(retention())
        try:
            yield
        finally:
            task.cancel()
            pruning.cancel()
            with suppress(asyncio.CancelledError):
                await task
            with suppress(asyncio.CancelledError):
                await pruning
            for identity in tuple(events.running):
                await events.finish(
                    identity,
                    Outcome.INTERRUPTED,
                    "Stopped before a definitive outcome was recorded.",
                )
            await events.close()

    async def read_day(*, day=None, limit=100, before=None, kind=None, flush=False):
        """Use installation-local days, including DST. History pages are bounded to 100 executions."""
        zone_name = timezone()
        if not zone_name:
            raise web.HTTPConflict(text="Home Assistant timezone is not available yet")
        zone = await asyncio.to_thread(ZoneInfo, zone_name)
        now = events.clock()
        try:
            selected, start, end, limit = _history_window(day, limit, now, zone)
            before = _history_before(before)
        except (ValueError, OverflowError):
            raise web.HTTPBadRequest(
                text="Choose a valid day, page size and activity cursor"
            ) from None
        start = max(start, now - timedelta(days=7))
        if kind is not None and not 1 <= len(kind) <= 128:
            raise web.HTTPBadRequest(text="Invalid activity type")
        try:
            if flush:
                await events.flush()
            rows = await asyncio.to_thread(store.read, start, end, before, limit + 1, kind)
        except (OSError, ValueError):
            raise web.HTTPServiceUnavailable(text="Activity history is unavailable") from None
        return {
            "day": selected.isoformat(),
            "timezone": zone_name,
            "activities": rows[:limit],
            "next": f"{rows[limit - 1]['started_at']}|{rows[limit - 1]['id']}"
            if len(rows) > limit
            else None,
        }

    async def history(request):
        """Return the browser history page after draining pending activity writes."""
        # A later publication may not be visible to this database read.
        cursor = events.activity_cursor
        result = await read_day(
            day=request.query.get("day"),
            limit=request.query.get("limit", "100"),
            before=request.query.get("before"),
            kind=request.query.get("kind"),
            flush=True,
        )
        return web.json_response(
            {**result, "activity_cursor": cursor}, headers={"Cache-Control": "no-store"}
        )

    async def subscribe(request):
        """A bounded long poll accepts bearer headers and keeps credentials out of URLs."""
        nonlocal subscribers
        if closing:
            raise web.HTTPServiceUnavailable(text="Restart in progress")
        cursor = request.query.get("cursor")
        if cursor is not None and len(cursor) > 96:
            raise web.HTTPBadRequest(text="Invalid event cursor")
        subscribers += 1
        subscribed.set()
        try:
            return web.json_response(
                await events.subscribe(cursor), headers={"Cache-Control": "no-store"}
            )
        finally:
            subscribers -= 1
            if not subscribers:
                subscribed.clear()

    app.cleanup_ctx.append(lifecycle)
    app[ACTIVITY_DAY] = read_day
    app.router.add_get("/v1/activities", history)
    app.router.add_get("/v1/events", subscribe)
    return events
