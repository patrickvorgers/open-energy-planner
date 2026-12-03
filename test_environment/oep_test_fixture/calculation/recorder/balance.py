"""Plan exact Recorder replacements from detached source frames without performing HA writes."""

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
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


def _baseline_hour(start):
    """Integrate the original simulator baseline over four quarters."""
    from ..energy import quarter_energy

    baseline = 0
    for quarter in range(QUARTERS_PER_HOUR):
        sample = quarter_energy(
            start + timedelta(minutes=quarter * QUARTER_MINUTES), include_dishwasher=False
        )
        baseline += _baseline_grid_supply(sample)
    return baseline


def _measured_channels(statistics, entities):
    """Index complete common hours before evaluating repair candidates."""
    channels = {
        entity: {
            row["start"]: row["sum"]
            for row in statistics.get(entity, [])
            if row.get("sum") is not None
        }
        for entity in entities
    }
    if not channels or any(not values for values in channels.values()):
        raise ValueError("Required simulation history is missing")
    stamps = sorted(set.intersection(*(set(values) for values in channels.values())))
    return channels, stamps


def _household_supply(roles, deltas):
    """Apply the simulator's grid and battery signs to measured increments."""
    return sum(
        deltas[entity] * (-1 if role in ("grid_export", "battery_charge") else 1)
        for entity, role in roles.items()
    )


def proposal(statistics, roles, consumers, controlled):
    """Identify impossible synthetic hours and grid-origin discontinuities without hiding other resets."""
    channels, stamps = _measured_channels(statistics, (*roles, *consumers))
    repairs = []
    for previous, current in pairwise(stamps):
        if current - previous != HOUR_SECONDS:
            continue
        deltas = {entity: values[current] - values[previous] for entity, values in channels.items()}
        grid_resets = _validated_grid_resets(deltas, roles, current)
        household = _household_supply(roles, deltas)
        selected = sum(deltas[entity] for entity in consumers)
        if not grid_resets and household + ENERGY_TOLERANCE_KWH >= selected:
            continue
        start = datetime.fromtimestamp(current, UTC)
        expected = _baseline_hour(start) + sum(deltas[entity] for entity in controlled)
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


