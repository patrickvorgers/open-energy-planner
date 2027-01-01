"""Expose bounded public setup metadata and browser-session credentials."""

import asyncio
import hmac
import ipaddress
import logging
import secrets
import time
from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import formatdate
from urllib.parse import urlsplit

from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken

from open_energy_planner.build_info import BUILD_STATUS, HEADER_FIELDS
from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.home_assistant.names import energy_source_names
from open_energy_planner.ingress import prefix
from open_energy_planner.storage.writes import complete_write

SESSION_COOKIE = "oep_session"
BROWSER_SESSION_HEADER = "X-OEP-Browser-Session"
TRUST_REQUEST_HEADER = "X-OEP-Trust-Browser"
SESSION_REVOCATION_BLOCK_ALL = "*"
BROWSER_SESSION_MAX_AGE_SECONDS = 400 * 24 * 60 * 60
_SESSION_CONTEXT = b"open-energy-planner-browser-session-fernet"


@dataclass(slots=True)
class BrowserSessionChanges:
    """Share login ordering and revocation durability across gateway and runtime."""

    generation: int = 0
    save_revocations: Callable[[dict[str, int]], None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


BROWSER_SESSION_CHANGES = web.AppKey("browser_session_changes", BrowserSessionChanges)
SESSION_REVOCATIONS = web.AppKey("session_revocations", dict[str, int])


def _timestamp(now=None):
    """Return whole Unix seconds while allowing deterministic tests to supply time."""
    return int(time.time() if now is None else now)


def _constant_time_text_equal(actual, expected):
    """Compare cookie text as bytes so malformed non-ASCII input cannot raise."""
    return hmac.compare_digest(
        actual.encode("utf-8", "replace"), expected.encode("utf-8", "replace")
    )


@dataclass(frozen=True, slots=True)
class BrowserSession:
    """An authenticated cookie's revocation identity, credential, and expiry."""

    browser_id: str
    credential_id: str
    expires: int
    trusted: bool


def _valid_session_id(session_id):
    """Accept only the canonical lowercase hexadecimal form issued by the server."""
    return len(session_id) == 32 and all(
        character in "0123456789abcdef" for character in session_id
    )


def _valid_expiry_text(expires_text):
    """Return whether an expiry component is bounded ASCII decimal digits."""
    return expires_text.isascii() and expires_text.isdigit() and len(expires_text) <= 16


def _session_cookie_cipher(token):
    """Derive a dedicated cookie encryption key from the installation token."""
    key = hmac.digest(token.encode("utf-8"), _SESSION_CONTEXT, "sha256")
    return Fernet(urlsafe_b64encode(key))


def _decode_session(value, token):
    """Authenticate and decode the two server-generated identities and their scope."""
    if not token or not value:
        return None
    try:
        payload = _session_cookie_cipher(token).decrypt(value.encode("ascii"))
        browser_id, credential_id, expiry, mode = payload.decode("ascii").split(".")
    except (InvalidToken, ValueError):
        return None
    if not _valid_session_id(browser_id) or not _valid_session_id(credential_id):
        return None
    if not _valid_expiry_text(expiry) or mode not in {"0", "1"}:
        return None
    return BrowserSession(
        f"{int(browser_id, 16):032x}", f"{int(credential_id, 16):032x}", int(expiry), mode == "1"
    )


def _active_session(request, token, now, revoked):
    """Apply expiry and both revocation checks to a decoded cookie."""
    session = _decode_session(request.cookies.get(SESSION_COOKIE, ""), token)
    if session is None or session.expires <= _timestamp(now):
        return None
    if revoked and {
        SESSION_REVOCATION_BLOCK_ALL,
        session.browser_id,
        session.credential_id,
    }.intersection(revoked):
        return None
    return session


def has_session_cookie(request, token, now=None, revoked=None):
    """Accept an authenticated, unexpired browser cookie with no revocation."""
    return _active_session(request, token, now, revoked) is not None


def same_origin_write(request, expected_host):
    """Reject unsafe cookie-authenticated requests that another site initiated."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    return urlsplit(request.headers.get("Origin", "")).netloc == expected_host


def _forwarded_https(request):
    """Return whether the first forwarded protocol reports HTTPS."""
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    return forwarded == "https"


def _secure_transport(request):
    """Return whether the browser reached the app over HTTPS or a trusted HTTPS proxy."""
    return bool(request.secure or _forwarded_https(request))


def _loopback_host(host):
    """Return whether a Host value names localhost or a loopback address."""
    hostname = (urlsplit(f"//{host}").hostname or "").lower()
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _request_host(request):
    """Use the maintenance gateway's public host when forwarding from loopback."""
    forwarded_host = request.headers.get("X-OEP-Original-Host")
    if forwarded_host and _loopback_host(request.host):
        return forwarded_host
    return request.host


def trust_allowed(request):
    """Allow the ordinary opt-in over HTTPS or a loopback address."""
    return _secure_transport(request) or _loopback_host(_request_host(request))


def _trust_requested(request):
    """Read the per-request browser opt-in without treating it as an authentication credential."""
    if prefix(request) is not None:
        return False
    choice = request.headers.get(TRUST_REQUEST_HEADER)
    return choice == "http-confirmed" or (choice == "1" and trust_allowed(request))


def browser_session_requested(request):
    """Report an explicit browser token login that may establish a session cookie."""
    return request.headers.get(BROWSER_SESSION_HEADER) == "1"


def _write_session_cookie(response, request, token, session):
    """Write an encrypted credential with browser persistence only when opted in."""
    payload = (
        f"{session.browser_id}.{session.credential_id}.{session.expires}.{int(session.trusted)}"
    ).encode("ascii")
    persistence = {}
    if session.trusted:
        persistence = {
            "max_age": BROWSER_SESSION_MAX_AGE_SECONDS,
            "expires": formatdate(session.expires, usegmt=True),
        }
    response.set_cookie(
        SESSION_COOKIE,
        _session_cookie_cipher(token).encrypt(payload).decode("ascii"),
        httponly=True,
        samesite="Strict",
        secure=_secure_transport(request),
        path="/",
        **persistence,
    )


async def _check_sign_in_order(existing, revoked, changes, generation):
    """Retire a stale credential's successor before rejecting an overlapping exchange."""
    if existing and existing.browser_id not in revoked and existing.credential_id in revoked:
        # A replacement may still be in transit, so invalidate the shared browser identity.
        await _revoke_session(existing.browser_id, existing.expires, revoked, changes, advance=True)
        raise web.HTTPConflict(
            text="The browser session changed while signing in. Sign in again.",
            headers={"Cache-Control": "no-store"},
        )
    if generation is not None and generation != changes.generation:
        raise web.HTTPConflict(
            text="A browser signed out while signing in. Sign in again.",
            headers={"Cache-Control": "no-store"},
        )


async def _sign_in_session(existing, trusted, revoked, changes):
    """Issue a credential for the chosen persistence scope after checking ordering."""
    expiry = _timestamp() + BROWSER_SESSION_MAX_AGE_SECONDS
    if existing is None:
        return BrowserSession(secrets.token_hex(16), secrets.token_hex(16), expiry, trusted)
    if existing.browser_id in revoked:
        await _revoke_session(existing.browser_id, existing.expires, revoked, changes)
        return BrowserSession(secrets.token_hex(16), secrets.token_hex(16), expiry, trusted)
    if existing.trusted == trusted:
        return BrowserSession(existing.browser_id, existing.credential_id, expiry, trusted)
    await _revoke_session(existing.credential_id, existing.expires, revoked, changes, advance=True)
    return BrowserSession(existing.browser_id, secrets.token_hex(16), expiry, trusted)


async def set_session_cookie(response, request, token, *, revoked, changes, generation=None):
    """Issue a revocable browser cookie, persistent only when opted in."""
    async with changes.lock:
        if response.prepared and generation in (None, changes.generation):
            return
        if SESSION_REVOCATION_BLOCK_ALL in revoked:
            raise web.HTTPServiceUnavailable(
                text="Browser session revocations could not be loaded. Check application storage.",
                headers={"Cache-Control": "no-store"},
            )
        existing = _decode_session(request.cookies.get(SESSION_COOKIE, ""), token)
        await _check_sign_in_order(existing, revoked, changes, generation)
        session = await _sign_in_session(existing, _trust_requested(request), revoked, changes)
        _write_session_cookie(response, request, token, session)


def renew_session_cookie(response, request, token, *, now=None, revoked=None):
    """Extend a valid persistent cookie without changing either revocation identity."""
    session = _active_session(request, token, now, revoked)
    if response.prepared or session is None or not session.trusted:
        return False
    renewed = BrowserSession(
        session.browser_id,
        session.credential_id,
        _timestamp(now) + BROWSER_SESSION_MAX_AGE_SECONDS,
        True,
    )
    _write_session_cookie(response, request, token, renewed)
    return True


def clear_session_cookie(response, request):
    """Expire the browser session cookie using the request's security attributes."""
    response.del_cookie(
        SESSION_COOKIE,
        path="/",
        secure=_secure_transport(request),
        httponly=True,
        samesite="Strict",
    )


async def _revoke_session(session_id, expiry, revoked, changes, *, advance=False):
    """Invalidate a browser or its old credential for the longest outstanding expiry."""
    revoked[session_id] = max(
        expiry, _timestamp() + BROWSER_SESSION_MAX_AGE_SECONDS, revoked.get(session_id, 0)
    )
    cancellation = None
    try:
        if changes.save_revocations is not None:
            now = _timestamp()
            for identity, expires in tuple(revoked.items()):
                if expires <= now:
                    del revoked[identity]
            cancellation = await complete_write(changes.save_revocations, revoked.copy())
    except OSError:
        logging.getLogger(__name__).error(
            "Could not persist browser session revocation. Check application storage."
        )
        raise web.HTTPServiceUnavailable(
            text="Browser session revocation could not be saved. Check application storage and retry.",
            headers={"Cache-Control": "no-store"},
        ) from None

    if advance:
        changes.generation += 1
    if cancellation:
        raise cancellation


async def sign_in_response(request, *, token, revoked, changes, expected_host=None):
    """Establish browser trust only after a same-origin token exchange succeeds."""
    host = expected_host or request.headers.get("X-OEP-Original-Host") or request.host
    if not same_origin_write(request, host):
        raise web.HTTPForbidden(text="Cross-site request rejected.")
    if not _constant_time_text_equal(request.headers.get("Authorization", ""), f"Bearer {token}"):
        raise web.HTTPUnauthorized()
    response = web.Response(status=204, headers={"Cache-Control": "no-store"})
    await set_session_cookie(response, request, token, revoked=revoked, changes=changes)
    return response


async def redirect_after_sign_out(request, *, token, revoked, changes, expected_host=None):
    """Revoke the browser session and raise the redirect with the cleared cookie."""
    host = expected_host or request.headers.get("X-OEP-Original-Host") or request.host
    if not same_origin_write(request, host):
        raise web.HTTPForbidden(text="Cross-site request rejected.")
    session = _decode_session(request.cookies.get(SESSION_COOKIE, ""), token)
    if session is not None:
        async with changes.lock:
            await _revoke_session(
                session.browser_id, session.expires, revoked, changes, advance=True
            )
    response = web.HTTPSeeOther(location="/")
    response.headers["Cache-Control"] = "no-store"
    clear_session_cookie(response, request)
    raise response


def register(app, catalogue, token):
    """Register public session metadata and standalone browser sign-out."""

    async def session(request):
        """Return unauthenticated GET setup metadata without returning a token.

        Report trusted ingress, a valid standalone browser session and the HA
        installation timezone, or None before discovery. Browser headers cannot
        establish ingress trust. A valid trusted browser cookie is renewed here
        as authenticated use.
        ``build_info`` contains the loaded app identity, last observed integration
        identity, ``integration_last_seen`` timestamp and ``status`` of ``matched``,
        ``mismatch`` or ``unavailable``. Matching requires recent observed contact
        and equal version/build identities, not continuous integration availability.
        App metadata contains only version and build. No credentials or commit
        provenance are included. Persistent blocker flags require authentication.
        """
        revoked = request.app[SESSION_REVOCATIONS]
        build_status = request.app[BUILD_STATUS]()
        build_status = {
            field: build_status[field]
            for field in ("app", "integration", "integration_last_seen", "status")
        }
        build_status["app"] = {field: build_status["app"][field] for field in HEADER_FIELDS}
        response = web.json_response(
            {
                "ingress": prefix(request) is not None,
                "authenticated": has_session_cookie(request, token, revoked=revoked),
                "timezone": (catalogue.value or {}).get("timezone"),
                "source_names_revision": digest(energy_source_names(catalogue.value)),
                "build_info": build_status,
            },
            headers={"Cache-Control": "no-store"},
        )
        renew_session_cookie(response, request, token, revoked=revoked)
        return response

    async def sign_in(request):
        """Exchange a valid standalone token for a protected browser cookie."""
        return await sign_in_response(
            request,
            token=token,
            revoked=request.app[SESSION_REVOCATIONS],
            changes=request.app[BROWSER_SESSION_CHANGES],
        )

    async def sign_out(request):
        """Clear a standalone browser session through a same-origin POST."""
        await redirect_after_sign_out(
            request,
            token=token,
            revoked=request.app[SESSION_REVOCATIONS],
            changes=request.app[BROWSER_SESSION_CHANGES],
        )

    app.router.add_get("/setup/session", session)
    app.router.add_post("/setup/sign-in", sign_in)
    app.router.add_post("/setup/sign-out", sign_out)
