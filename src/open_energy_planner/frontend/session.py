"""Expose bounded public setup metadata and browser-session credentials."""

import hashlib
import hmac
import ipaddress
import logging
import secrets
import string
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import formatdate
from urllib.parse import urlsplit

from aiohttp import web

from open_energy_planner.build_info import BUILD_STATUS, HEADER_FIELDS
from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.home_assistant.names import energy_source_names

SESSION_COOKIE = "oep_session"
BROWSER_SESSION_HEADER = "X-OEP-Browser-Session"
TRUST_REQUEST_HEADER = "X-OEP-Trust-Browser"
SESSION_REVOCATION_BLOCK_ALL = "*"
TRUSTED_SESSION_MAX_AGE_SECONDS = 400 * 24 * 60 * 60
_SESSION_CONTEXT = b"open-energy-planner-browser-session"
_TRUSTED_SESSION_CONTEXT = b"open-energy-planner-browser-session-trusted"


@dataclass(slots=True)
class BrowserSessionChanges:
    """Share login ordering and revocation durability across gateway and runtime."""

    generation: int = 0
    save_revocations: Callable[[], None] | None = None


BROWSER_SESSION_CHANGES = web.AppKey("browser_session_changes", BrowserSessionChanges)


def _timestamp(now=None):
    """Return whole Unix seconds while allowing deterministic tests to supply time."""
    return int(time.time() if now is None else now)


def _constant_time_text_equal(actual, expected):
    """Compare cookie text as bytes so malformed non-ASCII input cannot raise."""
    return hmac.compare_digest(
        actual.encode("utf-8", "replace"), expected.encode("utf-8", "replace")
    )


def session_cookie_value(token):
    """Derive a browser-session cookie from the administration token without exposing it."""
    return hmac.new(token.encode("utf-8"), _SESSION_CONTEXT, hashlib.sha256).hexdigest()


