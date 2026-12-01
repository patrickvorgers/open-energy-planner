"""Manage a single revocable MCP credential independently of Home Assistant pairing."""

import hashlib
import hmac
import json
import re
import secrets
from pathlib import Path

from aiohttp import web
from yarl import URL

from .ingress import prefix
from .storage.adapters.lifecycle.files import atomic_json

MCP_PATH = "/mcp"
SETTINGS_PATH = "/v1/mcp-access"
NO_STORE = {"Cache-Control": "no-store"}
_TOKEN_BYTES = 32
_TOKEN_LENGTH = 43
_DIGEST = re.compile(r"[a-f0-9]{64}")


class MCPAccess:
    """Persist only a verifier in the application's private technical data directory."""

    def __init__(self, directory):
        """Use a separate credential file so archive transfers cannot export access."""
        self.path = Path(directory) / "mcp-access"

    def digest(self):
        """Fail closed for a missing, unreadable or malformed credential file."""
        try:
            value = json.loads(self.path.read_text(encoding="ascii"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, str) and _DIGEST.fullmatch(value) else None

    def authorize(self, headers):
        """Accept only the dedicated high-entropy Bearer credential."""
        values = headers.getall("Authorization", [])
        if len(values) != 1 or not values[0].startswith("Bearer "):
            return False
        token = values[0][len("Bearer ") :]
        if len(token) != _TOKEN_LENGTH or not token.isascii():
            return False
        digest = self.digest()
        return digest is not None and hmac.compare_digest(
            digest, hashlib.sha256(token.encode("ascii")).hexdigest()
        )

    def replace(self):
        """Rotate immediately and deliver the new credential only in this response."""
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        atomic_json(self.path, hashlib.sha256(token.encode("ascii")).hexdigest(), mode=0o600)
        return token

    def revoke(self):
        """Atomically disable access even when no credential has been issued."""
        atomic_json(self.path, None, mode=0o600)


def register_settings(app, access, installation_id, configured_url):
    """Expose credential management through the existing authenticated installation routes."""

    url = _client_url(configured_url)

    def settings(request):
        """Use an explicit client-facing URL when Supervisor provides an ingress-only UI."""
        return {
            "installation_id": installation_id,
            "enabled": access.digest() is not None,
            "url": url or (MCP_PATH if prefix(request) is None else None),
        }

    async def get(request):
        """Read installation identity and access state without returning a secret."""
        return web.json_response(settings(request), headers=NO_STORE)

    async def update(request):
        """Apply one authenticated credential change and return replacements once."""
        try:
            if request.method == "POST":
                if request.content_type != "application/json" or await request.json() != {}:
                    raise web.HTTPBadRequest(headers=NO_STORE)
                token = access.replace()
                return web.json_response({**settings(request), "token": token}, headers=NO_STORE)
            access.revoke()
        except ValueError:
            raise web.HTTPBadRequest(headers=NO_STORE) from None
        except OSError:
            raise web.HTTPServiceUnavailable(
                text="MCP access could not be saved. Check app storage and reload this section.",
                headers=NO_STORE,
            ) from None
        return web.json_response(settings(request), headers=NO_STORE)

    app.router.add_get(SETTINGS_PATH, get)
    app.router.add_post(SETTINGS_PATH, update)
    app.router.add_delete(SETTINGS_PATH, update)


def _client_url(value):
    """Expose just an HTTPS endpoint URL without embedded authentication or query parameters."""
    if not value:
        return None
    try:
        url = URL(value)
    except ValueError:
        return None
    if url.scheme != "https" or not url.host or url.user is not None or url.query or url.fragment:
        return None
    return str(url)
