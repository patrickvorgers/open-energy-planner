"""Check expanded question coverage through the actual scoped MCP listener."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.app import create_app
from open_energy_planner.appliances.cycles.api import CYCLE_STATUS
from open_energy_planner.appliances.ev.api import EV_SETTINGS
from open_energy_planner.appliances.thermal.api import THERMAL_STATUS
from open_energy_planner.mcp.planning import PlanningToolError
from open_energy_planner.mcp.protocol import TOOLS, _dispatch
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.notifications.model import NoticeText, Notification
from tests.app.planning.test_planning_pipeline import ImmediateSolver
from tests.app.runtime.test_mcp import _ADMIN, _active_plan, _settings
from tests.app.runtime.test_mcp_reports import _call
from tests.ha_contract.support.metadata import setup_metadata


def test_window_uses_retained_plan_and_original_financial_comparison(tmp_path):
    """The same published plan yields identical window costs and bounded flows via MCP."""

    async def scenario():
        """Compare a full day with the existing three-scenario Planning reader."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            summary, archive = await _active_plan(client, token)
            plan_id = summary["plan"]["plan_id"]
            start = datetime.fromisoformat(summary["plan"]["start"])
            arguments = {
                "start": start.isoformat(),
                "end": (start + timedelta(hours=24)).isoformat(),
            }
            result = (await _call(client, token, "get_plan_window", **arguments))[
                "structuredContent"
            ]
            original = await client.get(
                f"/v1/plans/{plan_id}/comparison", params=arguments, headers=_ADMIN
            )
            assert original.status == 200
            assert result["scenarios"] == (await original.json())["scenarios"]
            assert set(result["scenarios"]) == {"optimizer", "without_battery", "self_consumption"}
            first = dict(
                zip(result["optimizer_columns"], result["optimizer_intervals"][0], strict=True)
            )
            assert first["start_offset_seconds"] == 0
            assert (
                first["import_rate_per_kwh"]
                == archive["input_snapshot"]["problem"]["intervals"][0]["buy_price"]
            )
            history = (await _call(client, token, "get_plan_history"))["structuredContent"]
            assert history["plans"][0]["plan_id"] == plan_id
            explicit = await _call(client, token, "get_plan_window", plan_id=plan_id, **arguments)
            assert explicit["structuredContent"] == result
            invalid = await _call(client, token, "get_plan_window", plan_id="absent", **arguments)
            assert invalid["isError"] and "not found" in invalid["content"][0]["text"]

    asyncio.run(scenario())


