"""Verify standalone browser-session trust, renewal and sign-out contracts."""

import asyncio
import hmac
import time
from base64 import urlsafe_b64encode
from types import SimpleNamespace

import pytest
from aiohttp import DummyCookieJar, web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from open_energy_planner.app import create_app
from open_energy_planner.frontend.session import (
    BROWSER_SESSION_CHANGES,
    SESSION_REVOCATION_BLOCK_ALL,
    SESSION_REVOCATIONS,
    _decode_session,
    has_session_cookie,
)

TEST_TOKEN = "browser-session-test-0123456789abcdef"
ROTATED_TOKEN = "rotated-browser-session-token-123456789"
SESSION_COOKIE = "oep_session"
BROWSER_SESSION_HEADER = "X-OEP-Browser-Session"
TRUST_REQUEST_HEADER = "X-OEP-Trust-Browser"
SESSION_ID = "a" * 32


def _cookie_cipher(token):
    """Implement the documented key derivation independently of the session module."""
    key = hmac.digest(token.encode(), b"open-energy-planner-browser-session-fernet", "sha256")
    return Fernet(urlsafe_b64encode(key))


def _trusted_cookie_fixture(token, session_id, expires):
    """Create an independent trusted cookie covering expiry and restart cases."""
    payload = f"{session_id}.{'b' * 32}.{int(expires)}.1".encode()
    return _cookie_cipher(token).encrypt(payload).decode()


def trusted_session_expiry(value, token, now, revoked=None):
    """Test expiry through the same admission check as an HTTP cookie request."""
    request = SimpleNamespace(cookies={SESSION_COOKIE: value})
    if has_session_cookie(request, token, now, revoked):
        return _decode_session(value, token).expires
    return None


MAX_AGE_SECONDS = 34560000


