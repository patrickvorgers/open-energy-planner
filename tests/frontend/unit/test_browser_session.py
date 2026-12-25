"""Verify standalone browser-session trust, renewal and sign-out contracts."""

import asyncio
import hashlib
import hmac
import time

from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.frontend.session import (
    trusted_session_cookie_value,
    trusted_session_expiry,
)

TEST_TOKEN = "browser-session-test-0123456789abcdef"
ROTATED_TOKEN = "rotated-browser-session-token-123456789"
SESSION_COOKIE = "oep_session"
TRUST_REQUEST_COOKIE = "oep_trust_browser"
MAX_AGE_SECONDS = 34560000


def test_browser_trust_requires_explicit_opt_in_and_safe_transport(tmp_path):
    """Trust stores a persistent signed cookie only with an explicit opt-in over HTTPS or loopback."""

    async def scenario():
        """Exercise real session middleware for opt-out, insecure remote HTTP and HTTPS trust."""
        async with TestClient(TestServer(create_app(tmp_path / "default", TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert response.status == 200
            default_cookie = response.cookies[SESSION_COOKIE]
            assert "." not in default_cookie.value
            assert len(default_cookie.value) == 64 and TEST_TOKEN not in default_cookie.value
            assert not default_cookie.get("max-age")
            assert not default_cookie.get("expires")

        async with TestClient(
            TestServer(create_app(tmp_path / "remote-http", TEST_TOKEN))
        ) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "Sec-Fetch-Mode": "cors",
                    "Host": "oep.example",
                    "Cookie": f"{TRUST_REQUEST_COOKIE}=1",
                },
            )
            assert response.status == 200
            insecure_cookie = response.cookies[SESSION_COOKIE]
            assert "." not in insecure_cookie.value
            assert not insecure_cookie.get("max-age")
            assert not insecure_cookie["secure"]

        async with TestClient(
            TestServer(create_app(tmp_path / "forwarded-https", TEST_TOKEN))
        ) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "Sec-Fetch-Mode": "cors",
                    "Host": "oep.example",
                    "X-Forwarded-Proto": "https, http",
                    "Cookie": f"{TRUST_REQUEST_COOKIE}=1",
                },
            )
            assert response.status == 200
            trusted_cookie = response.cookies[SESSION_COOKIE]
            assert trusted_cookie.value.split(".")[0].isdigit()
            assert trusted_cookie["max-age"] == str(MAX_AGE_SECONDS)
            assert trusted_cookie.get("expires")
            assert trusted_cookie["secure"] is True
            assert trusted_cookie["httponly"] is True
            assert trusted_cookie["samesite"] == "Strict"
            assert trusted_cookie["path"] == "/"
            assert response.cookies[TRUST_REQUEST_COOKIE]["max-age"] == "0"

        async with TestClient(TestServer(create_app(tmp_path / "loopback", TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "Sec-Fetch-Mode": "cors",
                    "Cookie": f"{TRUST_REQUEST_COOKIE}=1",
                },
            )
            assert response.status == 200
            loopback_cookie = response.cookies[SESSION_COOKIE]
            assert loopback_cookie.value.split(".")[0].isdigit()
            assert loopback_cookie["max-age"] == str(MAX_AGE_SECONDS)
            assert not loopback_cookie["secure"]

    asyncio.run(scenario())


def test_trusted_cookie_validates_signature_expiry_and_token_rotation(tmp_path):
    """Tampered, expired and rotated-token cookies are rejected without exposing the token."""
    now = 1_800_000_000
    value = trusted_session_cookie_value(TEST_TOKEN, now + 60)
    parts = value.split(".")
    assert len(parts) == 2 and parts[0] == str(now + 60)
    assert TEST_TOKEN not in value
    expected_signature = hmac.new(
        TEST_TOKEN.encode("utf-8"),
        b"open-energy-planner-browser-session-trusted" + str(now + 60).encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    assert parts[1] == expected_signature
    assert trusted_session_expiry(value, TEST_TOKEN, now) == now + 60
    tampered_expiry = ".".join((str(now + 120), parts[1]))
    assert trusted_session_expiry(tampered_expiry, TEST_TOKEN, now) is None
    tampered_signature = ".".join((parts[0], parts[1][:-1] + "0"))
    assert trusted_session_expiry(tampered_signature, TEST_TOKEN, now) is None
    assert trusted_session_expiry(value, TEST_TOKEN, now + 60) is None
    assert trusted_session_expiry(value, ROTATED_TOKEN, now) is None
    assert trusted_session_expiry("é." + parts[1], TEST_TOKEN, now) is None

    async def scenario():
        """Send a cookie signed by the old token to an app configured with the rotated token."""
        async with TestClient(TestServer(create_app(tmp_path, ROTATED_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={"Cookie": f"{SESSION_COOKIE}={value}"},
            )
            assert response.status == 401
            session = await client.get(
                "/setup/session", headers={"Cookie": f"{SESSION_COOKIE}={value}"}
            )
            assert (await session.json())["authenticated"] is False

    asyncio.run(scenario())


def test_trusted_cookie_renews_expiry_on_authenticated_use(tmp_path):
    """A still-valid trusted cookie receives a fresh 400-day expiry when used."""
    now = int(time.time())
    expiring = trusted_session_cookie_value(TEST_TOKEN, now + 30)

    async def scenario():
        """Read one protected route with a soon-expiring cookie and inspect its replacement."""
        async with TestClient(TestServer(create_app(tmp_path, TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={"Cookie": f"{SESSION_COOKIE}={expiring}"},
            )
            assert response.status == 200
            renewed = response.cookies[SESSION_COOKIE]
            assert renewed.value.split(".")[0].isdigit()
            assert renewed["max-age"] == str(MAX_AGE_SECONDS)
            renewed_expiry = int(renewed.value.split(".")[0])
            assert renewed_expiry >= now + MAX_AGE_SECONDS - 5
            assert renewed_expiry > now + 30
            assert trusted_session_expiry(renewed.value, TEST_TOKEN, now) == renewed_expiry

    asyncio.run(scenario())


def test_trusted_browser_cookie_protects_writes_and_same_origin_sign_out(tmp_path):
    """Cookie auth keeps same-origin writes, rejects MCP, and clears only after same-origin logout."""

    async def scenario():
        """Login, attempt unsafe writes and MCP, then sign out through a protected POST."""
        async with TestClient(TestServer(create_app(tmp_path, TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "Sec-Fetch-Mode": "cors",
                    "Cookie": f"{TRUST_REQUEST_COOKIE}=1",
                },
            )
            assert response.status == 200
            assert response.cookies[SESSION_COOKIE].value.split(".")[0].isdigit()
            origin = str(client.make_url("/")).rstrip("/")

            assert (
                await client.post("/setup/future.js", headers={"Origin": "https://evil.example"})
            ).status == 403
            assert (await client.post("/setup/future.js")).status == 403
            assert (await client.post("/setup/future.js", headers={"Origin": origin})).status == 405
            assert (
                await client.post(
                    "/mcp",
                    headers={"Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
            ).status == 401

            refused = await client.post(
                "/setup/sign-out", headers={"Origin": "https://evil.example"}
            )
            assert refused.status == 403
            assert (await client.post("/setup/sign-out")).status == 403
            assert (await client.get("/v1/notifications")).status == 200

            signed_out = await client.post(
                "/setup/sign-out",
                headers={
                    "Origin": origin,
                    "Referer": origin + "/setup?embedded=1",
                },
                allow_redirects=False,
            )
            assert signed_out.status == 303
            assert signed_out.headers["Location"] == "/setup?embedded=1"
            assert signed_out.cookies[SESSION_COOKIE].value == ""
            assert signed_out.cookies[SESSION_COOKIE]["max-age"] == "0"
            assert (await (await client.get("/setup/session")).json())["authenticated"] is False
            assert (await client.get("/v1/notifications")).status == 401

    asyncio.run(scenario())