def test_diagnostics_and_operating_tools_avoid_private_configuration(tmp_path):
    """Current app evidence supplies actionable notices and distinguishes unconfigured domains."""

    async def scenario():
        """Query actual app ownership seams without starting additional work."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], source="home_assistant")
        app[NOTIFICATIONS].register(
            "fixture",
            lambda: (
                Notification(
                    "input",
                    "missing_meter",
                    NoticeText(
                        "Grid meter unavailable",
                        "Check the meter in Home Assistant.",
                        "Open installation",
                        "/installation",
                    ),
                    blocks=("planning",),
                    detail="private-diagnostic-sentinel",
                ),
            ),
        )
        async with TestClient(TestServer(app)) as client:
            assert (
                await client.post("/v1/ha/catalogue", headers=_ADMIN, json=setup_metadata())
            ).status == 200
            token = (await _settings(client, "POST"))["token"]
            diagnostics = (await _call(client, token, "get_diagnostics"))["structuredContent"]
            notice = next(
                row for row in diagnostics["notifications"] if row["code"] == "missing_meter"
            )
            assert notice["message"] == "Check the meter in Home Assistant."
            assert notice["blocks"] == ["planning"] and notice["action_path"] == "/installation"
            assert "private-diagnostic-sentinel" not in repr(diagnostics)
            contract = (await _call(client, token, "get_contract"))["structuredContent"]
            assert contract["status"] == "not_configured"
            installation = (await _call(client, token, "get_installation"))["structuredContent"]
            assert installation["configured"] is False
            forecasts = (await _call(client, token, "get_current_forecasts"))["structuredContent"]
            assert forecasts["sources"][0]["source_id"] == "household"
            assert forecasts["sources"][0]["available"] is False
            for kind, field in (("cycle", "devices"), ("ev", "vehicles"), ("thermal", "devices")):
                device = (await _call(client, token, "get_device_status", kind=kind))[
                    "structuredContent"
                ]
                assert device[field] == []
            performance = (await _call(client, token, "get_planning_performance"))[
                "structuredContent"
            ]
            assert performance["count"] == 0 and performance["slowest"] is None
            storage = (await _call(client, token, "get_data_storage", period="week"))[
                "structuredContent"
            ]
            assert storage["capacity"]["backend"] == "sqlite"
            assert storage["capacity"]["database_bytes"] > 0
            assert str(tmp_path) not in repr(storage)

    asyncio.run(scenario())


@pytest.mark.parametrize("tool", TOOLS, ids=lambda tool: tool["name"])
def test_mcp_dispatcher_keeps_large_results_for_every_registered_tool(tool):
    """Both transports share this dispatcher. Every tool can return its selected evidence."""
    name = tool["name"]
    arguments = {field: "synthetic" for field in tool["inputSchema"].get("required", ())}
    evidence = {"description": "x" * (550 * 1024)}
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = asyncio.run(_dispatch(message, {name: lambda **_arguments: evidence}))
    assert response.status == 200
    assert len(response.body) > 1024**2
    result = json.loads(response.body)["result"]
    assert not result.get("isError")
    assert result["structuredContent"] == evidence
    assert json.loads(result["content"][0]["text"]) == evidence


def test_planning_performance_returns_a_bounded_page_on_a_busy_day(tmp_path):
    """Return all 30 permitted summaries even when each has complete solver timing."""
    from open_energy_planner.optimization.performance import CALCULATION_DAY

    async def scenario():
        """Exercise the real serialized MCP response with a full synthetic day."""
        day = "2026-01-15"
        start = datetime(2026, 1, 15, tzinfo=UTC)
        rows = []
        for quarter in range(96):
            timestamp = start + timedelta(minutes=15 * quarter)
            duration = 200.987654321 if quarter == 0 else 137.987654321
            rows.append(
                {
                    "id": f"{quarter:032x}",
                    "started_at": timestamp.isoformat(),
                    "finished_at": (timestamp + timedelta(seconds=duration)).isoformat(),
                    "duration_seconds": duration,
                    "strategy": "minimize cost",
                    "intervals": 192,
                    "reason": "published",
                    "plan_id": f"ba012345-6789-4abc-8def-{quarter:012x}",
                    "currency": "EUR",
                    "solve_seconds": 131.987654321,
                    "build_seconds": 1.23456789012345,
                    "first_candidate_seconds": 123.987654321,
                    "worker_start_seconds": 1.23456789012345,
                    "financial_started_seconds": 116.123456789,
                    "stop_reason": "time_limit",
                    "time_limit_seconds": 120,
                }
            )

        async def read_day(selected):
            """Return the same summary fields used by the production daily reader."""
            assert selected == day
            return {
                "day": day,
                "timezone": "Europe/Amsterdam",
                "retention": {"days": 7, "min_day": "2026-01-09", "max_day": day},
                "calculations": rows,
            }

        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        app[CALCULATION_DAY] = read_day
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            result = await _call(client, token, "get_planning_performance", day=day)
            assert not result.get("isError"), result["content"]
            output = result["structuredContent"]
            assert output["count"] == 96
            assert output["calculations"] == rows[-30:]
            assert output["slowest"] == rows[0]
            assert output["truncated"] is True

    asyncio.run(scenario())


def test_planning_performance_detail_retains_bounded_worker_reserve_proof(tmp_path):
    """Resolve real worker evidence and an older record through the scoped MCP endpoint."""
    from dataclasses import asdict, replace

    from open_energy_planner.installation.validation import validate
    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
    from open_energy_planner.optimization.performance import CalculationHistory
    from open_energy_planner.planning import PlanningOutcome
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from open_energy_planner.synthetic import capture
    from tests.app.installation.test_reserve_recovery import problem

    async def scenario():
        """Persist a native observation beside history written without reserve evidence."""
        now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        snapshot = replace(capture(now), problem=problem(power=2000, count=3))
        result = await ProcessSolver().solve(snapshot.problem)
        validate(snapshot.problem, result.plan)
        proof = result.reserve_proof
        assert proof.status == "proved" and proof.native_proved >= 1
        assert proof.checkpoint == proof.native_proved + proof.reused
        assert proof.best_feasible_shortfall_kwh == 0

        repository = SqlPlanRepository(tmp_path)
        try:
            history = CalculationHistory(SqlDocuments(repository.engine, "planning"))
            for index, value in enumerate((replace(result, reserve_proof=None), result)):
                started = now + timedelta(minutes=index)
                history.record(
                    snapshot,
                    PlanningOutcome(None, "published", value),
                    started,
                    started,
                    "published",
                )
            day = now.date().isoformat()
            legacy, current = history.day(day, "UTC")
        finally:
            repository.close()

        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], solver=ImmediateSolver())
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            for row, expected in ((legacy, None), (current, asdict(proof))):
                result = await _call(
                    client, token, "get_planning_performance", calculation_id=row["id"]
                )
                detail = result["structuredContent"]["calculation"]
                assert detail.get("reserve_proof") == expected
                assert "snapshot_id" not in detail
            listing = await _call(client, token, "get_planning_performance", day=day)
            assert current["id"] in {
                row["id"] for row in listing["structuredContent"]["calculations"]
            }
            assert all(
                "reserve_proof" not in row for row in listing["structuredContent"]["calculations"]
            )

    asyncio.run(scenario())


def test_activity_cursor_and_current_work(tmp_path):
    """Stored outcomes page without duplicates and scheduled work stays separately labeled."""

    async def scenario():
        """Publish owned activity through Events and read pages over MCP."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1])
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            events = app[EVENTS]
            for index in range(22):
                await events.start("fixture", "mcp-fixture", f"Activity {index}")
            events.scheduled(
                "fixture", "fixture-next", "Next check", datetime.now(UTC) + timedelta(hours=1)
            )
            await events.flush()
            first = (await _call(client, token, "get_recent_activity", kind="mcp-fixture"))[
                "structuredContent"
            ]
            assert len(first["activities"]) == 20
            second = (
                await _call(
                    client, token, "get_recent_activity", kind="mcp-fixture", before=first["next"]
                )
            )["structuredContent"]
            assert len(second["activities"]) == 2 and second["next"] is None
            assert {row["title"] for row in first["activities"]}.isdisjoint(
                row["title"] for row in second["activities"]
            )
            assert any(row["title"] == "Next check" for row in first["current"]["scheduled"])

    asyncio.run(scenario())


