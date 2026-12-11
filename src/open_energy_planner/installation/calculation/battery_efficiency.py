"""Estimate battery terminal round-trip efficiency from closed Recorder windows."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite, sqrt

HOUR = 3600
LOOKBACK_DAYS = 365
MAX_ROWS = LOOKBACK_DAYS * 24
MAX_CHUNK_ROWS = 31 * 24
MAX_BATTERIES = 16
MAX_CHUNKS = MAX_BATTERIES * -(-MAX_ROWS // MAX_CHUNK_ROWS)
SOC_TOLERANCE = 0.5


@dataclass(frozen=True, slots=True)
class BatteryEvidenceBinding:
    """Identify the meters, measured state of charge and capacity for DC evidence."""

    discharge_meter: str
    charge_meter: str | None
    soc_sensor: str | None
    capacity_kwh: float | None


def _read_row(row):
    """Validate a compact aligned hour containing SoC and two cumulative kWh readings."""
    if not isinstance(row, list) or len(row) != 4:
        raise ValueError("Invalid battery history row")
    timestamp, soc_bounds, charged, discharged = row
    if type(timestamp) is not int or timestamp <= 0 or timestamp % HOUR:
        raise ValueError("Invalid battery history row")
    if not _valid_counters(charged, discharged) or not _valid_soc_bounds(soc_bounds):
        raise ValueError("Invalid battery history row")
    return timestamp, soc_bounds, charged, discharged


def _valid_counters(charged, discharged):
    """Require finite cumulative readings in kWh."""
    return all(
        type(counter) in (float, int) and isfinite(counter) and counter >= 0
        for counter in (charged, discharged)
    )


def _valid_soc_bounds(bounds):
    """Accept an unknown range but require ordered, finite percentages when present."""
    if bounds is None:
        return True
    if not isinstance(bounds, list) or len(bounds) != 2:
        return False
    return all(type(level) in (float, int) and isfinite(level) for level in bounds) and (
        0 <= bounds[0] <= bounds[1] <= 100
    )


def _same_soc(left, right):
    """Compare the full observed ranges at two hours, including their variation."""
    return (
        left is not None
        and right is not None
        and (max(left[1], right[1]) - min(left[0], right[0]) <= SOC_TOLERANCE)
    )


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
    anchors = [row for previous, row in pairwise(run) if _same_soc(previous[1], row[1])]
    opening = 0
    for closing, end in enumerate(anchors):
        while end[0] - anchors[opening][0] > 28 * HOUR:
            opening += 1
        if end[2] - anchors[opening][2] < minimum_charge:
            continue
        match = _matched_cycle(anchors[opening:closing], end, minimum_charge)
        if match is not None:
            yield match
            opening = closing


def _matched_cycle(starts, end, minimum_charge):
    """Find the earliest physically consistent start for this closing anchor."""
    for start in starts:
        charge, discharge = end[2] - start[2], end[3] - start[3]
        if (
            charge >= minimum_charge
            and 0 < discharge <= 1.02 * charge
            and _same_soc(start[1], end[1])
        ):
            return start[0], end[0], charge, discharge
    return None


def _validated_runs(rows, now):
    """Validate incoming rows and split the current window at gaps or counter resets."""
    cutoff = (now - timedelta(days=LOOKBACK_DAYS)).timestamp()
    ceiling = now.timestamp()
    current = [row for row in map(_read_row, rows) if cutoff <= row[0] <= ceiling]
    return list(_runs(current))


def _estimate(runs, capacity):
    """Pool accepted cycles by energy without estimating directional rates independently."""
    cycles = [cycle for run in runs for cycle in _cycles(run, max(2, capacity * 0.1))]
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


def _estimate_bound_meter(battery, runs):
    """Keep Recorder observations tied to a complete current Energy battery."""
    if not battery.capacity_kwh or not battery.soc_sensor:
        raise ValueError("Incomplete battery history binding")
    return _estimate(runs, battery.capacity_kwh)


def _chunk_fields(chunk):
    """Validate the independently pageable monthly-size record."""
    if not isinstance(chunk, dict) or set(chunk) != {"meter", "rows"}:
        raise ValueError("Invalid battery history chunk")
    meter, rows = chunk["meter"], chunk["rows"]
    if (
        not isinstance(meter, str)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= MAX_CHUNK_ROWS
    ):
        raise ValueError("Invalid battery history chunk")
    return meter, rows


def _collect_rows(history, known_meters, paired_meters):
    """Join ordered chunks per battery and bound the combined data before estimation."""
    if not isinstance(history, list) or len(history) > MAX_CHUNKS:
        raise ValueError("Invalid battery history")
    grouped = {}
    for chunk in history:
        meter, rows = _chunk_fields(chunk)
        if meter not in known_meters:
            raise ValueError("Unknown or oversized battery history")
        if meter not in paired_meters:
            raise ValueError("Incomplete battery history binding")
        series = grouped.setdefault(meter, [])
        if len(series) + len(rows) > MAX_ROWS:
            raise ValueError("Unknown or oversized battery history")
        series.extend(rows)
    if len(grouped) > MAX_BATTERIES:
        raise ValueError("Invalid battery history")
    return grouped


def exclusive_battery_meters(batteries: Sequence[BatteryEvidenceBinding]) -> set[str]:
    """Identify batteries whose charge and discharge counters have exactly one assignment."""
    assignments = Counter(
        meter for battery in batteries for meter in (battery.discharge_meter, battery.charge_meter)
    )
    return {
        battery.discharge_meter
        for battery in batteries
        if battery.discharge_meter
        and battery.charge_meter
        and assignments[battery.charge_meter] == assignments[battery.discharge_meter] == 1
    }


def battery_efficiency_estimates(
    history, batteries: Sequence[BatteryEvidenceBinding], now, *, estimate: bool = True
):
    """Validate all bounded history and match cycles only when evidence is eligible."""
    by_meter = {
        battery.discharge_meter: battery for battery in batteries if battery.discharge_meter
    }
    paired_meters = {
        battery.discharge_meter
        for battery in batteries
        if battery.discharge_meter and battery.charge_meter
    }
    eligible = exclusive_battery_meters(batteries) if estimate else set()
    estimates = {}
    for meter, rows in _collect_rows(history, by_meter.keys(), paired_meters).items():
        runs = _validated_runs(rows, now)
        if (
            meter in eligible
            and (summary := _estimate_bound_meter(by_meter[meter], runs)) is not None
        ):
            estimates[meter] = summary
    return estimates
