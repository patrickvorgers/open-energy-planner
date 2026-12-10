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
    if (
        type(timestamp) is not int
        or timestamp <= 0
        or timestamp % HOUR
        or not all(type(value) in (float, int) and isfinite(value) for value in row[1:])
        or not 0 <= soc <= 100
        or min(charged, discharged) < 0
    ):
        raise ValueError("Invalid battery history row")
    return timestamp, soc, charged, discharged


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


def battery_efficiency_estimates(history, batteries, now):
    """Accept only exact current Energy battery bindings and project summary evidence."""
    if not isinstance(history, dict) or len(history) > MAX_BATTERIES:
        raise ValueError("Invalid battery history")
    by_meter = {battery["energy_entity"]: battery for battery in batteries}
    estimates = {}
    for meter, rows in history.items():
        battery = by_meter.get(meter)
        if not battery or not isinstance(rows, list) or len(rows) > MAX_ROWS:
            raise ValueError("Unknown or oversized battery history")
        capacity = battery.get("capacity_kwh")
        if not capacity or not battery.get("charge_energy_entity") or not battery.get("soc_entity"):
            raise ValueError("Incomplete battery history binding")
        result = _estimate(rows, capacity, now)
        if result is not None:
            estimates[meter] = result
    return estimates
