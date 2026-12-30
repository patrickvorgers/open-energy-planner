"""Frozen-command replay protects financial model selection from hindsight dispatch."""

from dataclasses import replace

import pytest

from open_energy_planner.optimization.adapters.highs.replay import dispatch
from tests.app.installation.test_installation import problem


def test_empty_battery_replay_imports_actual_demand():
    """A requested 1 kWh discharge cannot manufacture energy. The 1 kWh load is imported."""
    inputs = problem(prices=(5,), loads=(1,), pv=(0,), initial=0, hybrid=True)
    flow, wear = dispatch(
        inputs,
        inputs.intervals[0],
        {"battery": 0},
        {"battery": {"mode": "fixed_power", "power_w": 1000}},
    )
    assert flow.grid_import == pytest.approx(1)
    assert flow.batteries[0].discharge_kwh == pytest.approx(0)
    assert flow.batteries[0].end_kwh == pytest.approx(0)
    assert wear == 0


def test_fixed_replay_does_not_arbitrage_realized_price():
    """An idle command stays idle at either price. Actual prices never enter physical recourse."""
    for price in (-5, 5):
        inputs = problem(prices=(price,), loads=(1,), pv=(0,), initial=1, hybrid=True)
        flow, _ = dispatch(
            inputs,
            inputs.intervals[0],
            {"battery": 1},
            {"battery": {"mode": "fixed_power", "power_w": 0}},
        )
        assert flow.grid_import == pytest.approx(1)
        assert flow.batteries[0].end_kwh == pytest.approx(1)


def test_grid_following_reacts_only_to_current_realized_load():
    """A grid-following battery covers the current 1 kWh load within its lossless limits."""
    inputs = problem(prices=(5,), loads=(1,), pv=(0,), initial=1, hybrid=True)
    inputs = replace(inputs, batteries=(replace(inputs.batteries[0], can_follow_grid=True),))
    flow, _ = dispatch(
        inputs,
        inputs.intervals[0],
        {"battery": 1},
        {"battery": {"mode": "follow_grid_target", "power_w": None}},
    )
    assert flow.grid_import == pytest.approx(0)
    assert flow.grid_export == pytest.approx(0)
    assert flow.batteries[0].end_kwh == pytest.approx(0)


def test_replay_preserves_fixed_target_and_pv_decision_before_grid_following():
    """Grid following must keep a 0.25 kWh import when the fixed charge needs that energy."""
    inputs = problem(prices=(5,), loads=(0.5,), pv=(0.5,), initial=0.5, curtail=True)
    fixed = inputs.batteries[0]
    following = replace(
        fixed, device_id="following", inverter_id="following-inverter", can_follow_grid=True
    )
    inputs = replace(
        inputs,
        batteries=(fixed, following),
        inverters=(
            *inputs.inverters,
            replace(inputs.inverters[0], inverter_id="following-inverter"),
        ),
    )
    flow, wear = dispatch(
        inputs,
        inputs.intervals[0],
        {"battery": 0.5, "following": 0.5},
        {
            "battery": {"mode": "fixed_power", "power_w": -250},
            "following": {"mode": "follow_grid_target", "power_w": None},
            "pv": {"enabled": False},
        },
    )
    batteries = {item.device_id: item for item in flow.batteries}
    assert batteries["battery"].charge_kwh == pytest.approx(0.25)
    assert batteries["following"].discharge_kwh == pytest.approx(0.5)
    assert flow.solar[0].enabled is False
    assert flow.solar[0].used_kwh == 0
    assert flow.grid_import == pytest.approx(0.25)
    assert flow.grid_export == 0
    assert wear == 0


def test_replay_recovers_reserve_before_following_a_fixed_discharge():
    """Replay charges from 0.25 to the 0.77 kWh hysteresis target before a fixed discharge."""
    inputs = problem(prices=(5,), loads=(0,), pv=(0,), initial=0.25)
    unit = inputs.batteries[0]
    inputs = replace(
        inputs,
        batteries=(
            replace(unit, battery=replace(unit.battery, minimum_kwh=0.75, recover_reserve=True)),
        ),
    )
    flow, _wear = dispatch(
        inputs,
        inputs.intervals[0],
        {"battery": 0.25},
        {"battery": {"mode": "fixed_power", "power_w": 500}},
    )
    assert flow.batteries[0].end_kwh == pytest.approx(0.77)
    assert flow.batteries[0].discharge_kwh == 0
    assert flow.batteries[0].charge_kwh == pytest.approx(0.52)
    assert flow.grid_import == pytest.approx(0.52)


