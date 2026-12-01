"""Exercise the reporting tools through the authenticated MCP endpoint."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Outcome
from open_energy_planner.app import create_app
from open_energy_planner.history.model import EnergyHistory, EnergyHour
from open_energy_planner.home_assistant.observations import (
    Observation,
    ObservationReport,
    SourceConfiguration,
    SourceSpec,
)
from open_energy_planner.mcp.execution import execution_status
from open_energy_planner.mcp.live import live_energy
from open_energy_planner.solar.api import SOLAR_RUNTIME
from tests.app.runtime.test_mcp import _ADMIN, _rpc, _settings
from tests.frontend.browser.savings_fixture import seed
from tests.ha_contract.support.metadata import setup_metadata


async def _call(client, token, name, **arguments):
    """Call one tool over MCP rather than invoking its Python method directly."""
    status, payload = await _rpc(
        client, "tools/call", {"name": name, "arguments": arguments}, credential=token
    )
    assert status == 200
    return payload["result"]


def test_mcp_savings_matches_retained_screen_evidence(tmp_path):
    """Read measured cash and matched coverage from the same archive as the Savings page."""
    now = datetime.now(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    args = {"start": start.isoformat(), "end": (start + timedelta(days=1)).isoformat()}
    seed(tmp_path, now=now)

    async def scenario():
        """Compare the tool with the real Savings route and assert nonempty measured coverage."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/v1/ha/catalogue", headers=_ADMIN, json=setup_metadata())
            assert response.status == 200
            token = (await _settings(client, "POST"))["token"]
            savings = (await _call(client, token, "get_savings", **args))["structuredContent"]
            async with client.get("/v1/savings", params=args, headers=_ADMIN) as response:
                screen = (await response.json())["cash"]
            assert savings["coverage_seconds"] > 0
            assert savings["actual_cost"] == pytest.approx(screen["actual_cost"])
            assert savings["savings"] == pytest.approx(screen["savings"])
            assert savings["days"][0]["day"] == start.date().isoformat()
            assert "finalized_at" in savings["days"][0]

    asyncio.run(scenario())


