"""Prove scheduled battery power survives storage and bounds physical plans."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.installation.commands import plan_document
from open_energy_planner.installation.model import Installation, InstalledBattery
from open_energy_planner.installation.power_schedule import BatteryPowerSchedule
from open_energy_planner.installation.storage import parse, parse_edit
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval, Status
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.runtime.diagnostics.solver_replay import restore_problem
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.app.installation.support.problems import installation_problem

START = datetime(2026, 12, 17, 20, 45, tzinfo=UTC)


def test_power_schedule_roundtrips_and_clears_explicitly():
    """Keep absent settings compatible and reject time and rating violations."""
    battery = InstalledBattery("battery", "inverter", "sensor.soc", "sensor.power", 5, 2000, 2000)
    settings = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inverter", 2000, 1),), (battery,)
    )
    assert "power_schedule" not in settings.record()["batteries"][0]
    schedule = BatteryPowerSchedule(1320, 420, 1000, 0)
    configured = replace(settings, batteries=(replace(battery, power_schedule=schedule),))
    body = json.loads(json.dumps(configured.record()))
    assert parse(body) == configured
    del body["batteries"][0]["power_schedule"]
    assert parse_edit(body, configured) == configured
    body["batteries"][0]["power_schedule"] = None
    assert parse_edit(body, configured) == settings
    with pytest.raises(ValueError, match="quarter-hour"):
        BatteryPowerSchedule(1319, 420, 1000)
    with pytest.raises(ValueError, match="quarter-hour"):
        BatteryPowerSchedule(420, 420, 1000)
    with pytest.raises(ValueError):
        replace(battery, power_schedule=BatteryPowerSchedule(1320, 420, 2001))


def test_local_window_includes_midnight_and_repeated_quarter():
    """Use local quarter boundaries throughout a plan, including the repeated DST hour."""
    overnight = BatteryPowerSchedule(1320, 420, 1000, 0)
    assert not overnight.contains(START, "Europe/Amsterdam")
    assert overnight.contains(START + timedelta(minutes=15), "Europe/Amsterdam")
    assert overnight.contains(START + timedelta(hours=5), "Europe/Amsterdam")
    assert not overnight.contains(START + timedelta(hours=9, minutes=15), "Europe/Amsterdam")
    repeated = BatteryPowerSchedule(120, 180, 0)
    assert repeated.contains(datetime(2026, 10, 25, 0, 15, tzinfo=UTC), "Europe/Amsterdam")
    assert repeated.contains(datetime(2026, 10, 25, 1, 15, tzinfo=UTC), "Europe/Amsterdam")
    assert not repeated.contains(datetime(2026, 10, 25, 2, 0, tzinfo=UTC), "Europe/Amsterdam")


def test_solver_moves_charge_earlier_and_caps_discharge():
    """Prove the rated plan is rejected and HiGHS prepares stock before the night cap."""
    intervals = tuple(
        Interval(START + timedelta(minutes=15 * index), 0.25, buy, 0, load, 0)
        for index, (buy, load) in enumerate(((0.2, 0), (0.1, 0), (0.6, 0.5), (0.6, 0.5)))
    )
    normal = installation_problem(
        intervals, Battery(5, 0, charge_limit_w=2000, discharge_limit_w=2000)
    )
    scheduled = replace(
        normal,
        batteries=(
            replace(
                normal.batteries[0],
                power_schedule=BatteryPowerSchedule(1320, 420, 1000, 800),
                schedule_timezone="Europe/Amsterdam",
            ),
        ),
    )
    base = HighsSolver().solve(normal)
    assert base.status is Status.OPTIMAL
    with pytest.raises(ValueError, match="Battery terminal bounds"):
        validate(scheduled, base.plan)
    result = HighsSolver().solve(scheduled)
    assert result.status is Status.OPTIMAL
    costs = validate(scheduled, result.plan)
    flows = [piece.batteries[0] for piece in result.plan.flows]
    assert [row.charge_kwh for row in flows] == pytest.approx([0.15, 0.25, 0, 0])
    assert [row.discharge_kwh for row in flows] == pytest.approx([0, 0, 0.2, 0.2])
    snapshot = InputSnapshot(
        "window", "config", START, "measurement", "forecast", "prices", scheduled
    )
    document = plan_document(snapshot, result, costs, START)
    assert restore_problem(document["input_snapshot"]["problem"]) == scheduled
    assert [row["devices"]["battery"]["power_w"] for row in document["steps"]] == [
        -600,
        -1000,
        800,
        800,
    ]


def test_follow_grid_uses_the_scheduled_caps_across_a_boundary():
    """A zero-grid target cannot continue at the old rating after the window begins."""
    intervals = (
        Interval(START, 0.25, 0.2, 0, 0, 0),
        Interval(START + timedelta(minutes=15), 0.25, 0.2, 0, 0, 0),
    )
    inputs = installation_problem(
        intervals, Battery(5, 2, charge_limit_w=2000, discharge_limit_w=2000)
    )
    inputs = replace(
        inputs,
        batteries=(
            replace(
                inputs.batteries[0],
                can_follow_grid=True,
                power_schedule=BatteryPowerSchedule(1320, 420, 1000, 0),
                schedule_timezone="Europe/Amsterdam",
            ),
        ),
    )
    result = HighsSolver().solve(inputs)
    costs = validate(inputs, result.plan)
    snapshot = InputSnapshot(
        "following", "config", START, "measurement", "forecast", "prices", inputs
    )
    commands = [
        step["devices"]["battery"]["dispatch"]
        for step in plan_document(snapshot, result, costs, START)["steps"]
    ]
    assert [command["charge_limit_w"] for command in commands] == [2000, 1000]
    assert [command["discharge_limit_w"] for command in commands] == [2000, 0]
    assert commands[1]["discharge_destination"] == "disabled"
