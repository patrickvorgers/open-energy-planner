"""Verify the focused HA reads and their authority against the real app and archive."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.appliances.forecasting import ConsumerForecasts, ConsumerView
from open_energy_planner.build_info import BUILD_INFO
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.home_assistant import plan_api
from open_energy_planner.solar.runtime import SolarRuntime
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from tests.app.planning.test_planning_pipeline import ImmediateSolver
from tests.database.support.archive import read_state
from tests.database.support.query_evidence import executed_sql
from tests.ha_contract.support.connection import TOKEN


def test_command_projection_is_bounded_and_acknowledgement_idempotent(tmp_path, monkeypatch):
    """Read command status and a plan, then confirm only the first receipt needs a durable write."""

    async def scenario(engine):
        """Keep archive evidence out of the command payload and verify actual receipt SQL."""
        headers = {
            "Authorization": "Bearer " + TOKEN,
            "X-OEP-View": "commands",
            "X-OEP-Release": BUILD_INFO["version"],
            "X-OEP-Build": BUILD_INFO["build"] or "",
        }
        async with TestClient(
            TestServer(
                create_app(tmp_path, TOKEN, solver=ImmediateSolver(), database_engine=engine)
            )
        ) as client:

            async def acknowledge(payload):
                """Send one receipt request and capture its plan checkpoint statements."""
                with executed_sql(engine) as statements:
                    async with client.post("/v1/ack", json=payload, headers=headers) as response:
                        if response.status == 200:
                            assert await response.json() == {"accepted": True}
                        status = response.status
                # The activity recorder uses this engine independently of acknowledgements.
                return status, [
                    statement for statement in statements if "oep_archive_state" in statement
                ]

            plan_id = await published_plan(client, headers)
            async with client.get(
                "/v1/ha/plan", params={"plan_id": plan_id}, headers=headers
            ) as response:
                assert response.status == 200
                document = await response.json()
                assert len(await response.read()) < 256 * 1024
            assert document.keys() == {"instance_id", "plan", "devices", "ev_points"}
            assert document["plan"]["plan_id"] == plan_id
            assert {"input_snapshot", "independent_costs"}.isdisjoint(document["plan"])
            payload = {"plan_id": plan_id}
            status, statements = await acknowledge(payload)
            assert status == 200
            assert len(statements) == 1
            assert statements[0].startswith("UPDATE oep_archive_state ")
            assert await acknowledge(payload) == (200, [])
            for rejected, expected_status in (
                (["invalid-acknowledgement"], 400),
                ({"plan_id": "superseded-synthetic-plan"}, 409),
            ):
                assert await acknowledge(rejected) == (expected_status, [])
            async with client.get("/v1/ha/plan-status", headers=headers) as response:
                assert (await response.json())["acknowledged_plan"] == plan_id
            async with client.get("/v1/snapshot", headers=headers) as response:
                assert response.status == 404
            expired = datetime.fromisoformat(document["plan"]["valid_until"]) + timedelta(seconds=1)
            monkeypatch.setattr(
                plan_api,
                "datetime",
                SimpleNamespace(
                    now=lambda _timezone: expired.astimezone(UTC),
                    fromisoformat=datetime.fromisoformat,
                ),
            )
            async with client.get("/v1/ha/plan-status", headers=headers) as response:
                assert (await response.json())["plan_id"] is None
            async with client.get(
                "/v1/ha/plan", params={"plan_id": plan_id}, headers=headers
            ) as response:
                assert response.status == 409
            assert await acknowledge(payload) == (409, [])
            return plan_id

    engine = archive_engine(tmp_path)
    try:
        plan_id = asyncio.run(scenario(engine))
    finally:
        engine.dispose()
    assert read_state(tmp_path)["acknowledged_plan"] == plan_id


def test_pause_revokes_inflight_projection_and_status_before_response(tmp_path, monkeypatch):
    """Hold a real command projection and prove a pause and lightweight status can overtake it."""
    original = plan_api.execution_document

    async def scenario():
        """Reject the old identity after the background projection resumes."""
        entered = asyncio.Event()
        release = threading.Event()
        flushing = asyncio.Event()
        finish_save = threading.Event()
        loop = asyncio.get_running_loop()
        save = SqlPlanRepository.save

        def delayed_projection(
            plan, *, solar_surplus_following=False, explicit_battery_dispatch=False
        ):
            """Pause inside actual command document rendering outside the app lock."""
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return original(
                plan,
                solar_surplus_following=solar_surplus_following,
                explicit_battery_dispatch=explicit_battery_dispatch,
            )

        def delayed_pause(repository):
            """Leave the previously active plan committed until the gated pause can persist."""
            if not repository.state["enabled"]:
                loop.call_soon_threadsafe(flushing.set)
                assert finish_save.wait(5)
            save(repository)

        monkeypatch.setattr(plan_api, "execution_document", delayed_projection)
        monkeypatch.setattr(SqlPlanRepository, "save", delayed_pause)
        headers = {"Authorization": "Bearer " + TOKEN}
        async with TestClient(
            TestServer(create_app(tmp_path, TOKEN, solver=ImmediateSolver()))
        ) as client:
            plan_id = await published_plan(client, headers)
            reading = asyncio.create_task(
                client.get(
                    "/v1/ha/plan",
                    params={"plan_id": plan_id, "battery_dispatch": "1"},
                    headers=headers,
                )
            )
            pausing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                pausing = asyncio.create_task(
                    client.put(
                        "/v1/enabled",
                        json={"enabled": False, "request_id": "pause-plan"},
                        headers=headers,
                    )
                )
                await asyncio.wait_for(flushing.wait(), 2)
                async with asyncio.timeout(1):
                    async with client.get("/v1/ha/plan-status", headers=headers) as response:
                        status = await response.json()
                        assert status["plan_id"] is None and status["enabled"] is True
                        assert status["command_suspended"] is True
                    assert not pausing.done()
                    finish_save.set()
                    pause_response = await pausing
                    assert pause_response.status == 200
                    pause_response.release()
                    async with client.get("/v1/ha/plan-status", headers=headers) as response:
                        status = await response.json()
                        assert status["enabled"] is False and status["plan_id"] is None
                        assert "command_suspended" not in status
                    async with client.post(
                        "/v1/ack", json={"plan_id": plan_id}, headers=headers
                    ) as response:
                        assert response.status == 409
                assert not reading.done()
            finally:
                release.set()
                finish_save.set()
                if pausing is not None:
                    (await pausing).release()
                response = await reading
                assert response.status == 409
                response.release()

    asyncio.run(scenario())


def test_service_requests_skip_dashboard_and_command_assembly(tmp_path, monkeypatch):
    """The HA requests route returns only domain requests, diagnostics and required device views."""

    def unrelated_projection(*_args, **_kwargs):
        """A peer data request has no reason to materialize app dashboard or command documents."""
        raise AssertionError("HA requested a dashboard or plan document")

    async def scenario():
        """Keep a real published plan but fail if a data request consults its full document."""
        headers = {"Authorization": "Bearer " + TOKEN}
        async with TestClient(
            TestServer(create_app(tmp_path, TOKEN, solver=ImmediateSolver()))
        ) as client:
            await published_plan(client, headers)
            for runtime_type in (DemandRuntime, ConsumerForecasts, ConsumerView, SolarRuntime):
                monkeypatch.setattr(runtime_type, "document", unrelated_projection)
            monkeypatch.setattr(DemandRuntime, "capture_document", unrelated_projection)
            monkeypatch.setattr(plan_api, "execution_document", unrelated_projection)
            async with client.get("/v1/readiness") as response:
                assert response.status == 401
            async with client.get("/v1/readiness", headers=headers) as response:
                assert response.status == 200
                assert await response.json() == {
                    "source": "synthetic",
                    "plan_available": True,
                    "planning_status": "ready",
                }
            async with client.get("/v1/ha/requests", headers=headers) as response:
                assert response.status == 200
                metadata = await response.json()
            assert metadata.keys() == {
                "instance_id",
                "release",
                "source",
                "bonus_history",
                "savings_status",
                "forecast_quality_request",
                "forecast_quality_history_pending",
                "settlement_request",
                "settlement_history_pending",
                "market_price_request",
                "demand",
                "solar",
                "consumers",
                "appliances",
                "ev",
                "thermal",
                "installation",
            }
            assert metadata["forecast_quality_history_pending"] is False
            assert isinstance(metadata["settlement_history_pending"], bool)
            assert metadata["demand"].keys() == {
                "configuration",
                "history_issues",
                "issue",
                "request",
            }
            assert metadata["solar"].keys() == {
                "feedback_requests",
                "history_issues",
                "issue",
                "request",
            }
            assert metadata["consumers"].keys() == {"options", "selected", "result"}

    asyncio.run(scenario())


async def published_plan(client, headers):
    """Wait for synthetic startup publication through the focused public read."""
    async with asyncio.timeout(4):
        while True:
            async with client.get("/v1/ha/plan-status", headers=headers) as response:
                assert response.status == 200
                status = await response.json()
                if status["plan_id"] is not None:
                    return status["plan_id"]
            await asyncio.sleep(0.01)
