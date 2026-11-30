"""Plan exact Recorder replacements from detached source frames without performing HA writes."""

from bisect import bisect_left
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from ...policy import PARTS_PER_QUARTER, QUARTER_MINUTES, STATISTIC_MINUTES
from .history import quarter_start

HOUR_SECONDS = 3600


QUARTERS_PER_HOUR = HOUR_SECONDS // (QUARTER_MINUTES * 60)


ENERGY_TOLERANCE_KWH = 0.00001


COUNTER_TOLERANCE_KWH = 0.000000001


FINE_SECONDS = STATISTIC_MINUTES * 60


PARTS_PER_HOUR = HOUR_SECONDS // FINE_SECONDS


def _baseline_grid_supply(sample):
    """Combine the simulator's grid and solar channels in their original order."""
    return (
        sample["grid_import"]
        - sample["grid_export"]
        + sample["solar_roof"]
        + sample["solar_garage"]
    )


def _validated_grid_resets(deltas, roles, current):
    """Isolate grid origin changes, refusing unrelated counter resets."""
    grid_resets = {
        entity
        for entity, amount in deltas.items()
        if amount < -COUNTER_TOLERANCE_KWH and roles.get(entity) in ("grid_import", "grid_export")
    }
    negative = {
        entity: amount for entity, amount in deltas.items() if amount < -ENERGY_TOLERANCE_KWH
    }
    if negative.keys() - grid_resets:
        stamp = datetime.fromtimestamp(current, UTC).isoformat()
        raise ValueError(f"Counter resets require separate investigation at {stamp}: {negative}")
    return grid_resets


def proposal(statistics, roles, consumers, controlled):
    """Identify impossible synthetic hours and grid-origin discontinuities without hiding other resets."""
    from ..energy import quarter_energy

    channels = {
        entity: {
            row["start"]: row["sum"]
            for row in statistics.get(entity, [])
            if row.get("sum") is not None
        }
        for entity in (*roles, *consumers)
    }
    if not channels or any(not values for values in channels.values()):
        raise ValueError("Required simulation history is missing")
    stamps = sorted(set.intersection(*(set(values) for values in channels.values())))
    repairs = []
    for previous, current in pairwise(stamps):
        if current - previous != HOUR_SECONDS:
            continue
        deltas = {entity: values[current] - values[previous] for entity, values in channels.items()}
        grid_resets = _validated_grid_resets(deltas, roles, current)
        household = sum(
            deltas[entity] * (-1 if role in ("grid_export", "battery_charge") else 1)
            for entity, role in roles.items()
        )
        selected = sum(deltas[entity] for entity in consumers)
        if not grid_resets and household + ENERGY_TOLERANCE_KWH >= selected:
            continue
        start = datetime.fromtimestamp(current, UTC)
        baseline = 0
        for quarter in range(QUARTERS_PER_HOUR):
            sample = quarter_energy(
                start + timedelta(minutes=quarter * QUARTER_MINUTES), include_dishwasher=False
            )
            baseline += _baseline_grid_supply(sample)
        expected = baseline + sum(deltas[entity] for entity in controlled)
        if expected + ENERGY_TOLERANCE_KWH < selected:
            raise ValueError("Known simulation profile cannot explain this discrepancy")
        repairs.append(
            {
                "start": start.isoformat(),
                "household_kwh": household,
                "selected_kwh": selected,
                "expected_kwh": expected,
                "reason": "grid_origin_discontinuity"
                if grid_resets
                else "missing_controlled_energy",
            }
        )
    return repairs


