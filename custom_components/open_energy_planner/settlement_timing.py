"""Read a narrow Recorder window for corroborating a delayed battery charge counter."""

from bisect import bisect_left, bisect_right
from datetime import timedelta
from itertools import pairwise
from math import isfinite

from homeassistant.components.recorder.history import state_changes_during_period

COUNTER_UNITS = {"Wh": 0.001, "kWh": 1, "MWh": 1000}
POWER_UNITS = {"W": 1, "kW": 1000}
MAX_POWER_GAP = timedelta(minutes=5)
MAX_READINGS_PER_METER = 4096
QUARTER = timedelta(minutes=15)


def _quantity(state, factors):
    """Read an original measurement with a known unit, rejecting missing readings."""
    unit = state.attributes.get("unit_of_measurement")
    try:
        value = float(state.state) * factors[unit]
    except (ValueError, KeyError, TypeError):
        return None
    return value if isfinite(value) else None


def _charge_energy(states, start, boundary, end, inverted):
    """Integrate observed charge before and after the boundary without filling power gaps."""
    timestamps = [state.last_updated for state in states]
    first = bisect_right(timestamps, start) - 1
    last = bisect_left(timestamps, end)
    if first < 0 or last >= len(states):
        return None
    before_kwh = after_kwh = 0.0
    for left, right in pairwise(states[first : last + 1]):
        if right.last_updated - left.last_updated > MAX_POWER_GAP:
            return None
        power = _quantity(left, POWER_UNITS)
        if power is None or _quantity(right, POWER_UNITS) is None:
            return None
        charge_kw = max(0, power if inverted else -power) / 1000
        lower, upper = max(start, left.last_updated), min(end, right.last_updated)
        before_kwh += charge_kw * max(0, (min(upper, boundary) - lower).total_seconds()) / 3600
        after_kwh += charge_kw * max(0, (upper - max(lower, boundary)).total_seconds()) / 3600
    return before_kwh, after_kwh


def _counter_witness(meter, counters, power, start, boundary, end, inverted):
    """Pair adjacent real counter observations straddling a single quarter boundary."""
    position = bisect_right([state.last_updated for state in counters], boundary)
    if not 0 < position < len(counters):
        return None
    before, after = counters[position - 1 : position + 1]
    if not start <= before.last_updated < boundary < after.last_updated <= end:
        return None
    if after.last_updated - before.last_updated > boundary - start:
        return None
    previous_kwh, next_kwh = (_quantity(state, COUNTER_UNITS) for state in (before, after))
    if previous_kwh is None or next_kwh is None or not 0 <= previous_kwh < next_kwh:
        return None
    split = _charge_energy(power, before.last_updated, boundary, after.last_updated, inverted)
    if split is None:
        return None
    return [
        meter,
        before.last_updated.isoformat(),
        after.last_updated.isoformat(),
        previous_kwh,
        next_kwh,
        *split,
    ]


def read_battery_timing(hass, meters, window):
    """Return original counter bounds plus independently observed directional energy."""
    start, end = window
    if end - start != 2 * QUARTER or any(
        edge.timestamp() % QUARTER.total_seconds() for edge in (start, end)
    ):
        return []
    entities = sorted(set(meters) | {power for power, _inverted in meters.values()})
    states = {}
    for entity in entities:
        readings = state_changes_during_period(
            hass,
            start - MAX_POWER_GAP,
            end + timedelta(microseconds=1),
            entity,
            include_start_time_state=False,
            limit=MAX_READINGS_PER_METER + 1,
        ).get(entity, ())
        if len(readings) <= MAX_READINGS_PER_METER:
            states[entity] = readings
    boundary = start + QUARTER
    return [
        witness
        for charge, (power, inverted) in meters.items()
        if (
            witness := _counter_witness(
                charge,
                states.get(charge, ()),
                states.get(power, ()),
                start,
                boundary,
                end,
                inverted,
            )
        )
        is not None
    ]
