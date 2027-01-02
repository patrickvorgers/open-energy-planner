"""Read original home battery states immediately before a requested calendar boundary."""

from datetime import datetime, timedelta
from math import isfinite

from homeassistant.components.recorder.history import state_changes_during_period

SAMPLE_MAX_AGE = timedelta(hours=1)
MAX_INVENTORY_DAY_HOURS = 26
MAX_READINGS_PER_SENSOR = 4096


def _boundary_sample(hass, sensor, boundary):
    """Use the last recorded state only if it is recent, valid and in percent."""
    readings = state_changes_during_period(
        hass,
        boundary - SAMPLE_MAX_AGE,
        boundary + timedelta(microseconds=1),
        sensor,
        include_start_time_state=False,
        limit=MAX_READINGS_PER_SENSOR + 1,
    ).get(sensor, ())
    if not readings or len(readings) > MAX_READINGS_PER_SENSOR:
        return None
    sample = readings[-1]
    if sample.attributes.get("unit_of_measurement") != "%":
        return None
    try:
        value = float(sample.state)
    except (ValueError, TypeError):
        return None
    if not isfinite(value) or not 0 <= value <= 100 or sample.last_updated > boundary:
        return None
    return [sample.last_updated.isoformat(), value]


def read_inventory(hass, request, now):
    """Read each unique configured SoC sensor at both completed local day edges."""
    inventory = request["battery_inventory"]
    sensors = {sensor for sensor, _capacity in (inventory["batteries"] or {}).values()}
    start, end = [datetime.fromisoformat(request[key]) for key in ("start", "end")]
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Invalid battery inventory range")
    if not timedelta(0) < end - start <= timedelta(hours=MAX_INVENTORY_DAY_HOURS) or end > now:
        raise ValueError("Invalid battery inventory range")
    return {
        "request_version": request["version"],
        "battery_inventory": {
            sensor: [_boundary_sample(hass, sensor, boundary) for boundary in (start, end)]
            for sensor in sorted(sensors)
        },
    }
