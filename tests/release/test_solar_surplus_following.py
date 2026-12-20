"""Exercise charge-only following through solving, publication, wire projection and replay."""

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.installation.commands import execution_document, plan_document
from open_energy_planner.installation.surplus_following import preserve_surplus_authority
from open_energy_planner.optimization.adapters.highs.replay import dispatch
from open_energy_planner.planning import InputSnapshot
from tests.app.installation.test_installation import START, problem, solve


def _surplus_snapshot(*, needs_stock, multiple=False):
    """Provide 800 W PV and 200 W demand with at most 400 W of battery charging."""
    inputs = problem(
        prices=(0.24, 0.44), loads=(0.05, 0.15 if needs_stock else 0), pv=(0.2, 0), initial=0.5
    )
    first, second = inputs.intervals
    battery = inputs.batteries[0]
    follower = replace(
        battery,
        can_follow_grid=True,
        battery=replace(battery.battery, minimum_kwh=0.45, charge_limit_w=400),
    )
    batteries = (follower,)
    if multiple:
        fixed = replace(
            follower,
            device_id="other",
            battery=replace(follower.battery, charge_limit_w=0, discharge_limit_w=0),
        )
        batteries = (follower, fixed)
    inputs = replace(
        inputs,
        batteries=batteries,
        intervals=(
            replace(first, duration_h=0.25, sell_price=-0.10),
            replace(second, start=START + timedelta(minutes=15), duration_h=0.25),
        ),
    )
    return InputSnapshot("surplus", "config", START, "measurement", "forecast", "prices", inputs)


@pytest.mark.parametrize("multiple", (False, True))
def test_charge_only_surplus_keeps_residual_export_and_projects_a_legacy_fallback(multiple):
    """Preserve the expected 200 W export with one follower and keep older HA on fixed power."""
    snapshot = _surplus_snapshot(needs_stock=False, multiple=multiple)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    assert result.plan.flows[0].grid_export == pytest.approx(0.05)
    assert document["expected_flows"][0]["grid_export"] == pytest.approx(0.05)

    modern = Plan.parse(execution_document(document, solar_surplus_following=True), "config")
    legacy = Plan.parse(execution_document(document), "config")
    assert modern.steps[0].command.grid_control_mode == "solar_surplus"
    assert modern.steps[0].command.devices[0].mode == "follow_solar_surplus"
    assert modern.steps[0].command.devices[0].fallback_power_w == -400
    assert legacy.steps[0].command.grid_control_mode == "inactive"
    assert legacy.steps[0].command.devices[0].power_w == -400
    if multiple:
        assert modern.steps[0].command.devices[1].mode == "fixed_power"


def test_charge_only_surplus_requires_stock_for_the_costly_quarter():
    """Keep 400 W of charging when later 0.15 kWh discharge would otherwise cross the reserve."""
    snapshot = _surplus_snapshot(needs_stock=True)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    assert result.plan.flows[0].grid_export == pytest.approx(0.05)
    assert result.plan.flows[1].batteries[0].discharge_kwh == pytest.approx(0.15)
    assert document["steps"][0]["grid_control_mode"] == "inactive"


def test_newer_lower_soc_restores_the_fixed_power_before_publication():
    """Withdraw the optional execution mode and retain the original setpoint on changed evidence."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    original = snapshot.problem.batteries[0]
    measured = replace(original, battery=replace(original.battery, initial_kwh=0.49))
    current = replace(snapshot, problem=replace(snapshot.problem, batteries=(measured,)))
    preserve_surplus_authority(document, snapshot, current)
    assert document["steps"][0]["grid_control_mode"] == "inactive"
    assert document["steps"][0]["devices"]["battery"]["power_w"] == -400


def test_archived_solar_surplus_never_discharges_when_a_cloud_causes_net_import():
    """Replay the published charge-only proposal with larger demand and no realized PV."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    weather = replace(snapshot.problem.intervals[0], pv_kwh=0, pv_sources=(("pv", 0),))
    replay, _ = dispatch(
        snapshot.problem, weather, {"battery": 0.5}, document["steps"][0]["devices"]
    )
    assert replay.grid_import == pytest.approx(0.05)
    assert replay.batteries[0].discharge_kwh == 0
    assert replay.batteries[0].charge_kwh == 0


def test_surplus_following_absorbs_only_realized_solar_during_a_cloud():
    """Follow a smaller real surplus while the original fixed target would import."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    weather = replace(snapshot.problem.intervals[0], pv_kwh=0.125, pv_sources=(("pv", 0.125),))
    following, _ = dispatch(
        snapshot.problem, weather, {"battery": 0.5}, document["steps"][0]["devices"]
    )
    fixed, _ = dispatch(
        snapshot.problem,
        weather,
        {"battery": 0.5},
        execution_document(document)["steps"][0]["devices"],
    )
    assert following.grid_import == pytest.approx(0)
    assert following.batteries[0].charge_kwh == pytest.approx(0.075)
    assert fixed.grid_import == pytest.approx(0.025)