def test_browser_trust_requires_explicit_opt_in_and_safe_transport(tmp_path):
    """Trust stores a persistent encrypted cookie only with an explicit opt-in over HTTPS or loopback."""

    async def scenario():
        """Exercise real session middleware for opt-out, insecure remote HTTP and HTTPS trust."""
        async with TestClient(TestServer(create_app(tmp_path / "default", TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert response.status == 200
            default_cookie = response.cookies[SESSION_COOKIE]
            assert not _decode_session(default_cookie.value, TEST_TOKEN).trusted
            assert TEST_TOKEN not in default_cookie.value
            assert not default_cookie.get("max-age")
            assert not default_cookie.get("expires")

        async with TestClient(
            TestServer(create_app(tmp_path / "remote-http", TEST_TOKEN))
        ) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    TRUST_REQUEST_HEADER: "1",
                    "Sec-Fetch-Mode": "cors",
                    "Host": "oep.example",
                },
            )
            assert response.status == 200
            insecure_cookie = response.cookies[SESSION_COOKIE]
            assert not _decode_session(insecure_cookie.value, TEST_TOKEN).trusted
            assert not insecure_cookie.get("max-age")
            assert not insecure_cookie["secure"]

        async with TestClient(
            TestServer(create_app(tmp_path / "forwarded-https", TEST_TOKEN))
        ) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    TRUST_REQUEST_HEADER: "1",
                    "Sec-Fetch-Mode": "cors",
                    "Host": "oep.example",
                    "X-Forwarded-Proto": "https, http",
                },
            )
            assert response.status == 200
            trusted_cookie = response.cookies[SESSION_COOKIE]
            plaintext = _cookie_cipher(TEST_TOKEN).decrypt(trusted_cookie.value.encode()).decode()
            identity, credential, expiry, mode = plaintext.split(".")
            assert len(credential) == 32 and mode == "1"
            assert len(identity) == 32
            assert int(expiry) > time.time()
            assert identity not in trusted_cookie.value
            assert trusted_cookie["max-age"] == str(MAX_AGE_SECONDS)
            assert trusted_cookie.get("expires")
            assert trusted_cookie["secure"] is True
            assert trusted_cookie["httponly"] is True
            assert trusted_cookie["samesite"] == "Strict"
            assert trusted_cookie["path"] == "/"

        async with TestClient(TestServer(create_app(tmp_path / "loopback", TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    TRUST_REQUEST_HEADER: "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert response.status == 200
            loopback_cookie = response.cookies[SESSION_COOKIE]
            assert _decode_session(loopback_cookie.value, TEST_TOKEN).trusted
            assert loopback_cookie["max-age"] == str(MAX_AGE_SECONDS)
            assert not loopback_cookie["secure"]

        async with TestClient(
            TestServer(create_app(tmp_path / "bearer-only", TEST_TOKEN))
        ) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert response.status == 200
            assert SESSION_COOKIE not in response.cookies

    asyncio.run(scenario())


@pytest.mark.parametrize("choice", [None, "1", "http-confirmed"])
def test_remote_http_trust_requires_warning_opt_in(tmp_path, choice):
    """An authenticated network HTTP login is persistent only with HTTP-specific consent."""

    async def scenario():
        async with TestClient(TestServer(create_app(tmp_path, TEST_TOKEN))) as client:
            headers = {
                "Authorization": f"Bearer {TEST_TOKEN}",
                "Host": "oep.example",
                "Origin": "http://oep.example",
            }
            if choice is not None:
                headers[TRUST_REQUEST_HEADER] = choice
            response = await client.post("/setup/sign-in", headers=headers)
            assert response.status == 204
            cookie = response.cookies[SESSION_COOKIE]
            persistent = choice == "http-confirmed"
            assert bool(cookie["max-age"]) is persistent
            assert _decode_session(cookie.value, TEST_TOKEN).trusted is persistent
            assert cookie["httponly"] is True
            assert cookie["samesite"] == "Strict"
            assert not cookie["secure"]

    asyncio.run(scenario())


def test_trusted_cookie_validates_authenticity_expiry_and_token_rotation(tmp_path):
    """Tampered, expired and rotated-token cookies are rejected without exposing the token."""
    now = 1_800_000_000
    value = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, now + 60)
    assert TEST_TOKEN not in value and SESSION_ID not in value
    payload = _cookie_cipher(TEST_TOKEN).decrypt(value.encode())
    assert payload == f"{SESSION_ID}.{'b' * 32}.{now + 60}.1".encode()
    assert trusted_session_expiry(value, TEST_TOKEN, now) == now + 60
    tampered_cookie = "A" + value[1:]
    assert tampered_cookie != value
    assert trusted_session_expiry(tampered_cookie, TEST_TOKEN, now) is None
    assert trusted_session_expiry(payload.decode(), TEST_TOKEN, now) is None
    assert trusted_session_expiry(value, TEST_TOKEN, now + 60) is None
    assert trusted_session_expiry(value, ROTATED_TOKEN, now) is None
    assert trusted_session_expiry("é" + value[1:], TEST_TOKEN, now) is None
    uppercase_identity = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID.upper(), now + 60)
    assert trusted_session_expiry(uppercase_identity, TEST_TOKEN, now) is None
    assert trusted_session_expiry(value, TEST_TOKEN, now, {SESSION_ID: now + 60}) is None
    assert (
        trusted_session_expiry(value, TEST_TOKEN, now, {SESSION_REVOCATION_BLOCK_ALL: 2**63 - 1})
        is None
    )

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
    session_id = "0" + SESSION_ID[1:]

    async def scenario():
        """Read one protected route with a soon-expiring cookie and inspect its replacement."""
        async with TestClient(TestServer(create_app(tmp_path, TEST_TOKEN))) as client:
            now = int(time.time())
            expiring = _trusted_cookie_fixture(TEST_TOKEN, session_id, now + 30)
            response = await client.get(
                "/v1/notifications",
                headers={"Cookie": f"{SESSION_COOKIE}={expiring}"},
            )
            assert response.status == 200
            renewed = response.cookies[SESSION_COOKIE]
            identity = _decode_session(renewed.value, TEST_TOKEN)
            renewed_expiry = identity.expires
            assert identity.browser_id == session_id
            assert renewed["max-age"] == str(MAX_AGE_SECONDS)
            assert renewed_expiry >= now + MAX_AGE_SECONDS - 5
            assert renewed_expiry > now + 30
            assert trusted_session_expiry(renewed.value, TEST_TOKEN, now) == renewed_expiry

    asyncio.run(scenario())


@pytest.mark.parametrize("trust", [False, True])
def test_sign_out_revokes_trusted_sign_in_response_in_transit(tmp_path, trust):
    """Sign-out with the earlier cookie revokes a replacement already issued by the server."""

    async def scenario():
        application = create_app(tmp_path, TEST_TOKEN)
        issued = asyncio.Event()
        deliver = asyncio.Event()

        @web.middleware
        async def hold_sign_in(request, handler):
            response = await handler(request)
            if request.path == "/setup/sign-in":
                issued.set()
                await deliver.wait()
            return response

        application.middlewares.insert(0, hold_sign_in)
        old_cookie = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, time.time() + 60)
        async with TestClient(TestServer(application), cookie_jar=DummyCookieJar()) as client:
            origin = str(client.make_url("/").origin())
            old_headers = {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={old_cookie}"}
            async with asyncio.TaskGroup() as requests:
                login = requests.create_task(
                    client.post(
                        "/setup/sign-in",
                        headers={
                            **old_headers,
                            "Authorization": f"Bearer {TEST_TOKEN}",
                            TRUST_REQUEST_HEADER: "1" if trust else "0",
                        },
                    )
                )
                try:
                    await asyncio.wait_for(issued.wait(), timeout=5)
                    signed_out = await client.post(
                        "/setup/sign-out", headers=old_headers, allow_redirects=False
                    )
                    assert signed_out.status == 303
                finally:
                    deliver.set()
            late_response = login.result()
            assert late_response.status == 204
            replacement = late_response.cookies[SESSION_COOKIE]
            assert replacement.value != old_cookie
            assert replacement["max-age"] == (str(MAX_AGE_SECONDS) if trust else "")
            for value in (old_cookie, replacement.value):
                cookie_headers = {"Cookie": f"{SESSION_COOKIE}={value}"}
                assert (await client.get("/v1/readiness", headers=cookie_headers)).status == 401
            fresh = await client.post(
                "/setup/sign-in",
                headers={
                    **old_headers,
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    TRUST_REQUEST_HEADER: "1",
                },
            )
            assert fresh.status == 204
            assert (
                _decode_session(fresh.cookies[SESSION_COOKIE].value, TEST_TOKEN).browser_id
                != SESSION_ID
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("second_trust", ["0", "1"])
def test_stale_sign_in_cannot_leave_trusted_successor_active(tmp_path, second_trust):
    """Competing sign-ins using one predecessor cannot leave a trusted cookie active."""

    async def scenario():
        """Submit overlapping scope choices and retry with temporary access."""
        app = create_app(tmp_path, TEST_TOKEN)
        async with TestClient(TestServer(app), cookie_jar=DummyCookieJar()) as client:
            login_headers = {
                "Origin": str(client.make_url("/").origin()),
                "Authorization": f"Bearer {TEST_TOKEN}",
            }
            original = await client.post("/setup/sign-in", headers=login_headers)
            assert original.status == 204
            same_browser = {
                **login_headers,
                "Cookie": f"{SESSION_COOKIE}={original.cookies[SESSION_COOKIE].value}",
            }
            trusted = await client.post(
                "/setup/sign-in", headers={**same_browser, TRUST_REQUEST_HEADER: "1"}
            )
            assert trusted.status == 204
            assert trusted.cookies[SESSION_COOKIE]["max-age"] == str(MAX_AGE_SECONDS)
            trusted_cookie = {"Cookie": f"{SESSION_COOKIE}={trusted.cookies[SESSION_COOKIE].value}"}
            assert (await client.get("/v1/readiness", headers=trusted_cookie)).status == 200

            repeated = await client.post(
                "/setup/sign-in", headers={**same_browser, TRUST_REQUEST_HEADER: second_trust}
            )
            assert repeated.status == 409
            assert SESSION_COOKIE not in repeated.cookies
            assert (await client.get("/v1/readiness", headers=trusted_cookie)).status == 401

            retried = await client.post("/setup/sign-in", headers=same_browser)
            assert retried.status == 204
            temporary = retried.cookies[SESSION_COOKIE]
            assert not temporary["max-age"]
            temporary_cookie = {"Cookie": f"{SESSION_COOKIE}={temporary.value}"}
            assert (await client.get("/v1/readiness", headers=temporary_cookie)).status == 200
            assert (await client.get("/v1/readiness", headers=trusted_cookie)).status == 401

    asyncio.run(scenario())


@pytest.mark.parametrize("trusted_peer", [False, True])
def test_ingress_does_not_issue_persistent_browser_cookie(tmp_path, trusted_peer):
    """Only trusted Supervisor ingress suppresses the standalone persistence choice."""

    async def scenario():
        """Submit the same sign-in against valid and untrusted ingress metadata."""
        peer = "127.0.0.1" if trusted_peer else "192.0.2.1"
        app = create_app(tmp_path, TEST_TOKEN, ingress_peer=peer)
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/setup/sign-in",
                headers={
                    "Origin": str(client.make_url("/").origin()),
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    "X-Ingress-Path": "/api/hassio_ingress/test",
                    TRUST_REQUEST_HEADER: "http-confirmed",
                },
            )
            assert response.status == 204
            cookie = response.cookies[SESSION_COOKIE]
            assert bool(cookie["max-age"]) is not trusted_peer

    asyncio.run(scenario())


def test_overlapping_legacy_sign_in_retires_trusted_successor(tmp_path):
    """Reject the stale exchange and retire the trusted successor for that browser only."""

    async def scenario():
        """Hold the legacy handler between authentication and cookie issuance."""
        app = create_app(tmp_path, TEST_TOKEN)
        waiting = asyncio.Event()
        resume = asyncio.Event()

        @web.middleware
        async def hold_legacy(request, handler):
            """Pause behind the authentication middleware only for the legacy exchange."""
            if request.headers.get(BROWSER_SESSION_HEADER) == "1":
                waiting.set()
                await resume.wait()
            return await handler(request)

        app.middlewares.append(hold_legacy)
        async with TestClient(TestServer(app), cookie_jar=DummyCookieJar()) as client:
            headers = {"Authorization": f"Bearer {TEST_TOKEN}", "Origin": "http://oep.example"}

            async def sign_in(extra=None):
                """Use network HTTP with a synthetic browser credential."""
                result = await client.post(
                    "/setup/sign-in", headers={**headers, "Host": "oep.example", **(extra or {})}
                )
                assert result.status == 204
                return result.cookies[SESSION_COOKIE]

            original = await sign_in()
            other = await sign_in({TRUST_REQUEST_HEADER: "http-confirmed"})
            predecessor = {"Cookie": f"{SESSION_COOKIE}={original.value}"}
            async with asyncio.TaskGroup() as requests:
                legacy = requests.create_task(
                    client.get(
                        "/v1/notifications",
                        headers={
                            **headers,
                            **predecessor,
                            "Host": "oep.example",
                            BROWSER_SESSION_HEADER: "1",
                        },
                    )
                )
                try:
                    await asyncio.wait_for(waiting.wait(), timeout=5)
                    successor = await sign_in(
                        {**predecessor, TRUST_REQUEST_HEADER: "http-confirmed"}
                    )
                    assert successor["max-age"] == str(MAX_AGE_SECONDS)
                finally:
                    resume.set()

            assert legacy.result().status == 409
            assert SESSION_COOKIE not in legacy.result().cookies
            for cookie, status in ((successor, 401), (other, 200)):
                result = await client.get(
                    "/v1/readiness", headers={"Cookie": f"{SESSION_COOKIE}={cookie.value}"}
                )
                assert result.status == status

    asyncio.run(scenario())


def test_unchecked_trust_login_replaces_existing_trusted_cookie(tmp_path):
    """An explicit unchecked login returns the browser to a session-only cookie."""

    async def scenario():
        """Submit trusted then unchecked token-form requests over the same browser."""
        async with TestClient(TestServer(create_app(tmp_path, TEST_TOKEN))) as client:
            trusted = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    TRUST_REQUEST_HEADER: "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert trusted.status == 200
            assert _decode_session(trusted.cookies[SESSION_COOKIE].value, TEST_TOKEN).trusted

            untrusted = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert untrusted.status == 200
            cookie = untrusted.cookies[SESSION_COOKIE]
            assert not _decode_session(cookie.value, TEST_TOKEN).trusted
            assert not cookie.get("max-age")
            assert not cookie.get("expires")

    asyncio.run(scenario())


@pytest.mark.parametrize("trust", [False, True])
def test_browser_cookie_protects_writes_and_same_origin_sign_out(tmp_path, trust):
    """Cookie auth keeps same-origin writes, rejects MCP, and clears only after same-origin logout."""

    async def scenario():
        """Login, attempt unsafe writes and MCP, then sign out through a protected POST."""
        async with TestClient(TestServer(create_app(tmp_path, TEST_TOKEN))) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    "Authorization": f"Bearer {TEST_TOKEN}",
                    BROWSER_SESSION_HEADER: "1",
                    TRUST_REQUEST_HEADER: "1" if trust else "0",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert response.status == 200
            cookie_value = response.cookies[SESSION_COOKIE].value
            session_id = _decode_session(cookie_value, TEST_TOKEN).browser_id
            assert len(session_id) == 32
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
            assert signed_out.headers["Location"] == "/"
            assert signed_out.cookies[SESSION_COOKIE].value == ""
            assert signed_out.cookies[SESSION_COOKIE]["max-age"] == "0"
            for revoked_value in (
                cookie_value,
                _trusted_cookie_fixture(TEST_TOKEN, session_id, int(time.time()) + MAX_AGE_SECONDS),
            ):
                assert (
                    await client.get(
                        "/v1/notifications",
                        headers={"Cookie": f"{SESSION_COOKIE}={revoked_value}"},
                    )
                ).status == 401
                session = await client.get(
                    "/setup/session",
                    headers={"Cookie": f"{SESSION_COOKIE}={revoked_value}"},
                )
                assert (await session.json())["authenticated"] is False
            assert (await (await client.get("/setup/session")).json())["authenticated"] is False
            assert (await client.get("/v1/notifications")).status == 401

    asyncio.run(scenario())


def test_sign_out_revokes_identity_from_expired_signed_cookie(tmp_path):
    """A delayed sign-out carrying an expired signed cookie still revokes its session identity."""
    now = int(time.time())
    expired = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, now - 1)

    async def scenario():
        """Sign out with the expired cookie and reject a freshly signed value for the same session."""
        app = create_app(tmp_path, TEST_TOKEN)
        async with TestClient(TestServer(app)) as client:
            origin = str(client.make_url("/")).rstrip("/")
            signed_out = await client.post(
                "/setup/sign-out",
                headers={"Origin": origin, "Cookie": f"{SESSION_COOKIE}={expired}"},
                allow_redirects=False,
            )
            assert signed_out.status == 303
            assert app[SESSION_REVOCATIONS][SESSION_ID] >= now + MAX_AGE_SECONDS - 5
            renewed = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, now + MAX_AGE_SECONDS)
            session = await client.get(
                "/setup/session", headers={"Cookie": f"{SESSION_COOKIE}={renewed}"}
            )
            assert (await session.json())["authenticated"] is False
            assert (
                await client.get(
                    "/v1/notifications", headers={"Cookie": f"{SESSION_COOKIE}={renewed}"}
                )
            ).status == 401

    asyncio.run(scenario())


