"""Exercise charge-only following through solving, publication, wire projection and replay."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from custom_components.open_energy_planner.observation_bridge import ObservationBridge
from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.home_assistant import plan_api
from open_energy_planner.installation.commands import execution_document, plan_document
from open_energy_planner.installation.model import island_problem
from open_energy_planner.installation.surplus_following import preserve_surplus_authority
from open_energy_planner.installation.valuation import TerminalValuation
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
    explicit = Plan.parse(execution_document(document, explicit_battery_dispatch=True), "config")
    assert explicit.steps[0].command.devices[0].objective == "charge_from_surplus"
    if multiple:
        assert modern.steps[0].command.devices[1].mode == "fixed_power"
        fixed = explicit.steps[0].command.devices[1]
        assert fixed.power_w == 0
        assert fixed.dispatch.charge_source == fixed.dispatch.discharge_destination == "disabled"


def test_charge_only_surplus_requires_stock_for_the_costly_quarter():
    """Keep 400 W of charging when later 0.15 kWh discharge would otherwise cross the reserve."""
    snapshot = _surplus_snapshot(needs_stock=True)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    assert result.plan.flows[0].grid_export == pytest.approx(0.05)
    assert result.plan.flows[1].batteries[0].discharge_kwh == pytest.approx(0.15)
    assert document["steps"][0]["grid_control_mode"] == "inactive"


@pytest.mark.parametrize("explicit", (False, True), ids=("legacy", "explicit"))
def test_island_transition_revokes_solar_surplus_charging_until_a_new_grid_plan(explicit):
    """Solve both grid modes and require a new command boundary on reconnection."""
    snapshot = _surplus_snapshot(needs_stock=False)
    grid_problem = snapshot.problem
    first, second = grid_problem.intervals
    reduced_pv = replace(first, pv_kwh=0.125, pv_sources=(("pv", 0.125),))
    disconnected = island_problem(replace(grid_problem, intervals=(reduced_pv, second)))
    bridge = ObservationBridge(
        {},
        {
            "revision": "config",
            "bindings": [
                {
                    "key": "grid.island_mode",
                    "entity_id": "binary_sensor.island",
                    "quantity": "binary",
                    "required": False,
                    "multiplier": 1,
                    "maximum_age_s": 60,
                    "timestamp_attribute": None,
                }
            ],
        },
    )

    def transition(mode, now, inputs):
        assert bridge.record_grid_mode(mode, now)
        current = replace(
            snapshot,
            problem=inputs,
            island_mode=mode == "on",
            grid_mode_boundary=now.isoformat(),
        )
        result = solve(inputs)
        document = plan_document(current, result, result.plan.costs, now)
        packet = execution_document(
            document, solar_surplus_following=True, explicit_battery_dispatch=explicit
        )
        assert bridge.admits_grid_mode(packet)
        return packet, result.plan.flows[0]

    original, _ = transition("off", START, grid_problem)
    following_mode = "dynamic_power" if explicit else "follow_solar_surplus"
    assert Plan.parse(original, "config").steps[0].command.devices[0].mode == following_mode

    island, flow = transition("on", START + timedelta(seconds=1), disconnected)
    assert not bridge.admits_grid_mode(original)
    assert flow.grid_import == flow.grid_export == 0
    accepted = Plan.parse(island, "config")
    assert accepted.island_mode
    island_battery = accepted.steps[0].command.devices[0]
    assert island_battery.mode == "fixed_power"
    if explicit:
        assert not island_battery.dispatch.requires_grid

    restored, _ = transition("off", START + timedelta(seconds=2), grid_problem)
    assert not bridge.admits_grid_mode(original)
    assert not bridge.admits_grid_mode(island)
    assert Plan.parse(restored, "config").steps[0].command.devices[0].mode == following_mode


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


def test_http_plan_negotiates_charge_only_independently_for_each_client(monkeypatch):
    """Fetch one real HiGHS plan in both wire formats while preserving its identity."""

    async def scenario(document):
        """Read the real endpoint with and without the integration capability."""
        state = {
            "enabled": True,
            "command_suspended": False,
            "instance_id": "test-instance",
            "plan": document,
        }
        repository = SimpleNamespace(committed_control_state=lambda: state)
        live = SimpleNamespace(configuration=SimpleNamespace(revision="config"))
        app = web.Application()
        app.router.add_get(
            "/v1/ha/plan", plan_api.plan_handler(repository, live, asyncio.Lock(), dict)
        )
        async with TestClient(TestServer(app)) as client:
            for capability, expected in (
                ("battery_dispatch", "dynamic_power"),
                ("solar_surplus_following", "follow_solar_surplus"),
                (None, "fixed_power"),
            ):
                params = {"plan_id": document["plan_id"]}
                if capability is not None:
                    params[capability] = "1"
                async with client.get("/v1/ha/plan", params=params) as response:
                    assert response.status == 200
                    body = await response.json()
                plan = Plan.parse(body["plan"], "config")
                assert plan.plan_id == document["plan_id"]
                assert plan.steps[0].command.devices[0].mode == expected
                if capability == "battery_dispatch":
                    command = plan.steps[0].command
                    battery = command.devices[0]
                    assert command.grid_control_mode == "inactive"
                    assert battery.power_w is None
                    assert battery.fallback_power_w is None
                    assert battery.dispatch.record() == {
                        "objective": "charge_from_surplus",
                        "charge_source": "surplus_only",
                        "discharge_destination": "disabled",
                        "charge_limit_w": 400,
                        "discharge_limit_w": 0,
                    }

    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    monkeypatch.setattr(
        plan_api,
        "datetime",
        SimpleNamespace(now=lambda _: START, fromisoformat=datetime.fromisoformat),
    )
    asyncio.run(scenario(document))


@pytest.mark.parametrize(
    ("demand", "sell", "following", "mode", "objective", "destination", "target"),
    [
        (0.5, 0, False, "fixed_power", None, "self_consumption_only", 500),
        (0, 0.5, False, "fixed_power", None, "export_allowed", 1000),
        (0.5, 0, True, "dynamic_power", "follow_grid_target", "self_consumption_only", None),
        (0, 0, False, "fixed_power", None, "disabled", 0),
    ],
)
def test_solved_battery_flow_exposes_its_execution_permissions(
    demand, sell, following, mode, objective, destination, target
):
    """Distinguish planned sale, self-consumption, idle and dynamic regulation."""
    inputs = problem(prices=(1,), loads=(demand,), pv=(0,), initial=1)
    battery = replace(
        inputs.batteries[0],
        can_follow_grid=following,
        battery=replace(inputs.batteries[0].battery, charge_limit_w=0)
        if following
        else inputs.batteries[0].battery,
    )
    inputs = replace(
        inputs, intervals=(replace(inputs.intervals[0], sell_price=sell),), batteries=(battery,)
    )
    snapshot = InputSnapshot(
        "permissions", "config", START, "measurement", "forecast", "prices", inputs
    )
    result = solve(inputs)
    stored = plan_document(snapshot, result, result.plan.costs, START)
    wire = execution_document(stored, explicit_battery_dispatch=True)
    [instruction] = Plan.parse(wire, "config").steps[0].command.devices
    assert instruction.mode == mode
    assert instruction.power_w == target
    assert instruction.dispatch.record() == {
        "objective": objective,
        "charge_source": "disabled",
        "discharge_destination": destination,
        "charge_limit_w": 0,
        "discharge_limit_w": 1000 if following else target,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"charge_source": "grid_allowed"},
        {"discharge_destination": "self_consumption_only", "discharge_limit_w": 100},
        {"charge_limit_w": 0},
        {"power_w": -400},
        {"fallback_power_w": -400},
    ],
)
def test_surplus_wire_rejects_broader_permissions_and_targets(changes):
    """Reject dynamics that can charge from the grid or discharge in a surplus window."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    stored = plan_document(snapshot, result, result.plan.costs, START)
    wire = execution_document(stored, explicit_battery_dispatch=True)
    wire["steps"][0]["devices"]["battery"].update(changes)
    with pytest.raises(ValueError):
        Plan.parse(wire, "config")


