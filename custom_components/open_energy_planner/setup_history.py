"""Read shared start/end energy sums for setup through native Recorder APIs."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .battery_history import battery_setup_history
from .recorder_batches import channel_batches, finite_recorder_number

SECONDS_PER_DAY = 86400
HISTORY_TIMEOUT_SECONDS = 15

SETUP_HISTORY_LOOKBACK_DAYS = 365
SETUP_SUM_ENDPOINTS = 2
HOURLY_STATISTIC_PERIOD = timedelta(hours=1)

_MANUAL_ESTIMATE_GUIDANCE = (
    "Setup continues without Recorder history. You can enter an annual estimate manually."
)
_LOGGER = logging.getLogger(__name__)


async def setup_histories(hass, suggestions, *, enabled):
    """Collect optional Energy setup evidence without changing the saved configuration."""
    if not enabled:
        return {"history": []}
    summary = {"history": await setup_history(hass, suggestions["terms"])}
    if suggestions["energy_status"] == "ready" and suggestions["batteries"]:
        summary["battery_history"] = await battery_setup_history(hass, suggestions["batteries"])
    return summary


def _has_energy_sums(hass, ids):
    """Require convertible cumulative statistics for every selected meter."""
    metadata = {}
    for batch in channel_batches(ids):
        metadata.update(get_metadata(hass, statistic_ids=set(batch)))
    return all(
        entity in metadata
        and metadata[entity][1]["has_sum"]
        and metadata[entity][1]["unit_of_measurement"] in ("Wh", "kWh", "MWh")
        for entity in ids
    )


def _midnight_sums(hass, ids, start, end):
    """Keep only finite UTC midnight sums in kWh for the completed hour's end."""
    rows = {}
    for batch in channel_batches(ids):
        rows.update(
            statistics_during_period(
                hass, start, end, set(batch), "hour", {"energy": "kWh"}, {"sum"}
            )
        )
    return {
        entity: {
            row["end"]: row["sum"]
            for row in rows.get(entity, [])
            if finite_recorder_number(row.get("sum")) and row["end"] % SECONDS_PER_DAY == 0
        }
        for entity in ids
    }


def _read_common_endpoints(hass, ids, start, end):
    """Probe the year boundaries before scanning for the widest shared coverage."""
    if not _has_energy_sums(hass, ids):
        return []

    points = {entity: {} for entity in ids}
    for boundary in (start, end):
        for entity, values in _midnight_sums(
            hass, ids, boundary - HOURLY_STATISTIC_PERIOD, boundary
        ).items():
            points[entity].update(values)
    if any(len(values) != SETUP_SUM_ENDPOINTS for values in points.values()):
        points = _midnight_sums(hass, ids, start - HOURLY_STATISTIC_PERIOD, end)
    common = set.intersection(*(set(values) for values in points.values()))
    if len(common) < SETUP_SUM_ENDPOINTS:
        return []
    first, last = min(common), max(common)
    return [
        {
            "entity_id": entity,
            "points": [[instant, points[entity][instant]] for instant in (first, last)],
        }
        for entity in sorted(ids)
    ]


async def setup_history(hass, terms):
    """Return only shared start/end sums per AC meter. The app owns annual-demand estimation.

    Probe the two year boundaries first. Missing boundaries require a bounded
    history search for the widest common period, not an assumption of zero use.
    """
    if not terms or "recorder" not in hass.config.components:
        return []
    end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=SETUP_HISTORY_LOOKBACK_DAYS)
    ids = {term["entity_id"] for term in terms}

    scheduled = False
    try:
        read = get_instance(hass).async_add_executor_job(
            _read_common_endpoints, hass, ids, start, end
        )
        scheduled = True
        return await asyncio.wait_for(read, HISTORY_TIMEOUT_SECONDS)
    except TimeoutError:
        _LOGGER.debug("Setup history timed out. %s", _MANUAL_ESTIMATE_GUIDANCE)
    except Exception as error:
        # The rest of the setup catalogue remains usable even if Recorder fails.
        if not scheduled and isinstance(error, (KeyError, RuntimeError)):
            _LOGGER.debug(
                "Recorder cannot schedule setup history (%s). %s",
                type(error).__name__,
                _MANUAL_ESTIMATE_GUIDANCE,
            )
        else:
            evidence = (
                RuntimeError,
                RuntimeError("Optional Recorder history is unavailable"),
                error.__traceback__,
            )
            _LOGGER.debug(
                "Optional setup history read failed (%s). %s",
                type(error).__name__,
                _MANUAL_ESTIMATE_GUIDANCE,
                exc_info=evidence,
            )
    return []
