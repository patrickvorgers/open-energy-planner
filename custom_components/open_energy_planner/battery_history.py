"""Read aligned hourly battery meter and SoC observations from Home Assistant Recorder."""

import asyncio
import logging
from collections import Counter
from datetime import timedelta
from functools import partial

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .appliance_raw_history import RecorderQueryUnavailable, consume, recorder_result
from .recorder_batches import finite_recorder_number

_LOGGER = logging.getLogger(__name__)
_LOOKBACK = timedelta(days=365)
_MAX_BATTERIES = 16
_ROWS_PER_CHUNK = 31 * 24
_QUERY_TIMEOUT_SECONDS = 15
_QUERY_KEY = "open_energy_planner_battery_history_query"
_ENERGY_FIELDS = ("charge_energy_entity", "energy_entity")


def _readings(rows, field):
    """Keep actual meter readings, allowing the app to detect counter resets."""
    return {
        int(row["end"]): round(row[field], 5)
        for row in rows
        if finite_recorder_number(row.get(field))
    }


def _supports_battery_statistics(metadata, meters):
    """Require cumulative energy counters and a percentage SoC channel."""
    charge, discharge, soc = meters
    if soc not in metadata or metadata[soc][1]["unit_of_measurement"] != "%":
        return False
    return all(
        meter in metadata
        and metadata[meter][1]["has_sum"]
        and metadata[meter][1]["unit_of_measurement"] in ("Wh", "kWh", "MWh")
        for meter in (charge, discharge)
    )


def _soc_range(row):
    """Retain measured bounds without inferring stability from an average."""
    minimum, maximum = row.get("min"), row.get("max")
    if (
        finite_recorder_number(minimum)
        and finite_recorder_number(maximum)
        and 0 <= minimum <= maximum <= 100
    ):
        return [minimum, maximum]
    return None


def _battery_rows(hass, meters, start, end):
    """Read only explicitly paired Energy meters and their configured SoC sensor."""
    metadata = get_metadata(hass, statistic_ids=set(meters))
    if not _supports_battery_statistics(metadata, meters):
        return []
    charge, discharge, soc = meters
    energy = statistics_during_period(
        hass, start, end, {charge, discharge}, "hour", {"energy": "kWh"}, {"state"}
    )
    percentage = statistics_during_period(hass, start, end, {soc}, "hour", None, {"min", "max"})
    counts_in = _readings(energy.get(charge, []), "state")
    counts_out = _readings(energy.get(discharge, []), "state")
    levels = {int(row["end"]): _soc_range(row) for row in percentage.get(soc, [])}
    lower, upper = int(start.timestamp()), int(end.timestamp())
    return [
        [instant, levels[instant], counts_in[instant], counts_out[instant]]
        for instant in sorted(counts_in.keys() & counts_out.keys() & levels.keys())
        if lower < instant <= upper
        and instant % 3600 == 0
        and min(counts_in[instant], counts_out[instant]) >= 0
    ]


def _read_history(hass, batteries, end):
    """Bound Recorder work and return compact observations for eligible batteries."""
    history = []
    energy_assignments = Counter(
        battery.get(field) for battery in batteries for field in _ENERGY_FIELDS
    )
    for battery in batteries[:_MAX_BATTERIES]:
        meters = tuple(battery.get(field) for field in (*_ENERGY_FIELDS, "soc_entity"))
        if (
            battery.get("capacity_kwh")
            and all(meters)
            and len(set(meters)) == 3
            and all(energy_assignments[meter] == 1 for meter in meters[:2])
        ):
            rows = _battery_rows(hass, meters, end - _LOOKBACK, end)
            history.extend(
                {"meter": meters[1], "rows": rows[offset : offset + _ROWS_PER_CHUNK]}
                for offset in range(0, len(rows), _ROWS_PER_CHUNK)
            )
    return history


def _release_query(hass, future):
    """Drain errors and release the physical query slot after the worker settles."""
    consume(future)
    if hass.data.get(_QUERY_KEY) is future:
        hass.data.pop(_QUERY_KEY)


async def battery_setup_history(hass, batteries):
    """Bound the optional read without obstructing setup when Recorder is unavailable."""
    if not batteries or "recorder" not in hass.config.components:
        return []
    previous = hass.data.get(_QUERY_KEY)
    if previous is not None and not previous.done():
        return []
    end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    try:
        read = get_instance(hass).async_add_executor_job(_read_history, hass, batteries, end)
    except (KeyError, RuntimeError) as error:
        _LOGGER.debug(
            "Could not schedule optional battery efficiency history (%s).", type(error).__name__
        )
        return []
    future = asyncio.ensure_future(read)
    hass.data[_QUERY_KEY] = future
    future.add_done_callback(partial(_release_query, hass))
    try:
        return await recorder_result(
            asyncio.wait_for(asyncio.shield(future), _QUERY_TIMEOUT_SECONDS)
        )
    except TimeoutError:
        _LOGGER.debug("Optional battery efficiency history timed out.")
    except RecorderQueryUnavailable:
        _LOGGER.debug("Optional battery efficiency history unavailable.")
    return []
