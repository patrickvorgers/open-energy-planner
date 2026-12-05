"""Verify that only a checked, command-free EV fallback can replace a planning round."""

import asyncio
from dataclasses import replace

import pytest

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
from open_energy_planner.demand.calculation.composition import (
    LoadComponent,
    LoadStep,
    validate_components,
)
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.process import worker
from open_energy_planner.optimization.domain import (
    Battery,
    Interval,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
    Strategy,
)
from open_energy_planner.planning import PlanningCoordinator, PlanningService
from open_energy_planner.runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    planning_notifications,
)
from open_energy_planner.synthetic import capture
from tests.app.ev.support.solver import START, problem, work
from tests.app.installation.support.problems import installation_problem


def snapshot():
    """Two intervals with 2 and 3 kWh of expected charging and 1 kWh of other load each."""
    from datetime import timedelta

    intervals = (
        Interval(START, 1, 0.5, 0, load_kwh=1),
        Interval(START + timedelta(hours=1), 1, 0.1, 0, load_kwh=1),
    )
    inputs = installation_problem(
        intervals,
        Battery(1, 0, charge_limit_w=0, discharge_limit_w=0),
        grid_import_limit_w=16000,
        grid_export_limit_w=11000,
    )
    household = tuple(LoadStep(interval.start, 1, 1) for interval in intervals)
    replaced = tuple(LoadStep(interval.start, 1, 0) for interval in intervals)
    charger = tuple(
        LoadStep(interval.start, 1, energy)
        for interval, energy in zip(intervals, (2, 3), strict=True)
    )
    return replace(
        capture(START),
        problem=replace(inputs, ev_work=(work(),)),
        ev_revision="ev-settings",
        ev_power_bounds=(("sensor.charger", 11000),),
        load_components=(
            LoadComponent(None, "household", household, household),
            LoadComponent("sensor.charger", "charger", charger, replaced),
        ),
    )


def test_fallback_restores_load_and_protects_both_directions():
    """Reserve import for 11 kW charging and export for the chance of no charging."""
    original = snapshot()
    fallback = uncontrolled_snapshot(original)
    assert tuple(interval.load_kwh for interval in fallback.problem.intervals) == (3, 4)
    assert fallback.problem.grid_import_limit_w == 7000
    assert fallback.problem.grid_export_limit_w == 8000
    assert fallback.problem.ev_work == ()
    assert fallback.load_components[1].steps == original.load_components[1].forecast_steps
    assert original.problem.intervals[0].load_kwh == 1
    assert (
        uncontrolled_snapshot(replace(original, load_components=original.load_components[:1]))
        is None
    )
    assert (
        uncontrolled_snapshot(
            replace(original, problem=replace(original.problem, grid_export_limit_w=1000))
        )
        is None
    )


def test_fallback_restores_only_the_removed_fraction_of_complete_charging_load():
    """Original and fallback partitions validate against the same independently summed AC load."""
    from datetime import timedelta

    original = snapshot()
    base, charger = original.load_components
    first, second = charger.forecast_steps
    split = (
        LoadStep(first.start, 0.25, 0.5),
        LoadStep(first.start + timedelta(minutes=15), 0.75, 1.5),
        second,
    )
    intervals = tuple(
        replace(step, load_kwh=load)
        for step, load in zip(original.problem.intervals, (1.25, 1.5), strict=True)
    )
    retained = (replace(first, kwh=0.25), replace(second, kwh=0.5))
    original = replace(
        original,
        problem=replace(original.problem, intervals=intervals),
        load_components=(base, replace(charger, forecast_steps=split, steps=retained)),
    )
    validate_components(
        original.problem, original.load_components, controlled_entities=(charger.entity_id,)
    )

    fallback = uncontrolled_snapshot(original)
    assert fallback is not None
    assert tuple(step.load_kwh for step in fallback.problem.intervals) == (3, 4)
    assert fallback.problem.grid_import_limit_w == 7000
    assert fallback.problem.grid_export_limit_w == 8000
    assert fallback.load_components[1].steps == split
    assert original.load_components[1].steps == retained
    validate_components(fallback.problem, fallback.load_components)


@pytest.mark.parametrize(
    "defect", ["duplicate_meter", "original_gap", "retained_gap", "over_limit"]
)
def test_fallback_rejects_ambiguous_or_unbounded_charger_evidence(defect):
    """Without attributable coverage or physical headroom no alternative snapshot is admissible."""
    original = snapshot()
    base, charger = original.load_components
    if defect == "duplicate_meter":
        components = (base, charger, charger)
    else:
        original_steps, retained_steps = charger.forecast_steps, charger.steps
        if defect == "original_gap":
            original_steps = original_steps[:-1]
        elif defect == "retained_gap":
            retained_steps = retained_steps[:-1]
        else:
            original_steps = (replace(original_steps[0], kwh=12), *original_steps[1:])
        components = (base, replace(charger, forecast_steps=original_steps, steps=retained_steps))
    assert uncontrolled_snapshot(replace(original, load_components=components)) is None