def test_solar_surplus_keeps_stock_with_a_proved_terminal_value():
    """Do not sacrifice forecast value after the horizon, even with no later scheduled discharge."""
    snapshot = _surplus_snapshot(needs_stock=False)
    valuation = TerminalValuation(
        "battery",
        0.45,
        0.13,
        0.05,
        START,
        START + timedelta(minutes=30),
        "trailing_window_proxy",
    )
    inputs = replace(snapshot.problem, terminal_valuations=(valuation,))
    result = solve(inputs)
    document = plan_document(replace(snapshot, problem=inputs), result, result.plan.costs, START)
    assert result.plan.flows[0].grid_export == pytest.approx(0.05)
    assert document["steps"][0]["grid_control_mode"] == "inactive"


@pytest.mark.parametrize("fallback", (None, True, 0, 400, -1.5))
def test_wire_rejects_an_invalid_charge_only_fallback(fallback):
    """Reject missing, non-integer or nonnegative fallback commands during plan admission."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = execution_document(document, solar_surplus_following=True)
    packet["steps"][0]["devices"]["battery"]["fallback_power_w"] = fallback
    with pytest.raises(ValueError, match="requires a fixed charging fallback"):
        Plan.parse(packet, "config")


@pytest.mark.parametrize("additional_mode", ("follow_solar_surplus", "follow_grid_target"))
def test_wire_rejects_an_additional_follower_in_a_solar_surplus_step(additional_mode):
    """Require exclusive charge-only authority at the shared meter."""
    snapshot = _surplus_snapshot(needs_stock=False, multiple=True)
    result = solve(snapshot.problem)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = execution_document(document, solar_surplus_following=True)
    second = packet["steps"][0]["devices"]["other"]
    second.update(mode=additional_mode, power_w=None)
    if additional_mode == "follow_solar_surplus":
        second["fallback_power_w"] = -400
    with pytest.raises(
        ValueError, match="Grid command and battery follower modes disagree|exactly one"
    ):
        Plan.parse(packet, "config")


@pytest.mark.parametrize(
    ("changes", "grid_mode", "island_mode", "message"),
    [
        ({"charge_limit_w": True}, "inactive", False, "direction permission or limit"),
        ({"charge_limit_w": 401}, "inactive", False, "direction limits disagree"),
        ({"objective": "follow_grid_target"}, "inactive", False, "fixed battery objective"),
        ({}, "inactive", True, "Island commands cannot use the grid"),
        ({}, "zero_grid", False, "follower modes disagree"),
        ({}, "inactive", "on", "Invalid island mode"),
    ],
)
def test_explicit_fixed_dispatch_rejects_unsafe_wire_contract(
    changes, grid_mode, island_mode, message
):
    """Reject invalid permission and site-mode combinations before accepting a command."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    stored = plan_document(snapshot, result, result.plan.costs, START)
    packet = execution_document(stored, explicit_battery_dispatch=True)
    packet["island_mode"] = island_mode
    step = packet["steps"][0]
    step["grid_control_mode"] = grid_mode
    step["devices"]["battery"] = {
        "kind": "battery",
        "mode": "fixed_power",
        "power_w": -400,
        "objective": None,
        "charge_source": "grid_allowed",
        "discharge_destination": "disabled",
        "charge_limit_w": 400,
        "discharge_limit_w": 0,
        **changes,
    }
    with pytest.raises(ValueError, match=message):
        Plan.parse(packet, "config")


