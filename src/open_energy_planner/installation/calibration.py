"""Persist measured battery calibration, independently of predicted plan outcomes."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from typing import Protocol

from open_energy_planner.core.units import (
    FULL_SOC_PERCENT,
    HOURS_PER_DAY,
    SECONDS_PER_HOUR,
    WATTS_PER_KW,
)
from open_energy_planner.planning_policy import PLANNING_HORIZON_HOURS

from .calibration_ledger import (
    MAX_CALIBRATION_HOLD_HOURS,
    MAX_CALIBRATION_INTERVAL_DAYS,
    MIN_CALIBRATION_HOLD_HOURS,
    NATURAL_HOLD_STARTED_AT,
    instant,
    read_progress,
    write_progress,
)

__all__ = [
    "DEFAULT_CALIBRATION_HOLD_HOURS",
    "DEFAULT_CALIBRATION_INTERVAL_DAYS",
    "MAX_CALIBRATION_HOLD_HOURS",
    "MAX_CALIBRATION_INTERVAL_DAYS",
    "MIN_CALIBRATION_HOLD_HOURS",
    "BatteryCalibration",
    "available_charge_w",
    "definition",
]

DEFAULT_CALIBRATION_INTERVAL_DAYS = 14
DEFAULT_CALIBRATION_HOLD_HOURS = 3
CALIBRATION_MINIMUM_HOLD_SOC = 98.0
CALIBRATION_MAX_CAPTURE_GAP_SECONDS = 300
CALIBRATION_CHECKPOINT_SECONDS = 60
CALIBRATION_CHARGE_MARGIN_HOURS = 0.25
CALIBRATION_WINDOW_MARGIN_HOURS = 24
CALIBRATION_FORECAST_TOLERANCE_KWH = 1e-07


def forecast_hold_end(unit, intervals, flows):
    """Find a continuous forecasted full-charge hold using only detached energy evidence."""
    hold = timedelta(hours=unit.calibration_hold_hours)
    capacity = unit.battery.capacity_kwh - CALIBRATION_FORECAST_TOLERANCE_KWH
    full_since = intervals[0].start if unit.battery.initial_kwh >= capacity else None
    for step, flow in zip(intervals, flows, strict=True):
        battery = next(row for row in flow.batteries if row.device_id == unit.device_id)
        end = step.start + timedelta(hours=step.duration_h)
        if full_since is not None:
            completion = full_since + hold
            if unit.calibration_earliest_at is not None:
                completion = max(completion, unit.calibration_earliest_at)
            if step.start >= completion or (
                end >= completion and battery.discharge_kwh <= CALIBRATION_FORECAST_TOLERANCE_KWH
            ):
                return completion
        if battery.end_kwh < capacity:
            full_since = None
        elif full_since is None:
            full_since = end
    return None


def definition(battery):
    """Bind progress to its physical meter, capacity and enabled calibration policy."""
    return [
        battery.soc_entity,
        battery.power_entity,
        battery.power_inverted,
        battery.capacity_kwh,
        battery.calibration_interval_days,
        battery.calibration_hold_hours,
    ]


def available_charge_w(settings, battery, converter):
    """Bound deadline preparation by terminal, converter and shared connection power in watts."""
    return min(
        battery.charge_limit_w,
        converter.ac_limit_w
        * converter.efficiency
        * battery.dc_efficiency
        / sum(unit.inverter_id == battery.inverter_id for unit in settings.batteries),
        settings.import_limit_w
        * converter.efficiency
        * battery.dc_efficiency
        / max(1, len(settings.batteries)),
    )


def _matching_capture_pair(battery, soc, power, captured_at):
    """Require bound readings in the expected units and fresh explicit device samples."""
    if soc is None or power is None:
        return False
    if (soc.entity_id, power.entity_id) != (battery.soc_entity, battery.power_entity):
        return False
    if (soc.unit, power.unit) != ("%", "W"):
        return False
    return all(
        reading.timestamp_kind != "device_sample"
        or 0
        <= (captured_at - reading.observed_at).total_seconds()
        <= CALIBRATION_MAX_CAPTURE_GAP_SECONDS
        for reading in (soc, power)
    )


def _neighboring_capture(previous, current):
    """Check continuity between successive captures, including across restart."""
    return (
        previous is not None
        and (current - previous).total_seconds() <= CALIBRATION_MAX_CAPTURE_GAP_SECONDS
    )


def _record_hold(row, capture, can_start, hold_hours):
    """Start at a full measurement and finish only at a continuous hold deadline."""
    if can_start and capture.full() and row["hold_started_at"] is None:
        row["hold_started_at"] = capture.at.isoformat()
    started = row["hold_started_at"]
    if not started or capture.at < instant(started) + timedelta(hours=hold_hours):
        return
    row["completed_at"] = capture.at.isoformat()
    row["hold_started_at"] = None


class _CalibrationReading(Protocol):
    """Use normalized evidence without depending on its source transport."""

    entity_id: str
    unit: str
    value: float
    timestamp_kind: str
    observed_at: datetime


@dataclass(frozen=True)
class _MeasuredCapture:
    """Bind the normalized SoC and terminal power readings to one capture time."""

    at: datetime
    soc: _CalibrationReading | None
    power: _CalibrationReading | None

    def full(self):
        """Check for observed full charge without positive terminal discharge."""
        return self.power.value <= 0 and self.soc.value >= FULL_SOC_PERCENT

    def discharged(self):
        """Identify a measured break in a full hold outside the absorption tolerance."""
        return self.power.value > 0 or self.soc.value < CALIBRATION_MINIMUM_HOLD_SOC


def _natural_hold_qualified(row, hold_hours):
    """Require the last confirmed sample to prove the configured minimum duration."""
    started = row.get(NATURAL_HOLD_STARTED_AT)
    return started is not None and instant(row["observed_at"]) - instant(started) >= timedelta(
        hours=hold_hours
    )


def _finish_natural_hold(row, hold_hours, ended_at):
    """Credit the established end once, or rearm an interrupted unqualified hold."""
    if _natural_hold_qualified(row, hold_hours):
        row["completed_at"] = ended_at.isoformat()
        del row[NATURAL_HOLD_STARTED_AT]
    else:
        row[NATURAL_HOLD_STARTED_AT] = None


def _hold_state(row):
    """Describe transitions that must persist without waiting for a checkpoint."""
    return (
        row["hold_started_at"],
        row["completed_at"],
        NATURAL_HOLD_STARTED_AT in row,
        row.get(NATURAL_HOLD_STARTED_AT),
    )


def _checkpoint_due(persisted, rows, captured_at):
    """Persist routine evidence only after the configured checkpoint interval."""
    for key in rows:
        last_observed = persisted.get(key, {}).get("observed_at")
        if not last_observed:
            return True
        if (captured_at - instant(last_observed)).total_seconds() >= CALIBRATION_CHECKPOINT_SECONDS:
            return True
    return False


def _start_allowed(row, previous_hold, needs_charge, battery):
    """After completion, start only in the next charging window or at an interrupted hold."""
    return row["completed_at"] is None or previous_hold is not None or needs_charge(battery)


class BatteryCalibration:
    """Own one bounded active-database ledger, with durable transitions and minute checkpoints.

    The application state lock serializes callers. Observation writes run through
    the app's cancellation-draining worker. A missing interval never establishes
    completion, including across restart. Predicted full charge is not evidence.
    """

    def __init__(self, documents):
        """Restore finite, explicitly versioned progress or expose corruption as a blocking issue."""
        self.documents, self.state, self.issue = documents, {}, None
        self.persisted = {}
        try:
            self.state = read_progress(documents)
            self.persisted = deepcopy(self.state)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            self.issue = "battery_calibration_unreadable"

    def configured(self, settings, now):
        """Return reconciled progress, preserving unrelated edits and clearing disabled policies."""
        rows = {}
        for battery in settings.batteries:
            if battery.calibration_enabled:
                previous = self.state.get(battery.device_id)
                rows[battery.device_id] = (
                    deepcopy(previous)
                    if previous and previous["definition"] == definition(battery)
                    else {
                        "definition": definition(battery),
                        "enabled_at": now.isoformat(),
                        "completed_at": None,
                        "hold_started_at": None,
                        "observed_at": None,
                    }
                )
        return rows

    def write(self, rows):
        """Write a finite replacement inside the caller's existing transaction when present."""
        write_progress(self.documents, rows)

    def install(self, rows):
        """Publish progress only after the complete persistence transaction succeeds."""
        self.state, self.persisted = rows, deepcopy(rows)

    def due_at(self, battery):
        """Return the maximum elapsed-time interval, without inventing historical success."""
        row = self.state[battery.device_id]
        return instant(row["completed_at"] or row["enabled_at"]) + timedelta(
            days=battery.calibration_interval_days
        )

    def window_end(self, battery):
        """Return the last permitted completion time relative to the nominal date."""
        return self.due_at(battery) + timedelta(hours=CALIBRATION_WINDOW_MARGIN_HOURS)

    def completion_window(self, battery, available_charge_w):
        """Return both completion bounds and the rated preparation time in hours."""
        charge_hours = (
            battery.capacity_kwh
            / max(available_charge_w, 1)
            * WATTS_PER_KW
            / battery.charge_efficiency
        )
        lead = ceil(charge_hours) + battery.calibration_hold_hours + CALIBRATION_CHARGE_MARGIN_HOURS
        free_hours = max(0, battery.calibration_interval_days * HOURS_PER_DAY - lead)
        early_margin = min(CALIBRATION_WINDOW_MARGIN_HOURS, free_hours / 2)
        return self.due_at(battery) - timedelta(hours=early_margin), self.window_end(battery), lead

    @property
    def command_revision(self):
        """Identify hold/completion transitions, excluding routine capture checkpoints."""
        return tuple(
            (identity, row["hold_started_at"], row["completed_at"])
            for identity, row in sorted(self.state.items())
        )

    def directive(self, battery, now, available_charge_w):
        """Admit calibration once the window fits the forecast or preparation cannot wait."""
        if not battery.calibration_enabled:
            return False, None
        if self.issue or battery.device_id not in self.state:
            raise ValueError("Battery calibration progress unavailable")
        row = self.state[battery.device_id]
        if row["hold_started_at"]:
            return False, instant(row["hold_started_at"]) + timedelta(
                hours=battery.calibration_hold_hours
            )
        if row.get(NATURAL_HOLD_STARTED_AT):
            return False, None
        start, end, lead = self.completion_window(battery, available_charge_w)
        until_start = (start - now).total_seconds() / SECONDS_PER_HOUR
        until_end = (end - now).total_seconds() / SECONDS_PER_HOUR
        return (
            lead >= until_end or (lead >= until_start and until_end <= PLANNING_HORIZON_HOURS),
            None,
        )

    def observe(self, settings, report):
        """Advance only fresh SoC/power captures. Gaps, discharge and excessive sag restart the hold.

        Completion requires a real full-charge observation and continuous captures
        through the hold. Small SoC absorption drift is allowed without positive
        terminal discharge power. Explicit device samples must be at most 300 seconds
        old. Ordinary HA state/report timestamps remain provenance rather than a
        heartbeat. A new opportunistic hold is observed without restricting discharge
        and can complete only once its measured end is established.
        """
        enabled = tuple(battery for battery in settings.batteries if battery.calibration_enabled)
        if not enabled:
            return
        if self.issue:
            raise OSError("Battery calibration progress unavailable")
        rows = self.configured(settings, report.captured_at)
        force = self._apply_observations(settings, report, rows, enabled)
        checkpoint = _checkpoint_due(self.persisted, rows, report.captured_at)
        if force or checkpoint:
            self.write(rows)
            self.install(rows)
        else:
            self.state = rows

    def _apply_observations(self, settings, report, rows, enabled):
        """Apply every eligible device capture before deciding whether a write is needed."""
        readings = {reading.key: reading for reading in report.readings}
        converters = {converter.inverter_id: converter for converter in settings.inverters}

        def needs_charge(battery):
            """Read rated capacity only when evaluating the next charging window."""
            power = available_charge_w(settings, battery, converters[battery.inverter_id])
            return self.directive(battery, report.captured_at, power)[0]

        force = rows != self.state
        for battery in enabled:
            prefix = f"battery.{battery.device_id}"
            capture = _MeasuredCapture(
                report.captured_at, readings.get(f"{prefix}.soc"), readings.get(f"{prefix}.power")
            )
            changed = self._observe_battery(battery, rows[battery.device_id], capture, needs_charge)
            force = force or changed
        return force

    def _observe_battery(self, battery, row, capture, needs_charge):
        """Update one detached row and report whether its hold or completion changed."""
        if capture.at < instant(row["enabled_at"]):
            return False
        previous = instant(row["observed_at"]) if row["observed_at"] else None
        if previous is not None and capture.at <= previous:
            return False

        before = _hold_state(row)
        valid = _matching_capture_pair(battery, capture.soc, capture.power, capture.at)
        continuous = valid and _neighboring_capture(previous, capture.at)
        discharged = valid and capture.discharged()
        if not continuous or discharged:
            row["hold_started_at"] = None
            if row.get(NATURAL_HOLD_STARTED_AT):
                _finish_natural_hold(
                    row, battery.calibration_hold_hours, capture.at if continuous else previous
                )
        if discharged and row["completed_at"]:
            row[NATURAL_HOLD_STARTED_AT] = None
        if valid and not row.get(NATURAL_HOLD_STARTED_AT) and row["completed_at"] == before[1]:
            self._track_hold(battery, row, capture, before[0], needs_charge)
        row["observed_at"] = capture.at.isoformat()
        return _hold_state(row) != before

    def _track_hold(self, battery, row, capture, previous_hold, needs_charge):
        """Preserve protected holds and observe distinct natural holds outside that route."""
        start_allowed = _start_allowed(row, previous_hold, needs_charge, battery)
        _record_hold(row, capture, start_allowed, battery.calibration_hold_hours)
        if row["hold_started_at"] or (start_allowed and capture.full()):
            row.pop(NATURAL_HOLD_STARTED_AT, None)
        elif capture.full() and NATURAL_HOLD_STARTED_AT in row:
            row[NATURAL_HOLD_STARTED_AT] = capture.at.isoformat()

    def document(self, battery, now):
        """Expose readable progress separately from editable installation definitions."""
        if not battery.calibration_enabled:
            return {"status": "disabled"}
        row = self.state.get(battery.device_id)
        if self.issue or row is None:
            return {"status": "unavailable"}
        hold_end = (
            instant(row["hold_started_at"]) + timedelta(hours=battery.calibration_hold_hours)
            if row["hold_started_at"]
            else None
        )
        window_end = self.window_end(battery)
        return {
            "status": "overdue" if now >= window_end else "holding" if hold_end else "scheduled",
            "due_at": self.due_at(battery).isoformat(),
            "window_end_at": window_end.isoformat(),
            "completed_at": row["completed_at"],
            "hold_until": hold_end.isoformat() if hold_end else None,
        }
