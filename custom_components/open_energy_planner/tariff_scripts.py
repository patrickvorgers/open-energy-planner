"""Execute requested pricing scripts using Home Assistant's action response API."""

import asyncio
import logging
from datetime import datetime
from re import fullmatch

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)


class TariffScriptBridge:
    """Run bounded tariff work independently of command polling."""

    def __init__(self, hass):
        """Keep process-local peer work and deduplicate acknowledged action requests."""
        self.hass = hass
        self.task = None
        self.completed = set()

    def start(self, work, client):
        """Start one task without occupying the observation coordinator."""
        if not isinstance(work, dict) or self.task is not None and not self.task.done():
            return
        jobs = work.get("jobs", [])
        if not isinstance(jobs, list) or len(jobs) > 2:
            return
        seen = {job.get("request_id") for job in jobs if isinstance(job, dict)}
        self.completed.intersection_update(seen)
        pending = [
            job
            for job in jobs
            if isinstance(job, dict) and job.get("request_id") not in self.completed
        ]
        if pending or work.get("discover") is True:
            self.task = self.hass.async_create_background_task(
                self.transfer(work.get("discover"), pending, client), "OEP tariff scripts"
            )

    async def close(self):
        """Cancel and drain the tariff work on integration unload."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def transfer(self, discover, jobs, client):
        """Report script names and return each response to the matching peer request."""
        try:
            if discover is True:
                rows = [
                    {"entity_id": state.entity_id, "name": state.name[:200]}
                    for state in self.hass.states.async_all("script")[:1024]
                    if state.state not in {"unknown", "unavailable"}
                ]
                await client.request(
                    "POST",
                    "/v1/ha/tariff-scripts",
                    {"scripts": rows, "currency": self.hass.config.currency},
                )
            for job in jobs:
                request_id = job.get("request_id")
                if not isinstance(request_id, str) or not fullmatch(r"[a-f0-9]{32}", request_id):
                    continue
                reply = await self.call(job)
                self.completed.add(request_id)
                await client.request(
                    "POST", "/v1/ha/tariff-scripts", {"request_id": request_id, "response": reply}
                )
        except (ClientError, TimeoutError, ValueError, TypeError):
            _LOGGER.warning("Home Assistant tariff script transfer failed")

    async def call(self, job):
        """Call only a registered script action and request its response data."""
        entity = job.get("entity_id")
        slots = job.get("slots")
        if job.get("currency") != self.hass.config.currency:
            return None
        if (
            not isinstance(entity, str)
            or not fullmatch(r"script\.[a-z0-9_]{1,120}", entity)
            or not isinstance(slots, list)
            or not 1 <= len(slots) <= 200
        ):
            return None
        action = entity.removeprefix("script.")
        if (
            action in {"turn_on", "turn_off", "toggle", "reload"}
            or self.hass.states.get(entity) is None
            or not self.hass.services.has_service("script", action)
        ):
            return None
        try:
            for slot in slots:
                for key in ("start", "end"):
                    if datetime.fromisoformat(slot[key]).utcoffset() is None:
                        return None
            async with asyncio.timeout(15):
                return await self.hass.services.async_call(
                    "script", action, {"slots": slots}, blocking=True, return_response=True
                )
        except (HomeAssistantError, TimeoutError, ValueError, TypeError, KeyError):
            return None
