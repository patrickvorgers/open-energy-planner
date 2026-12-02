"""Verify OAuth consent, proof of possession and MCP transport over the actual app routes."""

import asyncio
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS
from open_energy_planner.mcp.oauth import (
    BRIDGE_PATH,
    CONSENT_PATH,
    READ_SCOPE,
    RESOURCE_PATH,
    valid_redirect,
)
from tests.app.planning.test_planning_pipeline import ImmediateSolver

_ADMIN = {"Authorization": "Bearer synthetic-planning-admin-token"}
_BRIDGE = {
    **_ADMIN,
    "X-OEP-View": "commands",
    **{header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()},
}
_INGRESS = {"X-Ingress-Path": "/api/hassio_ingress/test_token"}
_ISSUER = "https://home.example.test"
_REDIRECT = "http://127.0.0.1:4625/callback"
_VERIFIER = "q" * 64
_CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(_VERIFIER.encode()).digest()).decode()[:-1]


async def _bridge(client, operation, *, origin=_ISSUER, **body):
    """Call the app through the same authenticated envelope as Home Assistant."""
    payload = {"operation": operation, "origin": origin, **body}
    async with client.post(BRIDGE_PATH, headers=_BRIDGE, json=payload) as response:
        assert response.status == 200
        return await response.json()


async def _start(client):
    """Register a public client and ask for approval with its exact callback and S256 proof."""
    registration = await _bridge(
        client, "register", args={"redirect_uris": [_REDIRECT], "client_name": "Test client"}
    )
    assert registration["status"] == 201
    registered = registration["body"]["client_id"]
    args = {
        "response_type": "code",
        "client_id": registered,
        "redirect_uri": _REDIRECT,
        "code_challenge": _CHALLENGE,
        "code_challenge_method": "S256",
        "resource": _ISSUER + RESOURCE_PATH,
        "scope": READ_SCOPE,
        "state": "expected-client-state",
    }
    rejected = await _bridge(
        client, "authorize", args={**args, "redirect_uri": "https://other.example"}
    )
    assert rejected["body"] == {"error": "invalid_request"}
    other_host = await _bridge(client, "authorize", origin="https://other.example", args=args)
    assert other_host["body"] == {"error": "invalid_client"}
    authorization = await _bridge(client, "authorize", args=args)
    assert authorization["status"] == 200
    return registered, authorization["body"]["handle"]


async def _decision(client, handle, *, allow):
    """The public or installation-token route cannot approve a browser decision."""
    args = {"request": handle, "allow": allow}
    async with client.post(CONSENT_PATH, headers=_ADMIN, json=args) as response:
        assert response.status == 403
    async with client.get(CONSENT_PATH, headers=_INGRESS, params={"request": handle}) as response:
        assert await response.json() == {"client_name": "Test client", "redirect_uri": _REDIRECT}
    async with client.post(CONSENT_PATH, headers=_INGRESS, json=args) as response:
        assert response.status == 403
    wrong_origin = {**_INGRESS, "Origin": "https://other.example"}
    async with client.post(CONSENT_PATH, headers=wrong_origin, json=args) as response:
        assert response.status == 404
    authenticated = {**_INGRESS, "Origin": _ISSUER}
    async with client.post(CONSENT_PATH, headers=authenticated, json=args) as response:
        assert response.status == 200
        redirect = urlsplit((await response.json())["redirect"])
    assert redirect.hostname == "127.0.0.1"
    values = parse_qs(redirect.query)
    assert values.pop("state") == ["expected-client-state"]
    async with client.post(CONSENT_PATH, headers=authenticated, json=args) as response:
        assert response.status == 404
    return values


async def _exchange_code(client, registered, code):
    """Reject the wrong proof and resource, then consume the correct code exactly once."""
    args = {
        "client_id": registered,
        "grant_type": "authorization_code",
        "redirect_uri": _REDIRECT,
        "resource": _ISSUER + RESOURCE_PATH,
        "code": code,
        "code_verifier": _VERIFIER,
    }
    rejected = await _bridge(client, "token", args={**args, "code_verifier": "z" * 64})
    assert rejected["body"] == {"error": "invalid_grant"}
    rejected = await _bridge(client, "token", args={**args, "resource": _ISSUER + "/other"})
    assert rejected["body"] == {"error": "invalid_target"}
    exchanged = await _bridge(client, "token", args=args)
    assert exchanged["status"] == 200
    assert (await _bridge(client, "token", args=args))["body"] == {"error": "invalid_grant"}
    return exchanged["body"]


