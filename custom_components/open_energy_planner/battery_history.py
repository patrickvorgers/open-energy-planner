"""Read aligned hourly battery meter and SoC observations from Home Assistant Recorder."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .recorder_batches import finite_recorder_number

_LOGGER = logging.getLogger(__name__)
_LOOKBACK = timedelta(days=30)
_MAX_BATTERIES = 16


def _readings(rows, field):
    """Keep actual meter readings, allowing the app to detect counter resets."""
    return {
        int(row["end"]): round(row[field], 5)
        for row in rows
        if finite_recorder_number(row.get(field))
    }


def _read_recorder(reader, *args, **kwargs):
    """Keep failures from the native Recorder call separate from our processing."""
    try:
        return reader(*args, **kwargs)
    except Exception as error:
        evidence = (
            RuntimeError,
            RuntimeError("Optional battery Recorder history is unavailable"),
            error.__traceback__,
        )
        _LOGGER.debug(
            "Optional battery efficiency history unavailable (%s).",
            type(error).__name__,
            exc_info=evidence,
        )
        return {}


def _battery_rows(hass, meters, start, end):
    """Read only explicitly paired Energy meters and their configured SoC sensor."""
    charge, discharge, soc = meters
    metadata = _read_recorder(get_metadata, hass, statistic_ids=set(meters))
    if soc not in metadata or metadata[soc][1]["unit_of_measurement"] != "%":
        return []
    if not all(
        meter in metadata
        and metadata[meter][1]["has_sum"]
        and metadata[meter][1]["unit_of_measurement"] in ("Wh", "kWh", "MWh")
        for meter in (charge, discharge)
    ):
        return []
    energy = _read_recorder(
        statistics_during_period,
        hass,
        start,
        end,
        {charge, discharge},
        "hour",
        {"energy": "kWh"},
        {"state"},
    )
    percentage = _read_recorder(
        statistics_during_period, hass, start, end, {soc}, "hour", None, {"mean"}
    )
    counts_in = _readings(energy.get(charge, []), "state")
    counts_out = _readings(energy.get(discharge, []), "state")
    levels = _readings(percentage.get(soc, []), "mean")
    return [
        [instant, levels[instant], counts_in[instant], counts_out[instant]]
        for instant in sorted(counts_in.keys() & counts_out.keys() & levels.keys())
        if 0 <= levels[instant] <= 100 and min(counts_in[instant], counts_out[instant]) >= 0
    ]


def _read_history(hass, batteries, end):
    """Bound Recorder work and return compact observations for eligible batteries."""
    history = {}
    for battery in batteries[:_MAX_BATTERIES]:
        meters = tuple(
            battery.get(field) for field in ("charge_energy_entity", "energy_entity", "soc_entity")
        )
        if battery.get("capacity_kwh") and all(meters) and len(set(meters)) == 3:
            rows = _battery_rows(hass, meters, end - _LOOKBACK, end)
            if rows:
                history[meters[1]] = rows
    return history


async def battery_setup_history(hass, batteries):
    """Bound the optional read without obstructing setup when Recorder is unavailable."""
    if not batteries or "recorder" not in hass.config.components:
        return {}
    end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    try:
        read = get_instance(hass).async_add_executor_job(_read_history, hass, batteries, end)
    except (KeyError, RuntimeError) as error:
        _LOGGER.debug(
            "Could not schedule optional battery efficiency history (%s).", type(error).__name__
        )
        return {}
    try:
        return await asyncio.wait_for(read, 15)
    except TimeoutError:
        _LOGGER.debug("Optional battery efficiency history timed out.")
        return {}
