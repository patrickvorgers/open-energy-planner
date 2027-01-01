"""Verify OAuth consent, proof of possession and MCP transport over the actual app routes."""

import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS
from open_energy_planner.mcp import network_access, oauth
from open_energy_planner.mcp.network_settings import NETWORK_PATH
from open_energy_planner.mcp.oauth import (
    BRIDGE_PATH,
    CONSENT_PATH,
    READ_SCOPE,
    RESOURCE_PATH,
    valid_redirect,
)
from open_energy_planner.storage.adapters.lifecycle.files import (
    BootstrapDurabilityError,
    atomic_json,
)
from tests.app.planning.test_planning_pipeline import ImmediateSolver

_ADMIN = {"Authorization": "Bearer synthetic-planning-admin-token"}
_BRIDGE = {
    **_ADMIN,
    "X-OEP-View": "commands",
    **{header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()},
}
_INGRESS = {"X-Ingress-Path": "/api/hassio_ingress/test_token"}
_ADMIN_INGRESS = {
    **_INGRESS,
    "X-Remote-User-Id": "f" * 32,
    "X-Remote-User-Groups": "system-admin",
}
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


def _authorization_args(registered):
    """Build the bound authorization request for an existing public registration."""
    return {
        "response_type": "code",
        "client_id": registered,
        "redirect_uri": _REDIRECT,
        "code_challenge": _CHALLENGE,
        "code_challenge_method": "S256",
        "resource": _ISSUER + RESOURCE_PATH,
        "scope": READ_SCOPE,
        "state": "expected-client-state",
    }


async def _start(client):
    """Register a public client and ask for approval with its exact callback and S256 proof."""
    registration = await _bridge(
        client, "register", args={"redirect_uris": [_REDIRECT], "client_name": "Test client"}
    )
    assert registration["status"] == 201
    registered = registration["body"]["client_id"]
    args = _authorization_args(registered)
    rejected = await _bridge(
        client, "authorize", args={**args, "redirect_uri": "https://other.example"}
    )
    assert rejected["body"] == {"error": "invalid_request"}
    other_host = await _bridge(client, "authorize", origin="https://other.example", args=args)
    assert other_host["body"] == {"error": "invalid_client"}
    bad_scope = await _bridge(client, "authorize", args={**args, "scope": "unknown"})
    assert bad_scope["status"] == 302
    assert parse_qs(urlsplit(bad_scope["body"]["redirect"]).query) == {
        "error": ["invalid_scope"],
        "state": ["expected-client-state"],
    }
    authorization = await _bridge(client, "authorize", args=args)
    assert authorization["status"] == 200
    return registered, authorization["body"]["handle"]


async def _decision(client, handle, *, allow, admin=False):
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
    authenticated = {**(_ADMIN_INGRESS if admin else _INGRESS), "Origin": _ISSUER}
    async with client.post(CONSENT_PATH, headers=authenticated, json=args) as response:
        assert response.status == 200
        redirect = urlsplit((await response.json())["redirect"])
    assert redirect.hostname == "127.0.0.1"
    values = parse_qs(redirect.query)
    assert values.pop("state") == ["expected-client-state"]
    async with client.post(CONSENT_PATH, headers=authenticated, json=args) as response:
        assert response.status == 404
    return values


def _code_args(registered, code):
    """Build the token request for an issued authorization code."""
    return {
        "client_id": registered,
        "grant_type": "authorization_code",
        "redirect_uri": _REDIRECT,
        "resource": _ISSUER + RESOURCE_PATH,
        "code": code,
        "code_verifier": _VERIFIER,
    }


async def _exchange_code(client, registered, code):
    """Reject the wrong proof and resource, then consume the correct code exactly once."""
    args = _code_args(registered, code)
    rejected = await _bridge(client, "token", args={**args, "code_verifier": "z" * 64})
    assert rejected["body"] == {"error": "invalid_grant"}
    rejected = await _bridge(client, "token", args={**args, "resource": _ISSUER + "/other"})
    assert rejected["body"] == {"error": "invalid_target"}
    exchanged = await _bridge(client, "token", args=args)
    assert exchanged["status"] == 200
    assert (await _bridge(client, "token", args=args))["body"] == {"error": "invalid_grant"}
    return exchanged["body"]


