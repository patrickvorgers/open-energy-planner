"""Verify the HTTPS MCP surface on real HA with the paired TLS transport."""

import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from tests.custom_component.support.chain import running_chain

ORIGIN = "https://home.example.test"
CALLBACK = "http://127.0.0.1:4625/callback"
VERIFIER = "p" * 64
INGRESS = {
    "X-Ingress-Path": "/api/hassio_ingress/test_token",
    "Origin": ORIGIN,
    "X-Remote-User-Id": "e" * 32,
    "X-Remote-User-Groups": "system-admin",
}


async def _discover(public, resource, oauth):
    """Read the exact metadata and challenge the Access page uses to verify this installation."""
    metadata = "/.well-known/oauth-protected-resource" + resource
    async with public.get(resource) as denied:
        assert denied.status == 401
        assert f'resource_metadata="{ORIGIN}{metadata}"' in denied.headers["WWW-Authenticate"]
    async with public.get(metadata) as response:
        assert response.status == 200
        details = await response.json()
    assert details["resource"] == ORIGIN + resource
    assert details["authorization_servers"] == [ORIGIN + oauth]
    assert details["installation_proof"]
    async with public.get("/.well-known/oauth-authorization-server" + oauth) as response:
        assert response.status == 200
        server = await response.json()
    assert server["issuer"] == ORIGIN + oauth
    assert server["code_challenge_methods_supported"] == ["S256"]


async def _start_flow(public, resource, oauth):
    """Discover the app-owned issuer, register and open the real approval handoff."""
    await _discover(public, resource, oauth)
    async with public.post(oauth + "/register", json={"redirect_uris": [CALLBACK]}) as register:
        assert register.status == 201
        client_id = (await register.json())["client_id"]
    args = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": CALLBACK,
        "code_challenge": base64.urlsafe_b64encode(
            hashlib.sha256(VERIFIER.encode()).digest()
        ).decode()[:-1],
        "code_challenge_method": "S256",
        "state": "test-client-state",
    }
    async with public.get(oauth + "/authorize", params=args) as authorization:
        assert authorization.status == 200
        assert "frame-ancestors 'none'" in authorization.headers["Content-Security-Policy"]
        html = await authorization.text()
    assert "Review access in Home Assistant" in html
    assert 'href="/local_open_energy_planner"' in html
    handle = html.split('"open-energy-planner:mcp-consent","', 1)[1].split('"', 1)[0]
    return client_id, handle


async def _approve_and_exchange(public, app_url, oauth, client_id, handle):
    """Approve through the distinct ingress session and exchange with the original verifier."""
    async with (
        ClientSession() as session,
        session.post(
            app_url + "/v1/mcp-oauth/consent",
            headers=INGRESS,
            json={"request": handle, "allow": True},
        ) as response,
    ):
        assert response.status == 200
        callback = urlsplit((await response.json())["redirect"])
    query = parse_qs(callback.query)
    assert query["state"] == ["test-client-state"]
    async with public.post(
        oauth + "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code": query["code"][0],
            "code_verifier": VERIFIER,
        },
    ) as response:
        assert response.status == 200
        return (await response.json())["access_token"]


