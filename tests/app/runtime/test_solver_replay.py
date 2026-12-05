"""Verify local one-shot capture and replay with independently generated solver inputs."""

import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta

import pytest

from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
from open_energy_planner.contracts.model import TariffEvidence
from open_energy_planner.installation.valuation import derive
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status, Strategy
from open_energy_planner.runtime.diagnostics.solver_replay import (
    CAPTURE_ARM,
    CAPTURE_FILE,
    FailedSolveCapture,
    ReplayInput,
    read_capture,
)
from tests.app.planning.test_ev_fallback import snapshot


def test_replay_round_trips_both_exact_lanes_and_only_creates_one_local_file(monkeypatch, tmp_path):
    """Preserve post-horizon tariff evidence and run the actual fallback in a spawned child."""
    original = snapshot()
    last = original.problem.intervals[-1]
    end = last.start + timedelta(hours=last.duration_h)
    tariff = TariffEvidence(
        end,
        end + timedelta(hours=1),
        0.1,
        0.2,
        0.3,
        "published",
        60,
        "source",
        "price",
        "contract",
        0,
    )
    problem = replace(original.problem, terminal_valuations=derive(original.problem, (tariff,)))
    original = replace(original, problem=problem)
    base = uncontrolled_snapshot(original).problem
    inputs = ReplayInput(problem, SolveOptions(120, Strategy.COST), 125)
    alternative = ReplayInput(base, SolveOptions(30, Strategy.COST), 35)
    result = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    capture = FailedSolveCapture(tmp_path)
    capture.store((problem, inputs.options, inputs.timeout_s), result)
    assert not list(tmp_path.iterdir())
    (tmp_path / CAPTURE_ARM).touch()
    solver = ProcessSolver(failed_capture=capture)
    run = solver._run

    def stop_controlled(dispatched, strategy, **options):
        """Inject the EV stop while running the base through its real subprocess."""
        if dispatched is problem:
            return result
        assert dispatched is base and strategy is Strategy.COST
        return run(dispatched, strategy, **options)

    monkeypatch.setattr(solver, "_run", stop_controlled)
    selected, attempt = asyncio.run(solver.solve_with_ev_fallback(problem, base))
    assert attempt.used
    assert selected.status is Status.OPTIMAL
    path = tmp_path / CAPTURE_FILE
    assert list(tmp_path.iterdir()) == [path]
    assert read_capture(path) == (inputs, alternative)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["primary_reason"] == "ev_service_time_limit"
    assert record["base_reason"] == "optimal"
    captured = path.read_bytes()
    capture.store((problem, inputs.options, inputs.timeout_s), result)
    assert path.read_bytes() == captured
    assert [flow.grid_import for flow in selected.plan.flows] == [3, 4]
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "open_energy_planner.runtime.diagnostics.solver_replay",
            str(path),
            "--base",
        ],
        capture_output=True,
        text=True,
        timeout=40,
        check=True,
    )
    assert "Local solver replay completed. Status: optimal." in cli.stdout + cli.stderr


def test_solver_capture_receives_the_dispatched_problem_and_limits(monkeypatch, tmp_path):
    """Bind the compiled failed input and actual worker settings through the production solver port."""
    problem = snapshot().problem
    lane = ProcessSolver(15, 10, failed_capture=FailedSolveCapture(tmp_path))
    (tmp_path / CAPTURE_ARM).touch()

    def stop(dispatched, strategy):
        """Return synthetic failure while checking exact typed dispatch and strategy."""
        assert dispatched is problem
        assert strategy is Strategy.CONSUMPTION
        return SolveResult(Status.NO_CANDIDATE, None, "reserve_recovery_time_limit", 0, 0, None)

    monkeypatch.setattr(lane, "_run", stop)
    asyncio.run(lane.solve(problem, strategy=Strategy.CONSUMPTION))
    assert read_capture(tmp_path / CAPTURE_FILE) == (
        ReplayInput(problem, SolveOptions(10, Strategy.CONSUMPTION), 15),
        None,
    )


def test_replay_rejects_mismatched_build_and_oversized_input(tmp_path):
    """Refuse capture files outside the app identity and size boundary before solving."""
    path = tmp_path / CAPTURE_FILE
    path.write_text('{"build": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="another app build"):
        read_capture(path)
    path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="too large"):
        read_capture(path)