async def _tools(client, token, *, source=None):
    """Read the actual MCP tool catalogue via the paired transport."""
    return await _bridge(
        client,
        "rpc",
        method="POST",
        authorization="Bearer " + token,
        source=source,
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


@pytest.mark.parametrize(
    "body", [[], {"operation": "server", "origin": "http://home.example.test"}]
)
def test_oauth_bridge_requires_an_object_with_an_https_origin(tmp_path, body):
    """Reject malformed transport documents while retaining discovery for the paired origin."""

    async def scenario():
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            async with client.post(BRIDGE_PATH, headers=_BRIDGE, json=body) as response:
                assert response.status == 200
                reply = await response.json()
            assert reply == {"status": 400, "body": {"error": "invalid_target"}, "challenge": None}
            discovery = await _bridge(client, "server", origin="https://HOME.EXAMPLE.TEST/")
            assert discovery["body"]["issuer"] == _ISSUER + "/api/open_energy_planner/oauth"

    asyncio.run(scenario())


async def _authorized_clients(client):
    """Expose the current client names only through authenticated ingress."""
    async with client.get(CONSENT_PATH, headers=_ADMIN) as response:
        assert response.status == 403
    async with client.get(CONSENT_PATH, headers=_INGRESS) as response:
        assert response.status == 200
        body = await response.json()
        assert body == {"has_grants": bool(body["clients"]), "clients": body["clients"]}
        return body["clients"]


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
            assert await _authorized_clients(client) == []
            code = (await _decision(client, handle, allow=True))["code"][0]
            tokens = await _exchange_code(client, registered, code)
            original_clients = await _authorized_clients(client)
            assert [row["name"] for row in original_clients] == ["Test client"]
            assert original_clients[0]["authorized_at"].endswith("+00:00")
            public = await _tools(client, tokens["access_token"])
            authorization = "bearER   " + tokens["access_token"]
            for version, expected in (("bad-version", 400), ("2025-11-25", 405)):
                reply = await _bridge(
                    client, "rpc", method="GET", authorization=authorization, protocol=version
                )
                assert reply["status"] == expected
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
            assert await _authorized_clients(client) == original_clients
            storage = tmp_path / "mcp-oauth.json"
            saved = json.loads(storage.read_text(encoding="utf-8"))
            grant = next(iter(saved["grants"].values()))
            legacy = {key: value for key, value in grant.items() if key != "authorization"}
            atomic_json(storage, {**saved, "grants": {"historical": legacy}})
            assert await _authorized_clients(client) == [
                {"client_id": registered, "name": "Test client", "authorized_at": None}
            ]
            atomic_json(storage, {**saved, "grants": {"expired": {**grant, "refresh_until": 0}}})
            assert await _authorized_clients(client) == []
            atomic_json(storage, saved)
            async with client.delete(CONSENT_PATH, headers=_INGRESS, json={}) as response:
                assert await response.json() == {"has_grants": False}
            assert (await _tools(client, rotated["access_token"]))["status"] == 401
            assert await _authorized_clients(client) == []

    asyncio.run(scenario())


async def _outstanding_consent(client, registered):
    """Leave a pending request and an unused code for the same registration."""
    request = await _bridge(client, "authorize", args=_authorization_args(registered))
    approved = await _bridge(client, "authorize", args=_authorization_args(registered))
    assert request["status"] == approved["status"] == 200
    code = (await _decision(client, approved["body"]["handle"], allow=True))["code"][0]
    return request["body"]["handle"], code


async def _disconnect_registration(client, target, other_row, monkeypatch, durability_uncertain):
    """Check the authenticated write and its durability acknowledgement."""
    endpoint = CONSENT_PATH
    async with client.delete(endpoint, headers=_ADMIN, json={"client_id": target}) as response:
        assert response.status == 403
    async with client.delete(
        endpoint, headers=_INGRESS, json={"client_id": "Test client"}
    ) as response:
        assert response.status == 400
    remaining = {"has_grants": True, "clients": [other_row]}
    with monkeypatch.context() as patch:
        expected = remaining
        if durability_uncertain:
            _fail_directory_flush(patch)
            expected = {**remaining, "durability_uncertain": True}
        async with client.delete(
            endpoint, headers=_INGRESS, json={"client_id": target}
        ) as response:
            assert response.status == 200
            assert await response.json() == expected


@pytest.mark.parametrize("durability_uncertain", [False, True])
def test_disconnect_one_registration_preserves_client_with_same_name(
    tmp_path, monkeypatch, durability_uncertain
):
    """Only the selected assistant loses access, including after a retry."""

    async def scenario():
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            target, target_handle = await _start(client)
            other, other_handle = await _start(client)
            target_code = (await _decision(client, target_handle, allow=True))["code"][0]
            other_code = (await _decision(client, other_handle, allow=True))["code"][0]
            target_tokens = await _exchange_code(client, target, target_code)
            other_tokens = await _exchange_code(client, other, other_code)
            pending_target, unused_target = await _outstanding_consent(client, target)
            pending_other, unused_other = await _outstanding_consent(client, other)

            rows = await _authorized_clients(client)
            assert [(row["client_id"], row["name"]) for row in rows] == [
                (target, "Test client"),
                (other, "Test client"),
            ]
            await _disconnect_registration(
                client, target, rows[1], monkeypatch, durability_uncertain
            )

            async with client.get(
                CONSENT_PATH, headers=_INGRESS, params={"request": pending_target}
            ) as response:
                assert response.status == 404
            async with client.post(
                CONSENT_PATH,
                headers={**_INGRESS, "Origin": _ISSUER},
                json={"request": pending_target, "allow": True},
            ) as response:
                assert response.status == 404
            rejected = await _bridge(client, "token", args=_code_args(target, unused_target))
            assert rejected["body"] == {"error": "invalid_grant"}
            assert await _exchange_code(client, other, unused_other)
            assert "code" in await _decision(client, pending_other, allow=True)

            remaining = await _authorized_clients(client)
            assert [row["client_id"] for row in remaining] == [other]
            async with client.delete(
                CONSENT_PATH, headers=_INGRESS, json={"client_id": target}
            ) as response:
                assert response.status == 200
                assert await response.json() == {"has_grants": True, "clients": remaining}

            assert (await _tools(client, target_tokens["access_token"]))["status"] == 401
            assert (await _tools(client, other_tokens["access_token"]))["status"] == 200
            for client_id, tokens, expected in (
                (target, target_tokens, 400),
                (other, other_tokens, 200),
            ):
                reply = await _bridge(
                    client,
                    "token",
                    args={
                        "client_id": client_id,
                        "grant_type": "refresh_token",
                        "refresh_token": tokens["refresh_token"],
                    },
                )
                assert reply["status"] == expected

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


def _state_flow(access, registered=None):
    """Prepare a fresh consent request for a known or newly registered public client."""
    if registered is None:
        registered = access.register_client(_ISSUER, {"redirect_uris": [_REDIRECT]})["client_id"]
    request = {
        "client_id": registered,
        "redirect_uri": _REDIRECT,
        "response_type": "code",
        "code_challenge_method": "S256",
        "code_challenge": _CHALLENGE,
    }
    return registered, access.start(_ISSUER, request)["handle"]


def _state_code(access, registered, handle):
    """Approve one request and package its matching code and proof."""
    callback = access.decide(handle, _ISSUER, True)
    return {
        "client_id": registered,
        "redirect_uri": _REDIRECT,
        "grant_type": "authorization_code",
        "code": parse_qs(urlsplit(callback).query)["code"][0],
        "code_verifier": _VERIFIER,
    }


def _fail_directory_flush(monkeypatch):
    """Make the real new file visible before simulating a failed directory sync."""

    def visible_then_uncertain(target, document, *, mode):
        atomic_json(target, document, mode=mode)
        raise BootstrapDurabilityError("synthetic post-replacement failure")

    monkeypatch.setattr(oauth, "atomic_json", visible_then_uncertain)


def test_oauth_visible_grants_complete_once_and_revocation_clears_transient_work(
    tmp_path, monkeypatch
):
    """Preserve atomic visible-state semantics when the directory sync alone fails."""
    access = oauth.OAuthAccess(tmp_path)
    registered, handle = _state_flow(access)
    code = _state_code(access, registered, handle)

    with monkeypatch.context() as patch:
        _fail_directory_flush(patch)
        tokens = access.token(_ISSUER, code)
        with pytest.raises(oauth.OAuthError, match="invalid_grant"):
            access.token(_ISSUER, code)
        refresh = {
            "client_id": registered,
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
        }
        active = access.token(_ISSUER, refresh)
        with pytest.raises(oauth.OAuthError, match="invalid_grant"):
            access.token(_ISSUER, refresh)
    assert access.authorize(_ISSUER, "Bearer " + active["access_token"])
    assert not access.authorize(_ISSUER, "Bearer " + tokens["access_token"])

    _, approved = _state_flow(access, registered)
    old_code = _state_code(access, registered, approved)
    _, pending = _state_flow(access, registered)
    with monkeypatch.context() as patch:
        _fail_directory_flush(patch)
        with pytest.raises(BootstrapDurabilityError):
            access.revoke()
    assert not access.authorize(_ISSUER, "Bearer " + active["access_token"])
    with pytest.raises(oauth.OAuthError, match="invalid_grant"):
        access.token(_ISSUER, old_code)
    with pytest.raises(oauth.OAuthError, match="invalid_request"):
        access.consent(pending)


def test_oauth_codes_use_elapsed_time_and_approved_client_can_reconnect(tmp_path):
    """Wall-clock changes preserve the code deadline and revocation requires fresh consent."""
    time = {"now": 2000, "elapsed": 0}
    access = oauth.OAuthAccess(tmp_path, clock=lambda: time["now"], elapsed=lambda: time["elapsed"])
    registered, handle = _state_flow(access)
    expired = _state_code(access, registered, handle)
    time["now"] -= 300
    time["elapsed"] += 61
    with pytest.raises(oauth.OAuthError, match="invalid_grant"):
        access.token(_ISSUER, expired)

    _, handle = _state_flow(access, registered)
    tokens = access.token(_ISSUER, _state_code(access, registered, handle))
    time["now"] += 2000
    time["elapsed"] += 2000
    access.revoke()
    _, next_handle = _state_flow(access, registered)
    assert access.consent(next_handle)["redirect_uri"] == _REDIRECT
    assert not access.authorize(_ISSUER, "Bearer " + tokens["access_token"])
    time["now"] += oauth.APPROVED_CLIENT_IDLE_LIFETIME
    time["elapsed"] += oauth.REQUEST_LIFETIME + 1
    with pytest.raises(oauth.OAuthError, match="invalid_client"):
        _state_flow(access, registered)


def test_oauth_errors_return_canonical_codes_without_exception_contents(caplog):
    """Hide unowned validation text in both OAuth output and logs."""
    assert oauth.public_oauth_error(oauth.OAuthError("invalid_scope")) == "invalid_scope"
    private = "private-oauth-test-sentinel"
    assert oauth.public_oauth_error(oauth.OAuthError(private)) == "server_error"
    assert private not in caplog.text


async def _save_local_networks(client, networks, *, status=200):
    """Update the actual ingress-only policy endpoint."""
    policy = {"local_only": True, "networks": networks}
    async with client.put(NETWORK_PATH, headers=_INGRESS, json=policy) as response:
        assert response.status == status
        if status == 200:
            assert await response.json() == policy


def test_local_network_policy_stops_existing_tokens_and_persists(tmp_path):
    """Apply the saved restriction to discovery and to an already authorized client."""

    def app():
        """Reload from the same access settings and OAuth credential files."""
        return create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )

    async def scenario():
        """Switch scope without issuing another token."""
        async with TestClient(TestServer(app())) as client:
            registered, handle = await _start(client)
            code = (await _decision(client, handle, allow=True))["code"][0]
            tokens = await _exchange_code(client, registered, code)
            token = tokens["access_token"]
            assert (await _tools(client, token, source="198.51.100.8"))["status"] == 200
            async with client.put(
                NETWORK_PATH, headers=_ADMIN, json={"local_only": False, "networks": []}
            ) as response:
                assert response.status == 403
            await _save_local_networks(client, ["192.168.10.0/24", "fd12:3456::/64"])
            for invalid in ([], ["0.0.0.0/0"], ["192.168.10.5/24"], ["2001:db8::/32"]):
                await _save_local_networks(client, invalid, status=400)
            await _assert_local_oauth_policy(client, token)
        async with TestClient(TestServer(app())) as client:
            await _assert_local_oauth_policy(client, token)
            corrupt = tmp_path / "mcp-https-network.json"
            corrupt.write_text('{"local_only":true,"networks":[]}', encoding="utf-8")
            assert (await _tools(client, token, source="192.168.10.12"))["status"] == 503
            policy = {"local_only": False, "networks": ["192.168.10.0/24", "fd12:3456::/64"]}
            async with client.put(NETWORK_PATH, headers=_INGRESS, json=policy) as response:
                assert response.status == 200
                assert await response.json() == policy
            assert (await _tools(client, token, source="198.51.100.8"))["status"] == 200

    asyncio.run(scenario())