async def _verify_enabled_export(public, resource, token, app_url, directory):
    """Keep shared chunk bytes intact over the real pinned integration bridge."""
    from open_energy_planner.mcp.oauth_api import SOLVER_SHARING_PATH
    from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status
    from open_energy_planner.runtime.diagnostics.solver_replay import (
        CAPTURE_FILE,
        CAPTURE_NEXT,
        LocalSolveCapture,
    )
    from open_energy_planner.synthetic import capture

    def store_capture():
        """Explicitly create a synthetic file through the normal owner."""
        (directory / CAPTURE_NEXT).touch()
        return LocalSolveCapture(directory).store(
            (capture().problem, SolveOptions(120), 125),
            SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None),
        )

    capture_id = await asyncio.to_thread(store_capture)

    async def call(name, **arguments):
        """Read a tool through HA's real HTTPS view and its authenticated app bridge."""
        payload = {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        async with public.post(
            resource, json=payload, headers={"Authorization": "Bearer " + token}
        ) as response:
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            body = await response.read()
        assert len(body) < 50_000
        return json.loads(body)["result"]["structuredContent"]

    async with (
        ClientSession() as session,
        session.put(
            app_url + SOLVER_SHARING_PATH, json={"enabled": True}, headers=INGRESS
        ) as response,
    ):
        assert response.status == 200 and await response.json() == {"enabled": True}
    manifest = await call("get_solver_capture_export", capture_id=capture_id)
    assert manifest["status"] == "available"
    output = await call(
        "read_solver_capture_chunk", capture_id=capture_id, sha256=manifest["sha256"], index="0"
    )
    assert output["status"] == "chunk"
    raw = await asyncio.to_thread((directory / CAPTURE_FILE).read_bytes)
    assert base64.b64decode(output["base64"], validate=True) == raw[: 12 * 1024]


def test_paired_ha_https_mcp_reuses_app_read_protocol():
    """Reject cleartext and cross-origin credential reuse while serving the trusted HTTPS resource."""
    from homeassistant.components.http import KEY_HASS

    from custom_components.open_energy_planner.mcp_https import (
        OAUTH_PATH,
        RESOURCE_PATH,
        MCPHTTPSView,
    )

    @web.middleware
    async def tls_proxy(request, handler):
        """Model HA's validated transport scheme without trusting arbitrary production headers."""
        secure = request.headers.get("X-Test-Scheme", "https") == "https"
        return await handler(request.clone(scheme="https" if secure else "http"))

    async def scenario():
        """Exercise the actual integration view, paired TLS socket and app REST boundary."""
        async with running_chain(peer_gateway=True, mcp_ingress=True) as (hass, _, app_url, root):
            hass.config.external_url = "https://different-configured-home.example:8123"
            site = web.Application(middlewares=[tls_proxy])
            site[KEY_HASS] = hass
            MCPHTTPSView().register(hass, site, site.router)
            headers = {"Host": urlsplit(ORIGIN).netloc}
            async with TestClient(TestServer(site), headers=headers) as public:
                async with public.get(RESOURCE_PATH, headers={"X-Test-Scheme": "http"}) as response:
                    assert response.status == 404
                client_id, handle = await _start_flow(public, RESOURCE_PATH, OAUTH_PATH)
                token = await _approve_and_exchange(public, app_url, OAUTH_PATH, client_id, handle)
                headers = {"Authorization": "Bearer " + token}
                payload = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
                async with public.post(RESOURCE_PATH, json=payload, headers=headers) as response:
                    assert response.status == 200
                    tools = (await response.json())["result"]["tools"]
                    assert any(tool["name"] == "get_active_plan" for tool in tools)
                    assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
                await _verify_enabled_export(public, RESOURCE_PATH, token, app_url, root / "app")
                async with public.post(
                    RESOURCE_PATH, json=payload, headers={**headers, "Host": "other.example"}
                ) as response:
                    assert response.status == 401
                async with public.post(
                    RESOURCE_PATH,
                    json=payload,
                    headers={**headers, "Origin": "https://other.example"},
                ) as response:
                    assert response.status == 403

    asyncio.run(scenario())


def test_mcp_https_registers_with_real_home_assistant_http():
    """Register production routes on the real HTTP component with trusted forwarding enabled."""
    from aiohttp.test_utils import unused_port
    from homeassistant.auth import auth_manager_from_config
    from homeassistant.setup import async_setup_component

    from custom_components.open_energy_planner.mcp_https import OAUTH_PATH, RESOURCE_PATH, register

    port = unused_port()

    async def start_http(hass, _entry, _url):
        """Install the actual HTTP middleware before HA starts serving requests."""
        hass.auth = await auth_manager_from_config(hass, [], [])
        settings = {
            "server_host": "127.0.0.1",
            "server_port": port,
            "use_x_forwarded_for": True,
            "trusted_proxies": ["127.0.0.1", "192.168.10.250"],
        }
        assert await async_setup_component(hass, "http", {"http": settings})
        register(hass)

    async def scenario():
        """Send a request over the trusted forwarded HTTPS path registered by production wiring."""
        async with (
            running_chain(peer_gateway=True, mcp_ingress=True, before_start=start_http) as (
                _,
                _,
                app_url,
                _,
            ),
            ClientSession(
                headers={
                    "Host": "home.example.test",
                    "X-Forwarded-For": "192.0.2.10",
                    "X-Forwarded-Proto": "https",
                }
            ) as session,
        ):
            base = f"http://127.0.0.1:{port}"
            async with session.get(base + RESOURCE_PATH) as response:
                assert response.status == 401
                assert (
                    ORIGIN + "/.well-known/oauth-protected-resource"
                    in response.headers["WWW-Authenticate"]
                )
            async with session.get(base + OAUTH_PATH + "/token") as response:
                assert response.status == 405
                assert response.headers["Allow"] == "POST"
            await _assert_real_network_policy(session, app_url, base + RESOURCE_PATH)

    asyncio.run(scenario())


async def _assert_real_network_policy(session, app_url, resource):
    """Admit an allowed forwarded client and reject public or proxy-only addresses."""
    async with session.put(
        app_url + "/v1/mcp-oauth/network",
        headers={
            **INGRESS,
            "Host": urlsplit(app_url).netloc,
            "X-Forwarded-For": "",
            "X-Forwarded-Proto": "",
        },
        json={"local_only": True, "networks": ["192.168.10.0/24"]},
    ) as response:
        assert response.status == 200
    async with session.get(resource) as response:
        assert response.status == 403
    async with session.get(resource, headers={"X-Forwarded-For": "192.168.10.21"}) as response:
        assert response.status == 401
    for source in ("192.168.10.250", "192.168.10.21, 192.0.2.10"):
        async with session.get(resource, headers={"X-Forwarded-For": source}) as response:
            assert response.status == 403
