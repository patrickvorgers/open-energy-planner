"""Read observed curtailment states without executing or inferring physical commands."""

import asyncio
import logging
from datetime import datetime, timedelta
from functools import partial

from aiohttp import ClientError
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.util import dt as dt_util

from .client import AuthenticationError, InstallationMismatchError, ReleaseMismatchError
from .recorder_evidence import retained_feedback_bounds

MAX_FEEDBACK_READINGS = 10000
MAX_FEEDBACK_RANGE_DAYS = 367
FEEDBACK_TIMEOUT_SECONDS = 20
FEEDBACK_RETRY_SECONDS = 300
_LOGGER = logging.getLogger(__name__)


def feedback_value(value):
    """Admit only explicit on/off or boolean-like sensor states. Unknown stays unknown."""
    if value in ("on", "true", "1"):
        return True
    if value in ("off", "false", "0"):
        return False
    return None


def recorder_observations(hass, start, end, entity):
    """Keep the bounded first raw observation and native transitions under one executor owner."""
    first, covered = retained_feedback_bounds(hass, start, end, entity)
    states = state_changes_during_period(
        hass,
        # Recorder uses a strict lower SQL bound. Retain an exact cursor observation.
        start - timedelta(microseconds=1),
        end,
        entity,
        no_attributes=True,
        limit=MAX_FEEDBACK_READINGS + 1,
        include_start_time_state=False,
    )
    if first is not None:
        states.setdefault(entity, []).append(first)
    return states, covered


async def _read_recorder_feedback(hass, entity, read_observations, pending_reads):
    """Own the native read until completion, even when the caller's deadline expires."""
    pending_reads = pending_reads if pending_reads is not None else {}
    if entity in pending_reads and not pending_reads[entity].done():
        raise RuntimeError("Solar feedback Recorder read is still running")

    def completed(query):
        """Release native-work ownership only when the executor really finishes, even after timeout."""
        if not query.cancelled():
            query.exception()
        if pending_reads.get(entity) is query:
            pending_reads.pop(entity)

    recorder = get_instance(hass)
    async with asyncio.timeout(FEEDBACK_TIMEOUT_SECONDS):
        await recorder.async_block_till_done()
        query = asyncio.ensure_future(recorder.async_add_executor_job(read_observations))
        pending_reads[entity] = query
        query.add_done_callback(completed)
        return await asyncio.shield(query)


def _normalize_readings(observations, start, end, covered):
    """Preserve unknown coverage and resume at the first observation outside the page."""
    readings = {}
    for state in observations:
        at = state.last_updated
        if start <= at < end:
            value = feedback_value(state.state)
            if at in readings and readings[at] != value:
                value = None
            readings[at] = value
    if not covered and start not in readings:
        readings[start] = None
    ordered = sorted(readings.items())
    if len(ordered) > MAX_FEEDBACK_READINGS:
        end = ordered[MAX_FEEDBACK_READINGS][0]
        ordered = ordered[:MAX_FEEDBACK_READINGS]
    return ordered, end


async def capture(hass, request, *, pending_reads=None):
    """Read one indexed sensor history increment, preserving actual observation timestamps."""
    start, end = (datetime.fromisoformat(request[key]) for key in ("start", "end"))
    entity = request["entity_id"]
    if (
        not entity.startswith(("binary_sensor.", "sensor."))
        or not 0 < (end - start).total_seconds() <= MAX_FEEDBACK_RANGE_DAYS * 24 * 3600
    ):
        raise ValueError("Invalid curtailment feedback request")

    read_observations = partial(recorder_observations, hass, start, end, entity)
    states, covered = await _read_recorder_feedback(hass, entity, read_observations, pending_reads)
    observations = list(states.get(entity, ()))
    current = hass.states.get(entity)
    if current is not None:
        observations.append(current)
    ordered, end = _normalize_readings(observations, start, end, covered)
    return {
        "configuration_version": request["configuration_version"],
        "start": request["start"],
        "feedback": {
            "entity_id": entity,
            "checked_until": end.isoformat(),
            "readings": [[at.isoformat(), value] for at, value in ordered],
        },
    }


def _next_feedback_request(requests, pending_reads, attempts, now):
    """Choose the first source with no native read still running whose request is due."""
    for request in requests:
        entity = request["entity_id"]
        if entity in pending_reads:
            continue
        previous = attempts.get(entity)
        if previous is None or previous[0] != request["start"]:
            return request
        if (now - previous[1]).total_seconds() >= FEEDBACK_RETRY_SECONDS:
            return request
    return None


async def _send_feedback(coordinator, request):
    """Send only normalized evidence. A failed read never extends checked coverage."""
    try:
        body = await capture(
            coordinator.hass, request, pending_reads=coordinator.solar_feedback_reads
        )
        await coordinator.client.request("POST", "/v1/solar/feedback", body)
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, RuntimeError, ValueError, TypeError, KeyError):
        _LOGGER.debug(
            "Solar curtailment feedback could not be refreshed. Previously checked history is retained. Retrying in five minutes."
        )


async def synchronize(coordinator, snapshot):
    """Keep Recorder reads off the command synchronization path and consume completed tasks once."""
    previous = coordinator.solar_feedback_task
    if coordinator.closed or previous and not previous.done():
        return
    coordinator.solar_feedback_task = None
    if previous and not previous.cancelled():
        previous.result()
    now = dt_util.utcnow()
    request = _next_feedback_request(
        snapshot.get("solar", {}).get("feedback_requests", ()),
        coordinator.solar_feedback_reads,
        coordinator.solar_feedback_attempts,
        now,
    )
    if coordinator.closed or not request:
        return
    coordinator.solar_feedback_attempts[request["entity_id"]] = (request["start"], now)
    coordinator.solar_feedback_task = coordinator.hass.async_create_background_task(
        _send_feedback(coordinator, request), "OEP solar curtailment feedback"
    )
