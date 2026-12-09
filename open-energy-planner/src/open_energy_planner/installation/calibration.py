"""Persist measured battery calibration, independently of predicted plan outcomes."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from open_energy_planner.core.units import FULL_SOC_PERCENT

from .calibration_ledger import (
    MAX_CALIBRATION_HOLD_HOURS,
    MAX_CALIBRATION_INTERVAL_DAYS,
    MIN_CALIBRATION_HOLD_HOURS,
    NATURAL_HOLD_STARTED_AT,
    RECOVERY_STARTED_AT,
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
    "definition",
]

DEFAULT_CALIBRATION_INTERVAL_DAYS = 14
DEFAULT_CALIBRATION_HOLD_HOURS = 3
CALIBRATION_MINIMUM_HOLD_SOC = 98.0
CALIBRATION_MAX_CAPTURE_GAP_SECONDS = 300
CALIBRATION_CHECKPOINT_SECONDS = 60
CALIBRATION_PLANNING_WINDOW = timedelta(hours=24)
CALIBRATION_FORECAST_TOLERANCE_KWH = 1e-07


def forecast_hold_end(unit, intervals, flows):
    """Find a continuous forecasted full-charge hold using only detached energy evidence."""
    hold = timedelta(hours=unit.calibration_hold_hours)
    capacity = unit.battery.capacity_kwh - CALIBRATION_FORECAST_TOLERANCE_KWH
    duration_complete_at = (
        intervals[0].start + hold if unit.battery.initial_kwh >= capacity else None
    )
    for step, flow in zip(intervals, flows, strict=True):
        battery = _calibration_flow(flow, unit.device_id)
        if battery is None:
            return None
        completion = _forecast_completion(unit, duration_complete_at, step, battery)
        if completion is not None:
            return completion
        if battery.end_kwh < capacity:
            duration_complete_at = None
        elif duration_complete_at is None:
            duration_complete_at = step.start + timedelta(hours=step.duration_h) + hold
    return None


def _forecast_completion(unit, completion, step, battery):
    """Release at the first elapsed hold compatible with the frozen completion window."""
    if completion is None:
        return None
    if unit.calibration_earliest_at is not None:
        completion = max(completion, unit.calibration_earliest_at)
    if step.start >= completion:
        return completion
    end = step.start + timedelta(hours=step.duration_h)
    if end >= completion and battery.discharge_kwh <= CALIBRATION_FORECAST_TOLERANCE_KWH:
        return completion
    return None


def _calibration_flow(flow, device_id):
    """Find the battery's detached energy observation for one candidate interval."""
    return next((row for row in flow.batteries if row.device_id == device_id), None)


def _scheduled_start_time(intervals, start_index):
    """Return the requested start after checking the control boundary."""
    if type(start_index) is not int or not 0 <= start_index < len(intervals):
        raise ValueError("Invalid scheduled calibration start")
    first = intervals[start_index]
    if (
        start_index
        and first.control_group
        and first.control_group == intervals[start_index - 1].control_group
    ):
        raise ValueError("Scheduled calibration must start at a control boundary")
    return first.start


def _scheduled_window_end(unit, intervals, start_index):
    """Check that the scheduled hold ends inside the allowed window."""
    start = _scheduled_start_time(intervals, start_index)
    end = start + timedelta(hours=unit.calibration_hold_hours)
    if unit.calibration_earliest_at is not None and end < unit.calibration_earliest_at:
        raise ValueError("Scheduled calibration ends before the allowed window")
    if end > unit.calibration_due_at:
        raise ValueError("Scheduled calibration ends after the planning window")
    return end


def _scheduled_hold_end(unit, intervals, flows, start_index):
    """Prove the selected window using the detached battery energy trajectory."""
    end = _scheduled_window_end(unit, intervals, start_index)
    stored = unit.battery.initial_kwh
    if start_index:
        prior = _calibration_flow(flows[start_index - 1], unit.device_id)
        if prior is None:
            raise ValueError("Missing scheduled calibration battery flow")
        stored = prior.end_kwh
    if stored < unit.battery.capacity_kwh - CALIBRATION_FORECAST_TOLERANCE_KWH:
        raise ValueError("Scheduled calibration does not start full")

    for step, flow in zip(intervals[start_index:], flows[start_index:], strict=True):
        battery = _calibration_flow(flow, unit.device_id)
        if battery is None or battery.discharge_kwh > CALIBRATION_FORECAST_TOLERANCE_KWH:
            raise ValueError("Scheduled calibration requires a continuous full-charge hold")
        if step.start + timedelta(hours=step.duration_h) >= end:
            return end
    raise ValueError("Scheduled calibration extends beyond the forecast")


def _calibration_starts(units, starts):
    """Reject duplicate batteries or instructions for batteries without scheduled calibration."""
    scheduled = dict(starts)
    allowed = {unit.device_id for unit in units if unit.calibration_due_at is not None}
    if len(scheduled) != len(starts) or scheduled.keys() - allowed:
        raise ValueError("Invalid scheduled calibration batteries")
    return scheduled


