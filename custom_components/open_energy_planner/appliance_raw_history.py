"""Collect bounded original Recorder states while retaining physical executor ownership after timeout."""

import asyncio
import json
import logging
from datetime import timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_last_state_changes
from homeassistant.util import dt as dt_util
from sqlalchemy.exc import SQLAlchemyError

MAX_RAW_STATES = 2048
MAX_RAW_BYTES = 512 * 1024
RAW_WINDOW_HOURS = 14
RAW_QUERY_TIMEOUT_SECONDS = 20
_LOGGER = logging.getLogger(__name__)


def consume(future):
    """Drain completed executor failures without cancelling the underlying Recorder query."""
    if not future.cancelled():
        future.exception()


def _read_raw_states(hass, entity, power_entity):
    """Use Recorder's native row limit before materializing state attributes."""
    result = {}
    for identity in (entity, power_entity):
        result[identity] = [
            {
                "at": state.last_updated.isoformat(),
                "state": state.state,
                "unit": state.attributes.get("unit_of_measurement"),
            }
            for state in get_last_state_changes(hass, MAX_RAW_STATES + 1, identity).get(
                identity, []
            )
        ]
    return result


async def capture(coordinator, entity, power_entity, synthetic):
    """Read at most N+1 native states per selected sensor, with no unbounded pagination.

    HA's native query applies a SQL row limit before materializing attributes.
    It retains attribute-only state updates and original timestamps. A carry-in
    state stays at its original time, never a synthetic fresh sample. A limited
    tail does not prove coverage of the entire requested window.

    Shield the retained executor future. Cancelling/timing out this awaiter must
    not make a still-running query look finished to the next history pass.
    """
    if coordinator.closed or "recorder" not in coordinator.hass.config.components:
        return None
    future = _admit_raw_query(coordinator, entity, power_entity)
    if future is None:
        return None
    result = await _await_raw_query(future)
    if result is None or coordinator.closed:
        return None
    return _bounded_history(coordinator, (entity, power_entity), synthetic, result)


def _admit_raw_query(coordinator, entity, power_entity):
    """Retain one physical Recorder query until it has actually settled."""
    previous = getattr(coordinator, "appliance_raw_history_future", None)
    if previous is not None and not previous.done():
        return None
    if previous is not None:
        consume(previous)

    future = get_instance(coordinator.hass).async_add_executor_job(
        _read_raw_states, coordinator.hass, entity, power_entity
    )
    coordinator.appliance_raw_history_future = future
    future.add_done_callback(consume)
    return future


class RecorderQueryUnavailable(RuntimeError):
    """Report a native Recorder storage failure without exposing database details."""


async def recorder_result(read):
    """Translate only the native Recorder storage error at the existing adapter boundary."""
    try:
        return await read
    except SQLAlchemyError:
        raise RecorderQueryUnavailable("Recorder query unavailable") from None


async def _await_raw_query(future):
    """A cancelled observer or elapsed timeout leaves the retained native query admitted."""
    try:
        result = await recorder_result(
            asyncio.wait_for(asyncio.shield(future), RAW_QUERY_TIMEOUT_SECONDS)
        )
    except TimeoutError:
        return None
    except RecorderQueryUnavailable:
        _LOGGER.debug(
            "Raw appliance Recorder query unavailable. Retaining statistics and continuing historical scan. Retrying on the next history refresh"
        )
        return None
    return result


def _window_states(rows, start, end):
    """Keep the latest original carry-in and subsequent observations within the window."""
    carry_in = []
    selected = []
    for row in sorted(rows, key=lambda row: row["at"]):
        at = dt_util.parse_datetime(row["at"])
        if at < start:
            carry_in = [row]
        elif at <= end:
            selected.append(row)
    return carry_in + selected


def _reported_at(hass, identity, rows):
    """Report freshness only from a current HA state with the last recorded value and unit."""
    current = hass.states.get(identity)
    if not rows or current is None:
        return None
    last = rows[-1]
    measured = (current.state, current.attributes.get("unit_of_measurement"))
    if measured != (last["state"], last["unit"]):
        return None
    return current.last_reported.isoformat()


def _bounded_history(coordinator, pair, synthetic, result, *, observation_only=False):
    """Build the raw history report using native timestamps and a hard wire-size limit."""
    entity, power_entity = pair
    end = dt_util.utcnow()
    start = end - timedelta(hours=RAW_WINDOW_HOURS)
    energy, power = result[entity], result[power_entity]
    energy_states = _window_states(energy, start, end)
    power_states = _window_states(power, start, end)

    body = {
        "observer_session": coordinator.appliance_observer_session,
        "entity_id": entity,
        "power_entity": power_entity,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "energy_states": energy_states,
        "power_states": power_states,
        "energy_reported_at": _reported_at(coordinator.hass, entity, energy_states),
        "power_reported_at": _reported_at(coordinator.hass, power_entity, power_states),
        "limited": max(len(energy), len(power)) > MAX_RAW_STATES,
        "synthetic": synthetic,
    }
    if observation_only:
        body["observation_only"] = True
    if len(json.dumps(body, allow_nan=False).encode()) > MAX_RAW_BYTES:
        return None
    return body