@dataclass(frozen=True)
class _FrameReplacements:
    """Apply one meter's affected frames without changing its counter states."""

    frames: dict
    fine: dict

    def total(self, period, row):
        """Reconstruct an affected frame or shift a later cumulative sum."""
        stamp, original = row["start"], row["sum"]
        value = original
        for start, change in self.frames.items():
            if stamp < start:
                continue
            if period == "hour":
                value += change["hour_offset"]
            elif period == "5minute" and stamp >= start + HOUR_SECONDS:
                value += change["fine_offset"]
            elif period == "5minute":
                part = int((stamp - start) // FINE_SECONDS)
                origin = self.fine[start - FINE_SECONDS]["sum"]
                value += origin + sum(change["values"][: part + 1]) - original
        return value

    def changed(self, period, original):
        """Return only rows whose cumulative sum actually needs replacement."""
        changed = []
        for row in original:
            value = self.total(period, row)
            if abs(value - row["sum"]) > COUNTER_TOLERANCE_KWH:
                changed.append({**row, "sum": value})
        return changed


def frame_replacements(originals, frames, fine_maps, entities):
    """Replace complete known simulation frames and shift later sums."""
    writes = {"hour": {}, "5minute": {}}
    for entity in entities:
        replacements = _FrameReplacements(
            {start: frame[entity] for start, frame in frames.items() if entity in frame},
            fine_maps.get(entity, {}),
        )
        for period, original in originals.items():
            changed = replacements.changed(period, original.get(entity, []))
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


@dataclass(frozen=True)
class _SourceFrames:
    """Reconstruct known simulated source frames from two Recorder resolutions."""

    entity: str
    hours: dict
    channel: dict
    sample: Callable

    def previous_hour_differs(self, previous, previous_hour, expected):
        """Check preceding hour totals against both native Recorder resolutions."""
        hourly = self.hours[previous_hour]["sum"] - self.hours[previous_hour - HOUR_SECONDS]["sum"]
        if abs(hourly - expected) > ENERGY_TOLERANCE_KWH:
            return True
        boundary = self.channel.get(previous_hour - FINE_SECONDS)
        if not boundary:
            return False
        return abs(previous["sum"] - boundary["sum"] - expected) > ENERGY_TOLERANCE_KWH

    def affected_hours(self, hourly_rows, fine_rows):
        """Identify reset frames and any preceding hour whose total also changed."""
        affected = {
            row["start"] // HOUR_SECONDS * HOUR_SECONDS
            for _, row in _source_reset_pairs(hourly_rows, HOUR_SECONDS)
        }
        for previous, current in _source_reset_pairs(fine_rows, FINE_SECONDS):
            start = current["start"] // HOUR_SECONDS * HOUR_SECONDS
            affected.add(start)
            previous_hour = previous["start"] // HOUR_SECONDS * HOUR_SECONDS
            if (
                previous_hour == start
                or previous_hour not in self.hours
                or previous_hour - HOUR_SECONDS not in self.hours
            ):
                continue
            expected = sum(
                self.sample(
                    datetime.fromtimestamp(previous_hour, UTC)
                    + timedelta(minutes=part * QUARTER_MINUTES)
                )[self.entity]
                for part in range(QUARTERS_PER_HOUR)
            )
            if self.previous_hour_differs(previous, previous_hour, expected):
                affected.add(previous_hour)
        return affected

    def frame(self, start):
        """Reconstruct one complete origin frame from the simulated quarter energy."""
        stamps = [
            start - FINE_SECONDS,
            *(start + part * FINE_SECONDS for part in range(PARTS_PER_HOUR)),
        ]
        if (
            start not in self.hours
            or start - HOUR_SECONDS not in self.hours
            or any(stamp not in self.channel for stamp in stamps)
        ):
            raise ValueError(
                "Complete source frames are required to reconstruct a simulated origin transition"
            )
        values = [
            self.sample(quarter_start(datetime.fromtimestamp(stamp, UTC)))[self.entity]
            / PARTS_PER_QUARTER
            for stamp in stamps[1:]
        ]
        total = sum(values)
        return {
            "values": values,
            "hour_offset": total
            - (self.hours[start]["sum"] - self.hours[start - HOUR_SECONDS]["sum"]),
            "fine_offset": total
            - (self.channel[stamps[-1]]["sum"] - self.channel[stamps[0]]["sum"]),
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
        hourly_rows = originals["hour"].get(entity, [])
        fine_rows = fine.get(entity, [])
        source = _SourceFrames(
            entity, {row["start"]: row for row in hourly_rows}, source_maps.get(entity, {}), sample
        )
        for start in sorted(source.affected_hours(hourly_rows, fine_rows)):
            frame, total = source.frame(start)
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


def _align_recorder_origins(writes, repairs, evidence, original_fine, entities):
    """Align the fine sums with the completed hours that Recorder will compile."""
    for entity in entities:
        revised_hours = {
            **evidence.hours.get(entity, {}),
            **{row["start"]: row for row in writes["hour"].get(entity, [])},
        }
        revised_fine = {
            **evidence.fine.get(entity, {}),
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


def _append_flow(desired, members, energy):
    """Distribute a simulated flow equally among its configured counters."""
    if energy > ENERGY_TOLERANCE_KWH and not members:
        raise ValueError("The simulated Energy dashboard cannot represent this flow")
    for entity in members:
        desired[entity].append(energy / len(members))


@dataclass(frozen=True)
class _GridEvidence:
    """Index normalized Recorder data and source ownership for repair, including inferred points."""

    hours: dict
    fine: dict
    roles: dict
    controlled: set
    grid: dict

    @property
    def required(self):
        """Return counters that must supply evidence for each repair frame."""
        return {*self.roles, *self.controlled}

    def complete(self, start, stamps):
        """Infer only constant nongrid counter gaps and require every repair sample."""
        inferred = [
            {"entity_id": entity, "start": datetime.fromtimestamp(stamp, UTC).isoformat()}
            for entity in self.required - self.grid.keys()
            for stamp in _constant_counter_gaps(stamps, self.fine.get(entity, {}))
        ]
        missing = {}
        for entity in self.required:
            values = self.fine.get(entity, {})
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

    def deltas(self, previous, current):
        """Read the recorded energy increment and reject a non-grid origin reset."""
        delta = {
            entity: self.fine[entity][current]["sum"] - self.fine[entity][previous]["sum"]
            for entity in self.required
        }
        if any(
            amount < -ENERGY_TOLERANCE_KWH
            for entity, amount in delta.items()
            if entity not in self.grid
        ):
            raise ValueError("Non-grid counter resets require separate investigation")
        return delta

    def net_flow(self, previous, current):
        """Recover net grid energy from baseline supply and measured consumers."""
        from ..energy import quarter_energy

        delta = self.deltas(previous, current)
        instant = datetime.fromtimestamp(current, UTC)
        sample = quarter_energy(quarter_start(instant), include_dishwasher=False)
        baseline = _baseline_grid_supply(sample) / PARTS_PER_QUARTER
        supplied = sum(
            delta[entity] * (-1 if role == "battery_charge" else 1)
            for entity, role in self.roles.items()
            if entity not in self.grid
        )
        return baseline + sum(max(0, delta[entity]) for entity in self.controlled) - supplied

    def values(self, stamps):
        """Recover import and export from the simulator baseline and recorded controlled use."""
        desired = {entity: [] for entity in self.grid}
        imports = [entity for entity, role in self.grid.items() if role == "grid_import"]
        exports = [entity for entity, role in self.grid.items() if role == "grid_export"]
        for previous, current in pairwise(stamps):
            net = self.net_flow(previous, current)
            _append_flow(desired, imports, max(0, net))
            _append_flow(desired, exports, max(0, -net))
        return desired

    def offsets(self, start, stamps, desired):
        """Compare the same repaired hour with the original hourly and fine evidence."""
        frame = {}
        for entity, values in desired.items():
            if (
                start not in self.hours.get(entity, {})
                or start - HOUR_SECONDS not in self.hours[entity]
            ):
                raise ValueError("Complete hourly evidence is required for this simulated repair")
            total = sum(values)
            hour_delta = (
                self.hours[entity][start]["sum"] - self.hours[entity][start - HOUR_SECONDS]["sum"]
            )
            fine_delta = self.fine[entity][stamps[-1]]["sum"] - self.fine[entity][stamps[0]]["sum"]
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
    evidence = _GridEvidence(hours, maps, roles, controlled, grid)
    frames = {}
    for start in sorted(repairs):
        stamps = [
            start - FINE_SECONDS,
            *(start + part * FINE_SECONDS for part in range(PARTS_PER_HOUR)),
        ]
        inferred = evidence.complete(start, stamps)
        if inferred:
            repairs[start]["proven_constant_counter_points"] = inferred
        desired = evidence.values(stamps)
        frame = evidence.offsets(start, stamps, desired)
        frames[start] = frame
        repairs[start]["adjustments"] = {
            entity: value["hour_offset"] for entity, value in frame.items()
        }
    writes = frame_replacements({"hour": hourly, "5minute": fine}, frames, maps, grid)
    _include_source_replacements(writes, originals, normalized, corrected_sources)
    _align_recorder_origins(
        writes, repairs, evidence, originals["5minute"], (*grid, *corrected_sources)
    )
    return [*repairs.values(), *source_repairs], writes