async def _verify_ev_selection(client, token):
    """Distinguish a vehicle, its assigned point, an idle point and unfiltered EV evidence."""
    vehicle = (await _call(client, token, "get_device_status", kind="ev", device_id="vehicle"))[
        "structuredContent"
    ]
    assert vehicle["vehicles"][0]["actual"]["soc"] == 55
    assert vehicle["points"][0]["schedule"]["predicted_soc"] == 72
    assert vehicle["points"][0]["schedule"]["shortfall_kwh"] == 4.8
    point = (await _call(client, token, "get_device_status", kind="ev", device_id="charge-point"))[
        "structuredContent"
    ]
    assert point == vehicle
    idle = (await _call(client, token, "get_device_status", kind="ev", device_id="idle-point"))[
        "structuredContent"
    ]
    assert [point["id"] for point in idle["points"]] == ["idle-point"]
    assert idle["vehicles"] == []
    assert idle["timeline"] is None
    missing = (await _call(client, token, "get_device_status", kind="ev", device_id="unknown"))[
        "structuredContent"
    ]
    assert missing["points"] == missing["vehicles"] == []
    assert missing["timeline"] is None
    all_devices = (await _call(client, token, "get_device_status", kind="ev"))["structuredContent"]
    assert [vehicle["id"] for vehicle in all_devices["vehicles"]] == ["vehicle"]


