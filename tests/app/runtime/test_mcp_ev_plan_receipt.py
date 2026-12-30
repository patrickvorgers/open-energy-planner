"""Exercise an assigned EV session through real planning and MCP execution status."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from open_energy_planner.appliances.ev.service import EVService
from open_energy_planner.home_assistant import plan_api
from tests.app.ev.support.devices import (
    CAR,
    OTHER_CAR,
    POINT,
    SESSION,
    catalogue,
    observations,
    settings,
)
from tests.app.planning.test_live_app import FutureSource, basis, configure, running_app, send
from tests.ha_contract.support.metadata import setup_metadata


async def _json(client, method, url, *, status=200, **options):
    """Call a real HTTP route and surface the response if its status differs."""
    async with client.request(method, url, **options) as response:
        assert response.status == status, (url, await response.text())
        if response.content_type == "application/json":
            return await response.json()
        return await response.text()


async def _assigned_session(client, url, service, future):
    """Admit an owned session, with both a competing request and fresh meter evidence."""
    discovery, charging = setup_metadata(), catalogue()
    discovery["country"] = "NL"
    discovery["entities"].extend(
        {"state_class": "", "device_id": "", **entity} for entity in charging["entities"]
    )
    discovery["suggestions"]["consumers"] = charging["suggestions"]["consumers"]
    await _json(client, "POST", url + "/v1/ha/catalogue", json=discovery)
    saved = await _json(client, "GET", url + "/v1/ev")
    configuration = settings()
    configuration["vehicles"][0]["target_soc"] = 51
    saved = await _json(
        client,
        "POST",
        url + "/v1/ev/configuration",
        json={"expected_version": saved["configuration_version"], "configuration": configuration},
    )
    configured = SimpleNamespace(configuration_version=saved["configuration_version"])
    now = datetime.now(UTC)
    forecast = {
        "issued_at": now.isoformat(),
        "steps": [
            {
                "start": step.start.isoformat(),
                "duration_h": step.duration_h,
                "kwh": 0.02 * step.duration_h,
            }
            for step in future.future.problem.intervals
        ],
    }
    service.consumers.result = {
        "residual_baseline": forecast,
        "residual": forecast,
        "devices": [
            {
                "entity_id": "sensor.charger_energy",
                "forecast": forecast,
                "baseline_forecast": forecast,
            }
        ],
    }
    service.consumers.checked_at = now
    report = observations(configured, now)
    report["points"][0]["energy_kwh"] = 100
    unassigned = await _json(client, "POST", url + "/v1/ev/observations", json=report)
    assert unassigned["points"][0]["vehicle_id"] is None
    await _json(
        client,
        "POST",
        url + "/v1/ev/assign",
        json={"point_id": POINT, "vehicle_id": CAR, "session_id": SESSION},
    )
    for vehicle, target in ((CAR, 51), (OTHER_CAR, 80)):
        await _json(
            client,
            "POST",
            url + "/v1/ev/requests",
            json={"request_id": str(uuid4()), "vehicle_id": vehicle, "target_soc": target},
        )
    report = observations(configured, max(datetime.now(UTC), now + timedelta(microseconds=1)))
    report["points"][0]["energy_kwh"] = 100
    assigned = await _json(client, "POST", url + "/v1/ev/observations", json=report)
    assert assigned["points"][0]["vehicle_id"] == CAR
    assert assigned["points"][0]["recognition"]["origin"] == "manual"
    return configured


async def _published_commands(client, url):
    """Retrieve actual solver commands and require them to name only the owned session."""
    sources = (await configure(client, url))["measurement_config"]
    await send(client, url, sources)
    async with asyncio.timeout(5):
        while True:
            active = await _json(client, "GET", url + "/v1/ha/plan-status")
            if active["plan_id"]:
                break
            await asyncio.sleep(0.02)
    plan_id = active["plan_id"]
    plan = await _json(client, "GET", url + "/v1/ha/plan", params={"plan_id": plan_id})
    commands = [
        step for step in plan["plan"]["steps"] if step["devices"].get(POINT, {}).get("kind") == "ev"
    ]
    assert any(step["devices"][POINT]["power_w"] > 0 for step in commands)
    assert all(step["devices"][POINT]["session_id"] == SESSION for step in commands)
    return plan_id, commands


async def _reject_unusable_ere_rate(client, url, configured, plan_id):
    """Reject an invalid rate while retaining the settings and active commands the HA client fetched."""
    configuration = settings()
    configuration["vehicles"][0]["target_soc"] = 51
    configuration["points"][0]["ere"] = {"period": "year", "rate": 10**400}
    error = await _json(
        client,
        "POST",
        url + "/v1/ev/configuration",
        status=400,
        json={"expected_version": configured.configuration_version, "configuration": configuration},
    )
    assert error == "Choose a booking period and enter a positive ERE rate in EUR per kWh"
    current = await _json(client, "GET", url + "/v1/ev")
    assert current["configuration_version"] == configured.configuration_version
    status = await _json(client, "GET", url + "/v1/ha/plan-status")
    assert status["plan_id"] == plan_id
    assert status["acknowledged_plan"] != plan_id


async def _check_acknowledgement(client, url, tool, plan_id, commands):
    """Check that the MCP views agree with the exact published sequence and receipt."""
    before = await tool("get_execution_status", device_id=POINT)
    assert before["plan"]["plan_id"] == plan_id
    assert before["current_plan_acknowledged"] is False
    point = await tool("get_device_status", kind="ev", device_id=POINT)
    vehicle = await tool("get_device_status", kind="ev", device_id=CAR)
    assert point["vehicles"][0]["id"] == CAR and point["points"][0]["id"] == POINT
    assert point["timeline"] == vehicle["timeline"]
    expected_commands = [
        [step["start"], step["end"], step["devices"][POINT]["power_w"]] for step in commands
    ]
    offer_start, offer_end = expected_commands[0][0], expected_commands[-1][1]
    original_rows = point["timeline"]["rows"]
    assert original_rows[-1][1] > offer_end
    assert [
        [max(start, offer_start), min(end, offer_end), power]
        for start, end, power in original_rows
        if start < offer_end and end > offer_start
    ] == expected_commands
    assert point["points"][0]["schedule"]["target_soc"] == 51

    for _ in range(2):
        ack = await _json(client, "POST", url + "/v1/ack", json={"plan_id": plan_id})
        assert ack == {"accepted": True}
        receipt = await tool("get_execution_status", device_id=POINT)
        assert receipt["current_plan_acknowledged"] is True
        assert receipt["home_assistant_acknowledged_plan_id"] == plan_id
        assert receipt["automation_result"] is None
        observed = receipt["devices"][0]
        assert observed["observed"]["connected"] is True
        assert observed["observed"]["power_w"] == 0
        assert observed["observed_session_matches_command"] in (True, None)
    return datetime.fromisoformat(receipt["plan"]["valid_until"])


async def _check_expiration(client, url, tool, plan_id, valid_until, monkeypatch):
    """An old receipt remains historical after validity expires; it authorizes no commands."""
    expiration = valid_until + timedelta(seconds=1)
    with monkeypatch.context() as elapsed:
        elapsed.setattr(
            plan_api,
            "datetime",
            SimpleNamespace(now=lambda _zone: expiration, fromisoformat=datetime.fromisoformat),
        )
        expired = await tool("get_execution_status", device_id=POINT)
        assert expired["plan"] is None and expired["current_plan_acknowledged"] is None
        assert expired["home_assistant_acknowledged_plan_id"] == plan_id
        assert expired["devices"][0]["planned_now"] is None
        assert expired["devices"][0]["observed"]["power_w"] == 0
        vehicle = await tool("get_device_status", kind="ev", device_id=CAR)
        assert vehicle["timeline"] is None
        await _json(client, "POST", url + "/v1/ack", status=409, json={"plan_id": plan_id})


async def _check_reconnect(client, url, tool, configured):
    """A fresh unassigned connection clears the inherited timeline but keeps measured zero."""
    replacement = observations(configured, datetime.now(UTC), session=str(uuid4()))
    replacement["points"][0]["energy_kwh"] = 100.25
    accepted = await _json(client, "POST", url + "/v1/ev/observations", json=replacement)
    assert accepted["points"][0]["vehicle_id"] is None
    assert accepted["points"][0]["recognition"]["origin"] == "ambiguous"
    point = await tool("get_device_status", kind="ev", device_id=POINT)
    assert point["vehicles"] == [] and point["timeline"] is None
    status = await tool("get_execution_status", device_id=POINT)
    observed = status["devices"][0]
    assert observed["observed"]["power_w"] == 0
    assert observed["observed_session_matches_command"] in (False, None)
    assert observed["next_planned_charge_at"] is None
    assert status["automation_result"] is None


def test_ev_owner_and_receipt_report_the_same_original_session(tmp_path, monkeypatch):
    """Connect assignment and metering to a validated plan, acknowledgement and reconnect."""
    captured = []
    original_init = EVService.__init__

    def observe_init(service, *args, **kwargs):
        """Keep the real EV service so the test can supply synthetic consumer forecasts."""
        original_init(service, *args, **kwargs)
        captured.append(service)

    monkeypatch.setattr(EVService, "__init__", observe_init)
    future = FutureSource()
    fixture_basis = basis(now=datetime.now(UTC))
    # Keep a real EV charge opportunity in a small request and receipt scenario.
    problem = replace(fixture_basis.problem, intervals=fixture_basis.problem.intervals[:8])
    future.future = replace(fixture_basis, problem=problem)

    async def verify():
        """Trace the same connection through the live HTTP application and both MCP tools."""
        async with running_app(tmp_path, future) as (client, url):
            (service,) = captured
            configured = await _assigned_session(client, url, service, future)
            access = await _json(client, "POST", url + "/v1/mcp-access", json={})

            async def tool(name, **arguments):
                """Read the real MCP structured result using the fixture's scoped credential."""
                document = await _json(
                    client,
                    "POST",
                    url + "/mcp",
                    headers={
                        "Authorization": "Bearer " + access["token"],
                        "Accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                assert "structuredContent" in document["result"], document["result"]
                return document["result"]["structuredContent"]

            plan_id, commands = await _published_commands(client, url)
            await _reject_unusable_ere_rate(client, url, configured, plan_id)
            valid_until = await _check_acknowledgement(client, url, tool, plan_id, commands)
            await _check_expiration(client, url, tool, plan_id, valid_until, monkeypatch)
            await _check_reconnect(client, url, tool, configured)

    asyncio.run(verify())