def trusted_session_cookie_value(token, session_id, expires):
    """Derive a signed persistent cookie value with a stable session identity and expiry."""
    expires_seconds = int(expires)
    expires_bytes = str(expires_seconds).encode("ascii")
    signature = hmac.new(
        token.encode("utf-8"),
        _TRUSTED_SESSION_CONTEXT + session_id.encode("ascii") + b"." + expires_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"{session_id}.{expires_seconds}.{signature}"


def _valid_session_id(session_id):
    """Return whether a session identity is a fixed-length hexadecimal identifier."""
    return len(session_id) == 32 and all(character in string.hexdigits for character in session_id)


def _valid_expiry_text(expires_text):
    """Return whether an expiry component is bounded ASCII decimal digits."""
    return expires_text.isascii() and expires_text.isdigit() and len(expires_text) <= 16


def _trusted_signature(token, session_id, expires_text):
    """Compute the persistent-session signature for one identity and expiry."""
    return hmac.new(
        token.encode("utf-8"),
        _TRUSTED_SESSION_CONTEXT + session_id.encode("ascii") + b"." + expires_text.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def _session_revoked(session_id, revoked):
    """Return whether this session or all persistent sessions are revoked."""
    return revoked is not None and (
        SESSION_REVOCATION_BLOCK_ALL in revoked or session_id in revoked
    )


def trusted_session_identity(value, token, now=None, revoked=None, *, allow_expired=False):
    """Return the signed identity and expiry, allowing an expired cookie only for sign-out."""
    if not token or not value:
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return None
    session_id, expires_text, signature = parts
    if not _valid_session_id(session_id) or not _valid_expiry_text(expires_text):
        return None
    if not _constant_time_text_equal(
        signature, _trusted_signature(token, session_id, expires_text)
    ):
        return None
    expires = int(expires_text)
    if (not allow_expired and expires <= _timestamp(now)) or _session_revoked(session_id, revoked):
        return None
    return session_id, expires


def trusted_session_expiry(value, token, now=None, revoked=None):
    """Return the signed expiry when valid, otherwise reject malformed or expired cookies."""
    identity = trusted_session_identity(value, token, now, revoked)
    return identity[1] if identity is not None else None


def has_trusted_session_cookie(request, token, now=None, revoked=None):
    """Report whether the request carries a valid signed persistent browser cookie."""
    return (
        trusted_session_identity(request.cookies.get(SESSION_COOKIE, ""), token, now, revoked)
        is not None
    )


def has_session_cookie(request, token, now=None, revoked=None):
    """Accept only a cookie derived from the current administration token."""
    value = request.cookies.get(SESSION_COOKIE, "")
    if not token or not value:
        return False
    if _constant_time_text_equal(value, session_cookie_value(token)):
        return True
    return trusted_session_identity(value, token, now, revoked) is not None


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
    """Allow persistent browser trust only over HTTPS or a loopback address."""
    return _secure_transport(request) or _loopback_host(_request_host(request))


def _trust_requested(request):
    """Read the per-request browser opt-in without treating it as an authentication credential."""
    return request.headers.get(TRUST_REQUEST_HEADER) == "1"


def browser_session_requested(request):
    """Report an explicit browser token login that may establish a session cookie."""
    return request.headers.get(BROWSER_SESSION_HEADER) == "1"


def _write_session_cookie(response, request, token, *, trusted, session_id=None, now=None):
    """Apply unchanged browser-session attributes and optional persistent trust."""
    secure = _secure_transport(request)
    if trusted:
        expires = _timestamp(now) + TRUSTED_SESSION_MAX_AGE_SECONDS
        response.set_cookie(
            SESSION_COOKIE,
            trusted_session_cookie_value(token, session_id or secrets.token_hex(16), expires),
            max_age=TRUSTED_SESSION_MAX_AGE_SECONDS,
            expires=formatdate(expires, usegmt=True),
            httponly=True,
            samesite="Strict",
            secure=secure,
            path="/",
        )
    else:
        response.set_cookie(
            SESSION_COOKIE,
            session_cookie_value(token),
            httponly=True,
            samesite="Strict",
            secure=secure,
            path="/",
        )


def set_session_cookie(response, request, token, *, revoked, changes):
    """Remember the browser without script access, persistent only when opted in."""
    if response.prepared:
        return
    trusted = (
        _trust_requested(request)
        and trust_allowed(request)
        and SESSION_REVOCATION_BLOCK_ALL not in revoked
    )
    existing = (
        trusted_session_identity(request.cookies.get(SESSION_COOKIE, ""), token, revoked=revoked)
        if trusted
        else None
    )
    if not trusted and _revoke_trusted_cookie(request, token, revoked, changes.save_revocations):
        changes.generation += 1
    _write_session_cookie(
        response,
        request,
        token,
        trusted=trusted,
        session_id=existing[0] if existing is not None else None,
    )


def renew_session_cookie(response, request, token, *, now=None, revoked=None):
    """Extend a valid trusted browser cookie on authenticated use."""
    identity = trusted_session_identity(
        request.cookies.get(SESSION_COOKIE, ""), token, now, revoked
    )
    if response.prepared or identity is None:
        return False
    _write_session_cookie(response, request, token, trusted=True, session_id=identity[0], now=now)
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


def _revoke_trusted_cookie(request, token, revoked, save_revocations):
    """Invalidate the signed identity for the longest outstanding renewal."""
    identity = trusted_session_identity(
        request.cookies.get(SESSION_COOKIE, ""), token, allow_expired=True
    )
    if identity is None:
        return False
    session_id, expiry = identity
    revoked[session_id] = max(
        expiry, _timestamp() + TRUSTED_SESSION_MAX_AGE_SECONDS, revoked.get(session_id, 0)
    )
    if save_revocations is None:
        return True
    try:
        save_revocations()
    except OSError:
        logging.getLogger(__name__).error(
            "Could not persist browser session revocation. Check application storage."
        )
        raise web.HTTPServiceUnavailable(
            text="Browser session revocation could not be saved. Check application storage and retry.",
            headers={"Cache-Control": "no-store"},
        ) from None
    return True


def sign_in_response(request, *, token, revoked, changes, expected_host=None):
    """Establish browser trust only after a same-origin token exchange succeeds."""
    host = expected_host or request.headers.get("X-OEP-Original-Host") or request.host
    if not same_origin_write(request, host):
        raise web.HTTPForbidden(text="Cross-site request rejected.")
    if not _constant_time_text_equal(request.headers.get("Authorization", ""), f"Bearer {token}"):
        raise web.HTTPUnauthorized()
    response = web.Response(status=204, headers={"Cache-Control": "no-store"})
    set_session_cookie(response, request, token, revoked=revoked, changes=changes)
    return response


def sign_out_response(request, *, token, revoked, changes, expected_host=None):
    """Clear the browser cookie after a same-origin POST and return to standalone access."""
    host = expected_host or request.headers.get("X-OEP-Original-Host") or request.host
    if not same_origin_write(request, host):
        raise web.HTTPForbidden(text="Cross-site request rejected.")
    authenticated = has_session_cookie(request, token, revoked=revoked)
    recognized = _revoke_trusted_cookie(request, token, revoked, changes.save_revocations)
    if authenticated or recognized:
        changes.generation += 1
    response = web.HTTPSeeOther(location="/")
    response.headers["Cache-Control"] = "no-store"
    clear_session_cookie(response, request)
    return response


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
        from open_energy_planner.ingress import prefix

        revoked = request.app["session_revocations"]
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
        return sign_in_response(
            request,
            token=token,
            revoked=request.app["session_revocations"],
            changes=request.app[BROWSER_SESSION_CHANGES],
        )

    async def sign_out(request):
        """Clear a standalone browser session through a same-origin POST."""
        return sign_out_response(
            request,
            token=token,
            revoked=request.app["session_revocations"],
            changes=request.app[BROWSER_SESSION_CHANGES],
        )

    app.router.add_get("/setup/session", session)
    app.router.add_post("/setup/sign-in", sign_in)
    app.router.add_post("/setup/sign-out", sign_out)