def test_device_question_answers_keep_predictions_and_commands_separate(tmp_path):
    """Selected devices expose expected outcomes and omit command claims."""

    async def ev_status():
        """Provide the app owner's selected-vehicle and charge-point projections."""
        return {
            "points": [
                {
                    "id": "charge-point",
                    "vehicle_id": "vehicle",
                    "status": "ready",
                    "actual": {"connected": True, "power_w": 0},
                    "schedule": {"target_soc": 80, "predicted_soc": 72, "shortfall_kwh": 4.8},
                },
                {"id": "idle-point", "vehicle_id": None},
            ],
            "vehicles": [
                {
                    "id": "vehicle",
                    "name": "Test vehicle",
                    "target_soc": 80,
                    "next_departure": "2026-12-02T07:00:00+01:00",
                    "actual": {"soc": 55, "basis": "measured"},
                }
            ],
        }

    async def boiler_status():
        """Provide one original boiler interval beside a measured temperature."""
        return {
            "applications": [],
            "devices": [
                {
                    "id": "boiler",
                    "minimum_c": 50,
                    "actual": {"temperature_c": 44},
                    "planned": [
                        {
                            "start": "2026-12-02T03:00:00+00:00",
                            "end": "2026-12-02T03:15:00+00:00",
                            "power_w": 2000,
                            "end_c": 46,
                            "shortfall_kwh": 0.3,
                        }
                    ],
                }
            ],
        }

    async def cycle_status():
        """Provide learning and execution evidence plus an excluded command claim."""
        return {
            "devices": [
                {
                    "entity_id": "sensor.washer",
                    "shiftable": True,
                    "learning_status": "ready",
                    "profile": {"samples": 1},
                    "learned_profile": {
                        "power_w": [1200, 3600],
                        "samples": 5,
                        "evidence": "measured",
                        "phase_durations_seconds": [900, 300],
                    },
                    "task": {
                        "status": "running",
                        "attempt": {
                            "status": "confirmed",
                            "id": "private-claim-sentinel",
                        },
                    },
                    "request": {"attempt_id": "private-claim-sentinel"},
                }
            ]
        }

    async def scenario():
        """Exercise focused device lookup with the real MCP selection and response boundary."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1])
        app[EV_SETTINGS], app[THERMAL_STATUS], app[CYCLE_STATUS] = (
            ev_status,
            boiler_status,
            cycle_status,
        )
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            await _verify_ev_selection(client, token)
            boiler = (
                await _call(client, token, "get_device_status", kind="thermal", device_id="boiler")
            )["structuredContent"]
            assert boiler["devices"][0]["actual"]["temperature_c"] == 44
            assert boiler["timeline"]["rows"][0][2:] == [2000, 46, 0.3]
            cycle = (
                await _call(
                    client, token, "get_device_status", kind="cycle", device_id="sensor.washer"
                )
            )["structuredContent"]
            assert cycle["devices"][0]["task"]["status"] == "running"
            profile = cycle["devices"][0]["learned_profile"]
            assert profile == {
                "samples": 5,
                "evidence": "measured",
                "duration_minutes": 20,
                "energy_kwh": pytest.approx((1200 * 15 + 3600 * 5) / 60000),
            }
            assert cycle["devices"][0]["profile"] == {}
            assert "private-claim-sentinel" not in repr(cycle)

    asyncio.run(scenario())


def test_cycle_profile_saved_over_http_is_readable_via_mcp(tmp_path):
    """The real cycle owner exposes the saved 90-minute, 0.6 kWh estimate without the power trace."""

    async def scenario():
        """Select a metered consumer and save a manual cycle through the installation API."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], source="home_assistant")
        entity = "sensor.washer_energy"
        catalogue = setup_metadata()
        catalogue["entities"].append(
            {
                **catalogue["entities"][1],
                "entity_id": entity,
                "name": "Washer",
                "device_id": "washer",
            }
        )
        catalogue["suggestions"]["consumers"] = [{"entity_id": entity, "upstream": None}]
        async with TestClient(TestServer(app)) as client:
            assert (
                await client.post("/v1/ha/catalogue", headers=_ADMIN, json=catalogue)
            ).status == 200
            selection = await (await client.get("/v1/consumers", headers=_ADMIN)).json()
            response = await client.put(
                "/v1/consumers",
                headers=_ADMIN,
                json={
                    "expected_version": selection["version"],
                    "selected": [{"entity_id": entity, "weather_sensitive": False}],
                },
            )
            assert response.status == 200
            cycles = await (await client.get("/v1/appliances", headers=_ADMIN)).json()
            response = await client.post(
                "/v1/appliances/manual_profile",
                headers=_ADMIN,
                json={
                    "entity_id": entity,
                    "duration_minutes": 90,
                    "energy_kwh": 0.6,
                    "expected_version": cycles["revision"],
                },
            )
            assert response.status == 200
            token = (await _settings(client, "POST"))["token"]
            result = await _call(client, token, "get_device_status", kind="cycle", device_id=entity)
            (device,) = result["structuredContent"]["devices"]
            assert device["entity_id"] == entity
            assert device["profile"] == {
                "duration_minutes": 90,
                "energy_kwh": pytest.approx(0.6),
                "evidence": "manual",
                "samples": 1,
            }
            assert device["learned_profile"] == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["domain", "http", "storage", "serialization"])
