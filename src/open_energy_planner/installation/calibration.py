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
    CALIBRATION_WINDOW_MARGIN_HOURS,
    MAX_CALIBRATION_HOLD_HOURS,
    MAX_CALIBRATION_INTERVAL_DAYS,
    MIN_CALIBRATION_HOLD_HOURS,
    instant,
    read_recovery_progress,
    write_recovery_progress,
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
CALIBRATION_FORECAST_TOLERANCE_KWH = 1e-07


def forecast_hold_end(unit, intervals, flows):
    """Find a continuous forecasted full-charge hold using only detached energy evidence."""
    hold = timedelta(hours=unit.calibration_hold_hours)
    capacity = unit.battery.capacity_kwh - CALIBRATION_FORECAST_TOLERANCE_KWH
    full_since = intervals[0].start if unit.battery.initial_kwh >= capacity else None
    for step, flow in zip(intervals, flows, strict=True):
        battery = next((row for row in flow.batteries if row.device_id == unit.device_id), None)
        if battery is None:
            return None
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


def _scheduled_window_end(unit, intervals, start_index):
    """Check that the requested hold aligns with the control grid and allowed window."""
    if type(start_index) is not int or not 0 <= start_index < len(intervals):
        raise ValueError("Invalid scheduled calibration start")
    first = intervals[start_index]
    if (
        start_index
        and first.control_group
        and first.control_group == intervals[start_index - 1].control_group
    ):
        raise ValueError("Scheduled calibration must start at a control boundary")
    end = first.start + timedelta(hours=unit.calibration_hold_hours)
    if unit.calibration_earliest_at is not None and end < unit.calibration_earliest_at:
        raise ValueError("Scheduled calibration ends before the allowed window")
    return end


def _scheduled_hold_end(unit, intervals, flows, start_index):
    """Prove the selected window using the detached battery energy trajectory."""
    end = _scheduled_window_end(unit, intervals, start_index)
    stored = unit.battery.initial_kwh
    if start_index:
        prior = next(
            (row for row in flows[start_index - 1].batteries if row.device_id == unit.device_id),
            None,
        )
        if prior is None:
            raise ValueError("Missing scheduled calibration battery flow")
        stored = prior.end_kwh
    if stored < unit.battery.capacity_kwh - CALIBRATION_FORECAST_TOLERANCE_KWH:
        raise ValueError("Scheduled calibration does not start full")

    for step, flow in zip(intervals[start_index:], flows[start_index:], strict=True):
        battery = next((row for row in flow.batteries if row.device_id == unit.device_id), None)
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


def _hold_interrupted(soc, power, previous, captured_at):
    """A missing capture, actual discharge or large SoC sag invalidates an existing hold."""
    if previous is None:
        return True
    if (captured_at - previous).total_seconds() > CALIBRATION_MAX_CAPTURE_GAP_SECONDS:
        return True
    return power.value > 0 or soc.value < CALIBRATION_MINIMUM_HOLD_SOC


def _record_hold(row, capture, can_start, hold_hours):
    """Start at a full measurement and finish only at a continuous hold deadline."""
    if can_start and capture.full() and row["hold_started_at"] is None:
        row["hold_started_at"] = capture.at.isoformat()
    started = row["hold_started_at"]
    if not started or capture.at < instant(started) + timedelta(hours=hold_hours):
        return
    row["completed_at"] = capture.at.isoformat()
    row["hold_started_at"] = None
    row.pop("recovery_window_started_at", None)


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


def _window_end(row, interval_days):
    """Compute the booked end of the current scheduled or recovery window."""
    recovery_start = row.get("recovery_window_started_at")
    if recovery_start:
        start = instant(recovery_start)
    else:
        start = instant(row["completed_at"] or row["enabled_at"]) + timedelta(days=interval_days)
    return start + timedelta(hours=CALIBRATION_WINDOW_MARGIN_HOURS)


def _renew_recovery_window(row, captured_at, interval_days):
    """Anchor a missed window at the first subsequent capture without an active hold."""
    if row["hold_started_at"] is None and captured_at >= _window_end(row, interval_days):
        row["recovery_window_started_at"] = captured_at.isoformat()