def calibration_hold_ends(problem, plan):
    """Keep the command mapper and validator on the same physically proven release."""
    starts = plan.calibration_starts
    scheduled = _calibration_starts(problem.batteries, starts) if starts is not None else {}
    intervals, flows = problem.intervals, plan.flows
    ends = {}
    for unit in problem.batteries:
        device_id = unit.device_id
        if unit.calibration_due_at is None:
            ends[device_id] = (
                unit.calibration_hold_until if unit.calibration_hold_hours is not None else None
            )
        elif starts is None:
            ends[device_id] = forecast_hold_end(unit, intervals, flows)
        elif device_id in scheduled:
            ends[device_id] = _scheduled_hold_end(unit, intervals, flows, scheduled[device_id])
        else:
            ends[device_id] = None
    return ends


def calibration_restricts(unit, hold_end, group_start, first_group):
    """Keep calibration rules until a complete control group can use the normal ones."""
    if not (unit.calibration_charge or unit.calibration_hold_until is not None):
        return False
    return (
        hold_end is None
        or group_start < hold_end
        or (first_group and unit.calibration_hold_until is not None)
    )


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
    row.pop(RECOVERY_STARTED_AT, None)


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
        row.pop(RECOVERY_STARTED_AT, None)
    else:
        row[NATURAL_HOLD_STARTED_AT] = None


def _interrupt_holds(row, previous, valid_capture, hold_hours):
    """End interrupted holds using only the last contiguous evidence and rearm after discharge."""
    ended_at, discharged = previous, False
    if valid_capture is not None:
        continuous = _neighboring_capture(previous, valid_capture.at)
        discharged = valid_capture.discharged()
        if continuous:
            if not discharged:
                return
            ended_at = valid_capture.at
    row["hold_started_at"] = None
    if row.get(NATURAL_HOLD_STARTED_AT):
        _finish_natural_hold(row, hold_hours, ended_at)
    if discharged and row["completed_at"]:
        row[NATURAL_HOLD_STARTED_AT] = None


def _hold_state(row):
    """Describe transitions that must persist without waiting for a checkpoint."""
    return (
        row["hold_started_at"],
        row["completed_at"],
        NATURAL_HOLD_STARTED_AT in row,
        row.get(NATURAL_HOLD_STARTED_AT),
    )


def _transitions(row):
    """Read the progress fields that can invalidate a pending plan."""
    return row["hold_started_at"], row["completed_at"], row.get(RECOVERY_STARTED_AT)


def _checkpoint_due(persisted, rows, captured_at):
    """Persist routine evidence only after the configured checkpoint interval."""
    for key in rows:
        last_observed = persisted.get(key, {}).get("observed_at")
        if not last_observed:
            return True
        if (captured_at - instant(last_observed)).total_seconds() >= CALIBRATION_CHECKPOINT_SECONDS:
            return True
    return False


def _calibration_target(row, battery):
    """Calculate the next target from the supplied measured progress snapshot."""
    return instant(row["completed_at"] or row["enabled_at"]) + timedelta(
        days=battery.calibration_interval_days
    )


def _charging_window_open(row, battery, now):
    """Share the target-relative window opening between observation and planning."""
    return now >= _calibration_target(row, battery) - CALIBRATION_PLANNING_WINDOW


def _start_allowed(row, previous_hold, battery, now):
    """After completion, start only in the next charging window or at an interrupted hold."""
    return (
        row["completed_at"] is None
        or previous_hold is not None
        or _charging_window_open(row, battery, now)
    )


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
        """Return the target time from measured completion or first enabling."""
        return _calibration_target(self.state[battery.device_id], battery)

    @property
    def command_revision(self):
        """Expose transitions that can change the next command plan."""
        return tuple((identity, *_transitions(row)) for identity, row in sorted(self.state.items()))

    def directive(self, battery, now):
        """Open rolling planning when neither a protected nor a passive hold is active."""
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
        return _charging_window_open(row, battery, now), None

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

        force = rows != self.state
        for battery in enabled:
            prefix = f"battery.{battery.device_id}"
            capture = _MeasuredCapture(
                report.captured_at, readings.get(f"{prefix}.soc"), readings.get(f"{prefix}.power")
            )
            changed = self._observe_battery(battery, rows[battery.device_id], capture)
            force = force or changed
        return force

    def _observe_battery(self, battery, row, capture):
        """Update one detached row and report whether its hold or completion changed."""
        if capture.at < instant(row["enabled_at"]):
            return False
        previous = instant(row["observed_at"]) if row["observed_at"] else None
        if previous is not None and capture.at <= previous:
            return False

        before = _hold_state(row)
        valid = _matching_capture_pair(battery, capture.soc, capture.power, capture.at)
        valid_capture = capture if valid else None
        _interrupt_holds(row, previous, valid_capture, battery.calibration_hold_hours)
        if valid:
            self._track_hold(battery, row, capture, before)
        row["observed_at"] = capture.at.isoformat()
        return _hold_state(row) != before

    def _track_hold(self, battery, row, capture, before):
        """Advance protected or natural holds only when the capture did not complete one."""
        hold_started, completed_at, *_ = before
        if row.get(NATURAL_HOLD_STARTED_AT) or row["completed_at"] != completed_at:
            return
        start_allowed = _start_allowed(row, hold_started, battery, capture.at)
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
        target = self.due_at(battery)
        return {
            "status": "overdue" if now >= target else "holding" if hold_end else "scheduled",
            "due_at": target.isoformat(),
            "completed_at": row["completed_at"],
            "hold_until": hold_end.isoformat() if hold_end else None,
        }