def test_grid_arbitrage_publishes_fixed_grid_charge_then_home_only_discharge():
    """Solve an actual buy-low/use-later plan and check both battery instructions."""
    inputs = problem(prices=(1, 3), loads=(0, 1))
    snapshot = InputSnapshot(
        "arbitrage", "config", START, "measurement", "forecast", "prices", inputs
    )
    result = solve(inputs)
    assert result.plan.flows[0].grid_import == pytest.approx(1)
    assert result.plan.flows[1].grid_import == pytest.approx(0)
    stored = plan_document(snapshot, result, result.plan.costs, START)
    packet = execution_document(stored, explicit_battery_dispatch=True)
    parsed = Plan.parse(packet, "config")
    charge, discharge = [step.command.devices[0] for step in parsed.steps]
    assert (charge.mode, charge.power_w) == ("fixed_power", -1000)
    assert charge.dispatch.charge_source == "grid_allowed"
    assert charge.dispatch.charge_limit_w == 1000
    assert charge.dispatch.discharge_limit_w == 0
    assert (discharge.mode, discharge.power_w) == ("fixed_power", 1000)
    assert discharge.dispatch.discharge_destination == "self_consumption_only"
    assert discharge.dispatch.discharge_limit_w == 1000


def test_pre_dispatch_archive_remains_readable_without_new_execution_permission():
    """Keep legacy replay and clients usable while waiting for fresh permission evidence."""
    snapshot = _surplus_snapshot(needs_stock=False)
    result = solve(snapshot.problem)
    stored = plan_document(snapshot, result, result.plan.costs, START)
    for step in stored["steps"]:
        step["devices"]["battery"].pop("dispatch")
    assert execution_document(stored, explicit_battery_dispatch=True) is None
    archived_view = execution_document(stored)
    assert Plan.parse(archived_view, "config").steps[0].command.devices[0].power_w == -400
    assert stored["steps"][0]["devices"]["battery"]["fallback_power_w"] == -400
