"""Verify the bounded local capture projection through the authenticated MCP endpoint."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
from open_energy_planner.appliances.ev.model import refine
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import (
    SolveOptions,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
)
from open_energy_planner.optimization.performance import CalculationHistory
from open_energy_planner.planning import PlanningOutcome
from open_energy_planner.runtime.diagnostics.solver_replay import (
    CAPTURE_ARM,
    CAPTURE_FILE,
    CAPTURE_NEXT,
    LocalSolveCapture,
    read_capture,
)
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.planning.test_ev_fallback import snapshot
from tests.app.planning.test_planning_pipeline import ImmediateSolver
from tests.app.runtime.test_mcp import _ADMIN, _rpc, _settings
from tests.app.runtime.test_mcp_oauth import _bridge, _decision, _exchange_code, _start
from tests.app.runtime.test_mcp_reports import _call

_TOOL = "get_solver_capture"
_COMMAND = "python -m open_energy_planner.runtime.diagnostics.solver_replay solver-failure.json"


def _capture(directory, *, status=Status.NO_CANDIDATE, reason="ev_service_time_limit"):
    """Create one synthetic capture using the actual opt-in writer."""
    problem = snapshot().problem
    (directory / CAPTURE_ARM).touch()
    LocalSolveCapture(directory).store(
        (problem, SolveOptions(120), 125),
        SolveResult(status, None, reason, 0, 0, None),
        base=(problem, SolveOptions(30), 35),
        base_reason="private-exception-text",
    )
    return directory / CAPTURE_FILE


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (Status.NO_CANDIDATE, "ev_service_time_limit"),
        (Status.INFEASIBLE, "appliance_admission_infeasible"),
    ],
)
def test_capture_tool_reads_local_status_and_exact_replay_commands(tmp_path, status, reason):
    """Require the scoped credential and expose only a stable bounded summary."""

    async def scenario():
        """Check missing, available and older captures through the same HTTP tool."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        async with TestClient(TestServer(app)) as client:
            assert (await _rpc(client, "tools/call", {"name": _TOOL}, headers=_ADMIN))[0] == 401
            token = (await _settings(client, "POST"))["token"]
            missing = (await _call(client, token, _TOOL))["structuredContent"]
            assert missing == {
                "status": "not_captured",
                "installation_id": missing["installation_id"],
            }
            path = _capture(tmp_path, status=status, reason=reason)
            original = path.read_bytes()
            payload = (await _call(client, token, _TOOL))["structuredContent"]
            assert payload.pop("installation_id") == missing["installation_id"]
            assert len(payload.pop("capture_id")) == 32
            assert payload.pop("file_modified_at").endswith("+00:00")
            assert payload == {
                "status": "available",
                "primary": {
                    "solver_time_limit_seconds": 120,
                    "worker_timeout_seconds": 125,
                    "stop_reason": reason,
                },
                "base": {
                    "solver_time_limit_seconds": 30,
                    "worker_timeout_seconds": 35,
                    "stop_reason": "other",
                },
                "local_replay": {
                    "run_in": "Configured OEP data directory inside the app container",
                    "primary_command": _COMMAND,
                    "base_command": _COMMAND + " --base",
                },
            }
            assert path.read_bytes() == original
            record = json.loads(original)
            del record["capture_id"]
            path.write_text(json.dumps(record), encoding="utf-8")
            legacy = (await _call(client, token, _TOOL))["structuredContent"]
            assert legacy["status"] == "available"
            assert len(legacy["capture_id"]) == 64
            record["build"] = {"private-field": "private-build"}
            path.write_text(json.dumps(record), encoding="utf-8")
            old = (await _call(client, token, _TOOL))["structuredContent"]
            assert old["status"] == "different_build"
            assert old["local_replay"] is None
            assert "private-build" not in json.dumps(old)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b'{"private": "do not return"}', id="missing-build"),
        pytest.param(b'{"build": ["do not return"]}', id="invalid-build"),
        pytest.param(b"[" * (4 * 1024 * 1024 + 1), id="oversized"),
    ],
)
def test_capture_tool_rejects_malformed_and_oversized_data(tmp_path, data):
    """Report a sanitized status without forwarding a local error or its contents."""

    async def scenario():
        """Call the capture reader through the same local authorization boundary."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        (tmp_path / CAPTURE_FILE).write_bytes(data)
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            result = (await _call(client, token, _TOOL))["structuredContent"]
            assert result == {
                "status": "unavailable",
                "installation_id": result["installation_id"],
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "reason",
    [
        "interrupted",
        "objective_bound",
        "objective_target",
        "consumption_invalid_objective",
        "consumption_unproven",
        "reserve_recovery_invalid_objective",
        "reserve_recovery_unproven",
    ],
)
def test_capture_tool_rejects_non_file_and_reads_primary_only_record(tmp_path, reason):
    """Keep local paths private and return only the available replay command."""

    async def scenario():
        """Read a rejected filesystem object and a valid one-lane capture via MCP."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            path = tmp_path / CAPTURE_FILE
            path.mkdir()
            invalid = (await _call(client, token, _TOOL))["structuredContent"]
            assert invalid["status"] == "unavailable"
            path.rmdir()
            problem = snapshot().problem
            (tmp_path / CAPTURE_ARM).touch()
            LocalSolveCapture(tmp_path).store(
                (problem, SolveOptions(120), 125),
                SolveResult(Status.NO_CANDIDATE, None, reason, 0, 0, None),
            )
            result = (await _call(client, token, _TOOL))["structuredContent"]
            assert result["status"] == "available"
            assert result["base"] is None
            assert result["primary"]["stop_reason"] == reason
            assert result["local_replay"]["primary_command"] == _COMMAND
            assert result["local_replay"]["base_command"] is None

    asyncio.run(scenario())


