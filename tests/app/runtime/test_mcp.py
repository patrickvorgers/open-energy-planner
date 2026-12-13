"""Verify the dedicated planning credential through the real app and MCP HTTP boundary."""

import asyncio
from datetime import datetime
from uuid import UUID

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer, unused_port

from open_energy_planner.app import create_app
from open_energy_planner.runtime.maintenance import create_managed_app
from tests.app.planning.test_planning_pipeline import ImmediateSolver

_ADMIN = {"Authorization": "Bearer synthetic-planning-admin-token"}
_SETTINGS = "/v1/mcp-access"


async def _rpc(client, method, params=None, *, credential=None, identifier=7, headers=None):
    """Send an MCP request as a native Streamable HTTP client."""
    body = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        body["params"] = params
    if identifier is not None:
        body["id"] = identifier
    request_headers = {"Accept": "application/json, text/event-stream", **(headers or {})}
    if credential:
        request_headers["Authorization"] = "Bearer " + credential
    async with client.post("/mcp", headers=request_headers, json=body) as response:
        return (
            response.status,
            await response.json() if response.content_type == "application/json" else None,
        )


async def _settings(client, method="GET"):
    """Read or update the credential through the existing administration path."""
    kwargs = {"json": {}} if method == "POST" else {}
    async with client.request(method, _SETTINGS, headers=_ADMIN, **kwargs) as response:
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json()


def test_mcp_token_is_scoped_rotated_revocable_and_persistent(tmp_path):
    """Verify default denial, one-time disclosure, isolated credentials and a stable installation ID."""

    async def scenario():
        """Exercise the actual maintenance gateway across two app runtimes."""
        for started in (False, True):
            app = create_managed_app(
                tmp_path,
                _ADMIN["Authorization"].split()[-1],
                factory=create_app,
                solver=ImmediateSolver(),
            )
            async with TestClient(TestServer(app)) as client:
                if not started:
                    state = await _settings(client)
                    identity = state["installation_id"]
                    assert UUID(identity).version == 4
                    assert state == {
                        "installation_id": identity,
                        "url": "/mcp",
                        "host_port": None,
                        "enabled": False,
                    }
                    assert (await _rpc(client, "tools/list"))[0] == 401
                    assert (await _rpc(client, "tools/list", headers=_ADMIN))[0] == 401
                    token = (await _settings(client, "POST"))["token"]
                    assert token not in (tmp_path / "mcp-access").read_text()
                    async with client.get(
                        _SETTINGS, headers={"Authorization": "Bearer " + token}
                    ) as response:
                        assert response.status == 401
                    assert "token" not in await _settings(client)
                else:
                    assert (await _settings(client))["installation_id"] == identity
                    assert (await _rpc(client, "tools/list", credential=token))[0] == 200
                    replacement = (await _settings(client, "POST"))["token"]
                    assert replacement != token
                    assert (await _rpc(client, "tools/list", credential=token))[0] == 401
                    assert (await _rpc(client, "ping", credential=replacement))[0] == 200
                    assert not (await _settings(client, "DELETE"))["enabled"]
                    assert (await _rpc(client, "ping", credential=replacement))[0] == 401

    asyncio.run(scenario())


async def _active_plan(client, token):
    """Wait for the synthetic planner and read the authorized immutable archive for comparison."""
    for _ in range(100):
        status, response = await _rpc(
            client, "tools/call", {"name": "get_active_plan"}, credential=token
        )
        assert status == 200
        summary = response["result"]["structuredContent"]
        if plan := summary["plan"]:
            async with client.get(f"/v1/plans/{plan['plan_id']}", headers=_ADMIN) as archived:
                assert archived.status == 200
                return summary, await archived.json()
        await asyncio.sleep(0.03)
    raise AssertionError("Synthetic planning did not publish an active plan")


async def _verify_matching_window(client, token, plan_id, segments):
    """Read the same committed segments through the compact Planning window."""
    arguments = {"plan_id": plan_id, "start": segments[0]["start"], "end": segments[-1]["end"]}
    params = {"name": "get_plan_window", "arguments": arguments}
    _, response = await _rpc(client, "tools/call", params, credential=token)
    window = response["result"]["structuredContent"]
    assert window["plan_id"] == plan_id
    assert window["optimizer_origin"] == arguments["start"]
    origin = datetime.fromisoformat(window["optimizer_origin"])
    for segment, packed in zip(segments, window["optimizer_intervals"], strict=True):
        row = dict(zip(window["optimizer_columns"], packed, strict=True))
        for edge in ("start", "end"):
            assert (
                row.pop(f"{edge}_offset_seconds")
                == (datetime.fromisoformat(segment[edge]) - origin).total_seconds()
            )
        assert row == {
            field: value for field, value in segment.items() if field not in ("start", "end")
        }


