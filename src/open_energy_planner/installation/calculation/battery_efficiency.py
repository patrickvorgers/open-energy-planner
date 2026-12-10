"""Estimate battery terminal round-trip efficiency from closed Recorder windows."""

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite, sqrt

HOUR = 3600
MAX_ROWS = 30 * 24
MAX_BATTERIES = 16
SOC_TOLERANCE = 0.5


def _read_row(row):
    """Validate a compact aligned hour containing SoC and two cumulative kWh readings."""
    if not isinstance(row, list) or len(row) != 4:
        raise ValueError("Invalid battery history row")
    timestamp, soc, charged, discharged = row
    if type(timestamp) is not int or timestamp <= 0 or timestamp % HOUR:
        raise ValueError("Invalid battery history row")
    if not _valid_readings(soc, charged, discharged):
        raise ValueError("Invalid battery history row")
    return timestamp, soc, charged, discharged


def _valid_readings(soc, charged, discharged):
    """Keep only physically bounded measurements with explicit units."""
    values = (soc, charged, discharged)
    if not all(type(value) in (float, int) and isfinite(value) for value in values):
        return False
    return 0 <= soc <= 100 and min(charged, discharged) >= 0


def _runs(rows):
    """Split at missing hours and resets of either raw Recorder counter."""
    run = []
    for row in rows:
        if run:
            previous = run[-1]
            if row[0] <= previous[0]:
                raise ValueError("Battery history must be in time order")
            if row[0] - previous[0] != HOUR or row[2] < previous[2] or row[3] < previous[3]:
                yield run
                run = []
        run.append(row)
    if run:
        yield run


def _cycles(run, minimum_charge):
    """Use nonoverlapping windows with stable, matching SoC near each boundary."""
    anchors = [row for previous, row in pairwise(run) if abs(row[1] - previous[1]) <= SOC_TOLERANCE]
    opening = 0
    for closing, end in enumerate(anchors):
        while end[0] - anchors[opening][0] > 28 * HOUR:
            opening += 1
        for start in anchors[opening:closing]:
            charge, discharge = end[2] - start[2], end[3] - start[3]
            if (
                charge >= minimum_charge
                and 0 < discharge <= 1.02 * charge
                and abs(start[1] - end[1]) <= SOC_TOLERANCE
            ):
                yield start[0], end[0], charge, discharge
                opening = closing
                break


def _estimate(rows, capacity, now):
    """Pool accepted cycles by energy without estimating directional rates independently."""
    cutoff = (now - timedelta(days=30)).timestamp()
    parsed = [_read_row(row) for row in rows]
    current = [row for row in parsed if cutoff <= row[0] <= now.timestamp()]
    cycles = [cycle for run in _runs(current) for cycle in _cycles(run, max(2, capacity * 0.1))]
    if len(cycles) < 2:
        return None
    charged = sum(cycle[2] for cycle in cycles)
    discharged = sum(cycle[3] for cycle in cycles)
    efficiency = discharged / charged
    if not 0 < efficiency <= 1:
        return None
    return {
        "cycle_count": len(cycles),
        "charged_kwh": round(charged, 2),
        "round_trip_percent": round(100 * efficiency, 1),
        "direction_percent": round(100 * sqrt(efficiency), 1),
        "start": datetime.fromtimestamp(cycles[0][0], UTC).isoformat(),
        "end": datetime.fromtimestamp(cycles[-1][1], UTC).isoformat(),
    }


def _estimate_bound_meter(battery, rows, now):
    """Keep Recorder observations tied to a complete current Energy battery."""
    if not battery or not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError("Unknown or oversized battery history")
    required = ("capacity_kwh", "charge_energy_entity", "soc_entity")
    if not all(battery.get(field) for field in required):
        raise ValueError("Incomplete battery history binding")
    return _estimate(rows, battery["capacity_kwh"], now)


def battery_efficiency_estimates(history, batteries, now):
    """Accept bounded history and return only summaries with usable evidence."""
    if not isinstance(history, dict) or len(history) > MAX_BATTERIES:
        raise ValueError("Invalid battery history")
    by_meter = {battery["energy_entity"]: battery for battery in batteries}
    return {
        meter: result
        for meter, rows in history.items()
        if (result := _estimate_bound_meter(by_meter.get(meter), rows, now)) is not None
    }
