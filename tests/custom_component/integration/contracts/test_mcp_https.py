"""Verify the HTTPS MCP surface on real HA with the paired TLS transport."""

import asyncio
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from tests.custom_component.support.chain import running_chain

ORIGIN = "https://home.example.test"
CALLBACK = "http://127.0.0.1:4625/callback"
VERIFIER = "p" * 64
INGRESS = {"X-Ingress-Path": "/api/hassio_ingress/test_token", "Origin": ORIGIN}


async def _start_flow(public, resource, oauth):
    """Discover the app-owned issuer, register and open the real approval handoff."""
    async with public.get(resource) as denied:
        assert denied.status == 401
        assert resource in denied.headers["WWW-Authenticate"]
    async with public.get("/.well-known/oauth-authorization-server" + oauth) as discover:
        assert (await discover.json())["issuer"] == ORIGIN + oauth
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
        async with running_chain(peer_gateway=True, mcp_ingress=True) as (hass, _, app_url, _):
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
