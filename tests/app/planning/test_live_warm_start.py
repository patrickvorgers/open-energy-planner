"""Prove the published-plan hint remains optional in real live HiGHS replanning."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import highspy
import pytest

from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import SolveOptions, Status
from open_energy_planner.planning import PlanningService, _published_battery_directions
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.synthetic import capture

NOW = datetime(2026, 10, 19, tzinfo=UTC)


def live_snapshot(now=NOW, *, initial_kwh=0, first_load_kwh=0):
    """Use only the deterministic fixture on the real live planning source route."""
    return replace(capture(now, initial_kwh, first_load_kwh), source="home_assistant")


def rolling_snapshot():
    """Move one quarter ahead with the same retained prices and a new measured SoC."""
    old = live_snapshot()
    current = live_snapshot(NOW + timedelta(minutes=15))
    intervals = (*old.problem.intervals[1:], current.problem.intervals[-1])
    return replace(current, problem=replace(current.problem, intervals=intervals))


def published_plan():
    """Publish validated original flows in the real plan wire format."""
    outcome = asyncio.run(
        PlanningService(ProcessSolver(), clock=lambda: NOW).calculate(live_snapshot())
    )
    assert outcome.document and outcome.result.status == Status.OPTIMAL
    return outcome.document


@pytest.fixture
def previous():
    """Provide one verified past plan for each independent case."""
    return published_plan()


def test_live_replan_uses_only_exact_overlapping_battery_slots(previous):
    """Keep the matched hint optional and validate a different measured battery state."""
    later = NOW + timedelta(minutes=15)
    snapshot = rolling_snapshot()
    prior = deepcopy(previous)
    # The old discharge is only a hint. The measured empty battery cannot reproduce it.
    assert _published_battery_directions(snapshot, previous, later) == ((0, "battery", 0),)
    cold = asyncio.run(PlanningService(ProcessSolver(), clock=lambda: later).calculate(snapshot))
    warm = asyncio.run(
        PlanningService(
            ProcessSolver(), clock=lambda: later, published_plan=lambda: previous
        ).calculate(snapshot)
    )
    assert cold.document and warm.document and previous == prior
    assert warm.document["plan_id"] != previous["plan_id"]
    assert warm.document["input_snapshot"] == snapshot.record()
    assert warm.document["independent_costs"]["objective"] == pytest.approx(
        cold.document["independent_costs"]["objective"]
    )
    assert previous["expected_flows"][1]["batteries"][0]["discharge_kwh"] > 0
    assert warm.result.plan.flows[0].batteries[0].discharge_kwh == 0
    assert warm.result.status == cold.result.status == Status.OPTIMAL


def test_pv_source_redistribution_disables_hint_but_reordering_does_not():
    """Keep the original battery hint only when each inverter has the same PV input."""
    from open_energy_planner.installation.model import PVUnit

    original = live_snapshot()
    initial = original.problem
    sources = (("east", 0.25), ("west", 0))
    intervals = tuple(
        replace(
            interval,
            pv_kwh=0.25 if index == 1 else 0,
            pv_sources=sources if index == 1 else (("east", 0), ("west", 0)),
        )
        for index, interval in enumerate(initial.intervals)
    )
    problem = replace(
        initial,
        intervals=intervals,
        inverters=(*initial.inverters, SolarInverter("east", 4000), SolarInverter("west", 4000)),
        pv_sources=(PVUnit("east", "east", False), PVUnit("west", "west", False)),
    )
    outcome = asyncio.run(
        PlanningService(ProcessSolver(), clock=lambda: NOW).calculate(
            replace(original, problem=problem)
        )
    )
    assert outcome.document and outcome.result.status == Status.OPTIMAL
    assert outcome.result.plan.flows[1].batteries[0].discharge_kwh > 0

    later = NOW + timedelta(minutes=15)
    for pv, expected in (
        (tuple(reversed(sources)), ((0, "battery", 0),)),
        ((("east", 0), ("west", 0.25)), ()),
    ):
        revised = replace(intervals[1], pv_sources=pv)
        rolled = replace(problem, intervals=(revised, *intervals[2:]))
        snapshot = replace(live_snapshot(later), problem=rolled)
        assert _published_battery_directions(snapshot, outcome.document, later) == expected


@pytest.mark.parametrize(
    "reason", ["expired", "missing", "new_ev", "new_battery", "partial_slot", "forecast"]
)
def test_unusable_prior_evidence_yields_no_hints(previous, reason):
    """Keep the cold path for incompatible or missing overlap evidence."""
    now = NOW + timedelta(minutes=15)
    snapshot = rolling_snapshot()
    if reason == "expired":
        previous["valid_until"] = now.isoformat()
    elif reason == "missing":
        previous = None
    elif reason == "new_ev":
        snapshot = replace(snapshot, ev_revision="new charging session")
    elif reason == "new_battery":
        battery = replace(snapshot.problem.batteries[0], device_id="replacement")
        snapshot = replace(snapshot, problem=replace(snapshot.problem, batteries=(battery,)))
    elif reason == "forecast":
        snapshot = live_snapshot(now)
    else:
        snapshot = live_snapshot(now + timedelta(minutes=1))
    assert _published_battery_directions(snapshot, previous, now) == ()


@pytest.mark.parametrize("load", [0.5, 2.0])
def test_native_hint_cannot_make_current_infeasible_inputs_publishable(previous, load, monkeypatch):
    """A proposed direction never overrides new physical bounds or independent validation."""
    now = NOW + timedelta(minutes=15)
    snapshot = live_snapshot(now, initial_kwh=0.25, first_load_kwh=load)
    directions = _published_battery_directions(rolling_snapshot(), previous, now)
    assert directions
    solver = HighsSolver()
    cold = solver.solve(snapshot.problem)
    native_offer = highspy.Highs.setSolution
    offered = []

    def observe(native, *args):
        """Check HiGHS accepted the optional hint before the current model solves."""
        status = native_offer(native, *args)
        if len(args) == 3:
            offered.append(status)
        return status

    monkeypatch.setattr(highspy.Highs, "setSolution", observe)
    warm = solver.solve(snapshot.problem, SolveOptions(battery_directions=directions))
    assert offered == [highspy.HighsStatus.kOk]
    assert cold.status == warm.status
    if load > 1:
        assert warm.status == Status.INFEASIBLE and warm.plan is cold.plan is None
    else:
        assert warm.status == Status.OPTIMAL
        assert validate(snapshot.problem, warm.plan).objective == pytest.approx(
            validate(snapshot.problem, cold.plan).objective
        )


def test_rejected_native_start_continues_cold(previous, monkeypatch):
    """Clear a rejected sparse start and solve the same current model."""
    solves = []

    def reject_start(_native, count, _columns, values):
        """Reject only the attempted sparse start, leaving real native optimizations active."""
        solves.append((count, values))
        return highspy.HighsStatus.kError

    now = NOW + timedelta(minutes=15)
    snapshot = live_snapshot(now, initial_kwh=0.25)
    directions = _published_battery_directions(rolling_snapshot(), previous, now)
    monkeypatch.setattr(highspy.Highs, "setSolution", reject_start)
    result = HighsSolver().solve(snapshot.problem, SolveOptions(battery_directions=directions))
    assert solves == [(1, [0])]
    assert result.status == Status.OPTIMAL
    validate(snapshot.problem, result.plan)


def test_failure_replay_preserves_warm_primary_and_cold_ev_fallback(monkeypatch, tmp_path):
    """Capture both lane settings and replay the primary through the real native worker."""
    from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
    from open_energy_planner.appliances.ev.model import refine
    from open_energy_planner.optimization.adapters.process import worker
    from open_energy_planner.optimization.domain import SolveResult, Strategy
    from open_energy_planner.runtime.diagnostics.solver_replay import (
        CAPTURE_ARM,
        CAPTURE_FILE,
        LocalSolveCapture,
        ReplayInput,
        read_capture,
        replay,
    )
    from tests.app.planning.test_ev_fallback import snapshot

    original = snapshot()
    primary = refine(original.problem, original.problem.ev_work)
    fallback = uncontrolled_snapshot(replace(original, problem=primary)).problem
    hints = ((0, primary.batteries[0].device_id, 1),)
    stop = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    calls = []
    run_child = worker.run_child

    def observe(target, problem, timeout, options, *, on_progress, cancel=None):
        """Observe the exact arguments across both bounded start requests."""
        calls.append((problem is primary, timeout, options))
        return stop

    monkeypatch.setattr(worker, "run_child", observe)
    (tmp_path / CAPTURE_ARM).touch()
    solver = ProcessSolver(solve_capture=LocalSolveCapture(tmp_path))
    result, attempt = asyncio.run(
        solver.solve_with_ev_fallback(primary, fallback, battery_directions=hints)
    )
    assert replace(result, capture_id=None) == stop and attempt is not None
    primary_options = SolveOptions(120, Strategy.COST, hints)
    base_options = SolveOptions(30, Strategy.COST)
    assert calls == [(True, 150, primary_options), (False, 60, base_options)]
    recorded, base = read_capture(tmp_path / CAPTURE_FILE)
    assert result.capture_id
    assert recorded == ReplayInput(primary, primary_options, 150)
    assert base == ReplayInput(fallback, base_options, 60)

    def observe_replay(target, problem, timeout, options, **kwargs):
        """Check exact replay dispatch before invoking the real child process."""
        assert problem == primary
        assert (timeout, options) == (150, primary_options)
        return run_child(target, problem, timeout, options, **kwargs)

    monkeypatch.setattr(worker, "run_child", observe_replay)
    replayed = asyncio.run(replay(recorded))
    assert replayed.status == Status.OPTIMAL, replayed.stop_reason
    assert sum(flow.ev[0].stored_kwh for flow in replayed.plan.flows) == pytest.approx(0.6)


def test_solver_capture_preserves_short_island_worker_watchdog(monkeypatch, tmp_path):
    """Save the same worker limit that a bounded prefix actually dispatched."""
    from open_energy_planner.installation.model import island_problem
    from open_energy_planner.optimization.adapters.process import worker
    from open_energy_planner.optimization.domain import SolveResult
    from open_energy_planner.runtime.diagnostics.solver_replay import (
        CAPTURE_ARM,
        CAPTURE_FILE,
        LocalSolveCapture,
        ReplayInput,
        read_capture,
    )

    inputs = island_problem(live_snapshot().problem)
    options = SolveOptions(60)

    def expire(target, problem, timeout, dispatched, **kwargs):
        assert problem is inputs and timeout == 60 and dispatched == options
        return SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 60, None)

    monkeypatch.setattr(worker, "run_child", expire)
    (tmp_path / CAPTURE_ARM).touch()
    solver = ProcessSolver(solve_capture=LocalSolveCapture(tmp_path))
    result = asyncio.run(solver.solve(inputs, solver_budget_s=60, worker_budget_s=60))
    assert result.capture_id
    assert read_capture(tmp_path / CAPTURE_FILE) == (ReplayInput(inputs, options, 60), None)
