"""Run historical battery alternatives through the native optimizer."""

import json
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles.model import ApplianceWork, CycleProfile
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.battery_simulation import Scenario, solve_scenario
from open_energy_planner.planning import InputSnapshot
from tests.app.solver_regression.bus_cases import network, slots, storage
from tests.app.solver_regression.cases import START


def recorded_plan(problem):
    """Build the archive on the public solver and runtime-independent validation path."""
    result = HighsSolver().solve(problem)
    assert result.plan is not None
    snapshot = InputSnapshot("simulation", "site", START, "meter", "forecast", "prices", problem)
    document = {
        "plan_id": "original",
        "strategy": "minimize cost",
        "input_snapshot": snapshot.record(),
        "expected_flows": [asdict(flow) for flow in result.plan.flows],
        "independent_costs": asdict(validate(problem, result.plan)),
        "appliance_schedule": [],
    }
    return json.loads(json.dumps(document, default=lambda instant: instant.isoformat()))


def test_period_simulation_keeps_prefix_and_moves_discharge():
    """Cheap stock remains charged before the edit and 1 kWh moves from 43 to 33 cents."""
    problem = network(
        slots((0.20, 0.43, 0.41, 0.33), (0, 0, 0, 0), loads=(0, 1, 0, 1)),
        (storage("A"),),
    )
    original = recorded_plan(problem)
    original_bytes = json.dumps(original)
    result = solve_scenario(
        original,
        Scenario(
            START + timedelta(minutes=15), START + timedelta(minutes=45), None, "skip_discharge"
        ),
    )
    assert result["status"] == "optimal"
    alternative = result["plan"]
    assert alternative["device_commands"] is False
    assert alternative["solution_status"] == result["status"]
    assert json.loads(json.dumps(alternative["expected_flows"][0])) == original["expected_flows"][0]
    assert [
        row["batteries"][0]["discharge_kwh"] for row in alternative["expected_flows"]
    ] == pytest.approx((0, 0, 0, 1))
    assert result["economics"]["alternative"] - result["economics"]["original"] == pytest.approx(
        0.10
    )
    assert all(
        "dispatch" not in device
        for step in result["plan"]["steps"]
        for device in step["devices"].values()
    )
    assert json.dumps(original) == original_bytes


def test_simulated_solar_charge_keeps_zero_grid_mode():
    """A solar-only alternative retains grid following without executable dispatch limits."""
    unit = replace(storage("A"), can_follow_grid=True)
    problem = network(slots((0.3,), (0,), pv=(0.3,)), (unit,))
    result = solve_scenario(
        recorded_plan(problem), Scenario(START, START + timedelta(minutes=15), "A", "charge", 1200)
    )
    alternative = result["plan"]
    step = alternative["steps"][0]
    assert step["grid_control_mode"] == "zero_grid"
    assert step["devices"]["A"]["mode"] == "follow_grid_target"
    assert "dispatch" not in step["devices"]["A"]
    assert alternative["device_commands"] is False


def test_fixed_power_on_split_quarter_counts_original_billing_durations():
    """At 2 kW, segments of five and ten minutes consume 1/6 and 1/3 kWh at DC."""
    original_quarter = slots((0.30, 0.30), (0, 0))
    first = replace(original_quarter[0], control_group="first", duration_h=5 / 60)
    second = replace(first, start=START + timedelta(minutes=5), duration_h=10 / 60)
    problem = network((first, second, original_quarter[1]), (storage("A"),))
    original = recorded_plan(problem)
    result = solve_scenario(
        original, Scenario(START, START + timedelta(minutes=15), "A", "charge", 2000)
    )
    assert result["status"] == "optimal"
    assert [flow["batteries"][0]["charge_kwh"] for flow in result["plan"]["expected_flows"]][
        :2
    ] == pytest.approx((1 / 6, 1 / 3))
    assert result["economics"]["alternative"] == pytest.approx(0.15)


@pytest.mark.parametrize("with_optional_task", [False, True])
def test_impossible_terminal_power_has_no_preview(with_optional_task):
    """A fixed power over the terminal rating is infeasible and no command escapes."""
    problem = network(slots((0.30,), (0,)), (storage("A"),))
    if with_optional_task:
        appliance = ApplianceWork(
            "dishwasher",
            "sensor.dishwasher_energy",
            START,
            START + timedelta(minutes=15),
            CycleProfile((1000,)),
        )
        problem = replace(problem, appliances=(appliance,))
    original = recorded_plan(problem)
    result = solve_scenario(
        original, Scenario(START, START + timedelta(minutes=15), "A", "charge", 5000)
    )
    assert result == {"status": "infeasible"}


@pytest.mark.parametrize(
    ("action", "device", "power", "duration"),
    [
        ("charge", None, 1000, 15),
        ("charge", "A", 0, 15),
        ("discharge", "A", 1000, 30),
        ("skip_charge", "A", 1000, 15),
        ("unknown", "A", None, 15),
        ("idle", None, None, 10),
    ],
)
def test_simulation_rejects_ambiguous_actions(action, device, power, duration):
    """Refuse invalid targets, unexpected watt values and partial control quarters."""
    with pytest.raises(ValueError):
        Scenario(START, START + timedelta(minutes=duration), device, action, power)


def test_archive_refuses_outside_range_and_unknown_battery():
    """Reject an invalid frozen-plan scope before running the native solver."""
    original = recorded_plan(network(slots((0.30,), (0,)), (storage("A"),)))
    with pytest.raises(ValueError, match="within the original plan"):
        solve_scenario(original, Scenario(START, START + timedelta(minutes=30), None, "idle"))
    with pytest.raises(ValueError, match="Select a battery"):
        solve_scenario(original, Scenario(START, START + timedelta(minutes=15), "B", "idle"))
