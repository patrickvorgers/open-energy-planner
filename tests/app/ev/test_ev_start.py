"""Verify bounded assistance through the ordinary HiGHS installation solver."""

import logging
from time import perf_counter

import highspy
import pytest

from open_energy_planner.optimization.adapters.highs import ev_start
from open_energy_planner.optimization.adapters.highs.priority_candidate import (
    satisfies_locked_model,
)
from tests.app.ev.support.solver import problem, solve, work


def test_full_on_off_target_produces_a_validated_start(caplog):
    """A full quarter and exact tail can seed the search without enforcing their price rank."""
    inputs = problem((work(target_soc=56),), prices=(0.5, 0.1, 0.3, 0.2) * 2, hours=0.25)
    with caplog.at_level(logging.DEBUG, logger=ev_start.__name__):
        plan = solve(inputs)

    assert "EV start validated" in caplog.text
    assert sum(flow.ev[0].stored_kwh for flow in plan.flows) == pytest.approx(3.6)
    assert plan.costs.cash_cost == pytest.approx(0.4)


def test_on_off_helper_uses_one_budget_and_continues_if_no_start(monkeypatch):
    """When the auxiliary search cannot supply a witness, the real solver still proves service."""
    inputs = problem((work(),), prices=(0.5, 0.1) * 4, hours=0.25)
    seen = []

    def reject(native, controls, chosen, expression, target, deadline):
        seen.append((target, deadline - perf_counter()))

    monkeypatch.setattr(ev_start, "_checked_start", reject)
    plan = solve(inputs)

    ((target, seconds),) = seen
    assert target == pytest.approx(0.6)
    assert 0 < seconds <= ev_start.EV_START_SECONDS == 10
    assert sum(flow.ev[0].stored_kwh for flow in plan.flows) == pytest.approx(0.6)


def test_shorter_shared_deadline_bounds_the_start(monkeypatch):
    """The auxiliary helper can never spend more than the remaining primary deadline."""
    from open_energy_planner.optimization.adapters.highs import HighsSolver
    from open_energy_planner.optimization.domain import SolveOptions

    inputs = problem((work(),), prices=(0.5, 0.1) * 4, hours=0.25)
    seen = []

    def reject(native, controls, chosen, expression, target, deadline):
        seen.append(deadline - perf_counter())

    monkeypatch.setattr(ev_start, "_checked_start", reject)
    result = HighsSolver().solve(inputs, SolveOptions(time_limit_s=9))

    assert result.plan is not None
    (seconds,) = seen
    assert 0 < seconds <= 9


def test_fractional_relaxation_repairs_only_after_restoring_integrality():
    """The partial start keeps exact choices and the native repair completes the rest."""
    model = highspy.Highs()
    model.setOptionValue("output_flag", False)
    model.setOptionValue("threads", 1)
    fixed, fractional = model.addBinary(), model.addBinary()
    model.addConstr(fixed == 1)
    model.addConstr(fractional >= 0.5)
    model.setObjective(fractional)
    model.setOptionValue("solve_relaxation", True)
    assert model.run() == highspy.HighsStatus.kOk
    relaxed = model.getSolution()
    assert relaxed.col_value == pytest.approx([1, 0.5])
    assert not satisfies_locked_model(model, relaxed)

    repaired = ev_start._complete_integer_start(model, relaxed, perf_counter() + 5)

    assert satisfies_locked_model(model, repaired)
    assert repaired.col_value == pytest.approx([1, 1])
