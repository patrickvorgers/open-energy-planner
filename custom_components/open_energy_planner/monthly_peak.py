"""Capture available full quarters from the Home Assistant Energy import counters."""

import asyncio
from datetime import UTC, datetime
from math import isfinite

from homeassistant.components.recorder import get_instance

from .settlement import (
    CAPTURE_TIMEOUT_SECONDS,
    MAX_CAPTURE_INTERVALS,
    QUARTER_SECONDS,
    STATISTIC_SECONDS,
    _recorder_endpoints,
)


def quarter_import(datasets, imports, start):
    """Return the cumulative delta only when all import meters prove both quarter boundaries."""
    values = []
    for identity in imports:
        rows = datasets.get(identity, {})
        left, right = rows.get(start), rows.get(start + QUARTER_SECONDS)
        if left is None or right is None:
            return None
        delta = right["sum"] - left["sum"]
        if not isfinite(delta) or delta < 0:
            return None
        values.append(delta)
    return sum(values)


def _capture(hass, request):
    """Read only fine statistics and keep gaps separate from zero consumption."""
    start, end, imports = request["start"], request["end"], request["imports"]
    seconds = end - start
    if not 0 < seconds <= MAX_CAPTURE_INTERVALS * QUARTER_SECONDS or seconds % QUARTER_SECONDS:
        raise ValueError("Invalid monthly peak history request")
    _, ((rows, _),) = _recorder_endpoints(
        hass,
        imports,
        datetime.fromtimestamp(start, UTC),
        datetime.fromtimestamp(end, UTC),
        periods=(("5minute", STATISTIC_SECONDS),),
    )
    return {
        **request,
        "quarter_kwh": [
            quarter_import(rows, imports, instant) for instant in range(start, end, QUARTER_SECONDS)
        ],
    }


class MonthlyPeakBridge:
    """Run optional recorder work after delivering current HA control decisions."""

    def __init__(self, hass):
        """Use the normal Recorder executor for optional grid evidence."""
        self.hass = hass

    async def capture(self, request):
        """Read a single bounded window and never fall back to hourly sums."""
        if "recorder" not in self.hass.config.components:
            return None
        try:
            return await asyncio.wait_for(
                get_instance(self.hass).async_add_executor_job(_capture, self.hass, request),
                CAPTURE_TIMEOUT_SECONDS,
            )
        except Exception as error:
            raise ValueError("Monthly peak history could not be read") from error
