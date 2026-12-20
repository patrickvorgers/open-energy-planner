"""Keep an HA connection bound to its configured installation across address reuse."""

import asyncio

import pytest
from aiohttp import ClientResponseError, ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.open_energy_planner.client import (
    ForecastHistoryStaleError,
    InstallationMismatchError,
    LocalClient,
    ReleaseMismatchError,
    SupersededInstallationExchangeError,
)
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS


@pytest.mark.parametrize("replacement", [None, "22222222-2222-4222-8222-222222222222"])
def test_changed_identity_blocks_exchanges_until_original_installation_returns(replacement):
    """Missing or foreign identity blocks writes without silently retargeting the saved connection."""

    async def scenario():
        """Exercise real HTTP and prove rejected writes never reach the server."""
        original = "11111111-1111-4111-8111-111111111111"
        snapshot = {"instance_id": original}
        requests = []

        async def respond(request):
            """Retain only request paths and return a separately mutable installation identity."""
            requests.append(request.path)
            return web.json_response(
                snapshot if request.path == "/v1/ha/plan-status" else {"accepted": True},
                headers={
                    header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()
                },
            )

        application = web.Application()
        application.router.add_get("/v1/ha/plan-status", respond)
        application.router.add_post("/v1/ha/source-choices", respond)
        async with TestServer(application) as server, ClientSession() as session:
            client = LocalClient(
                session, str(server.make_url("")), "synthetic-token", expected_instance_id=original
            )
            unconfirmed = LocalClient(
                session,
                str(server.make_url("")),
                "synthetic-token",
                expected_instance_id="foreign-installation",
            )
            with pytest.raises(InstallationMismatchError):
                await unconfirmed.request("POST", "/v1/ha/source-choices", {"failed": True})
            assert requests == ["/v1/ha/plan-status"]
            requests.clear()
            assert await client.request("POST", "/v1/ha/source-choices", {}) == {"accepted": True}
            assert requests == ["/v1/ha/plan-status", "/v1/ha/source-choices"]
            requests.clear()
            snapshot.clear()
            if replacement is not None:
                snapshot["instance_id"] = replacement
            with pytest.raises(InstallationMismatchError):
                await client.plan_status()
            with pytest.raises(InstallationMismatchError):
                await client.request("POST", "/v1/ha/source-choices", {"failed": True})
            assert requests == ["/v1/ha/plan-status"]
            snapshot["instance_id"] = original
            await client.plan_status()
            assert (await client.request("POST", "/v1/ha/source-choices", {"failed": True}))[
                "accepted"
            ]
            assert requests[-2:] == ["/v1/ha/plan-status", "/v1/ha/source-choices"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "late_exchange",
    ["initial_snapshot", "identified_reply", "foreign_reply", "receipt", "conflict"],
)
def test_reply_started_before_a_mismatch_cannot_confirm_identity_or_success(late_exchange):
    """Late matching snapshots or receipts cannot undo a newer installation mismatch."""

    async def scenario():
        """Use events to hold a real HTTP response until a competing request records the mismatch."""
        original = "11111111-1111-4111-8111-111111111111"
        foreign = "22222222-2222-4222-8222-222222222222"
        started = asyncio.Event()
        release = asyncio.Event()
        snapshots = 0
        writes = 0

        headers = {header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()}

        async def plan_status(_request):
            """Hold the first snapshot when required and report the intervening mismatch."""
            nonlocal snapshots
            snapshots += 1
            order = snapshots
            if late_exchange == "initial_snapshot" and order == 1:
                started.set()
                await release.wait()
            identity = foreign if order == 2 else original
            return web.json_response({"instance_id": identity}, headers=headers)

        async def history(_request):
            """Return the chosen stale history response once the mismatch has been seen."""
            started.set()
            await release.wait()
            if late_exchange == "conflict":
                return web.Response(status=409)
            if late_exchange in ("identified_reply", "foreign_reply"):
                identity = foreign if late_exchange == "foreign_reply" else original
                return web.json_response({"instance_id": identity}, headers=headers)
            return web.json_response({"accepted": True}, headers=headers)

        async def source_choices(_request):
            """Count only source publications that reach the installed server route."""
            nonlocal writes
            writes += 1
            return web.json_response({"accepted": True}, headers=headers)

        application = web.Application()
        application.router.add_get("/v1/ha/plan-status", plan_status)
        application.router.add_post("/v1/history", history)
        application.router.add_post("/v1/ha/source-choices", source_choices)
        async with TestServer(application) as server, ClientSession() as session:
            client = LocalClient(
                session, str(server.make_url("")), "synthetic-token", expected_instance_id=original
            )
            if late_exchange != "initial_snapshot":
                await client.plan_status()
            late = asyncio.create_task(
                client.request(
                    "POST",
                    "/v1/ha/source-choices"
                    if late_exchange == "initial_snapshot"
                    else "/v1/history",
                    {},
                )
            )
            try:
                await asyncio.wait_for(started.wait(), 2)
                with pytest.raises(InstallationMismatchError):
                    await client.plan_status()
                with pytest.raises(InstallationMismatchError):
                    await client.request("POST", "/v1/ha/source-choices", {})
                await client.plan_status()
            finally:
                release.set()
            with pytest.raises(SupersededInstallationExchangeError):
                await late
            assert writes == 0
            await client.request("POST", "/v1/ha/source-choices", {})
            assert writes == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("response_header", "error"),
    [
        ({"X-OEP-Conflict": "forecast-history-stale"}, ForecastHistoryStaleError),
        ({"X-OEP-Mismatch": "true"}, ReleaseMismatchError),
        ({}, ClientResponseError),
    ],
)
def test_forecast_revision_conflict_does_not_hide_other_http_rejections(response_header, error):
    """Only the app-marked stale request is eligible for refresh without an error."""

    async def scenario():
        """Send a real HTTP POST through the paired client."""

        async def handler(_request):
            """Model the app's distinct conflict responses."""
            return web.Response(status=409, headers=response_header)

        application = web.Application()
        endpoint = "/v1/forecast-quality/history"
        application.router.add_post(endpoint, handler)
        async with TestServer(application) as server, ClientSession() as session:
            client = LocalClient(session, str(server.make_url("")), "synthetic-token")
            with pytest.raises(error):
                await client.request("POST", endpoint, {})

    asyncio.run(scenario())