async def _assert_local_oauth_policy(client, token):
    """Check all public operations and both allowed address families."""
    for remote in (None, "198.51.100.8", "192.168.11.3", "invalid"):
        denied = await _tools(client, token, source=remote)
        assert denied["status"] == 403
        assert denied["body"] == {"error": "local_network_required"}
    for operation in ("resource", "server", "register", "authorize", "token"):
        assert (await _bridge(client, operation, source="198.51.100.8"))["status"] == 403
    for local in ("192.168.10.12", "::ffff:192.168.10.12", "fd12:3456::8"):
        assert (await _tools(client, token, source=local))["status"] == 200


@pytest.mark.parametrize("after_replacement", [False, True])
def test_network_save_reports_the_active_policy_on_storage_failure(
    tmp_path, monkeypatch, after_replacement
):
    """Distinguish a visible replacement from an operation that never replaced the settings."""
    policy = {"local_only": True, "networks": ["192.168.10.0/24"]}

    def unavailable(path, document, **options):
        """Inject either failure boundary without changing production filesystem behavior."""
        if after_replacement:
            atomic_json(path, document, **options)
            raise BootstrapDurabilityError("synthetic post-replacement failure")
        raise OSError("synthetic pre-replacement failure")

    async def scenario():
        """Compare the returned state with real subsequent bridge admission."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            monkeypatch.setattr(network_access, "atomic_json", unavailable)
            async with client.put(NETWORK_PATH, headers=_INGRESS, json=policy) as response:
                if after_replacement:
                    assert response.status == 200
                    assert await response.json() == {**policy, "durability_uncertain": True}
                else:
                    assert response.status == 503
            assert (await _bridge(client, "resource", source="198.51.100.8"))["status"] == (
                403 if after_replacement else 200
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("lookalike", [False, True])
def test_network_save_hides_private_error_values(tmp_path, monkeypatch, caplog, lookalike):
    """Report unknown failure identity without exposing exception arguments or private values."""
    private = "synthetic-private-network-error"
    public = "Enter up to 16 private networks with their prefix lengths."

    def invalid(*_args, **_kwargs):
        """Inject either an unknown error or one resembling an approved literal."""
        raise ValueError(*(public, private) if lookalike else (private,))

    async def scenario():
        """Use the authenticated HTTP route and inspect the response and server log."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            monkeypatch.setattr(network_access, "atomic_json", invalid)
            async with client.put(
                NETWORK_PATH,
                headers=_INGRESS,
                json={"local_only": True, "networks": ["192.168.10.0/24"]},
            ) as response:
                assert response.status == 400
                assert await response.json() == {"error": public}
        assert private not in caplog.text
        assert "Save HTTPS network access failed (ValueError)" in caplog.text
        assert ": invalid" in caplog.text

    asyncio.run(scenario())