def test_oauth_grant_can_read_the_capture_but_cannot_select_a_path(tmp_path):
    """Verify the same safe projection through the actual paired OAuth bridge."""

    async def scenario():
        """Use a real grant and reject arguments that could broaden the read."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        _capture(tmp_path)
        async with TestClient(TestServer(app)) as client:
            registered, handle = await _start(client)
            code = (await _decision(client, handle, allow=True))["code"][0]
            token = (await _exchange_code(client, registered, code))["access_token"]
            message = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": _TOOL}}
            rejected = await _bridge(
                client, "rpc", method="POST", authorization="Bearer invalid", message=message
            )
            assert rejected["status"] == 401
            allowed = await _bridge(
                client, "rpc", method="POST", authorization="Bearer " + token, message=message
            )
            result = allowed["body"]["result"]["structuredContent"]
            assert result["status"] == "available"
            assert result["base"]["stop_reason"] == "other"
            message["params"]["arguments"] = {"path": "another.json"}
            invalid = await _bridge(
                client, "rpc", method="POST", authorization="Bearer " + token, message=message
            )
            assert invalid["body"]["error"]["code"] == -32602

    asyncio.run(scenario())


def _record(history, original, result, attempt, *, started, reason):
    """Write through the real history owner and return the new Planning Performance ID."""
    history.record(
        original,
        PlanningOutcome(None, reason, result, ev_fallback_attempt=attempt),
        started,
        started + timedelta(seconds=5),
        reason,
    )
    return history.day(started.date().isoformat(), "UTC")[-1]["id"]


async def _calculate_cases(directory, monkeypatch):
    """Record a legacy row, real native success, primary failure and real fallback."""
    repository = SqlPlanRepository(directory)
    original = snapshot()
    original = replace(original, problem=refine(original.problem, original.problem.ev_work))
    base = uncontrolled_snapshot(original)
    worker = ProcessSolver(solve_capture=LocalSolveCapture(directory))
    native_run = worker._run
    try:
        documents = SqlDocuments(repository.engine, "planning")
        history = CalculationHistory(documents)
        start = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        legacy = _record(history, original, None, None, started=start, reason="stale_input")
        documents.write(
            f"calculation-{legacy}.json", {**history.detail(legacy), "ev_fallback_attempt": {}}
        )
        (directory / CAPTURE_ARM).touch()
        (directory / CAPTURE_NEXT).touch()
        success = await worker.solve(original.problem)
        validate(original.problem, success.plan)
        assert (directory / CAPTURE_ARM).exists()
        assert not (directory / CAPTURE_NEXT).exists()
        assert read_capture(directory / CAPTURE_FILE)[0].problem == original.problem
        success_id = _record(
            history,
            original,
            success,
            None,
            started=start + timedelta(seconds=1),
            reason="published",
        )

        def stop_primary(problem, strategy, **options):
            """Model a primary worker stop but run the genuine fallback child."""
            if problem is base.problem:
                return native_run(problem, strategy, **options)
            return SolveResult(
                Status.NO_CANDIDATE,
                None,
                "worker_timeout",
                0,
                0,
                None,
                timeout_progress=SolveProgress(SolvePhase.EV),
                time_limit_seconds=120,
            )

        monkeypatch.setattr(worker, "_run", stop_primary)
        failure = await worker.solve(original.problem)
        assert failure.capture_id
        assert not (directory / CAPTURE_ARM).exists()
        failed_id = _record(
            history,
            original,
            failure,
            None,
            started=start + timedelta(seconds=2),
            reason="worker_timeout",
        )
        (directory / CAPTURE_NEXT).touch()
        fallback, attempt = await worker.solve_with_ev_fallback(original.problem, base.problem)
        validate(base.problem, fallback.plan)
        assert fallback.capture_id != failure.capture_id
        fallback_id = _record(
            history,
            original,
            fallback,
            attempt,
            started=start + timedelta(seconds=3),
            reason="ev_control_deferred",
        )
        return legacy, success_id, failed_id, fallback_id
    finally:
        repository.close()


def test_capture_tool_links_one_exact_local_capture_to_retained_solver_evidence(
    tmp_path, monkeypatch
):
    """Read successful, failed, fallback and old calculations without guessing a match."""

    async def scenario():
        """Check matched and replaced capture identity through the real retained reader."""
        identities = await _calculate_cases(tmp_path, monkeypatch)
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            legacy, success, failure, fallback = [
                (await _call(client, token, _TOOL, calculation_id=identity))["structuredContent"]
                for identity in identities
            ]
            assert legacy["local_capture"] == {"status": "not_recorded"}
            assert legacy["calculation"]["solver_status"] is None
            assert legacy["calculation"]["outcome"] == "stale_input"
            assert legacy["calculation"]["ev_fallback"] is None
            assert legacy["calculation"]["timings"]["build_seconds"] is None
            assert success["calculation"]["solver_status"] == "optimal"
            assert success["calculation"]["timings"]["time_limit_seconds"] == 120
            assert success["local_capture"] == {"status": "no_longer_available"}
            assert failure["calculation"]["solver_status"] == "no_candidate"
            assert failure["calculation"]["last_phase"] == "ev"
            assert failure["local_capture"] == {"status": "no_longer_available"}
            assert fallback["calculation"]["outcome"] == "ev_control_deferred"
            assert fallback["calculation"]["timings"]["time_limit_seconds"] == 30
            comparison = fallback["calculation"]["ev_fallback"]
            assert comparison["used"]
            assert comparison["primary_last_phase"] == "ev"
            assert comparison["primary_budget_seconds"] == 120
            assert comparison["fallback_budget_seconds"] == 30
            latest = (await _call(client, token, _TOOL))["structuredContent"]
            assert fallback["local_capture"]["capture_id"] == latest["capture_id"]
            assert set(fallback["local_capture"]["base"]) == {
                "solver_time_limit_seconds",
                "worker_timeout_seconds",
                "stop_reason",
            }
            assert "sensor.charger" not in json.dumps(fallback)
            unknown = await _call(client, token, _TOOL, calculation_id="0" * 32)
            assert unknown["isError"]
            assert "Calculation not found in retained history." in unknown["content"][0]["text"]

    asyncio.run(scenario())
