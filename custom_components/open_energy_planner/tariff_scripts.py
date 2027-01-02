"""Execute requested pricing scripts using Home Assistant's action response API."""

import asyncio
import logging
from datetime import datetime
from re import fullmatch
from time import monotonic

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry

_LOGGER = logging.getLogger(__name__)
QUARTER_SECONDS = 15 * 60
MAX_REQUEST_QUARTERS = 200
MAX_DISCOVERED_SCRIPTS = 1024
MAX_JOBS_PER_POLL = 2
SCRIPT_ACTION_TIMEOUT_SECONDS = 15
WATCH_RETRY_SECONDS = 15
# Retain acknowledgements longer than the app can offer a request.
ACKNOWLEDGEMENT_SECONDS = 120


def _script_period(job):
    """Return a bounded pair of aligned timestamps with explicit UTC offsets."""
    start, end = job.get("start"), job.get("end")
    first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
    if first.utcoffset() is None or last.utcoffset() is None:
        raise ValueError("A tariff request needs explicit UTC offsets")
    first_second, last_second = first.timestamp(), last.timestamp()
    if any(value % QUARTER_SECONDS for value in (first_second, last_second)):
        raise ValueError("A tariff request needs quarter-aligned boundaries")
    if not 0 < last_second - first_second <= MAX_REQUEST_QUARTERS * QUARTER_SECONDS:
        raise ValueError("Tariff request duration is outside its supported range")
    return {"start": start, "end": end}


def _valid_job(job):
    """Reject malformed or unbounded request identities before deduplication."""
    if not isinstance(job, dict):
        return False
    request_id = job.get("request_id")
    return isinstance(request_id, str) and fullmatch(r"[a-f0-9]{32}", request_id) is not None


class TariffScriptBridge:
    """Run bounded tariff work independently of command polling."""

    def __init__(self, hass):
        """Keep process-local peer work and deduplicate acknowledged action requests."""
        self.hass = hass
        self.task = None
        self.watch_task = None
        self.completed = {}

    def start_watch(self, work, client):
        """Listen for explicit tests independently of the general service exchange."""
        if self.watch_task is not None or not isinstance(work, dict):
            return
        self.watch_task = self.hass.async_create_background_task(
            self.watch(client), "OEP tariff test watch"
        )

    async def watch(self, client):
        """Read fresh test work after any existing script transfer has settled."""
        cursor = None
        while True:
            try:
                cursor, jobs = await client.watch_tariff_test(cursor)
            except (ClientError, TimeoutError, ValueError, TypeError):
                cursor = None
                await asyncio.sleep(WATCH_RETRY_SECONDS)
                continue
            if jobs and self.task is not None and not self.task.done():
                await asyncio.shield(self.task)
                cursor = None
                continue
            self.start({"jobs": jobs}, client)

    def start(self, work, client):
        """Start one task without occupying the observation coordinator."""
        if not isinstance(work, dict) or self.task is not None and not self.task.done():
            return
        pending = self._pending_jobs(work.get("jobs", []))
        discover = work.get("discover") is True
        if pending or discover:
            self.task = self.hass.async_create_background_task(
                self.transfer(discover, pending, client), "OEP tariff scripts"
            )

    def _pending_jobs(self, jobs):
        """Deduplicate overlapping watch and service responses for the request lifetime."""
        if not isinstance(jobs, list) or len(jobs) > MAX_JOBS_PER_POLL:
            return ()
        offers = {job["request_id"]: job for job in jobs if _valid_job(job)}
        now = monotonic()
        self.completed = {
            request_id: expires for request_id, expires in self.completed.items() if expires > now
        }
        return tuple(offers[key] for key in offers if key not in self.completed)

    async def close(self):
        """Cancel and drain the tariff work on integration unload."""
        tasks = [task for task in (self.watch_task, self.task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def transfer(self, discover, jobs, client):
        """Report script names and return each response to the matching peer request."""
        try:
            if discover is True:
                rows = [
                    {"entity_id": state.entity_id, "name": state.name[:200]}
                    for state in self.hass.states.async_all("script")[:MAX_DISCOVERED_SCRIPTS]
                    if state.state not in {"unknown", "unavailable"}
                ]
                await client.request(
                    "POST",
                    "/v1/ha/tariff-scripts",
                    {"scripts": rows, "currency": self.hass.config.currency},
                )
            for job in jobs:
                request_id = job["request_id"]
                reply = await self.call(job)
                await client.request(
                    "POST", "/v1/ha/tariff-scripts", {"request_id": request_id, "response": reply}
                )
                self.completed[request_id] = monotonic() + ACKNOWLEDGEMENT_SECONDS
        except (ClientError, TimeoutError, ValueError, TypeError):
            # The shared app client owns request failure, retry and recovery logging.
            _LOGGER.debug("Tariff script transfer will retry on a subsequent request.")

    async def call(self, job):
        """Call only a registered script action and request its response data."""
        if job.get("currency") != self.hass.config.currency:
            return None
        action = self._registered_script(job.get("entity_id"))
        if action is None:
            return None
        try:
            period = _script_period(job)
            async with asyncio.timeout(SCRIPT_ACTION_TIMEOUT_SECONDS):
                return await self.hass.services.async_call(
                    "script", action, period, blocking=True, return_response=True
                )
        except (HomeAssistantError, TimeoutError, ValueError, TypeError, OverflowError):
            return None

    def _registered_script(self, entity):
        """Resolve only a reachable, named Home Assistant script action."""
        if not isinstance(entity, str) or not fullmatch(r"script\.[a-z0-9_]{1,120}", entity):
            return None
        entry = entity_registry.async_get(self.hass).async_get(entity)
        action = entry.unique_id if entry is not None else entity.removeprefix("script.")
        if not fullmatch(r"[a-z0-9_]{1,120}", action) or action in {
            "turn_on",
            "turn_off",
            "toggle",
            "reload",
        }:
            return None
        if self.hass.states.get(entity) is None or not self.hass.services.has_service(
            "script", action
        ):
            return None
        return action