def test_mcp_policy_and_oauth_writes_leave_the_loop(tmp_path, monkeypatch):
    """Apply policy, register over the actual bridge and ensure file access runs off-loop."""
    from threading import get_ident

    from open_energy_planner.mcp import network_access, oauth

    loop_thread = get_ident()
    accessed = set()

    def inspect(operation, name):
        """Record storage calls only when the request loop is free to do other work."""

        def run(*args, **kwargs):
            """Keep the original file operation and its error behavior."""
            assert get_ident() != loop_thread
            accessed.add(name)
            return operation(*args, **kwargs)

        return run

    monkeypatch.setattr(
        network_access.NetworkAccess,
        "read",
        inspect(network_access.NetworkAccess.read, "policy read"),
    )
    monkeypatch.setattr(
        network_access, "atomic_json", inspect(network_access.atomic_json, "policy write")
    )
    monkeypatch.setattr(oauth, "atomic_json", inspect(oauth.atomic_json, "OAuth write"))

    async def scenario():
        """Use an ingress administrator and the paired bridge with a synthetic local policy."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            await _start(client)
            await _save_local_networks(client, ["192.168.10.0/24"])
            assert (await _bridge(client, "resource", source="192.168.10.12"))["status"] == 200

    asyncio.run(scenario())
    assert accessed == {"policy read", "policy write", "OAuth write"}
