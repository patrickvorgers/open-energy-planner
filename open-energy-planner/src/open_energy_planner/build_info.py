"""Read immutable packaged identity once, independent of runtime Git or environment variables."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from aiohttp import web

BUILD_INFO = json.loads(Path(__file__).with_name("build-info.json").read_text(encoding="utf-8"))
RELEASE = BUILD_INFO["version"]
INTEGRATION_CONTACT_MAX_AGE_SECONDS = 30
HEADER_FIELDS = {"version": "X-OEP-Release", "build": "X-OEP-Build"}
BUILD_STATUS = web.AppKey("build_status", object)
_LOGGER = logging.getLogger(__name__)


def _response_headers():
    """Expose the build actually loaded by this app in each API reply."""
    return {header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()}


def _matches_build(integration):
    """Match the observed release and build to the currently loaded identity."""
    return all(integration[field] == BUILD_INFO[field] for field in HEADER_FIELDS)


def _identified_request(request):
    """Recognize requests sent by an identified integration or its command view."""
    return "X-OEP-Release" in request.headers or request.headers.get("X-OEP-View") == "commands"


class _BuildContact:
    """Track only in-memory identity, contact and mismatch recovery for this app."""

    def __init__(self):
        """Begin without any integration evidence."""
        self.integration = None
        self.last_seen = None
        self.last_contact = None
        self.last_mismatch = None

    def observe(self, headers):
        """Record authenticated peer contact, returning whether the loaded identities match."""
        self.integration = {
            field: headers.get(header) or None for field, header in HEADER_FIELDS.items()
        }
        self.last_seen = datetime.now(UTC)
        self.last_contact = monotonic()
        if not _matches_build(self.integration):
            self._record_mismatch()
            return False
        if self.last_mismatch is not None:
            _LOGGER.info("Integration data accepted again. App and integration builds match")
            self.last_mismatch = None
        return True

    def _record_mismatch(self):
        """Report each newly observed incompatible identity once."""
        identity = tuple(self.integration[field] for field in HEADER_FIELDS)
        if identity != self.last_mismatch:
            _LOGGER.info(
                "Integration data blocked: release_mismatch. Install the app and integration "
                "from the same installation bundle."
            )
            self.last_mismatch = identity

    def status(self):
        """Retain a blocking mismatch until matching contact, even after its status expires."""
        recent = (
            self.last_contact is not None
            and monotonic() - self.last_contact <= INTEGRATION_CONTACT_MAX_AGE_SECONDS
        )
        return {
            "app": BUILD_INFO,
            "integration": self.integration,
            "integration_last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "blocking_mismatch": self.last_mismatch is not None,
            "status": "unavailable"
            if not recent
            else "matched"
            if _matches_build(self.integration)
            else "mismatch",
        }


def register(app):
    """Check identified integration requests after authentication and expose loaded identities."""
    contact = _BuildContact()

    @web.middleware
    async def identity(request, handler):
        """Reject a different peer build before it can reach the API handler."""
        api = request.path.startswith("/v1/")
        if api and _identified_request(request) and not contact.observe(request.headers):
            return web.json_response(
                {"error": "release_mismatch", "app": BUILD_INFO},
                status=409,
                headers={**_response_headers(), "X-OEP-Mismatch": "true"},
            )
        response = await handler(request)
        if api:
            response.headers.update(_response_headers())
        return response

    async def version(request):
        """Return authenticated process provenance for post-deployment verification."""
        return web.json_response(contact.status(), headers={"Cache-Control": "no-store"})

    app[BUILD_STATUS] = contact.status
    app.middlewares.append(identity)
    app.router.add_get("/v1/version", version)
