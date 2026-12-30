"""Independent heat-balance arithmetic and electrical command validation."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import exp, isfinite

from open_energy_planner.appliances.thermal.buffer_validation import (
    BufferIntervalCheck,
    validate_buffer_interval,
    validate_idle_buffer,
)
from open_energy_planner.core.units import SECONDS_PER_HOUR, SECONDS_PER_MINUTE, WATTS_PER_KW
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES

THERMAL_COMMAND_WATT_TOLERANCE = 1e-5
SMALL_DECAY_EXPONENT = 1e-6
THERMAL_TIME_TOLERANCE_SECONDS = 1e-6
QUARTER_SECONDS = FINE_INTERVAL_MINUTES * SECONDS_PER_MINUTE


@dataclass(frozen=True)
class AdmittedInterval:
    """Track only the physical portion of a solver interval after state admission."""

    index: int
    start: datetime
    end: datetime

    duration_hours: float


class _ThermalValidator:
    """Track admitted thermal state while independently checking each interval."""

    def __init__(self, problem, tolerance):
        """Initialize device temperatures and command tracking from the planning inputs."""
        self.works = {work.device_id: work for work in getattr(problem, "thermal_work", ())}
        self.previous = {identity: work.initial_c for identity, work in self.works.items()}
        self.buffers = {
            identity: work.buffer.initial_c for identity, work in self.works.items() if work.buffer
        }
        self.controls = {}
        self.tolerance = tolerance

    def check(self, problem, plan):
        """Validate every interval and device against the admitted thermal state."""
        for interval_index, (step, flow) in enumerate(
            zip(problem.intervals, plan.flows, strict=True)
        ):
            self._interval(interval_index, step, flow)

    def _interval(self, interval_index, step, flow):
        rows = {row.device_id: row for row in flow.thermal}
        _require(
            len(rows) == len(flow.thermal) and rows.keys() == self.works.keys(),
            "Thermal identities",
        )
        end = step.start + timedelta(hours=step.duration_h)
        for row in rows.values():
            self._row(row, interval_index, step, end)

    def _row(self, row, interval_index, step, end):
        identity = row.device_id
        work = self.works[identity]
        _validate_evidence(work, row, interval_index, self.tolerance)
        active_start = max(step.start, work.state_at or step.start)
        duration_hours = max(0, (end - active_start).total_seconds()) / SECONDS_PER_HOUR
        active = AdmittedInterval(interval_index, active_start, end, duration_hours)
        expected_temperature = self._row_temperature(identity, work, row, active)
        self._require_balance(work, row, duration_hours, expected_temperature)
        self.previous[identity] = row.end_c

    def _row_temperature(self, identity, work, row, active):
        if not active.duration_hours:
            _require(
                abs(row.power_w) <= THERMAL_COMMAND_WATT_TOLERANCE,
                "Thermal heating before state admission",
            )
            _require(
                abs(row.unmet_draw_kwh) <= self.tolerance,
                "Thermal unmet draw before state admission",
            )
            if work.buffer is not None:
                validate_idle_buffer(row.buffer, self.buffers[identity], self.tolerance)
            return self.previous[identity]
        _validate_command(work, row, active, self.controls)
        if work.buffer is not None:
            expected = validate_buffer_interval(
                BufferIntervalCheck(
                    work,
                    row,
                    active,
                    self.previous[identity],
                    self.buffers[identity],
                    self.tolerance,
                )
            )
            self.buffers[identity] = row.buffer.end_c
            return expected
        return _expected_temperature(work, row, active, self.previous[identity])

    def _require_balance(self, work, row, duration_hours, expected_temperature):
        tolerance = self.tolerance
        _require(
            abs(row.ac_kwh - row.power_w * duration_hours / WATTS_PER_KW) <= tolerance,
            "Thermal AC energy",
        )
        _require(
            abs(row.end_c - expected_temperature) * work.capacity_kwh_per_c <= tolerance,
            "Thermal heat balance",
        )
        expected_shortfall = max(0.0, work.minimum_c - row.end_c) * work.capacity_kwh_per_c
        _require(
            abs(row.shortfall_kwh - expected_shortfall) <= tolerance,
            "Thermal physical shortfall",
        )


def validate(problem, plan, tolerance):
    """Reject fabricated heat, wrong devices, unbounded temperatures and inconsistent quarter controls.

    Recompute exponential cooling and constant-rate heating/served draw independently
    from the native builder. The small-exponent polynomial avoids cancellation
    in (1 - exp(-exponent)) / exponent without sharing the builder's helper.
    Unmet draw requires no remaining heat above the tank's zero lower bound.
    """
    _ThermalValidator(problem, tolerance).check(problem, plan)


def _require(condition, reason):
    """Fail closed before publication when independent physical evidence disagrees."""
    if not condition:
        raise ValueError(reason)


def _validate_evidence(work, row, interval_index, tolerance):
    """Validate finite physical evidence before any command or heat-balance arithmetic."""
    _require(
        all(
            type(value) in (int, float) and isfinite(value)
            for value in (
                row.ac_kwh,
                row.end_c,
                row.shortfall_kwh,
                row.power_w,
                row.unmet_draw_kwh,
            )
        ),
        "Thermal finite physical evidence",
    )
    _require(
        row.ac_kwh >= -tolerance
        and row.shortfall_kwh >= -tolerance
        and -tolerance <= row.unmet_draw_kwh <= work.demand_kwh[interval_index] + tolerance
        and -tolerance <= row.end_c <= work.maximum_c + tolerance,
        "Thermal physical bounds",
    )
    _require(
        row.unmet_draw_kwh <= tolerance or row.end_c * work.capacity_kwh_per_c <= tolerance,
        "Thermal unmet draw requires exhausted heat",
    )
    if work.buffer is not None:
        return
    _require(row.buffer is None, "Unexpected buffer heat")
    _require(
        abs(row.power_w) <= THERMAL_COMMAND_WATT_TOLERANCE
        or abs(row.power_w - work.heater_w) <= THERMAL_COMMAND_WATT_TOLERANCE,
        "Thermal fixed heater power",
    )


def _validate_command(work, row, active, controls):
    """Keep heater commands consistent within each quarter and buffer dispatch phase."""
    if active.start >= work.ready_at:
        quarter = int(active.start.timestamp()) // QUARTER_SECONDS
        _require(
            active.end.timestamp()
            <= (quarter + 1) * QUARTER_SECONDS + THERMAL_TIME_TOLERANCE_SECONDS,
            "Thermal refined control interval",
        )
        continuing_buffer = (
            row.buffer is not None
            and work.continuation_until is not None
            and active.start < work.continuation_until
        )
        control_key = (work.device_id, quarter, continuing_buffer)
        control_power = controls.setdefault(control_key, row.power_w)
        _require(
            abs(row.power_w - control_power) <= THERMAL_COMMAND_WATT_TOLERANCE,
            "Thermal quarter control",
        )
        if row.buffer is not None:
            if continuing_buffer:
                _require_continued_buffer_mode(work, row)
            rate = row.buffer.delivered_kwh / active.duration_hours
            previous = controls.setdefault((control_key, "buffer"), (row.buffer.mode, rate))
            _require(
                previous[0] == row.buffer.mode and abs(previous[1] - rate) <= 1e-6,
                "Buffer quarter control",
            )
    else:
        _require(
            abs(row.power_w) <= THERMAL_COMMAND_WATT_TOLERANCE,
            "Thermal heating before readiness",
        )


def _require_continued_buffer_mode(work, row):
    """Allow idle or the previous mode only before a fresh start was admissible."""
    active = row.power_w > THERMAL_COMMAND_WATT_TOLERANCE or row.buffer.delivered_kwh > 0
    _require(not active or row.buffer.mode == work.continuation_mode, "Thermal continuation mode")


def _expected_temperature(work, row, active, previous):
    """Evaluate the independent heat equation for the admitted portion of an interval."""
    interval_index = active.index
    decay_exponent = (
        work.loss_w_per_c * active.duration_hours / WATTS_PER_KW / work.capacity_kwh_per_c
    )
    decay = exp(-decay_exponent)
    heating_factor = (
        1 - decay_exponent / 2 + decay_exponent * decay_exponent / 6
        if decay_exponent < SMALL_DECAY_EXPONENT
        else (1 - decay) / decay_exponent
    )
    ambient = work.ambient_profile_c[interval_index] if work.ambient_profile_c else work.ambient_c
    return (
        ambient
        + (previous - ambient) * decay
        + (work.efficiency * row.ac_kwh - work.demand_kwh[interval_index] + row.unmet_draw_kwh)
        * heating_factor
        / work.capacity_kwh_per_c
    )
