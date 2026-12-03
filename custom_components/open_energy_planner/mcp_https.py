"""Route the public HTTPS MCP surface through the existing paired app connection."""

import json
import re
import secrets
from ipaddress import ip_address
from time import monotonic

from aiohttp import ClientError, web
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from multidict import MultiDict

from .const import DOMAIN

RESOURCE_PATH = "/api/open_energy_planner/mcp"
OAUTH_PATH = "/api/open_energy_planner/oauth"
BRIDGE_PATH = "/v1/mcp-oauth/bridge"
RESOURCE_METADATA = "/.well-known/oauth-protected-resource" + RESOURCE_PATH
SERVER_METADATA = "/.well-known/oauth-authorization-server" + OAUTH_PATH
MAX_BODY_BYTES = 16 * 1024
REQUESTS_PER_WINDOW = 20
MAX_TRACKED_SOURCES = 256
MAX_OAUTH_FORM_FIELDS = 20
RATE_WINDOW_SECONDS = 60
RESPONSE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
GET_OPERATIONS = {
    RESOURCE_PATH: "rpc",
    RESOURCE_METADATA: "resource",
    SERVER_METADATA: "server",
    OAUTH_PATH + "/authorize": "authorize",
}
POST_OPERATIONS = {
    RESOURCE_PATH: "rpc",
    OAUTH_PATH + "/register": "register",
    OAUTH_PATH + "/token": "token",
}


def _origin(request):
    """Use the HTTPS origin accepted by Home Assistant's HTTP transport."""
    if not request.secure:
        raise web.HTTPNotFound(headers=RESPONSE_HEADERS)
    try:
        # Home Assistant has already applied its trusted-proxy checks to the scheme.
        return str(request.url.origin())
    except ValueError:
        raise web.HTTPBadRequest(headers=RESPONSE_HEADERS) from None


def _source(request, hass):
    """Use Home Assistant's effective remote IP and never admit a trusted proxy itself."""
    try:
        address = ip_address(request.remote)
    except ValueError:
        return None
    client_address = getattr(address, "ipv4_mapped", None) or address
    proxies = getattr(hass.http, "trusted_proxies", ())
    if any(address in network or client_address in network for network in proxies):
        return None
    return str(client_address)


def _client(hass):
    """Use only the one currently loaded Open Energy Planner installation."""
    entries = hass.config_entries.async_entries(DOMAIN)
    active = [entry for entry in entries if entry.state is ConfigEntryState.LOADED]
    if len(active) != 1:
        raise web.HTTPServiceUnavailable(headers=RESPONSE_HEADERS)
    return active[0].runtime_data.client


def _unique(form):
    """Reject ambiguous OAuth parameters before forwarding fields."""
    if len(form) != len(set(form)):
        raise web.HTTPBadRequest(headers=RESPONSE_HEADERS)
    if not all(isinstance(value, str) for value in form.values()):
        raise web.HTTPBadRequest(headers=RESPONSE_HEADERS)
    return dict(form)


async def _body(request):
    """Read a small OAuth or MCP request even if the transfer uses chunked encoding."""
    body = bytearray()
    async for part in request.content.iter_chunked(MAX_BODY_BYTES):
        body.extend(part)
        if len(body) > MAX_BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=MAX_BODY_BYTES, actual_size=len(body), headers=RESPONSE_HEADERS
            )
    return bytes(body)


async def _args(request, operation):
    """Parse only the allowed media type for an operation."""
    if request.method == "GET":
        return _unique(request.query)
    data = await _body(request)
    try:
        if operation == "token" and request.content_type == "application/x-www-form-urlencoded":
            from urllib.parse import parse_qsl

            return _unique(
                MultiDict(
                    parse_qsl(
                        data.decode(), keep_blank_values=True, max_num_fields=MAX_OAUTH_FORM_FIELDS
                    )
                )
            )
        if operation != "token" and request.content_type == "application/json":
            return json.loads(data)
    except (ValueError, RecursionError):
        raise web.HTTPBadRequest(headers=RESPONSE_HEADERS) from None
    raise web.HTTPUnsupportedMediaType(headers=RESPONSE_HEADERS)


async def _request_payload(request, operation, origin):
    """Keep MCP credentials separate from the paired Home Assistant credential."""
    payload = {"operation": operation, "origin": origin}
    if operation == "rpc":
        if request.headers.get("Origin") not in {None, origin}:
            raise web.HTTPForbidden(headers=RESPONSE_HEADERS)
        auth = request.headers.getall("Authorization", [])
        return {
            **payload,
            "method": request.method,
            "authorization": auth[0] if len(auth) == 1 and len(auth[0]) <= 128 else None,
            "protocol": request.headers.get("MCP-Protocol-Version"),
            "message": await _args(request, operation) if request.method == "POST" else None,
        }
    if operation in {"authorize", "register", "token"}:
        payload["args"] = await _args(request, operation)
    return payload