async def _verify_quarter(client, token):
    """Check original plan energy, interval allocation and rejection of stale arguments."""
    summary, archive = await _active_plan(client, token)
    plan = summary["plan"]
    assert plan["economic_costs"] == archive["independent_costs"]
    assert plan["generated_at"] == archive["generated_at"]
    sample = archive["input_snapshot"]["problem"]["intervals"][0]
    args = {"at": sample["start"], "plan_id": plan["plan_id"]}
    params = {"name": "get_plan_interval", "arguments": args}
    _, response = await _rpc(client, "tools/call", params, credential=token)
    quarter = response["result"]["structuredContent"]
    assert quarter["installation_id"] == summary["installation_id"]
    assert (
        datetime.fromisoformat(quarter["end"]) - datetime.fromisoformat(quarter["start"])
    ).total_seconds() == 900
    assert quarter["segments"][0]["import_rate_per_kwh"] == sample["buy_price"]
    segment = quarter["segments"][0]
    covered_hours = (
        datetime.fromisoformat(segment["end"]) - datetime.fromisoformat(segment["start"])
    ).total_seconds() / 3600
    assert segment["grid_import_kwh"] == pytest.approx(
        archive["expected_flows"][0]["grid_import"] * covered_hours / sample["duration_h"]
    )
    assert "steps" not in quarter and "input_snapshot" not in quarter
    await _verify_matching_window(client, token, plan["plan_id"], quarter["segments"])
    _, response = await _rpc(
        client, "tools/call", {"name": "get_planning_status"}, credential=token
    )
    assert response["result"]["structuredContent"]["plan"]["plan_id"] == plan["plan_id"]
    args["plan_id"] = "superseded"
    _, response = await _rpc(client, "tools/call", params, credential=token)
    assert response["result"]["isError"]
    args["at"] = "2026-12-01T12:00:00"
    _, response = await _rpc(client, "tools/call", params, credential=token)
    assert response["result"]["content"][0]["text"].endswith("UTC offset.")


