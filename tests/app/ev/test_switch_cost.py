"""Charge-point switch cost: configuration bounds, solver behaviour and independent validation."""

from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from types import SimpleNamespace

import pytest

from open_energy_planner.appliances.ev.configuration import configuration
from open_energy_planner.appliances.ev.model import (
    EV_SWITCH_ACTIVITY_W,
    MAX_EV_SWITCH_COST,
    windows,
)
from open_energy_planner.appliances.ev.validation import switch_penalty
from tests.app.ev.support.devices import catalogue, settings
from tests.app.ev.support.solver import START, problem, solve, work


def _configured(body):
    """Run the charge-point configuration boundary with one Energy-owned consumer."""
    consumers = SimpleNamespace(
        selected=[],
        options=[
            {
                "entity_id": "sensor.charger_energy",
                "power_entity": "sensor.charger_power",
                "upstream": None,
            }
        ],
    )
    appliances = SimpleNamespace(state={"devices": {}})
    return configuration(body, catalogue(), consumers, appliances, previous_points=())


def test_valid_switch_cost_is_retained():
    """A positive per-switch fee survives charge-point validation unchanged."""
    body = settings()
    body["points"][0]["switch_cost"] = 0.15
    result, _selected = _configured(body)
    assert result["points"][0]["switch_cost"] == 0.15


@pytest.mark.parametrize("value", [None, 0])
def test_disabled_switch_cost_is_omitted(value):
    """An absent, null or zero switch cost is left out of the canonical document."""
    body = settings()
    if value is not None:
        body["points"][0]["switch_cost"] = value
    result, _selected = _configured(body)
    assert "switch_cost" not in result["points"][0]


@pytest.mark.parametrize("value", [-1, MAX_EV_SWITCH_COST + 1, "0.5", True])
def test_invalid_switch_cost_is_rejected(value):
    """Negative, out-of-range, textual and boolean fees are rejected with owned advice."""
    body = settings()
    body["points"][0]["switch_cost"] = value
    with pytest.raises(ValueError, match="Invalid EV switch cost"):
        _configured(body)


def test_ev_work_rejects_invalid_switch_cost():
    """The immutable work item bounds the switching fee like the other physical settings."""
    with pytest.raises(ValueError, match="Invalid EV physical quantity"):
        replace(work(), switch_cost=-0.5)
    with pytest.raises(ValueError, match="Invalid EV physical quantity"):
        replace(work(), switch_cost=MAX_EV_SWITCH_COST + 1)


def _switch_count(inputs, plan, session_id):
    """Count adjacent-window transitions of published power independently of the optimizer."""
    requested = next(item for item in inputs.ev_work if item.session_id == session_id)
    position = [row.session_id for row in plan.flows[0].ev].index(session_id)
    active = [
        any(
            step.start >= window.start
            and step.start < window.end
            and plan.flows[index].ev[position].power_w > EV_SWITCH_ACTIVITY_W
            for index, step in enumerate(inputs.intervals)
        )
        for window in windows(requested, inputs.intervals)
    ]
    return sum(previous != current for previous, current in pairwise(active)), active


def _scenario(switch_cost):
    """Charge 12 useful kWh across a cheap, expensive, cheap three-hour horizon."""
    car = work(
        capacity_kwh=60,
        initial_soc=50,
        target_soc=70,
        deadline=START + timedelta(hours=3),
        switch_cost=switch_cost,
    )
    inputs = problem((car,), prices=(0.1, 0.2, 0.1), hours=1)
    return inputs, solve(inputs)


def test_switch_cost_merges_charging_blocks():
    """A fee trades a slightly dearer block for fewer on/off transitions of the charge point."""
    free_inputs, free_plan = _scenario(0.0)
    paid_inputs, paid_plan = _scenario(1.0)
    free_switches, _free_active = _switch_count(free_inputs, free_plan, "session-a")
    paid_switches, _paid_active = _switch_count(paid_inputs, paid_plan, "session-a")
    assert free_switches >= 2
    assert paid_switches == 1
    assert paid_plan.costs.ev_switch_cost == pytest.approx(1.0)
    assert paid_plan.costs.cash_cost > free_plan.costs.cash_cost
    assert paid_plan.costs.objective == pytest.approx(paid_plan.costs.cash_cost + 1.0)


def test_switch_penalty_matches_published_transitions():
    """The independent oracle charges exactly the adjacent-window transitions of a solved plan."""
    inputs, plan = _scenario(1.0)
    switches, _active = _switch_count(inputs, plan, "session-a")
    assert switch_penalty(inputs, plan) == pytest.approx(switches * 1.0)


def test_zero_switch_cost_leaves_the_objective_unchanged():
    """Disabling the fee keeps the archived objective equal to the grid cash cost."""
    _inputs, plan = _scenario(0.0)
    assert plan.costs.ev_switch_cost == 0
    assert plan.costs.objective == pytest.approx(plan.costs.cash_cost)