def _approval_page(handle, panel):
    """Carry one consent handle to the same-origin, authenticated Access page."""
    if not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", handle):
        raise web.HTTPBadGateway(headers=RESPONSE_HEADERS)
    if not isinstance(panel, str) or not re.fullmatch(
        r"/(?:[A-Za-z0-9_-]+|hassio/dashboard)", panel
    ):
        raise web.HTTPBadGateway(headers=RESPONSE_HEADERS)
    nonce = secrets.token_urlsafe(24)
    html = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Open Energy Planner access</title><main>"
        "<h1>Connect to Open Energy Planner</h1>"
        "<p>Sign in to Home Assistant and review the request to read your energy data.</p>"
        f'<p><a id="open-access" href="{panel}">Review access in Home Assistant</a></p>'
        '<p id="access-error" role="status"></p></main>'
        f'<script nonce="{nonce}">'
        'document.getElementById("open-access").addEventListener("click",event=>{'
        f'try{{sessionStorage.setItem("open-energy-planner:mcp-consent","{handle}");}}'
        'catch{event.preventDefault();document.getElementById("access-error").textContent='
        '"Allow site storage in this browser and try again.";}});'
        "</script></html>"
    )
    return web.Response(
        text=html,
        content_type="text/html",
        headers={
            **RESPONSE_HEADERS,
            "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )


def _response(operation, reply):
    """Return only the app-owned result and allowlisted response metadata."""
    status, body = reply["status"], reply["body"]
    if operation == "authorize" and status == 200:
        return _approval_page(body["handle"], body["panel"])
    headers = dict(RESPONSE_HEADERS)
    if operation == "authorize" and status == 302:
        return web.Response(status=302, headers={**headers, "Location": body["redirect"]})
    if reply.get("challenge"):
        headers["WWW-Authenticate"] = reply["challenge"]
    if status == 405:
        headers["Allow"] = "POST"
    if body is None:
        return web.Response(status=status, headers=headers)
    return web.json_response(body, status=status, headers=headers)


class MCPHTTPSView(HomeAssistantView):
    """Publish only OAuth and read-only MCP routes on the Home Assistant HTTPS host."""

    url = RESOURCE_PATH
    extra_urls = sorted((GET_OPERATIONS.keys() | POST_OPERATIONS.keys()) - {url})
    name = "api:open_energy_planner:mcp"
    requires_auth = False

    def __init__(self):
        """Keep public registration and consent-rate accounting local to this HA runtime."""
        self.attempts = {}

    def _limit(self, request):
        """Bound writes and short-lived requests from one connection source."""
        now = monotonic()
        expired = [peer for peer, (until, _) in self.attempts.items() if until <= now]
        for peer in expired:
            del self.attempts[peer]
        source = request.remote
        entry = self.attempts.get(source)
        if entry is None and len(self.attempts) >= MAX_TRACKED_SOURCES:
            raise web.HTTPTooManyRequests(headers=RESPONSE_HEADERS)
        expires, attempts = entry or (now + RATE_WINDOW_SECONDS, 0)
        if attempts >= REQUESTS_PER_WINDOW:
            raise web.HTTPTooManyRequests(
                headers={**RESPONSE_HEADERS, "Retry-After": str(int(expires - now) + 1)}
            )
        self.attempts[source] = expires, attempts + 1

    async def get(self, request):
        """Read discovery metadata or start an authorization request."""
        return await self._exchange(request, GET_OPERATIONS)

    async def post(self, request):
        """Accept only native MCP reads, registration and token exchange."""
        return await self._exchange(request, POST_OPERATIONS)

    async def _exchange(self, request, operations):
        """Forward a verified public resource path to a loaded installation."""
        operation = operations.get(request.path)
        if operation is None:
            allowed = [
                method
                for method, routes in (("GET", GET_OPERATIONS), ("POST", POST_OPERATIONS))
                if request.path in routes
            ]
            raise web.HTTPMethodNotAllowed(request.method, allowed, headers=RESPONSE_HEADERS)
        hass = request.app[KEY_HASS]
        origin = _origin(request)
        client = _client(hass)
        if operation in {"authorize", "register", "token"}:
            self._limit(request)
        payload = await _request_payload(request, operation, origin)
        payload["source"] = _source(request, hass)
        try:
            reply = await client.request("POST", BRIDGE_PATH, payload)
            return _response(operation, reply)
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            raise web.HTTPServiceUnavailable(headers=RESPONSE_HEADERS) from None


def register(hass):
    """Register once without replacing lifecycle ownership of the paired installation."""
    key = DOMAIN + "_mcp_https"
    if hass.http is not None and not hass.data.get(key):
        hass.http.register_view(MCPHTTPSView)
        hass.data[key] = True
