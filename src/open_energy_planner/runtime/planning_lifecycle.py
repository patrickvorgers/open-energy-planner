"""Run the app's planning clocks and persist explicit enable intent."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.planning import InputSnapshot, PlanningCoordinator
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    from .settings_reads import ApplicationStateLock

MAX_REQUEST_ID_LENGTH = 128


@dataclass(frozen=True, kw_only=True)
class PlanningLifecycle:
    """Own planning startup, live scheduling and explicit command enablement."""

    planner: PlanningCoordinator
    live: LiveInputs | None
    capture: Callable[[], InputSnapshot]
    lock: ApplicationStateLock
    repository: SqlPlanRepository
    publish_status: Callable[[], None]
    save_state: Callable[[], Awaitable[None]]
    tick_appliances: Callable[[], Awaitable[None]]

    async def startup(self, _app):
        """Start synthetic planning while live mode waits for matching measurements."""
        if not self.live:
            self.planner.submit(self.capture())

    async def cleanup(self, _app):
        """Drain the app's live clock and appliance ticks before closing the planner."""
        schedule = asyncio.create_task(self.live.run(self.lock)) if self.live else None
        appliance_clock = asyncio.create_task(self.tick_appliances())
        try:
            yield
        finally:
            tasks = [task for task in (schedule, appliance_clock) if task is not None]
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await self.planner.close()

    async def enabled(self, request):
        """Persist explicit enable intent and replan once per new resume request."""
        body = await request.json()
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            raise web.HTTPBadRequest(text="enabled must be boolean")
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= MAX_REQUEST_ID_LENGTH:
            raise web.HTTPBadRequest(text="A control request identifier is required")
        async with self.lock:
            if body["enabled"] and request_id != self.repository.state["last_control_id"]:
                if self.live:
                    await self.live.refresh_async(force=True)
                else:
                    self.planner.submit(self.capture())
            self.repository.state["enabled"] = body["enabled"]
            self.repository.state["last_control_id"] = request_id
            self.publish_status()
            await self.save_state()
            return web.json_response(
                {
                    "accepted": True,
                    "enabled": self.repository.state["enabled"],
                    "request_id": request_id,
                }
            )
