"""Build physical quarter intervals and boiler work from an admitted planning window."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.thermal.model import (
    THERMAL_DISPATCH_LEAD_SECONDS,
    THERMAL_RUNNING_POWER_FRACTION,
    WATER_KWH_PER_LITRE_C,
    ThermalWork,
)
from open_energy_planner.core.units import SECONDS_PER_HOUR
from open_energy_planner.installation.model import slice_interval
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES


@dataclass(frozen=True)
class DispatchWindow:
    """Hold the exact observed and rounded dispatch boundaries for refined heat work."""

    intervals: tuple
    now: datetime
    ready: datetime
    zone: ZoneInfo


def dispatch_ready(now, additional_solver_time_s=0):
    """Extend the lead for this solve and round up without shortening it."""
    dispatch = now + timedelta(seconds=THERMAL_DISPATCH_LEAD_SECONDS + additional_solver_time_s)
    minute = dispatch.replace(second=0, microsecond=0)
    return minute + timedelta(minutes=bool(dispatch.second or dispatch.microsecond))


def _boundaries(step, ready_at):
    """Use the original edges, the readiness edge and each complete quarter boundary."""
    end = step.start + timedelta(hours=step.duration_h)
    boundaries = {step.start, end}
    if step.start < ready_at < end:
        boundaries.add(ready_at)
    quarter = step.start.replace(
        minute=step.start.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES,
        second=0,
        microsecond=0,
    )
    while quarter < end:
        if quarter > step.start:
            boundaries.add(quarter)
        quarter += timedelta(minutes=FINE_INTERVAL_MINUTES)
    return sorted(boundaries)


def _refine_bonus(bonus, parents):
    """Copy the existing economic decisions to each physical child interval."""
    return replace(
        bonus,
        rates=tuple(bonus.rates[index] for index in parents),
        caps_kwh=tuple(bonus.caps_kwh[index] for index in parents),
        periods=tuple(bonus.periods[index] for index in parents),
        prevent_battery_export=tuple(bonus.prevent_battery_export[index] for index in parents)
        if bonus.prevent_battery_export
        else (),
    )


def refine(problem, ready_at):
    """Give heaters quarter controls without releasing existing battery or appliance groups."""
    intervals, parents = [], []
    for parent_index, step in enumerate(problem.intervals):
        parent = replace(step, control_group=step.control_group or f"thermal-parent:{parent_index}")
        for left, right in pairwise(_boundaries(step, ready_at)):
            intervals.append(slice_interval(parent, left, right))
            parents.append(parent_index)
    return replace(
        problem,
        intervals=tuple(intervals),
        reserve_checkpoints=problem.reserve_checkpoints
        or tuple(step.start + timedelta(hours=step.duration_h) for step in problem.intervals),
        export_bonuses=tuple(_refine_bonus(bonus, parents) for bonus in problem.export_bonuses),
    )


def boiler_work(row, reading, window, zone):
    """Build one boiler's inherited dispatch state and remaining hourly draw."""
    draws = tuple(
        row["draw_profile_kwh"][step.start.astimezone(zone).hour]
        * max(
            0,
            (
                step.start + timedelta(hours=step.duration_h) - max(step.start, window.now)
            ).total_seconds(),
        )
        / SECONDS_PER_HOUR
        for step in window.intervals
    )
    running = reading["power_w"] >= row["heater_w"] * THERMAL_RUNNING_POWER_FRACTION
    return ThermalWork(
        row["id"],
        window.now if running else window.ready,
        reading["temperature_c"],
        row["minimum_c"],
        row["maximum_c"],
        row["ambient_c"],
        row["volume_litres"] * WATER_KWH_PER_LITRE_C,
        row["loss_w_per_c"],
        row["heater_w"],
        1,
        draws,
        max(row["minimum_c"], reading["temperature_c"]),
        state_at=window.now,
        initially_heating=running,
    )
