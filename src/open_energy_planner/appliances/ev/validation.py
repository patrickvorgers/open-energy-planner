"""Independent arithmetic and command-shape checks for vehicle charging candidates."""

from datetime import timedelta
from itertools import pairwise
from math import isfinite

from open_energy_planner.appliances.ev.model import delivered_power, tail_options, windows
from open_energy_planner.core.units import SECONDS_PER_HOUR, WATTS_PER_KW

EV_COMMAND_WATT_TOLERANCE = 1e-5


def _require(condition, reason):
    """Fail closed on an inconsistent candidate before any HA command can be published."""
    if not condition:
        raise ValueError(reason)


def _validate_interval_charge(work, step, row, tolerance):
    """Check the per-segment energy and attainable physical charging command."""
    _require(
        all(
            isfinite(value) and value >= -tolerance
            for value in (row.ac_kwh, row.stored_kwh, row.power_w)
        ),
        "EV finite nonnegative charge",
    )
    _require(
        row.power_w <= work.maximum_w + EV_COMMAND_WATT_TOLERANCE,
        "EV power limit",
    )
    if row.power_w > EV_COMMAND_WATT_TOLERANCE:
        end = step.start + timedelta(hours=step.duration_h)
        _require(step.start >= work.ready_at and end <= work.deadline, "EV time window")
        _require(row.power_w + EV_COMMAND_WATT_TOLERANCE >= work.minimum_w, "EV minimum power")
        if work.control == "on_off":
            _require(
                abs(row.power_w - work.maximum_w) <= EV_COMMAND_WATT_TOLERANCE,
                "EV fixed power",
            )
    _require(
        abs(row.ac_kwh - row.power_w * step.duration_h / WATTS_PER_KW) <= tolerance,
        "EV AC energy",
    )
    _require(
        abs(
            row.stored_kwh
            - delivered_power(max(0, row.power_w), work.delivery_points)
            * step.duration_h
            / WATTS_PER_KW
        )
        <= tolerance,
        "EV conversion energy",
    )


def _validate_command_windows(work, commands, intervals, tolerance):
    """Check continuity, one setpoint and the exact permitted stop for the session."""
    partial_stops = 0
    allowed_stops = tail_options(work, intervals)
    for window in windows(work, intervals):
        rows = [
            (step, power) for step, power in commands if window.start <= step.start < window.end
        ]
        active = [(step, power) for step, power in rows if power > EV_COMMAND_WATT_TOLERANCE]
        if not active:
            continue
        first_power = active[0][1]
        _require(
            active[0][0].start == window.start
            and all(
                abs(power - first_power) <= EV_COMMAND_WATT_TOLERANCE for _step, power in active
            ),
            "EV command group",
        )
        stop = active[-1][0].start + timedelta(hours=active[-1][0].duration_h)
        active_hours = sum(step.duration_h for step, _power in active)
        _require(
            abs(active_hours - (stop - window.start).total_seconds() / SECONDS_PER_HOUR)
            <= tolerance,
            "EV interrupted command group",
        )
        if stop != window.end:
            partial_stops += 1
            _require(
                any(
                    abs(first_power - power) <= EV_COMMAND_WATT_TOLERANCE
                    and abs((stop - window.start).total_seconds() - seconds)
                    <= tolerance * SECONDS_PER_HOUR
                    for power, seconds in allowed_stops
                ),
                "EV partial stop",
            )
    _require(partial_stops <= 1, "EV multiple partial stops")


def validate(problem, plan, tolerance):
    """Reject wrong vehicles, fabricated energy, out-of-window charging and unattainable setpoints."""
    work_by_id = {work.session_id: work for work in problem.ev_work}
    energy = dict.fromkeys(work_by_id, 0.0)
    commands = {identity: [] for identity in work_by_id}

    for step, flow in zip(problem.intervals, plan.flows, strict=True):
        rows = {row.session_id: row for row in flow.ev}
        _require(len(rows) == len(flow.ev) and set(rows) == set(work_by_id), "EV identities")
        for identity, row in rows.items():
            work = work_by_id[identity]
            _validate_interval_charge(work, step, row, tolerance)
            energy[identity] += row.stored_kwh
            _require(energy[identity] <= work.required_kwh + tolerance, "EV target overcharge")
            commands[identity].append((step, row.power_w))
    for identity, work in work_by_id.items():
        _validate_command_windows(work, commands[identity], problem.intervals, tolerance)


def switch_penalty(problem, plan):
    """Independently charge each charge point's on/off transitions between adjacent EV windows.

    A window is charging when its planned AC power is positive, so power to zero
    is off. Only transitions between adjacent windows count, and the state before
    the first window is not charged.
    """
    commands = {work.session_id: [] for work in problem.ev_work}
    for step, flow in zip(problem.intervals, plan.flows, strict=True):
        for row in flow.ev:
            commands[row.session_id].append((step, row.power_w))
    penalty = 0.0
    for work in problem.ev_work:
        if work.switch_cost <= 0:
            continue
        active = [
            any(
                step.start >= window.start
                and step.start < window.end
                and power > EV_COMMAND_WATT_TOLERANCE
                for step, power in commands[work.session_id]
            )
            for window in windows(work, problem.intervals)
        ]
        penalty += work.switch_cost * sum(
            previous != current for previous, current in pairwise(active)
        )
    return penalty