async def _tools(client, token):
    """Read the actual MCP tool catalogue via the paired transport."""
    return await _bridge(
        client,
        "rpc",
        method="POST",
        authorization="Bearer " + token,
        protocol="2025-11-25",
        message={"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
    )


async def _discovery(client):
    """Identify the local app reached through the HTTPS resource and advertise OAuth."""
    async with client.get("/v1/mcp-access", headers=_INGRESS) as response:
        assert response.status == 200
        proof = (await response.json())["https_proof"]
    metadata = await _bridge(client, "resource")
    assert metadata["body"]["resource"] == _ISSUER + RESOURCE_PATH
    assert metadata["body"]["installation_proof"] == proof
    server = await _bridge(client, "server")
    assert server["body"]["code_challenge_methods_supported"] == ["S256"]
    rejected = await _tools(client, "unrecognized")
    assert rejected["status"] == 401
    assert "/.well-known/oauth-protected-resource" + RESOURCE_PATH in rejected["challenge"]


def test_oauth_grants_read_only_refreshes_and_revokes(tmp_path):
    """Drive discovery, consent, real MCP, restart, rotation and revocation without exchanging HA tokens."""

    def app():
        """Create a fresh runtime around the same installation files."""
        return create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )

    async def scenario():
        """Exercise the current public client grant across a normal app restart."""
        async with TestClient(TestServer(app())) as client:
            await _discovery(client)
            registered, handle = await _start(client)
            code = (await _decision(client, handle, allow=True))["code"][0]
            tokens = await _exchange_code(client, registered, code)
            public = await _tools(client, tokens["access_token"])
            assert "get_active_plan" in {tool["name"] for tool in public["body"]["result"]["tools"]}
            assert all(
                tool["annotations"]["readOnlyHint"] for tool in public["body"]["result"]["tools"]
            )
            async with client.post(
                "/mcp", headers={"Authorization": "Bearer " + tokens["access_token"]}
            ) as response:
                assert response.status == 401
            async with client.post(
                CONSENT_PATH, headers=_INGRESS, json={"request": handle}
            ) as response:
                assert response.status == 400
            assert all(
                value not in (tmp_path / "mcp-oauth.json").read_text()
                for value in (tokens["access_token"], tokens["refresh_token"])
            )
        async with TestClient(TestServer(app())) as client:
            assert (await _tools(client, tokens["access_token"]))["status"] == 200
            refresh = {
                "client_id": registered,
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
            }
            rotated = (await _bridge(client, "token", args=refresh))["body"]
            assert (await _tools(client, tokens["access_token"]))["status"] == 401
            assert (await _bridge(client, "token", args=refresh))["body"] == {
                "error": "invalid_grant"
            }
            assert (await _tools(client, rotated["access_token"]))["status"] == 200
            async with client.delete(CONSENT_PATH, headers=_INGRESS, json={}) as response:
                assert await response.json() == {"has_grants": False}
            assert (await _tools(client, rotated["access_token"]))["status"] == 401

    asyncio.run(scenario())


def test_oauth_denial_never_issues_a_code_and_protected_bridge_requires_pairing(tmp_path):
    """Deny untrusted bridge calls and return authorization denial only to the registered URI."""

    async def scenario():
        """Use an ingress client to deny a valid authorization request."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            async with client.post(BRIDGE_PATH, json={}) as response:
                assert response.status == 401
            async with client.post(BRIDGE_PATH, headers=_INGRESS, json={}) as response:
                assert response.status == 403
            _, handle = await _start(client)
            assert await _decision(client, handle, allow=False) == {"error": ["access_denied"]}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("redirect", "allowed"),
    [
        ("https://client.example/oauth/return?keep=1", True),
        ("http://127.0.0.1:4625/callback", True),
        ("http://[::1]:4625/callback", True),
        ("http://client.example/callback", False),
        ("http://127.0.0.1/callback", False),
        ("https://client.example:abc/callback", False),
        ("https://name@client.example/callback", False),
        ("https://client.example/callback#fragment", False),
        ("https://client.example/callback?%63ode=already-there", False),
        ("https://client.example/\ncallback", False),
    ],
)
def test_oauth_only_accepts_unambiguous_registration_callbacks(redirect, allowed):
    """Allow secure callbacks and literal loopback exceptions without redirect ambiguity."""
    assert valid_redirect(redirect) is allowed