def test_sign_out_revocation_covers_latest_renewal_window(tmp_path):
    """Sign-out retains its session identity through the latest possible renewal expiry."""
    now = int(time.time())
    short = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, now + 30)

    async def scenario():
        """Sign out a short-lived trusted cookie and verify the retained invalidation window."""
        app = create_app(tmp_path, TEST_TOKEN)
        async with TestClient(TestServer(app)) as client:
            origin = str(client.make_url("/")).rstrip("/")
            signed_out = await client.post(
                "/setup/sign-out",
                headers={"Origin": origin, "Cookie": f"{SESSION_COOKIE}={short}"},
                allow_redirects=False,
            )
            assert signed_out.status == 303
        retained = app[SESSION_REVOCATIONS][SESSION_ID]
        assert retained >= now + MAX_AGE_SECONDS - 5
        later = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, now + MAX_AGE_SECONDS)
        assert trusted_session_expiry(later, TEST_TOKEN, now + 31, app[SESSION_REVOCATIONS]) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("operation", "pending_login"),
    [
        ("sign-out", True),
        ("expired-sign-out", True),
        ("retry-sign-out", True),
        ("uncheck-trust", False),
        ("uncheck-trust", True),
        ("anonymous-sign-out", True),
    ],
)
def test_pending_browser_request_cannot_restore_trust(tmp_path, operation, pending_login):
    """Clear or downgrade trust while a real authenticated response is pending."""

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(_request):
            started.set()
            await release.wait()
            return web.json_response({"ready": True})

        app = create_app(tmp_path, TEST_TOKEN)
        app.router.add_get("/v1/test-pending-session", hold)
        expiry = time.time() + (-60 if operation == "expired-sign-out" else 60)
        value = _trusted_cookie_fixture(TEST_TOKEN, SESSION_ID, expiry)
        headers = {"Cookie": f"{SESSION_COOKIE}={value}"}
        login_headers = {
            "Authorization": f"Bearer {TEST_TOKEN}",
            BROWSER_SESSION_HEADER: "1",
        }
        wants_trust = {**login_headers, TRUST_REQUEST_HEADER: "1"}
        pending_headers = {**headers, **wants_trust} if pending_login else headers

        async with TestClient(TestServer(app), cookie_jar=DummyCookieJar()) as client:
            pending = asyncio.create_task(
                client.get("/v1/test-pending-session", headers=pending_headers)
            )
            try:
                await asyncio.wait_for(started.wait(), 5)
                if operation.endswith("sign-out"):
                    sign_out_headers = {"Origin": str(client.make_url("/").origin())}
                    if operation != "anonymous-sign-out":
                        sign_out_headers.update(headers)
                    if operation == "retry-sign-out":
                        changes = app[BROWSER_SESSION_CHANGES]

                        def fail_persistence(_snapshot):
                            raise OSError("Synthetic failure")

                        changes.save_revocations = fail_persistence
                        failed = await client.post(
                            "/setup/sign-out", headers=sign_out_headers, allow_redirects=False
                        )
                        assert failed.status == 503
                        changes.save_revocations = None
                    response = await client.post(
                        "/setup/sign-out", headers=sign_out_headers, allow_redirects=False
                    )
                    assert response.status == 303
                else:
                    response = await client.get(
                        "/v1/readiness", headers={**headers, **login_headers}
                    )
                    assert response.status == 200
                    assert not response.cookies[SESSION_COOKIE]["max-age"]
            finally:
                release.set()
            late = await pending
            if operation == "anonymous-sign-out":
                assert late.status == 200
                assert late.cookies[SESSION_COOKIE]["max-age"] == str(MAX_AGE_SECONDS)
                return
            assert late.status == (409 if pending_login else 200)
            assert SESSION_COOKIE not in late.cookies

            stale = await client.get("/v1/readiness", headers=headers)
            assert stale.status == 401
            fresh = await client.get("/v1/readiness", headers=wants_trust)
            assert fresh.status == 200
            assert fresh.cookies[SESSION_COOKIE]["max-age"] == str(MAX_AGE_SECONDS)
            assert _decode_session(fresh.cookies[SESSION_COOKIE].value, TEST_TOKEN).trusted

    asyncio.run(scenario())