def test_mcp_discovers_and_reads_one_quarter_of_the_active_plan(tmp_path):
    """Negotiate Streamable HTTP, compare with original evidence and reject stale access."""

    async def scenario():
        """Drive initialization and tool calls through the app listener."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            assert (
                await _rpc(
                    client,
                    "tools/list",
                    headers={"X-Ingress-Path": "/api/hassio_ingress/test_token"},
                )
            )[0] == 401
            status, response = await _rpc(
                client, "initialize", {"protocolVersion": "2025-11-25"}, credential=token
            )
            assert status == 200 and response["result"]["protocolVersion"] == "2025-11-25"
            assert (
                await _rpc(client, "notifications/initialized", credential=token, identifier=None)
            ) == (202, None)
            _, response = await _rpc(client, "tools/list", credential=token)
            assert {tool["name"] for tool in response["result"]["tools"]} == {
                "get_active_plan",
                "get_plan_interval",
                "get_planning_status",
                "get_savings",
                "get_forecast_quality",
                "get_energy_prices",
                "get_recent_activity",
                "get_execution_status",
                "get_live_energy",
                "get_diagnostics",
                "get_installation",
                "get_contract",
                "get_planning_performance",
                "get_solver_failure_capture",
                "get_data_storage",
                "get_plan_history",
                "get_plan_window",
                "get_device_status",
                "get_current_forecasts",
            }
            await _verify_quarter(client, token)
            _, response = await _rpc(client, "replan", credential=token)
            assert response["error"]["code"] == -32601
            assert (
                await _rpc(
                    client,
                    "tools/list",
                    credential=token,
                    headers={"Origin": "https://untrusted.example.test"},
                )
            )[0] == 403
            async with client.post(
                "/mcp",
                data=b" " * 16385,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token,
                },
            ) as oversized:
                assert oversized.status == 413

    asyncio.run(scenario())


def test_supervisor_listener_only_proxies_mcp(tmp_path):
    """Verify the LAN listener exposes MCP and rejects admin routes and ingress impersonation."""

    async def scenario():
        """Check the dedicated listening socket using either credential."""
        port = unused_port()
        app = create_managed_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            factory=create_app,
            solver=ImmediateSolver(),
            mcp_port=port,
        )
        async with TestClient(TestServer(app)) as client, ClientSession() as session:
            token = (await _settings(client, "POST"))["token"]
            address = f"http://127.0.0.1:{port}"
            async with session.get(address + _SETTINGS, headers=_ADMIN) as response:
                assert response.status == 404
            body = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
            async with session.post(address + "/mcp", headers=_ADMIN, json=body) as response:
                assert response.status == 401
            async with session.post(
                address + "/mcp", headers={"Authorization": f"Bearer {token}"}, json=body
            ) as response:
                assert response.status == 200
                names = {tool["name"] for tool in (await response.json())["result"]["tools"]}
                assert "get_solver_failure_capture" in names

    asyncio.run(scenario())


def test_mcp_waiting_for_live_inputs_returns_status_without_a_plan(tmp_path):
    """Return no plan while awaiting Home Assistant inputs and reject malformed calls."""

    async def scenario():
        """Check unavailable plan and invalid argument responses over the authenticated route."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            _, status = await _rpc(
                client, "tools/call", {"name": "get_planning_status"}, credential=token
            )
            result = status["result"]["structuredContent"]
            assert result["plan"] is None
            assert result["latest_measurement_at"] is None
            assert result["ev_observation"] is None
            _, absent = await _rpc(
                client,
                "tools/call",
                {"name": "get_plan_interval", "arguments": {"at": "2026-12-01T10:00:00Z"}},
                credential=token,
            )
            assert absent["result"]["content"][0]["text"] == "There is no active plan."
            for arguments in ({}, {"at": 1}, {"at": "a", "unexpected": "b"}):
                _, invalid = await _rpc(
                    client,
                    "tools/call",
                    {"name": "get_plan_interval", "arguments": arguments},
                    credential=token,
                )
                assert invalid["error"]["code"] == -32602
            async with client.post(
                "/mcp", headers={"Authorization": f"Bearer {token}"}, json=[]
            ) as response:
                assert (await response.json())["error"]["code"] == -32600

    asyncio.run(scenario())


def test_mcp_settings_use_the_confirmed_lan_port_for_home_assistant(tmp_path):
    """Report just the configured port on ingress and preserve the standalone URL."""

    async def host_port():
        """Provide the effective app network mapping."""
        return 61742

    async def scenario():
        """Exercise both installation entry points on one real app."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
            mcp_host_port=host_port,
        )
        async with TestClient(TestServer(app)) as client:
            response = await _settings(client)
            assert response["url"] == "/mcp" and response["host_port"] is None
            headers = {**_ADMIN, "X-Ingress-Path": "/api/hassio_ingress/test_token"}
            async with client.get(_SETTINGS, headers=headers) as settings:
                assert settings.status == 200
                payload = await settings.json()
            assert payload["url"] is None and payload["host_port"] == 61742

    asyncio.run(scenario())


def test_mcp_execution_reports_the_committed_plan_and_its_receipt_separately(tmp_path):
    """Use a real MCP caller and the independent authenticated Home Assistant receipt."""

    async def scenario():
        """Compare state before and after acknowledging the exact current plan."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            summary, _ = await _active_plan(client, token)
            plan_id = summary["plan"]["plan_id"]
            call = {"name": "get_execution_status"}
            _, response = await _rpc(client, "tools/call", call, credential=token)
            before = response["result"]["structuredContent"]
            assert before["plan"]["plan_id"] == plan_id
            assert before["current_plan_acknowledged"] is False
            async with client.post("/v1/ack", headers=_ADMIN, json={"plan_id": plan_id}) as ack:
                assert ack.status == 200
            _, response = await _rpc(client, "tools/call", call, credential=token)
            after = response["result"]["structuredContent"]
            assert after["home_assistant_acknowledged_plan_id"] == plan_id
            assert after["current_plan_acknowledged"] is True
            assert after["automation_result"] is None
            missing = {**call, "arguments": {"device_id": "unconfigured"}}
            _, response = await _rpc(client, "tools/call", missing, credential=token)
            assert response["result"]["isError"]
            assert (
                "No current plan or measurement evidence"
                in response["result"]["content"][0]["text"]
            )

    asyncio.run(scenario())
