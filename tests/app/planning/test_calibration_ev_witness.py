"""Verify the certified calibration shortcut and the normal planning publication path."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest

from open_energy_planner.appliances.ev.ere import BookingCredit
from open_energy_planner.appliances.ev.model import refine
from open_energy_planner.demand.calculation.composition import LoadComponent, LoadStep
from open_energy_planner.installation.model import BatteryState, InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver, calibration
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import (
    Battery,
    Interval,
    SolveOptions,
    Status,
    Strategy,
)
from open_energy_planner.planning import PlanningCoordinator, PlanningService
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.synthetic import capture
from tests.app.ev.support.solver import START, work


def _case(*, battery_needed, possible=True):
    """Force the EV to use the battery after a hold, or let the grid serve it directly."""
    model = InstallationProblem(
        tuple(
            Interval(START + timedelta(minutes=15 * index), 0.25, 10 if index == 0 else 0, 0)
            for index in range(8)
        ),
        (SolarInverter("inv", 4000, 1),),
        (
            BatteryState(
                "battery",
                "inv",
                Battery(
                    2,
                    2 if possible else 0,
                    minimum_kwh=1,
                    charge_limit_w=4000,
                    discharge_limit_w=4000,
                ),
                calibration_charge=True,
                calibration_hold_hours=0.25,
                calibration_due_at=START + timedelta(hours=2 if possible else 0.25),
            ),
        ),
        (),
        2500 if battery_needed else 4000,
        4000,
    )
    ev = work(
        ready_at=START + timedelta(minutes=15 if battery_needed else 0),
        deadline=START + timedelta(hours=1),
        minimum_w=4000,
        maximum_w=4000,
    )
    return model, ev


@pytest.mark.parametrize(
    ("battery_needed", "possible", "strategy", "with_ere", "ordinary_runs", "expected_holds"),
    [
        (True, True, Strategy.COST, False, 0, 1),
        (True, True, Strategy.COST, True, 0, 1),
        (False, False, Strategy.COST, False, 1, 0),
        (True, True, Strategy.CONSUMPTION, False, 1, 1),
    ],
)
def test_calibration_proof_reuses_only_an_existing_zero(
    monkeypatch, battery_needed, possible, strategy, with_ere, ordinary_runs, expected_holds
):
    """Count real calibration solves while independently validating the resulting command plan."""
    inputs, ev = _case(battery_needed=battery_needed, possible=possible)
    problem = refine(inputs, (ev,))
    if with_ere:
        credit = BookingCredit(START, START + timedelta(hours=2), (ev.point_id,), 0.1, 10, 0, 0, 0)
        problem = replace(problem, ere_credits=(credit,))
    ordinary = calibration._prove_calibration_penalty
    certify = calibration.zero_calibration_seed
    observed = []

    def track(*args):
        observed.append(True)
        return ordinary(*args)

    def certify_with_unused_slack(native, ports, penalty, saved):
        """A selected hold stays valid when its unused preparation slack is normalized."""
        columns = list(saved)
        for _, preparation in ports:
            columns[int(preparation)] = 1.0
        assert penalty.evaluate(columns) > 0
        return certify(native, ports, penalty, columns)

    monkeypatch.setattr(calibration, "_prove_calibration_penalty", track)
    if ordinary_runs == 0:
        monkeypatch.setattr(calibration, "zero_calibration_seed", certify_with_unused_slack)
    result = HighsSolver().solve(problem, SolveOptions(strategy=strategy))
    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(problem, result.plan)
    assert len(observed) == ordinary_runs
    assert len(result.plan.calibration_starts) == expected_holds
    assert sum(flow.stored_kwh for step in result.plan.flows for flow in step.ev) == pytest.approx(
        0.6
    )
    if strategy == Strategy.CONSUMPTION:
        assert result.consumption_optimum_kwh is not None
    if with_ere:
        assert result.plan.costs.ere_income > 0


@pytest.mark.parametrize("damage", ["truncated", "nonfinite", "current_lock"])
def test_witness_guard_falls_back_to_real_proof(monkeypatch, damage):
    """An invalid vector or an earlier priority violation cannot skip the native proof."""
    inputs, ev = _case(battery_needed=True)
    problem = refine(inputs, (ev,))
    certify = calibration.zero_calibration_seed
    rejected = []

    def attempt(native, ports, penalty, saved):
        assert certify(native, ports, penalty, saved) is not None
        columns = list(saved)
        if damage == "truncated":
            columns.pop()
        elif damage == "nonfinite":
            columns[0] = float("nan")
        else:
            index = len(native.getLp().row_upper_) - 1
            added = native.addConstr(native.getVariables()[0] <= columns[0] - 0.001)
            try:
                assert int(added) == index + 1
                rejected.append(certify(native, ports, penalty, columns))
            finally:
                assert native.deleteRows(1, [int(added)]).name == "kOk"
            return
        rejected.append(certify(native, ports, penalty, columns))
        return

    monkeypatch.setattr(calibration, "zero_calibration_seed", attempt)
    result = HighsSolver().solve(problem)
    assert rejected == [None]
    assert result.status == Status.OPTIMAL, result.stop_reason
    assert len(result.plan.calibration_starts) == 1
    validate(problem, result.plan)


def test_calibration_witness_plan_reaches_publication_from_real_subprocess():
    """Publish a validated cost plan through the worker and the normal coordinator."""
    inputs, ev = _case(battery_needed=True)
    problem = refine(inputs, (ev,))
    zeros = tuple(LoadStep(step.start, step.duration_h, 0) for step in problem.intervals)
    snapshot = replace(
        capture(START),
        problem=problem,
        ev_revision="synthetic-ev",
        ev_evidence=(
            {
                "work": {
                    "point_id": ev.point_id,
                    "vehicle_id": ev.vehicle_id,
                    "session_id": ev.session_id,
                },
                "energy_entity": "sensor.charger",
            },
        ),
        load_components=(
            LoadComponent(None, "household", zeros, zeros),
            LoadComponent("sensor.charger", "meter", zeros, zeros),
        ),
    )
    documents = []

    async def publish(document):
        documents.append(document)

    async def scenario():
        coordinator = PlanningCoordinator(
            PlanningService(ProcessSolver(), clock=lambda: START), publish
        )
        coordinator.submit(snapshot)
        await coordinator.wait()
        assert coordinator.status == "ready", coordinator.reason
        assert coordinator.reason == "validated"

    asyncio.run(scenario())
    (document,) = documents
    assert document["ev_schedule"][0]["planned_kwh"] == pytest.approx(0.6)
    assert document["battery_calibration"]
    assert document["independent_costs"]["objective"] == pytest.approx(0.0)
