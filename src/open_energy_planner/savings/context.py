"""Reconstruct typed physics from original plan evidence without reoptimizing it."""

from dataclasses import replace
from datetime import datetime, timedelta

from open_energy_planner.core.electrical import nominal_phase_voltage
from open_energy_planner.solar.calculation.model import SolarInverter

from ..installation.model import BatteryState, InstallationProblem, PVUnit
from ..installation.valuation import TerminalValuation
from ..optimization.domain import Battery, Interval


def appliance_schedule(plan, *, immediate=False):
    """Project the same acknowledged cycles at their frozen or immediate reference starts."""
    from open_energy_planner.appliances.cycles.model import restore_profile

    data = plan["input_snapshot"]["problem"]
    intervals = data["intervals"]
    schedules = {row["task_id"]: row for row in plan.get("appliance_schedule", ())}
    result = []
    for work in data.get("appliances", ()):
        if not immediate and work["task_id"] not in schedules:
            continue
        cycle = restore_profile(work["profile"])
        start = (
            datetime.fromisoformat(work["fixed_start"])
            if work.get("fixed_start")
            else max(
                datetime.fromisoformat(work["ready_at"]),
                datetime.fromisoformat(intervals[0]["start"]),
            )
            if immediate
            else datetime.fromisoformat(schedules[work["task_id"]]["start"])
        )
        result.append(
            {
                "task_id": work["task_id"],
                "entity_id": work["entity_id"],
                "start": start.isoformat(),
                "end": (start + timedelta(seconds=cycle.duration_seconds)).isoformat(),
                "interval_kwh": [
                    cycle.energy(
                        start,
                        datetime.fromisoformat(step["start"]),
                        datetime.fromisoformat(step["start"]) + timedelta(hours=step["duration_h"]),
                    )
                    for step in intervals
                ],
            }
        )
    return result


def _archived_battery(row):
    """Restore a battery's original physical state and optional hold deadline."""
    hold_until = row.get("calibration_hold_until")
    due_at = row.get("calibration_due_at")
    earliest_at = row.get("calibration_earliest_at")
    return BatteryState(
        **{
            **row,
            "battery": Battery(**row["battery"]),
            "calibration_hold_until": datetime.fromisoformat(hold_until) if hold_until else None,
            "calibration_due_at": datetime.fromisoformat(due_at) if due_at else None,
            "calibration_earliest_at": datetime.fromisoformat(earliest_at) if earliest_at else None,
        }
    )


def physical_context(plan, *, immediate_appliances=False):
    """Read only installation physics. Tariffs, counter states and measurements have separate owners."""
    data = plan["input_snapshot"]["problem"]
    intervals = tuple(
        Interval(
            **{
                **row,
                "start": datetime.fromisoformat(row["start"]),
                "pv_sources": tuple(tuple(pair) for pair in row.get("pv_sources", ())),
            }
        )
        for row in data["intervals"]
    )
    if data.get("ev_work"):
        flows = plan["expected_flows"]
        if len(flows) != len(intervals):
            raise ValueError("EV service evidence is incomplete")
        intervals = tuple(
            replace(step, load_kwh=step.load_kwh + sum(row["ac_kwh"] for row in flow["ev"]))
            for step, flow in zip(intervals, flows, strict=True)
        )
    if data.get("thermal_work"):
        flows = plan["expected_flows"]
        if len(flows) != len(intervals):
            raise ValueError("Thermal service evidence is incomplete")
        intervals = tuple(
            replace(step, load_kwh=step.load_kwh + sum(row["ac_kwh"] for row in flow["thermal"]))
            for step, flow in zip(intervals, flows, strict=True)
        )
    if data.get("appliances"):
        schedules = appliance_schedule(plan, immediate=immediate_appliances)
        intervals = tuple(
            replace(
                step, load_kwh=step.load_kwh + sum(row["interval_kwh"][index] for row in schedules)
            )
            for index, step in enumerate(intervals)
        )
    curves = tuple(
        TerminalValuation(
            **{
                **row,
                "window_start": datetime.fromisoformat(row["window_start"]),
                "window_end": datetime.fromisoformat(row["window_end"]),
                "tariff_evidence": (),
            }
        )
        for row in data.get("terminal_valuations", ())
    )
    return InstallationProblem(
        intervals=intervals,
        inverters=tuple(SolarInverter(**row) for row in data["inverters"]),
        batteries=tuple(_archived_battery(row) for row in data["batteries"]),
        pv_sources=tuple(PVUnit(**row) for row in data["pv_sources"]),
        grid_import_limit_w=data["grid_import_limit_w"],
        grid_export_limit_w=data["grid_export_limit_w"],
        connection_phases=data.get("connection_phases"),
        fuse_a=data.get("fuse_a"),
        ev_phase_configured=data.get("ev_phase_configured", False),
        phase_voltage_v=data.get("phase_voltage_v", nominal_phase_voltage(None)),
        terminal_valuations=curves,
    )
