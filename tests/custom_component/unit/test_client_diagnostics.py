"""Verify safe Home Assistant diagnostics for failed app exchanges."""

import asyncio
import logging
from itertools import count

import pytest
from aiohttp import ClientResponseError, ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.open_energy_planner import client as client_module
from custom_components.open_energy_planner.client import (
    AuthenticationError,
    LocalClient,
    ReleaseMismatchError,
)
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS


def test_request_logs_failures_and_recovery_without_private_values(caplog, monkeypatch):
    """Report failures, repeats, a changed HTTP status and recovery with safe timing."""
    ticks = count()
    monkeypatch.setattr(client_module, "monotonic", lambda: next(ticks))
    caplog.set_level(logging.DEBUG, logger=client_module.__name__)

    async def scenario():
        """Exercise HTTP status failures and recovery through the same app route."""
        statuses = iter([503, 503, 409, 200, 200, 503, 200])

        async def respond(request):
            """Return controlled responses carrying synthetic values that must stay private."""
            assert request.headers["Authorization"] == "Bearer synthetic-private-token"
            assert request.query["key"] == "synthetic-private-query"
            status = next(statuses)
            if status != 200:
                return web.Response(status=status, reason="synthetic-private-response")
            headers = {header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()}
            return web.json_response({"ok": True}, headers=headers)

        application = web.Application()
        application.router.add_get("/v1/ha/plan-status", respond)
        async with TestServer(application) as server, ClientSession() as session:
            client = LocalClient(session, str(server.make_url("")), "synthetic-private-token")
            route = "/v1/ha/plan-status?key=synthetic-private-query"
            for status in (503, 503, 409):
                with pytest.raises(ClientResponseError) as failure:
                    await client.request("GET", route)
                assert failure.value.status == status
            assert await client.request("GET", route) == {"ok": True}
            assert await client.request("GET", route) == {"ok": True}
            with pytest.raises(ClientResponseError):
                await client.request("GET", route)
            assert await client.request("GET", route) == {"ok": True}

    asyncio.run(scenario())
    records = [record for record in caplog.records if record.name == client_module.__name__]
    assert [(record.levelno, record.getMessage()) for record in records] == [
        (
            logging.WARNING,
            "App request GET /v1/ha/plan-status failed after 2.000 s (ClientResponseError (HTTP 503), after response headers at 1.000 s, request ID unavailable).",
        ),
        (
            logging.DEBUG,
            "App request GET /v1/ha/plan-status failed after 2.000 s (ClientResponseError (HTTP 503), after response headers at 1.000 s, request ID unavailable).",
        ),
        (
            logging.WARNING,
            "App request GET /v1/ha/plan-status failed after 2.000 s (ClientResponseError (HTTP 409), after response headers at 1.000 s, request ID unavailable).",
        ),
        (logging.INFO, "App request GET /v1/ha/plan-status recovered in 2.000 s."),
        (
            logging.DEBUG,
            "App request GET /v1/ha/plan-status failed after 2.000 s (ClientResponseError (HTTP 503), after response headers at 1.000 s, request ID unavailable).",
        ),
        (logging.DEBUG, "App request GET /v1/ha/plan-status recovered in 2.000 s."),
    ]
    assert "synthetic-private" not in caplog.text


@pytest.mark.parametrize("service_poll", [False, True])
def test_timeout_logs_the_actual_route_and_service_request_id(caplog, monkeypatch, service_poll):
    """Identify the stalled route and match the service poll ID to the wire header."""
    request_ids = []
    method, route = ("GET", "/v1/ha/requests") if service_poll else ("POST", "/v1/observations")
    monkeypatch.setattr(client_module, "HTTP_TIMEOUT_SECONDS", 0.01)

    async def scenario():
        """Hold the app response until the integration's HTTP deadline expires."""
        release = asyncio.Event()

        async def respond(request):
            """Keep the connection open without sending response headers."""
            request_ids.append(request.headers.get("X-OEP-Request-ID"))
            await release.wait()
            return web.json_response({})

        application = web.Application()
        application.router.add_route(method, route, respond)
        async with TestServer(application) as server, ClientSession() as session:
            client = LocalClient(session, str(server.make_url("")), "synthetic-private-token")
            try:
                with pytest.raises(TimeoutError):
                    if service_poll:
                        await client.service_requests()
                    else:
                        await client.observations({"value": "synthetic-private-measurement"})
            finally:
                release.set()

    asyncio.run(scenario())
    assert f"App request {method} {route} failed after " in caplog.text
    (request_id,) = request_ids
    if service_poll:
        assert len(request_id) == 32
    else:
        assert request_id is None
    assert (
        f"(TimeoutError, waiting for response headers, request ID {request_id or 'unavailable'})"
        in caplog.text
    )
    assert "synthetic-private" not in caplog.text


@pytest.mark.parametrize(
    ("status", "headers", "error_type"),
    [
        (401, {}, AuthenticationError),
        (403, {}, AuthenticationError),
        (409, {"X-OEP-Mismatch": "true"}, ReleaseMismatchError),
    ],
)
def test_request_logs_status_for_app_rejections(caplog, status, headers, error_type):
    """Log the HTTP status even when the app rejection has a specific exception type."""

    async def scenario():
        """Return an app rejection and preserve the exception used by recovery handling."""

        async def respond(_request):
            """Return the synthetic status and optional release-mismatch header."""
            return web.Response(status=status, headers=headers)

        application = web.Application()
        application.router.add_get("/v1/ha/plan-status", respond)
        async with TestServer(application) as server, ClientSession() as session:
            client = LocalClient(session, str(server.make_url("")), "synthetic-private-token")
            with pytest.raises(error_type):
                await client.plan_status()

    asyncio.run(scenario())
    assert f"({error_type.__name__} (HTTP {status}), after response headers" in caplog.text