def test_mcp_activity_prices_and_live_energy_handle_missing_evidence(tmp_path):
    """Read retained activity without refreshing producers and keep absent data explicit."""

    async def scenario():
        """Exercise actual readers, authentication and period rejection in the running app."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1])
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            prices = (await _call(client, token, "get_energy_prices"))["structuredContent"]
            assert prices["intervals"] == [] and prices["issue"]
            bad_period = await _call(client, token, "get_energy_prices", start="2026-10-23")
            assert bad_period["isError"] and "UTC offsets" in bad_period["content"][0]["text"]
            live = (await _call(client, token, "get_live_energy"))["structuredContent"]
            assert live["battery"]["captured_at"] is None
            assert live["solar"] == [] and live["ev"] is None
            events = app[EVENTS]
            identity = await events.start("synthetic", "example", "Synthetic MCP activity")
            await events.finish(identity, Outcome.COMPLETED, "Internal fixture detail", usable=True)
            await events.flush()
            result = (await _call(client, token, "get_recent_activity"))["structuredContent"]
            row = next(
                item for item in result["activities"] if item["title"] == "Synthetic MCP activity"
            )
            assert row["state"] == "completed"
            assert row["detail"] == "Internal fixture detail"
            assert row["usable"] is True
            assert len(result["activities"]) <= 20

    asyncio.run(scenario())


def test_live_energy_distinguishes_stale_battery_and_measured_solar_hours():
    """Present valid zeroes, stale values and measured solar boundaries without substitution."""
    now = datetime(2026, 12, 1, 12, 1, tzinfo=UTC)
    captured = now - timedelta(seconds=40)
    specs = tuple(
        SourceSpec(key, f"sensor.{quantity}", quantity, True, 1, age, None)
        for key, quantity, age in (
            ("battery.home.soc", "soc", 45),
            ("battery.home.power", "power", 30),
        )
    )
    values = tuple(
        Observation(spec.key, spec.entity_id, value, unit, captured, captured, "report")
        for spec, value, unit in zip(specs, (55, 1800), ("%", "W"), strict=True)
    )
    live = SimpleNamespace(
        configuration=SourceConfiguration("version", specs),
        report=ObservationReport("sample", "version", captured, values, ()),
    )
    start = now.replace(minute=0) - timedelta(hours=1)
    source = SimpleNamespace(source_id="roof", entity_id="sensor.roof", measurement_boundary="ac")
    history = EnergyHistory(
        source.entity_id,
        (EnergyHour(start - timedelta(hours=1), 4, 4), EnergyHour(start, 5.25, 5.25)),
    )
    solar = SimpleNamespace(
        configuration=SimpleNamespace(sources=(source,)), histories={source.entity_id: history}
    )
    ev = SimpleNamespace(
        report={"at": captured.isoformat()},
        live=lambda _now: [{"id": "charger", "connected": True, "power_w": 0}],
    )
    result = live_energy({SOLAR_RUNTIME: solar}, live, ev, now=now)
    assert [row["value"] for row in result["battery"]["readings"]] == [55, None]
    assert result["solar"][0]["latest_complete_hour"] == {
        "start": start.isoformat(),
        "end": (start + timedelta(hours=1)).isoformat(),
        "measured_kwh": 1.25,
    }
    assert result["ev"]["points"] == [
        {"charge_point_id": "charger", "connected": True, "power_w": 0}
    ]


def test_execution_preserves_zero_advice_and_matches_the_next_ev_session():
    """A charging measurement can differ from zero advice without proving automation behavior."""
    now = datetime.now(UTC)
    first, next_start = now - timedelta(minutes=5), now + timedelta(hours=4)
    current = {"kind": "ev", "power_w": 0, "session_id": "current"}
    prior = {"kind": "ev", "power_w": 3600, "session_id": "prior"}
    planned = {"kind": "ev", "power_w": 3600, "session_id": "current"}
    plan = {
        "plan_id": "plan",
        "config_revision": "demo-1",
        "generated_at": first.isoformat(),
        "valid_until": (now + timedelta(minutes=5)).isoformat(),
        "steps": [
            {
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=15)).isoformat(),
                "grid_control_mode": "inactive",
                "devices": {"driveway": command},
            }
            for start, command in (
                (first, current),
                (now + timedelta(hours=1), prior),
                (next_start, planned),
            )
        ],
    }
    state = {
        "instance_id": "test-installation",
        "plan": plan,
        "acknowledged_plan": "plan",
        "enabled": True,
        "command_suspended": False,
    }
    point = {"id": "driveway", "connected": True, "session_id": "current", "power_w": 3600}
    planning = SimpleNamespace(
        repository=SimpleNamespace(committed_control_state=lambda: state),
        live=None,
        ev=SimpleNamespace(report={"at": now.isoformat()}, live=lambda _now: [point]),
    )
    result = execution_status(planning, device_id="driveway", now=now)
    assert result["current_plan_acknowledged"] is True
    assert result["automation_result"] is None
    assert result["devices"] == [
        {
            "device_id": "driveway",
            "kind": "ev",
            "planned_now": {"power_w": 0},
            "observed": {"captured_at": now.isoformat(), "connected": True, "power_w": 3600},
            "observed_session_matches_command": True,
            "next_planned_charge_at": next_start.isoformat(),
        }
    ]

    point["session_id"] = "new-connection"
    replaced_session = execution_status(planning, now=now)["devices"][0]
    assert replaced_session["observed_session_matches_command"] is False
    assert replaced_session["next_planned_charge_at"] is None
    assert replaced_session["observed"]["power_w"] == 3600

    state["command_suspended"] = True
    suspended = execution_status(planning, now=now)
    assert suspended["plan"] is None and suspended["current_plan_acknowledged"] is None
    assert suspended["command_suspended"] is True
    assert suspended["devices"][0]["planned_now"] is None
    assert suspended["devices"][0]["observed"]["power_w"] == 3600
