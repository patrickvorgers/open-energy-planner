"""Read original home battery states immediately before a requested calendar boundary."""

from datetime import UTC, datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period

SAMPLE_MAX_AGE = timedelta(hours=1)
MAX_INVENTORY_DAY_HOURS = 26
FIRST_RECORDED_INSTANT = datetime.fromtimestamp(0, UTC)


def _can_carry_forward(runs, observed, boundary):
    """Carry a stable state only within a known continuous Recorder run."""
    for run in (runs.current, runs.first):
        if run.closed_incorrect or run.start > observed:
            continue
        if run.end is None or boundary < run.end:
            return True
    return False


def _trusted_observation(runs, observed, boundary):
    """Keep recent observations, but do not cross a known restart or recorded stop."""
    if observed > boundary or observed < runs.current.start <= boundary:
        return False
    first_run = runs.first
    if first_run.end is not None and first_run.start <= observed < first_run.end <= boundary:
        return False
    return boundary - observed <= SAMPLE_MAX_AGE or _can_carry_forward(runs, observed, boundary)


def _boundary_sample(hass, sensor, boundary, runs):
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
    if not 0 <= value <= 100 or not _trusted_observation(runs, observed, boundary):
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
    runs = get_instance(hass).recorder_runs_manager
    return {
        "request_version": request["version"],
        "battery_inventory": {
            sensor: [_boundary_sample(hass, sensor, boundary, runs) for boundary in (start, end)]
            for sensor in sorted(sensors)
        },
    }
