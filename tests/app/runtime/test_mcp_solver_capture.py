"""Verify the bounded local capture projection through the authenticated MCP endpoint."""

import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status
from open_energy_planner.runtime.diagnostics.solver_replay import (
    CAPTURE_ARM,
    CAPTURE_FILE,
    FailedSolveCapture,
)
from tests.app.planning.test_ev_fallback import snapshot
from tests.app.planning.test_planning_pipeline import ImmediateSolver
from tests.app.runtime.test_mcp import _ADMIN, _rpc, _settings
from tests.app.runtime.test_mcp_oauth import _bridge, _decision, _exchange_code, _start
from tests.app.runtime.test_mcp_reports import _call

_TOOL = "get_solver_failure_capture"
_COMMAND = (
    "python -m open_energy_planner.runtime.diagnostics.solver_replay /data/solver-failure.json"
)


def _capture(directory):
    """Create one synthetic capture using the actual opt-in writer."""
    problem = snapshot().problem
    (directory / CAPTURE_ARM).touch()
    FailedSolveCapture(directory).store(
        (problem, SolveOptions(120), 125),
        SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None),
        base=(problem, SolveOptions(30), 35),
        base_reason="private-exception-text",
    )
    return directory / CAPTURE_FILE


def test_capture_tool_reads_local_status_and_exact_replay_commands(tmp_path):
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
            path = _capture(tmp_path)
            original = path.read_bytes()
            payload = (await _call(client, token, _TOOL))["structuredContent"]
            assert payload.pop("installation_id") == missing["installation_id"]
            assert len(payload.pop("capture_id")) == 64
            assert payload.pop("file_modified_at").endswith("+00:00")
            assert payload == {
                "status": "available",
                "primary": {
                    "solver_time_limit_seconds": 120,
                    "worker_timeout_seconds": 125,
                    "stop_reason": "ev_service_time_limit",
                },
                "base": {
                    "solver_time_limit_seconds": 30,
                    "worker_timeout_seconds": 35,
                    "stop_reason": "other",
                },
                "local_replay": {
                    "run_in": "Open Energy Planner app container",
                    "primary_command": _COMMAND,
                    "base_command": _COMMAND + " --base",
                },
            }
            assert path.read_bytes() == original
            record = json.loads(original)
            record["build"] = {"private-field": "private-build"}
            path.write_text(json.dumps(record), encoding="utf-8")
            old = (await _call(client, token, _TOOL))["structuredContent"]
            assert old["status"] == "different_build"
            assert old["local_replay"] is None
            assert "private-build" not in json.dumps(old)

    asyncio.run(scenario())


@pytest.mark.parametrize("data", [b'{"private": "do not return"}', b"[" * (4 * 1024 * 1024 + 1)])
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
