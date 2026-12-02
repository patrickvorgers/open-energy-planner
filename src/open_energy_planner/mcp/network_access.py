"""Apply installation-owned network policy to the paired HTTPS MCP transport."""

import json
from ipaddress import ip_address, ip_network

from aiohttp import web

from ..ingress import prefix
from ..runtime.settings_reads import mark_command_free
from ..storage.adapters.lifecycle.files import atomic_json
from .access import NO_STORE

NETWORK_PATH = "/v1/mcp-oauth/network"
LOCAL_RANGES = tuple(
    ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
MAX_NETWORKS = 16


def _networks(values):
    """Accept only explicit private IPv4 or unique-local IPv6 subnets."""
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_NETWORKS:
        raise ValueError("Enter between 1 and 16 local networks in CIDR notation.")
    return tuple(dict.fromkeys(_local_network(value) for value in values))


def _local_network(value):
    """Limit local-only policy to explicit, bounded LAN ranges."""
    if not isinstance(value, str) or len(value) > 49 or "/" not in value or "%" in value:
        raise ValueError("Enter local networks in CIDR notation.")
    try:
        network = ip_network(value)
    except ValueError:
        raise ValueError("Enter a valid network address and prefix length.") from None
    if not any(
        network.version == allowed.version and network.subnet_of(allowed)
        for allowed in LOCAL_RANGES
    ):
        raise ValueError("Use a private IPv4 or unique-local IPv6 network.")
    return network


def _configuration(body):
    """Validate the complete network scope before persisting it."""
    if not isinstance(body, dict) or set(body) != {"local_only", "networks"}:
        raise ValueError("Provide the network scope and allowed networks.")
    if type(body["local_only"]) is not bool:
        raise ValueError("Choose a network scope.")
    values = body["networks"]
    networks = () if values == [] and not body["local_only"] else _networks(values)
    return body["local_only"], networks


class NetworkAccess:
    """Keep the HTTPS admission policy with installation-local access settings."""

    def __init__(self, directory):
        """Keep local security settings outside transferable planning data."""
        self.path = directory / "mcp-https-network.json"

    def read(self):
        """Keep existing access scope on upgrade and reject an unreadable saved policy."""
        try:
            contents = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False, ()
        return _configuration(json.loads(contents))

    def write(self, body):
        """Persist only fully validated settings and return their canonical form."""
        configuration = _configuration(body)
        atomic_json(self.path, _document(configuration), mode=0o600)
        return configuration

    def allows(self, source):
        """Deny unverified sources in local-only mode before any OAuth or MCP work."""
        local_only, networks = self.read()
        if not local_only:
            return True
        if not isinstance(source, str) or "%" in source:
            return False
        try:
            address = ip_address(source)
        except ValueError:
            return False
        address = getattr(address, "ipv4_mapped", None) or address
        return any(address in network for network in networks)


def _document(configuration):
    """Return policy status without credentials or request data."""
    local_only, networks = configuration
    return {"local_only": local_only, "networks": [str(network) for network in networks]}


def register_network(app, network):
    """Manage network access only through authenticated Home Assistant ingress."""

    async def settings(request):
        """Read or replace the network policy through the Access page."""
        mark_command_free(request)
        if not prefix(request):
            raise web.HTTPForbidden(headers=NO_STORE)
        try:
            configuration = await _settings(request, network)
        except (OSError, ValueError):
            raise web.HTTPServiceUnavailable(headers=NO_STORE) from None
        if isinstance(configuration, web.Response):
            return configuration
        return web.json_response(_document(configuration), headers=NO_STORE)

    app.router.add_get(NETWORK_PATH, settings)
    app.router.add_put(NETWORK_PATH, settings)


async def _settings(request, network):
    """Report input errors without touching the previously saved policy."""
    if request.method == "GET":
        return network.read()
    if request.content_type != "application/json":
        raise web.HTTPBadRequest(headers=NO_STORE)
    try:
        return network.write(await request.json())
    except ValueError as error:
        return web.json_response({"error": str(error)}, status=400, headers=NO_STORE)
