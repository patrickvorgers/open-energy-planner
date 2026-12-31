"""Prove scheduled battery power survives storage and bounds physical plans."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from open_energy_planner.installation.commands import execution_document, plan_document
from open_energy_planner.installation.model import Installation, InstalledBattery
from open_energy_planner.installation.power_schedule import BatteryPowerSchedule
from open_energy_planner.installation.storage import parse, parse_edit, sources
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval, Status
from open_energy_planner.planning import InputSnapshot, _authority_boundary_changed
from open_energy_planner.runtime.diagnostics.solver_replay import restore_problem
from open_energy_planner.savings.context import physical_context
from open_energy_planner.solar.calculation.model import SolarConfiguration, SolarInverter
from tests.app.forecast.support.basis import forecast_basis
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


def test_override_binding_accepts_a_battery_at_the_existing_measurement_key_limit():
    """The optional override fits any battery identity whose existing power key fits."""
    identity = "b" * 114
    battery = InstalledBattery(
        identity,
        "inverter",
        "sensor.soc",
        "sensor.power",
        5,
        2000,
        2000,
        power_schedule=BatteryPowerSchedule(1320, 420, 1000, override_entity="input_boolean.skip"),
    )
    settings = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inverter", 2000, 1),), (battery,)
    )
    restored = parse(json.loads(json.dumps(settings.record())))
    assert restored == settings
    bindings = {binding.key: binding.entity_id for binding in sources(restored).bindings}
    assert bindings[f"battery.{identity}.power"] == "sensor.power"
    assert bindings[f"battery.{identity}.skip"] == "input_boolean.skip"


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
    restored = physical_context(document)
    assert restored.batteries == scheduled.batteries
    assert [row["devices"]["battery"]["power_w"] for row in document["steps"]] == [
        -600,
        -1000,
        800,
        800,
    ]


@pytest.mark.parametrize("charged_w", [0, 1000])
def test_scheduled_charge_limit_saturates_storage_for_pv_clipping(charged_w):
    """Both solve and validation use the time cap when fixed PV must be clipped."""
    from tests.app.installation.test_installation import problem

    inputs = problem(prices=(0,), loads=(0,), pv=(1,), initial=0.1)
    step = replace(
        inputs.intervals[0], start=START + timedelta(minutes=15), duration_h=0.25, sell_price=-1
    )
    unit = replace(
        inputs.batteries[0],
        battery=replace(inputs.batteries[0].battery, charge_limit_w=2000),
        power_schedule=BatteryPowerSchedule(1320, 420, charged_w),
        schedule_timezone="Europe/Amsterdam",
    )
    inputs = replace(inputs, intervals=(step,), batteries=(unit,))
    result = HighsSolver().solve(inputs)
    assert result.status is Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.inverters[0].clipping
    assert flow.batteries[0].charge_kwh == pytest.approx(charged_w * step.duration_h / 1000)
    validate(inputs, result.plan)


@pytest.mark.parametrize(
    "entity",
    ["binary_sensor.quiet_override", "input_boolean.quiet_override", "switch.quiet_override"],
)
def test_home_assistant_override_changes_the_solved_and_published_limits(entity):
    """Only on bypasses the window, with the original settings and archive remaining intact."""
    schedule = BatteryPowerSchedule(1200, 420, 1000, 0, override_entity=entity)
    battery = InstalledBattery(
        "battery",
        "inverter",
        "sensor.soc",
        "sensor.power",
        5,
        2000,
        2000,
        power_schedule=schedule,
    )
    settings = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inverter", 2000, 1),), (battery,)
    )
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, off = forecast_basis(START, solar, settings=settings)
    key = "battery.battery.skip"
    spec = next(row for row in configuration.bindings if row.key == key)
    assert (spec.entity_id, spec.quantity, spec.required) == (entity, "binary", False)

    missing = replace(off, readings=tuple(row for row in off.readings if row.key != key))
    on = replace(
        off,
        readings=tuple(replace(row, value=1) if row.key == key else row for row in off.readings),
    )
    for report, overridden in ((missing, False), (off, False), (on, True)):
        basis = source.current(configuration, START, report=report)
        unit = basis.problem.batteries[0]
        assert unit.power_schedule == schedule
        assert unit.power_schedule_overridden is overridden
        assert unit.terminal_power_limits(START) == ((2000, 2000) if overridden else (1000, 0))
        intervals = tuple(
            replace(step, buy_price=1, load_kwh=0.5) for step in basis.problem.intervals[:2]
        )
        problem = replace(basis.problem, intervals=intervals)
        result = HighsSolver().solve(problem)
        costs = validate(problem, result.plan)
        discharged = [flow.batteries[0].discharge_kwh for flow in result.plan.flows]
        assert discharged == pytest.approx([0.5, 0.5] if overridden else [0, 0])
        snapshot = InputSnapshot(
            "override", configuration.revision, START, report.version, "forecast", "prices", problem
        )
        plan = plan_document(snapshot, result, costs, START)
        authoritative = execution_document(plan)
        assert authoritative.get("battery_power_overrides", []) == (
            ["battery"] if overridden else []
        )
        restored = physical_context(plan)
        assert restored.batteries == problem.batteries


def test_in_flight_battery_plan_cannot_publish_after_timezone_change():
    """Reject the original solve if the same local window maps to new UTC quarters."""
    problem = installation_problem(
        (Interval(START, 0.25, 0.2, 0, 0, 0),),
        Battery(5, 2, charge_limit_w=2000, discharge_limit_w=2000),
    )
    unit = replace(
        problem.batteries[0],
        power_schedule=BatteryPowerSchedule(1320, 420, 1000),
        schedule_timezone="Europe/Amsterdam",
    )
    original = InputSnapshot(
        "zone",
        "config",
        START,
        "measurement",
        "forecast",
        "prices",
        replace(problem, batteries=(unit,)),
    )
    changed = replace(
        original, problem=replace(problem, batteries=(replace(unit, schedule_timezone="UTC"),))
    )
    assert _authority_boundary_changed(original, original) is None
    assert _authority_boundary_changed(original, changed) == "configuration_changed"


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
