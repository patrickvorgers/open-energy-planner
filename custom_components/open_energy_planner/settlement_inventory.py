"""Read original home battery states immediately before a requested calendar boundary."""

from datetime import UTC, datetime, timedelta

from homeassistant.components.recorder.history import state_changes_during_period

from .recorder_evidence import recorder_run_start

MAX_INVENTORY_DAY_HOURS = 26
FIRST_RECORDED_INSTANT = datetime.fromtimestamp(0, UTC)


def _boundary_sample(hass, sensor, boundary, run_start):
    """Read the recorded state at the boundary without carrying it across a known outage."""
    readings = state_changes_during_period(
        hass,
        FIRST_RECORDED_INSTANT,
        boundary + timedelta(microseconds=1),
        sensor,
        include_start_time_state=False,
        descending=True,
        limit=1,
    ).get(sensor, ())
    if not readings:
        return None
    sample = readings[-1]
    if sample.attributes.get("unit_of_measurement") != "%":
        return None
    try:
        value = float(sample.state)
    except (ValueError, TypeError):
        return None
    observed = sample.last_updated
    if not 0 <= value <= 100 or not run_start <= observed <= boundary:
        return None
    return [observed.isoformat(), value]


def read_inventory(hass, request, now):
    """Read each unique configured SoC sensor at both completed local day edges."""
    inventory = request["battery_inventory"]
    sensors = {sensor for sensor, _capacity in (inventory["batteries"] or {}).values()}
    start, end = [datetime.fromisoformat(request[key]) for key in ("start", "end")]
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Invalid battery inventory range")
    if not timedelta(0) < end - start <= timedelta(hours=MAX_INVENTORY_DAY_HOURS) or end > now:
        raise ValueError("Invalid battery inventory range")
    covered = []
    if sensors:
        covered = [(boundary, recorder_run_start(hass, boundary)) for boundary in (start, end)]
    return {
        "request_version": request["version"],
        "battery_inventory": {
            sensor: [
                None if run_start is None else _boundary_sample(hass, sensor, boundary, run_start)
                for boundary, run_start in covered
            ]
            for sensor in sorted(sensors)
        },
    }
