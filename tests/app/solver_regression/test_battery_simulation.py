"""Run historical battery alternatives through the native optimizer."""

import json
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.battery_simulation import Scenario, solve_scenario
from tests.app.solver_regression.bus_cases import network, slots, storage
from tests.app.solver_regression.cases import START


def recorded_plan(problem):
    """Build the archive on the public solver and runtime-independent validation path."""
    result = HighsSolver().solve(problem)
    assert result.plan is not None
    document = {
        "plan_id": "original",
        "strategy": "minimize cost",
        "input_snapshot": {"problem": asdict(problem)},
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
    assert json.loads(json.dumps(alternative["expected_flows"][0])) == original["expected_flows"][0]
    assert [
        row["batteries"][0]["discharge_kwh"] for row in alternative["expected_flows"]
    ] == pytest.approx((0, 0, 0, 1))
    assert result["economics"]["alternative"] - result["economics"]["original"] == pytest.approx(
        0.10
    )
    assert json.dumps(original) == original_bytes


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


def test_impossible_terminal_power_has_no_preview():
    """A fixed power over the terminal rating is infeasible and no command escapes."""
    original = recorded_plan(network(slots((0.30,), (0,)), (storage("A"),)))
    result = solve_scenario(
        original, Scenario(START, START + timedelta(minutes=15), "A", "charge", 5000)
    )
    assert result == {"status": "infeasible"}
