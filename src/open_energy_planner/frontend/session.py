"""Expose bounded public setup metadata without disclosing credentials."""

import hashlib
import hmac
from urllib.parse import urlsplit

from aiohttp import web

from open_energy_planner.build_info import BUILD_STATUS, HEADER_FIELDS
from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.home_assistant.names import energy_source_names

SESSION_COOKIE = "oep_session"
_SESSION_CONTEXT = b"open-energy-planner-browser-session"


def session_cookie_value(token):
    """Derive a browser-session cookie from the administration token without exposing it."""
    return hmac.new(token.encode("utf-8"), _SESSION_CONTEXT, hashlib.sha256).hexdigest()


def has_session_cookie(request, token):
    """Accept only a cookie derived from the current administration token."""
    value = request.cookies.get(SESSION_COOKIE, "")
    return bool(token) and bool(value) and hmac.compare_digest(value, session_cookie_value(token))


def same_origin_write(request, expected_host):
    """Reject unsafe cookie-authenticated requests that another site initiated."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    return urlsplit(request.headers.get("Origin", "")).netloc == expected_host


def set_session_cookie(response, request, token):
    """Remember the browser for this browser session without script access."""
    if not request.headers.get("Sec-Fetch-Mode"):
        return
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    response.set_cookie(
        SESSION_COOKIE,
        session_cookie_value(token),
        httponly=True,
        samesite="Strict",
        secure=request.secure or forwarded == "https",
        path="/",
    )


def register(app, catalogue, token):
    """Register the public session projection using the app-owned catalogue and identity reader."""

    async def session(request):
        """Return unauthenticated GET setup metadata without returning a token.

        Report trusted ingress, a valid standalone browser session and the HA
        installation timezone, or None before discovery. Browser headers cannot
        establish ingress trust.
        ``build_info`` contains the loaded app identity, last observed integration
        identity, ``integration_last_seen`` timestamp and ``status`` of ``matched``,
        ``mismatch`` or ``unavailable``. Matching requires recent observed contact
        and equal version/build identities, not continuous integration availability.
        App metadata contains only version and build. No credentials or commit
        provenance are included. Persistent blocker flags require authentication.
        """
        from open_energy_planner.ingress import prefix

        build_status = request.app[BUILD_STATUS]()
        build_status = {
            field: build_status[field]
            for field in ("app", "integration", "integration_last_seen", "status")
        }
        build_status["app"] = {field: build_status["app"][field] for field in HEADER_FIELDS}
        return web.json_response(
            {
                "ingress": prefix(request) is not None,
                "authenticated": has_session_cookie(request, token),
                "timezone": (catalogue.value or {}).get("timezone"),
                "source_names_revision": digest(energy_source_names(catalogue.value)),
                "build_info": build_status,
            },
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_get("/setup/session", session)
