"""Offer a bounded wake signal for authenticated Home Assistant plan reconciliation."""

import asyncio
import re
from contextlib import suppress
from uuid import uuid4

from aiohttp import web

WATCH_SECONDS = 20
WATCH_PATH = "/v1/ha/plan-status/watch"
_CURSOR = re.compile(r"[0-9a-f]{32}")


class PlanStatusWatch:
    """Signal state changes to the connected peer without sending command data."""

    def __init__(self):
        """Keep a fresh opaque cursor for this app process."""
        self._cursor = uuid4().hex
        self._changed = asyncio.Event()
        self._status: tuple | None = None
        self._closing = False

    def publish(self, status: tuple):
        """Wake existing requests after a new authoritative status becomes visible."""
        if self._closing or status == self._status:
            return
        self._status = status
        self._cursor = uuid4().hex
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    async def wait(self, cursor: str | None) -> str:
        """Return the current cursor after a change or bounded idle wait."""
        if cursor == self._cursor:
            with suppress(TimeoutError):
                async with asyncio.timeout(WATCH_SECONDS):
                    await self._changed.wait()
        return self._cursor

    async def shutdown(self, _app: web.Application):
        """Release pending waits before the app starts draining HTTP handlers."""
        self._closing = True
        self._changed.set()

    async def response(self, request: web.Request, *, fields=dict) -> web.Response:
        """Return the advisory cursor and any route-owned advisory fields after waking."""
        cursor = request.query.get("cursor")
        if cursor is not None and not _CURSOR.fullmatch(cursor):
            raise web.HTTPBadRequest(text="Invalid plan status cursor")
        observed = await self.wait(cursor)
        if self._closing:
            raise web.HTTPServiceUnavailable(text="Restart in progress")
        return web.json_response(
            {**fields(), "cursor": observed},
            headers={"Cache-Control": "no-store"},
        )