@pytest.mark.parametrize("reject", [False, True])
@pytest.mark.parametrize("stop_reason", ["ev_service_unproven", "ev_service_time_limit"])
def test_verified_fallback_publishes_and_has_no_ev_permissions(monkeypatch, reject, stop_reason):
    """Use the real fallback optimizer after an injected EV proof failure, then validate the HA plan."""
    original_solve = HighsSolver.solve

    def solve(solver, inputs, options):
        """Only inject the proof failure on the controlled attempt."""
        if inputs.ev_work:
            assert options.time_limit_s == 120
            return SolveResult(Status.NO_CANDIDATE, None, stop_reason, 0, 0, None)
        assert options.time_limit_s == 30
        return original_solve(solver, inputs, options)

    def run_child(target, primary, timeout, *options, on_progress):
        """Run both sides of the worker contract without crossing a process boundary."""
        assert timeout == (125 if primary.ev_work else 35)
        received = []

        class Sender:
            """Collect a single worker response."""

            def send(self, value):
                """Collect the transmitted result."""
                received.append(value)

            def close(self):
                """Complete the in-memory worker channel."""

        target(primary, Sender(), *options)
        for progress in received[:-1]:
            on_progress(progress)
        return received[-1]

    async def scenario():
        """Publish through the coordinator using the independent validation path."""
        documents = []

        async def publish(document):
            """Collect the exact candidate approved for publication."""
            documents.append(document)

        def validate_candidate(inputs, plan):
            """Use independent validation and allow a deliberate candidate rejection."""
            if reject:
                raise ValueError("Grid bound")
            return validate(inputs, plan)

        coordinator = PlanningCoordinator(
            PlanningService(
                worker.ProcessSolver(), clock=lambda: START, validator=validate_candidate
            ),
            publish,
        )
        coordinator.submit(snapshot())
        await coordinator.wait()
        if reject:
            assert coordinator.status == "failed"
            assert coordinator.reason == "ev_service_unproven"
            assert not documents
            return
        assert coordinator.status == "ready"
        assert coordinator.reason == "ev_control_deferred"
        (document,) = documents
        assert document["ev_control_deferred"] is True
        assert document["ev_fallback_reason"] == stop_reason
        assert [flow["grid_import"] for flow in document["expected_flows"]] == pytest.approx([3, 4])
        assert document["ev_context"]["work"] == []
        assert document["ev_schedule"] == []
        assert all(
            device.kind != "ev"
            for step in Plan.parse(document, "demo-1").steps
            for device in step.command.devices
        )

    monkeypatch.setattr(HighsSolver, "solve", solve)
    monkeypatch.setattr(worker, "run_child", run_child)
    asyncio.run(scenario())


def test_unrelated_solver_failure_does_not_remove_charging(monkeypatch):
    """Restrict the fallback to the EV priority proof failure."""
    inputs = snapshot().problem
    result = SolveResult(Status.NO_CANDIDATE, None, "reserve_recovery_time_limit", 0, 0, None)

    def solve(problem, _strategy):
        """Reject every second attempt for this unrelated stop."""
        assert problem is inputs
        return result

    solver = worker.ProcessSolver()
    monkeypatch.setattr(solver, "_run", solve)
    assert asyncio.run(solver.solve_with_ev_fallback(inputs, replace(inputs))) == (result, None)


def test_failed_fallback_preserves_primary_stop_and_records_both_attempts(monkeypatch):
    """The fallback gets its full separate window after a 120-second primary attempt."""
    primary = snapshot().problem
    fallback = uncontrolled_snapshot(snapshot()).problem
    primary_result = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    clock = [0]

    def run_child(_target, inputs, timeout, budget, strategy, *, on_progress):
        assert strategy == Strategy.COST
        if inputs is primary:
            assert (timeout, budget) == (125, 120)
            clock[0] += 120
            return primary_result
        assert inputs is fallback and (timeout, budget) == (35, 30)
        clock[0] += 35
        on_progress(SolveProgress(SolvePhase.FINANCIAL, True))
        raise TimeoutError("worker_timeout")

    monkeypatch.setattr(worker, "run_child", run_child)
    monkeypatch.setattr(worker, "monotonic", lambda: clock[0])
    result, attempt = asyncio.run(worker.ProcessSolver().solve_with_ev_fallback(primary, fallback))
    assert result is primary_result
    assert (attempt.primary_seconds, attempt.fallback_seconds) == (120, 35)
    assert attempt.fallback_reason == "worker_timeout"
    assert attempt.fallback_timeout_progress == SolveProgress(SolvePhase.FINANCIAL, True)
    assert not attempt.used


def test_ev_worker_preserves_strategy_through_spawn():
    """Pass the solver options through the real child process and retain the controlled result."""
    solver = worker.ProcessSolver(timeout_s=30, solver_time_limit_s=20)
    result, attempt = asyncio.run(
        solver.solve_with_ev_fallback(
            problem((work(),)), problem(()), strategy=Strategy.CONSUMPTION
        )
    )
    assert result.plan is not None
    assert result.consumption_optimum_kwh is not None
    assert result.time_limit_seconds == 20
    assert attempt is None


def test_wait_notice_distinguishes_an_active_plan_from_a_blocker():
    """Keep automatic retry visible while clearly describing whether commands are available."""
    active = PlanningStatus(
        "calculating",
        None,
        None,
        ev_fallback_active=True,
        ev_fallback_reason="ev_service_time_limit",
    )
    (notice,) = planning_notifications(active, lambda _reason: None)
    assert notice.blocks == ()
    assert "plan active" in notice.text.title
    assert "next planning round" in notice.text.message
    assert "reached its time limit" in notice.text.message
    (legacy,) = planning_notifications(
        replace(active, ev_fallback_reason=None), lambda _reason: None
    )
    assert "A verified EV charging schedule was unavailable" in legacy.text.message
    blocked = PlanningStatus("failed", "ev_service_unproven", START)
    (notice,) = planning_notifications(blocked, lambda _reason: None)
    assert notice.blocks == ("planning",)
    assert "retries automatically" in notice.text.message
