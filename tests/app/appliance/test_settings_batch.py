"""Exercise batched appliance settings through real HTTP handlers and SQLite state."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from tests.app.appliance.support import ENTITY, register_appliance_routes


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