def _transitions(row):
    """Read the progress fields that can invalidate a pending plan."""
    return row["hold_started_at"], row["completed_at"], row.get("recovery_window_started_at")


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
            self.state = read_recovery_progress(documents)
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
        write_recovery_progress(self.documents, rows)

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
        return _window_end(self.state[battery.device_id], battery.calibration_interval_days)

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
        recovery_start = self.state[battery.device_id].get("recovery_window_started_at")
        start = (
            instant(recovery_start)
            if recovery_start
            else self.due_at(battery) - timedelta(hours=early_margin)
        )
        return start, self.window_end(battery), lead

    @property
    def command_revision(self):
        """Expose transitions that can change the next command plan."""
        return tuple((identity, *_transitions(row)) for identity, row in sorted(self.state.items()))

    def directive(self, battery, now, available_charge_w):
        """Check whether a natural full-charge observation may start the next hold."""
        if not battery.calibration_enabled:
            return False, None
        if self.issue or battery.device_id not in self.state:
            raise ValueError("Battery calibration progress unavailable")
        row = self.state[battery.device_id]
        if row["hold_started_at"]:
            return False, instant(row["hold_started_at"]) + timedelta(
                hours=battery.calibration_hold_hours
            )
        start, end, lead = self.completion_window(battery, available_charge_w)
        until_start = (start - now).total_seconds() / SECONDS_PER_HOUR
        until_end = (end - now).total_seconds() / SECONDS_PER_HOUR
        return (
            lead >= until_end or (lead >= until_start and until_end <= PLANNING_HORIZON_HOURS),
            None,
        )

    def planning_directive(self, battery, now):
        """Admit an unmeasured hold from one day before the original completion deadline."""
        if self.issue or battery.device_id not in self.state:
            raise ValueError("Battery calibration progress unavailable")
        row = self.state[battery.device_id]
        if row["hold_started_at"]:
            return False, instant(row["hold_started_at"]) + timedelta(
                hours=battery.calibration_hold_hours
            )
        return now >= self.due_at(battery), None

    def planning_deadline(self, battery, now):
        """Retain the original deadline, then permit a new hold in the rolling horizon."""
        end = self._scheduled_deadline(battery)
        return end if now < end else now + timedelta(hours=PLANNING_HORIZON_HOURS)

    def _scheduled_deadline(self, battery):
        """Keep the displayed deadline independent of the rolling forecast horizon."""
        return self.due_at(battery) + timedelta(hours=CALIBRATION_WINDOW_MARGIN_HOURS)

    def observe(self, settings, report):
        """Advance only fresh SoC/power captures. Gaps, discharge and excessive sag restart the hold.

        Completion requires a real full-charge observation and continuous captures
        through the hold. Small SoC absorption drift is allowed without positive
        terminal discharge power. Explicit device samples must be at most 300 seconds
        old. Ordinary HA state/report timestamps remain provenance rather than a
        heartbeat. Successful natural full-charge holds also count.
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

        previous_transitions = _transitions(row)
        valid = _matching_capture_pair(battery, capture.soc, capture.power, capture.at)
        if not valid or _hold_interrupted(capture.soc, capture.power, previous, capture.at):
            row["hold_started_at"] = None

        start_allowed = _start_allowed(row, previous_transitions[0], needs_charge, battery)
        _record_hold(row, capture, valid and start_allowed, battery.calibration_hold_hours)
        row["observed_at"] = capture.at.isoformat()
        _renew_recovery_window(row, capture.at, battery.calibration_interval_days)
        return _transitions(row) != previous_transitions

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
        window_end = self._scheduled_deadline(battery)
        return {
            "status": "overdue" if now >= window_end else "holding" if hold_end else "scheduled",
            "due_at": self.due_at(battery).isoformat(),
            "window_end_at": window_end.isoformat(),
            "completed_at": row["completed_at"],
            "hold_until": hold_end.isoformat() if hold_end else None,
        }