def _replacement_total(period, row, entity, frames, fine_maps):
    """Apply each affected frame's in-hour reconstruction or subsequent origin shift."""
    stamp, original = row["start"], row["sum"]
    value = original
    for start, frame in frames.items():
        if stamp < start or entity not in frame:
            continue
        change = frame[entity]
        if period == "hour":
            value += change["hour_offset"]
        elif period == "5minute" and stamp >= start + HOUR_SECONDS:
            value += change["fine_offset"]
        elif period == "5minute":
            part = int((stamp - start) // FINE_SECONDS)
            origin = fine_maps[entity][start - FINE_SECONDS]["sum"]
            value += origin + sum(change["values"][: part + 1]) - original
    return value


def frame_replacements(originals, frames, fine_maps, entities):
    """Replace complete known simulation frames and shift later sums without changing counter states."""
    writes = {"hour": {}, "5minute": {}}
    for entity in entities:
        for period, original in originals.items():
            changed = []
            for row in original.get(entity, []):
                value = _replacement_total(period, row, entity, frames, fine_maps)
                if abs(value - row["sum"]) > COUNTER_TOLERANCE_KWH:
                    changed.append({**row, "sum": value})
            if changed:
                writes[period][entity] = changed
    return writes


def _source_reset_pairs(rows, width):
    """Yield adjacent source rows that show a cumulative counter reset."""
    for previous, current in pairwise(rows):
        if current["sum"] - previous["sum"] >= -COUNTER_TOLERANCE_KWH:
            continue
        if current["start"] - previous["start"] != width:
            raise ValueError("A simulated source reset across a history gap requires investigation")
        yield previous, current


def _previous_source_hour_differs(previous, previous_hour, hours, channel, expected):
    """Check preceding hour totals against both native Recorder resolutions."""
    hourly = hours[previous_hour]["sum"] - hours[previous_hour - HOUR_SECONDS]["sum"]
    if abs(hourly - expected) > ENERGY_TOLERANCE_KWH:
        return True
    boundary = channel.get(previous_hour - FINE_SECONDS)
    if not boundary:
        return False
    return abs(previous["sum"] - boundary["sum"] - expected) > ENERGY_TOLERANCE_KWH


def _affected_source_hours(originals, entity, hours, channel, sample):
    """Identify reset frames and any preceding hour whose total also changed."""
    affected = {
        row["start"] // HOUR_SECONDS * HOUR_SECONDS
        for _, row in _source_reset_pairs(originals["hour"].get(entity, []), HOUR_SECONDS)
    }
    for previous, current in _source_reset_pairs(
        originals["5minute"].get(entity, []), FINE_SECONDS
    ):
        start = current["start"] // HOUR_SECONDS * HOUR_SECONDS
        affected.add(start)
        previous_hour = previous["start"] // HOUR_SECONDS * HOUR_SECONDS
        if (
            previous_hour == start
            or previous_hour not in hours
            or previous_hour - HOUR_SECONDS not in hours
        ):
            continue
        expected = sum(
            sample(
                datetime.fromtimestamp(previous_hour, UTC)
                + timedelta(minutes=part * QUARTER_MINUTES)
            )[entity]
            for part in range(QUARTERS_PER_HOUR)
        )
        if _previous_source_hour_differs(previous, previous_hour, hours, channel, expected):
            affected.add(previous_hour)
    return affected


def _source_frame(start, entity, hours, channel, sample):
    """Reconstruct one complete origin frame from the simulated quarter energy."""
    stamps = [
        start - FINE_SECONDS,
        *(start + part * FINE_SECONDS for part in range(PARTS_PER_HOUR)),
    ]
    if (
        start not in hours
        or start - HOUR_SECONDS not in hours
        or any(stamp not in channel for stamp in stamps)
    ):
        raise ValueError(
            "Complete source frames are required to reconstruct a simulated origin transition"
        )
    values = [
        sample(quarter_start(datetime.fromtimestamp(stamp, UTC)))[entity] / PARTS_PER_QUARTER
        for stamp in stamps[1:]
    ]
    total = sum(values)
    return {
        "values": values,
        "hour_offset": total - (hours[start]["sum"] - hours[start - HOUR_SECONDS]["sum"]),
        "fine_offset": total - (channel[stamps[-1]]["sum"] - channel[stamps[0]]["sum"]),
    }, total


def _normalize_source_frames(originals, roles, sample):
    """Return replacement views, notices and identities for simulated source counter resets.

    Source rows are left intact. Only complete affected frames can be reconstructed
    from the simulator's quarter energy.
    """
    fine = originals["5minute"]
    normalized = {}
    source_repairs = []
    corrected_sources = set()
    source_frames = {}
    source_maps = {entity: {row["start"]: row for row in rows} for entity, rows in fine.items()}
    for entity, role in roles.items():
        if role not in ("solar", "battery_charge", "battery_discharge"):
            continue
        hours = {row["start"]: row for row in originals["hour"].get(entity, [])}
        channel = source_maps.get(entity, {})
        for start in sorted(_affected_source_hours(originals, entity, hours, channel, sample)):
            frame, total = _source_frame(start, entity, hours, channel, sample)
            source_frames.setdefault(start, {})[entity] = frame
            corrected_sources.add(entity)
            source_repairs.append(
                {
                    "start": datetime.fromtimestamp(start, UTC).isoformat(),
                    "reason": "simulated_source_origin_discontinuity",
                    "entity_id": entity,
                    "expected_kwh": total,
                }
            )
    source_writes = frame_replacements(originals, source_frames, source_maps, corrected_sources)
    for period, original in originals.items():
        normalized[period] = dict(original)
        for entity, rows in source_writes[period].items():
            replacements = {row["start"]: row for row in rows}
            normalized[period][entity] = [
                replacements.get(row["start"], row) for row in original[entity]
            ]
    return normalized, source_repairs, corrected_sources


def _mark_fine_grid_discontinuities(repairs, maps, grid):
    """Include affected hours where only the fine grid counter reveals a reset."""
    for entity in grid:
        for previous, current in pairwise(sorted(maps.get(entity, {}))):
            if (
                current - previous == FINE_SECONDS
                and maps[entity][current]["sum"] - maps[entity][previous]["sum"]
                < -COUNTER_TOLERANCE_KWH
            ):
                start = current // HOUR_SECONDS * HOUR_SECONDS
                repairs.setdefault(
                    start,
                    {
                        "start": datetime.fromtimestamp(start, UTC).isoformat(),
                        "reason": "fine_grid_origin_discontinuity",
                    },
                )


def _align_recorder_origins(writes, repairs, hours, maps, original_fine, entities):
    """Align the fine sums with the completed hours that Recorder will compile."""
    for entity in entities:
        revised_hours = {
            **hours.get(entity, {}),
            **{row["start"]: row for row in writes["hour"].get(entity, [])},
        }
        revised_fine = {
            **maps.get(entity, {}),
            **{row["start"]: row for row in writes["5minute"].get(entity, [])},
        }
        anchors = [
            stamp for stamp in revised_hours if stamp + HOUR_SECONDS - FINE_SECONDS in revised_fine
        ]
        if not anchors:
            raise ValueError("A shared completed hour is required to align Recorder sum origins")
        anchor = max(anchors)
        shift = (
            revised_hours[anchor]["sum"] - revised_fine[anchor + HOUR_SECONDS - FINE_SECONDS]["sum"]
        )
        if abs(shift) <= COUNTER_TOLERANCE_KWH:
            continue
        writes["5minute"][entity] = [
            {**row, "sum": revised_fine[row["start"]]["sum"] + shift}
            for row in original_fine.get(entity, [])
            if abs(revised_fine[row["start"]]["sum"] + shift - row["sum"]) > COUNTER_TOLERANCE_KWH
        ]
        repairs.setdefault(
            anchor,
            {
                "start": datetime.fromtimestamp(anchor, UTC).isoformat(),
                "reason": "recorder_origin_alignment",
            },
        )
        repairs[anchor].setdefault("fine_origin_shifts", {})[entity] = shift


def _constant_counter_gaps(stamps, values):
    """Infer a gap only between equal original counter totals."""
    known = sorted(values)
    for stamp in stamps:
        if stamp in values:
            continue
        position = bisect_left(known, stamp)
        if position == 0 or position == len(known):
            continue
        before, after = values[known[position - 1]], values[known[position]]
        if before and after and abs(before["sum"] - after["sum"]) <= COUNTER_TOLERANCE_KWH:
            values[stamp] = {"start": stamp, "sum": before["sum"]}
            yield stamp


def _complete_frame_evidence(start, stamps, required, grid, maps):
    """Infer only constant nongrid counter gaps and require every repair sample."""
    inferred = [
        {"entity_id": entity, "start": datetime.fromtimestamp(stamp, UTC).isoformat()}
        for entity in required - grid.keys()
        for stamp in _constant_counter_gaps(stamps, maps.get(entity, {}))
    ]
    missing = {}
    for entity in required:
        values = maps.get(entity, {})
        absent = [stamp for stamp in stamps if stamp not in values]
        if absent:
            missing[entity] = [
                datetime.fromtimestamp(stamp, UTC).isoformat() for stamp in absent[:2]
            ]
    if missing:
        raise ValueError(
            f"Complete five-minute evidence is required at {datetime.fromtimestamp(start, UTC).isoformat()}: {missing}"
        )
    return inferred


def _checked_frame_deltas(previous, current, required, maps, grid):
    """Read the recorded energy increment and reject a non-grid origin reset."""
    delta = {
        entity: maps[entity][current]["sum"] - maps[entity][previous]["sum"] for entity in required
    }
    if any(
        amount < -ENERGY_TOLERANCE_KWH for entity, amount in delta.items() if entity not in grid
    ):
        raise ValueError("Non-grid counter resets require separate investigation")
    return delta


def _grid_frame_values(stamps, required, maps, roles, controlled, grid):
    """Recover import and export from the simulator baseline and recorded controlled use."""
    from ..energy import quarter_energy

    desired = {entity: [] for entity in grid}
    imports = [entity for entity, role in grid.items() if role == "grid_import"]
    exports = [entity for entity, role in grid.items() if role == "grid_export"]
    for previous, current in pairwise(stamps):
        delta = _checked_frame_deltas(previous, current, required, maps, grid)
        instant = datetime.fromtimestamp(current, UTC)
        sample = quarter_energy(quarter_start(instant), include_dishwasher=False)
        baseline = _baseline_grid_supply(sample) / PARTS_PER_QUARTER
        supplied = sum(
            delta[entity] * (-1 if role == "battery_charge" else 1)
            for entity, role in roles.items()
            if entity not in grid
        )
        net = baseline + sum(max(0, delta[entity]) for entity in controlled) - supplied
        for members, energy in ((imports, max(0, net)), (exports, max(0, -net))):
            if energy > ENERGY_TOLERANCE_KWH and not members:
                raise ValueError("The simulated Energy dashboard cannot represent this flow")
            for entity in members:
                desired[entity].append(energy / len(members))
    return desired


def _grid_frame_offsets(start, stamps, desired, hours, maps):
    """Compare the same repaired hour with the original hourly and fine evidence."""
    frame = {}
    for entity, values in desired.items():
        if start not in hours.get(entity, {}) or start - HOUR_SECONDS not in hours[entity]:
            raise ValueError("Complete hourly evidence is required for this simulated repair")
        total = sum(values)
        hour_delta = hours[entity][start]["sum"] - hours[entity][start - HOUR_SECONDS]["sum"]
        fine_delta = maps[entity][stamps[-1]]["sum"] - maps[entity][stamps[0]]["sum"]
        frame[entity] = {
            "values": values,
            "hour_offset": total - hour_delta,
            "fine_offset": total - fine_delta,
        }
    return frame


def _include_source_replacements(writes, originals, normalized, corrected_sources):
    """Include changed source sums alongside the grid replacements."""
    for period, entities in writes.items():
        for entity in corrected_sources:
            before = {row["start"]: row for row in originals[period].get(entity, [])}
            changed = [
                row
                for row in normalized[period].get(entity, [])
                if abs(row["sum"] - before[row["start"]]["sum"]) > COUNTER_TOLERANCE_KWH
            ]
            if changed:
                entities[entity] = changed


def repair_documents(hourly, fine, roles, consumers, controlled, *, sample):
    """Reconstruct simulated source frames and grid flows without inventing measured device use.

    Preserve unrelated deltas and counter states. Align fine sums with the last
    completed hour so Recorder can compile subsequent hours without an origin jump.
    An adjacent source decrease beyond COUNTER_TOLERANCE_KWH identifies an origin
    transition. Reconstruct its complete affected hour from the canonical PV or
    stationary-battery simulator profile, removing positive and negative spikes
    together. Gaps at such transitions raise ValueError. Controlled meters use
    recorded consumption. Only equal bounding counters establish a constant gap.
    Return preview records and replacement sums, retaining original source states.
    """
    originals = {"hour": hourly, "5minute": fine}
    normalized, source_repairs, corrected_sources = _normalize_source_frames(
        originals, roles, sample
    )
    hourly, fine = normalized["hour"], normalized["5minute"]

    grid = {
        entity: role for entity, role in roles.items() if role in ("grid_import", "grid_export")
    }
    maps = {entity: {row["start"]: row for row in rows} for entity, rows in fine.items()}
    hours = {entity: {row["start"]: row for row in rows} for entity, rows in hourly.items()}
    repairs = {
        datetime.fromisoformat(row["start"]).timestamp(): row
        for row in proposal(hourly, roles, consumers, controlled)
    }
    _mark_fine_grid_discontinuities(repairs, maps, grid)
    frames = {}
    for start in sorted(repairs):
        stamps = [
            start - FINE_SECONDS,
            *(start + part * FINE_SECONDS for part in range(PARTS_PER_HOUR)),
        ]
        required = {*roles, *controlled}
        inferred = _complete_frame_evidence(start, stamps, required, grid, maps)
        if inferred:
            repairs[start]["proven_constant_counter_points"] = inferred
        desired = _grid_frame_values(stamps, required, maps, roles, controlled, grid)
        frame = _grid_frame_offsets(start, stamps, desired, hours, maps)
        frames[start] = frame
        repairs[start]["adjustments"] = {
            entity: value["hour_offset"] for entity, value in frame.items()
        }
    writes = frame_replacements({"hour": hourly, "5minute": fine}, frames, maps, grid)
    _include_source_replacements(writes, originals, normalized, corrected_sources)
    _align_recorder_origins(
        writes, repairs, hours, maps, originals["5minute"], (*grid, *corrected_sources)
    )
    return [*repairs.values(), *source_repairs], writes
