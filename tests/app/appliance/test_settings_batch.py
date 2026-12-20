"""Exercise batched appliance settings through real HTTP handlers and SQLite state."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.appliances.cycles import api
from open_energy_planner.appliances.cycles.model import restore_profile
from open_energy_planner.appliances.cycles.service import ApplianceView
from tests.app.appliance.support import ENTITY, NOW, register_appliance_routes


async def _batch(client, revision, edits):
    """Submit changes against the last acknowledged appliance revision."""
    return await client.post(
        "/v1/appliances/settings",
        json={
            "expected_version": revision,
            "edits": [
                {"operation": operation, "fields": {"entity_id": ENTITY, **fields}}
                for operation, fields in edits
            ],
        },
    )


def test_settings_batch_preserves_committed_prefix_and_retries_with_latest_revision(service):
    """One forced refresh is enough for the committed prefix of a rejected request."""

    async def scenario():
        """Reject the invalid middle edit, then retry it against the returned revision."""
        app = web.Application()
        refresh = AsyncMock()
        register_appliance_routes(app, service, live=SimpleNamespace(refresh_async=refresh))
        async with TestClient(TestServer(app)) as client:
            start = service.revision
            response = await _batch(
                client,
                start,
                [
                    ("profile_options", {"learn_additional_profile": True}),
                    ("manual_profile", {"duration_minutes": 12, "energy_kwh": 0.4}),
                    ("device", {"shiftable": True}),
                ],
            )
            assert response.status == 200
            partial = await response.json()
            assert partial == {
                "revision": service.revision,
                "applied": 1,
                "error": "Enter a duration of 15 to 720 minutes and positive energy in kWh",
            }
            refresh.assert_awaited_once_with(force=True)
            [device] = (await (await client.get("/v1/appliances")).json())["devices"]
            assert device["learn_additional_profile"] is True
            assert not device.get("shiftable")
            assert device.get("manual_profile") is None

            remaining = [
                ("manual_profile", {"duration_minutes": 90, "energy_kwh": 0.4}),
                ("device", {"shiftable": True}),
            ]
            stale = await _batch(client, start, remaining)
            assert stale.status == 400
            refresh.assert_awaited_once_with(force=True)
            retry = await _batch(client, partial["revision"], remaining)
            assert await retry.json() == {"revision": service.revision, "applied": 2, "error": None}
            assert refresh.await_count == 2
            [saved] = (await (await client.get("/v1/appliances")).json())["devices"]
            assert saved["learn_additional_profile"] is True
            assert saved["shiftable"] is True
            assert saved["manual_profile"] == {"duration_minutes": 90, "energy_kwh": 0.4}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "invalid_edit",
    [
        "device",
        {"operation": "claim", "fields": {}},
        {"operation": "device", "fields": None},
        {"operation": "device", "fields": {"entity_id": ENTITY, "expected_version": "other"}},
    ],
)
def test_settings_batch_validates_every_envelope_before_the_first_write(service, invalid_edit):
    """Malformed or task operations cannot leave an accepted appliance edit behind."""

    async def scenario():
        """Use the production HTTP owner and verify no revision or planning refresh changes."""
        app = web.Application()
        refresh = AsyncMock()
        register_appliance_routes(app, service, live=SimpleNamespace(refresh_async=refresh))
        async with TestClient(TestServer(app)) as client:
            start = service.revision
            result = await client.post(
                "/v1/appliances/settings",
                json={
                    "expected_version": start,
                    "edits": [
                        {"operation": "device", "fields": {"entity_id": ENTITY, "shiftable": True}},
                        invalid_edit,
                    ],
                },
            )
            assert result.status == 400
            assert await result.text() == "Unsupported appliance operation or fields"
            assert service.revision == start
            refresh.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("at_plan_expiry", [False, True])
def test_saved_settings_enable_only_an_unexpired_start_for_the_frozen_profile(
    service, monkeypatch, at_plan_expiry
):
    """Plan publication and claim consume the exact manually saved profile and shift permission."""
    current_time = NOW

    class Clock:
        """Advance wall time at the exclusive lease boundary without waiting."""

        @staticmethod
        def now(_zone):
            """Return the time seen by the production HTTP owner."""
            return current_time

    monkeypatch.setattr(api, "datetime", Clock)

    async def scenario():
        """Exercise save, readiness, committed plan publication and HTTP start authority."""
        nonlocal current_time
        plan_end = NOW + timedelta(seconds=30)
        repository = SimpleNamespace(
            state={"enabled": True, "plan": None}, pending_invalidation=False
        )
        app = web.Application()
        lock = register_appliance_routes(app, service, repository=repository)
        async with TestClient(TestServer(app)) as client:
            task = await _save_then_submit(client, service)
            plan = {
                "plan_id": "manual-profile-plan",
                "valid_until": plan_end.isoformat(),
                "appliance_schedule": [{"task_id": task["id"], "start": NOW.isoformat()}],
            }
            async with lock:
                repository.state["plan"] = plan
                service.accept_plan(plan)
                service.tick(NOW, True, plan)
            current_time = plan_end - timedelta(seconds=1)
            [device] = (await (await client.get("/v1/appliances")).json())["devices"]
            request = device["request"]
            assert request["task_id"] == task["id"]
            assert request["expires_at"] == plan_end.isoformat()
            claim = {
                "entity_id": ENTITY,
                "task_id": task["id"],
                "attempt_id": request["attempt_id"],
            }
            stale = await client.post(
                "/v1/appliances/claim", json={**claim, "plan_id": "older-plan"}
            )
            assert stale.status == 400
            assert service.state["tasks"][ENTITY]["attempt"]["status"] == "requested"
            claim["plan_id"] = plan["plan_id"]
            if at_plan_expiry:
                original_document = ApplianceView.document

                def cross_lease_end(view, *arguments, **keywords):
                    """Advance past authority only after a worker built a command-bearing read."""
                    nonlocal current_time
                    projection = original_document(view, *arguments, **keywords)
                    if projection["devices"][0]["request"]:
                        current_time = plan_end
                    return projection

                monkeypatch.setattr(ApplianceView, "document", cross_lease_end)
                [expired] = (await (await client.get("/v1/appliances")).json())["devices"]
                assert current_time == plan_end
                assert expired["request"] is None
            result = await client.post("/v1/appliances/claim", json=claim)
            if at_plan_expiry:
                assert result.status == 400
                assert "Start request expired" in await result.text()
                assert service.state["tasks"][ENTITY]["attempt"]["status"] == "requested"
            else:
                assert result.status == 200
                assert (await result.json())["result"] == {"authorized": True, **request}
                replay = await client.post("/v1/appliances/claim", json=claim)
                assert replay.status == 400
                assert service.state["tasks"][ENTITY]["attempt"]["status"] == "claimed"
                feedback = {
                    **{key: claim[key] for key in ("entity_id", "task_id", "attempt_id")},
                    "event": "not_started",
                    "at": current_time.isoformat(),
                    "cancelled": True,
                }
                for _ in range(2):
                    recorded = await client.post("/v1/appliances/feedback", json=feedback)
                    assert recorded.status == 200
                    assert (await recorded.json())["result"]["status"] == "pending"
                assert len(service.state["tasks"][ENTITY]["events"]) == 1

    asyncio.run(scenario())


async def _save_then_submit(client, service):
    """Show the same readiness is rejected before granting permission and saving its profile."""
    readiness = {
        "entity_id": ENTITY,
        "request_id": "manual-program-ready",
        "ready_at": NOW.isoformat(),
        "deadline": (NOW + timedelta(hours=4)).isoformat(),
    }
    rejected = await client.post("/v1/appliances/tasks", json=readiness)
    assert rejected.status == 400
    assert "Enable shifting" in await rejected.text()
    response = await _batch(
        client,
        service.revision,
        [
            ("device", {"shiftable": True}),
            ("manual_profile", {"duration_minutes": 90, "energy_kwh": 0.6}),
        ],
    )
    assert response.status == 200
    assert await response.json() == {"revision": service.revision, "applied": 2, "error": None}
    accepted = await client.post("/v1/appliances/tasks", json=readiness)
    assert accepted.status == 200
    task = (await accepted.json())["result"]
    profile = restore_profile(task["profile"])
    assert profile.duration_seconds == 5400
    assert profile.energy_kwh == pytest.approx(0.6)
    return task