def test_private_tool_failure_is_omitted_from_mcp_and_logs(tmp_path, caplog, failure):
    """Sanitize unknown read errors and reject nonfinite evidence in authenticated MCP results."""
    private = "private-reading-sentinel"

    async def unavailable():
        """Supply either a failing read or nonfinite evidence that fails serialization."""
        if failure == "http":
            raise web.HTTPConflict(text=f"Home Assistant timezone unavailable {private}")
        if failure == "domain":
            raise PlanningToolError(f"There is no active plan. {private}")
        if failure == "storage":
            raise OSError(private)
        return {"vehicles": [{"actual": {"soc": float("nan")}}], "points": [], "issue": private}

    async def scenario():
        """Call the failing owner through the real authenticated MCP route."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1])
        app[EV_SETTINGS] = unavailable
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            reply = await _call(client, token, "get_device_status", kind="ev")
            assert reply == {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "OEP could not read this evidence. Check the application diagnostics and retry.",
                    }
                ],
            }

    asyncio.run(scenario())
    assert private not in caplog.text
    assert "MCP evidence read failed" in caplog.text


def test_owned_http_failure_keeps_its_public_mcp_explanation(tmp_path):
    """Return the public setup message when EV reads have no Home Assistant timezone."""

    async def scenario():
        """Request EV evidence before Home Assistant has supplied its catalogue."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            token = (await _settings(client, "POST"))["token"]
            reply = await _call(client, token, "get_device_status", kind="ev")
            assert reply["isError"] is True
            assert reply["content"] == [
                {
                    "type": "text",
                    "text": "Connect Home Assistant before configuring EV charging",
                }
            ]

    asyncio.run(scenario())