@pytest.mark.parametrize(
    ("stored", "load", "solar", "expected_import", "expected_export"),
    [(0.25, 0.3, 0, 0.3, 0), (1, 0, 0.5, 0, 0.5)],
)
def test_phase_mapped_following_preserves_battery_energy_limits(
    stored, load, solar, expected_import, expected_export
):
    """Only explicit reserve recovery may import for storage and a full battery leaves surplus."""
    inputs = problem(prices=(5,), loads=(load,), pv=(solar,), initial=stored, hybrid=True)
    unit = inputs.batteries[0]
    battery = replace(unit.battery, minimum_kwh=0.75, recover_reserve=True)
    inputs = replace(
        inputs,
        inverters=(replace(inputs.inverters[0], phase="L1"),),
        connection_phases=1,
        batteries=(replace(unit, battery=battery, can_follow_grid=True),),
    )
    commands = {
        "battery": {
            "mode": "follow_grid_target",
            "power_w": None,
            "dispatch": {"charge_limit_w": 3000, "discharge_limit_w": 3000},
        },
    }
    flow, _ = dispatch(inputs, inputs.intervals[0], {"battery": stored}, commands)
    assert flow.batteries[0].end_kwh == pytest.approx(stored)
    assert flow.grid_import == pytest.approx(expected_import)
    assert flow.grid_export == pytest.approx(expected_export)


@pytest.mark.parametrize(("fixed_power", "expected_import"), [(0, 0), (-200, 0.5)])
def test_phase_following_distinguishes_idle_battery_from_opposing_flow(
    fixed_power, expected_import
):
    """An idle battery below reserve cannot block a different battery from serving demand."""
    inputs = problem(prices=(5,), loads=(0.3,), pv=(0,), initial=1)
    unit = inputs.batteries[0]
    other = replace(
        unit,
        device_id="other",
        inverter_id="other-inverter",
        battery=replace(unit.battery, initial_kwh=0.25, minimum_kwh=0.75, recover_reserve=False),
    )
    inverter = replace(inputs.inverters[0], phase="L1")
    inputs = replace(
        inputs,
        inverters=(inverter, replace(inverter, inverter_id=other.inverter_id)),
        batteries=(replace(unit, can_follow_grid=True), other),
        connection_phases=1,
    )
    commands = {
        unit.device_id: {
            "mode": "follow_grid_target",
            "dispatch": {"charge_limit_w": 1000, "discharge_limit_w": 1000},
        },
        other.device_id: {"mode": "fixed_power", "power_w": fixed_power},
    }
    flow, _ = dispatch(
        inputs, inputs.intervals[0], {unit.device_id: 1, other.device_id: 0.25}, commands
    )
    batteries = {battery.device_id: battery for battery in flow.batteries}
    assert flow.grid_import == pytest.approx(expected_import)
    assert batteries[unit.device_id].discharge_kwh == pytest.approx(0.3 if fixed_power == 0 else 0)
    assert batteries[other.device_id].charge_kwh == pytest.approx(-fixed_power / 1000)


def test_replay_proves_reserve_with_pv_off_and_directional_limits():
    """Prove the reachable reserve when the archived command curtails all available solar."""
    inputs = problem(prices=(5,), loads=(0,), pv=(0.6,), initial=0.25, curtail=True, grid=0)
    unit = inputs.batteries[0]
    battery = replace(unit.battery, minimum_kwh=0.75, recover_reserve=True)
    inputs = replace(inputs, batteries=(replace(unit, battery=battery, can_follow_grid=True),))
    commands = {
        "battery": {
            "mode": "follow_grid_target",
            "power_w": None,
            "dispatch": {"charge_limit_w": 600, "discharge_limit_w": 0},
        },
        "pv": {"enabled": False},
    }
    flow, _ = dispatch(inputs, inputs.intervals[0], {"battery": 0.25}, commands)
    assert flow.batteries[0].end_kwh == pytest.approx(0.25)
    assert flow.batteries[0].charge_kwh == 0
    assert flow.batteries[0].discharge_kwh == 0
    assert flow.solar[0].enabled is False
    assert flow.solar[0].used_kwh == 0
    assert flow.grid_import == 0


@pytest.mark.parametrize("stage", ("deadline", "reserve", "native"))
def test_replay_timeouts_are_retryable(monkeypatch, stage):
    """Every exhausted native stage raises TimeoutError, preserving recorded evidence for retry."""
    from open_energy_planner.optimization.adapters.highs import replay

    inputs = problem(prices=(5,), loads=(1,), pv=(0,), initial=1, hybrid=True)
    if stage == "deadline":
        ticks = iter((0, 3))
        monkeypatch.setattr(replay, "perf_counter", lambda: next(ticks))
    elif stage == "reserve":
        monkeypatch.setattr(
            replay, "prioritize_reserve", lambda *_args: "reserve_recovery_time_limit"
        )
    else:
        monkeypatch.setattr(
            replay.highspy.Highs,
            "getModelStatus",
            lambda _native: replay.highspy.HighsModelStatus.kTimeLimit,
        )
    with pytest.raises(TimeoutError, match="time limit"):
        dispatch(
            inputs,
            inputs.intervals[0],
            {"battery": 1},
            {"battery": {"mode": "fixed_power", "power_w": 0}},
        )
