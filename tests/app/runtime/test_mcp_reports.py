"""Exercise the reporting tools through the authenticated MCP endpoint."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Outcome
from open_energy_planner.app import create_app
from open_energy_planner.forecast_quality.history import HistoryArchive
from open_energy_planner.history.model import EnergyHistory, EnergyHour
from open_energy_planner.home_assistant.observations import (
    Observation,
    ObservationReport,
    SourceConfiguration,
    SourceSpec,
)
from open_energy_planner.mcp.live import live_energy
from open_energy_planner.solar.api import SOLAR_RUNTIME
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.runtime.test_mcp import _ADMIN, _rpc, _settings
from tests.database.contracts.test_forecast_quality import daily_fixture
from tests.frontend.browser.savings_fixture import seed
from tests.ha_contract.support.metadata import setup_metadata


async def _call(client, token, name, **arguments):
    """Call one tool over MCP rather than invoking its Python method directly."""
    status, payload = await _rpc(
        client, "tools/call", {"name": name, "arguments": arguments}, credential=token
    )
    assert status == 200
    return payload["result"]


def test_mcp_cash_and_quality_match_retained_screen_evidence(tmp_path):
    """Verify actual monetary and frozen forecast values in one authenticated app."""
    now = datetime.now(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    args = {"start": start.isoformat(), "end": (start + timedelta(days=1)).isoformat()}
    seed(tmp_path, now=now)
    repository = SqlPlanRepository(tmp_path)
    try:
        quality = HistoryArchive(SqlDocuments(repository.engine, "demand"))
        daily_fixture(quality, "2026-10-23")
    finally:
        repository.close()

    async def scenario():
        """Compare the two read ports with their browser routes and assert domain evidence."""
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
            quality = (await _call(client, token, "get_forecast_quality", day="2026-10-23"))[
                "structuredContent"
            ]
            source = quality["sources"][0]
            assert source["daily"]["predicted_kwh"] == 24
            assert source["daily"]["measured_kwh"] == 30
            assert source["daily"]["relative_error_percent"] == 20
            assert "rows" not in source
            invalid = await _call(client, token, "get_forecast_quality", day="2026-02-30")
            assert invalid["isError"] and "Invalid calendar day" in invalid["content"][0]["text"]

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
            assert row["state"] == "completed" and "detail" not in row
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
