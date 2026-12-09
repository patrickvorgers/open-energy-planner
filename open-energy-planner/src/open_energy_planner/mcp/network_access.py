"""Apply installation-owned network policy to the paired HTTPS MCP transport."""

import json
from ipaddress import ip_address, ip_network

from ..storage.adapters.lifecycle.files import BootstrapDurabilityError, atomic_json

LOCAL_RANGES = tuple(
    ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
MAX_NETWORKS = 16
INVALID_NETWORK_POLICY = "Enter up to 16 private networks with their prefix lengths."


def _networks(values):
    """Accept only explicit private IPv4 or unique-local IPv6 subnets."""
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_NETWORKS:
        raise ValueError(INVALID_NETWORK_POLICY)
    return tuple(dict.fromkeys(_local_network(value) for value in values))


def _local_network(value):
    """Limit local-only policy to explicit, bounded LAN ranges."""
    if not isinstance(value, str) or len(value) > 49 or "/" not in value or "%" in value:
        raise ValueError(INVALID_NETWORK_POLICY)
    try:
        network = ip_network(value)
    except ValueError:
        raise ValueError(INVALID_NETWORK_POLICY) from None
    if not any(
        network.version == allowed.version and network.subnet_of(allowed)
        for allowed in LOCAL_RANGES
    ):
        raise ValueError(INVALID_NETWORK_POLICY)
    return network


def suggested_local_networks(addresses):
    """Convert detected host addresses into subnets accepted by the access policy."""
    networks = {}
    for address in addresses:
        if not isinstance(address, str) or "/" not in address or "%" in address:
            continue
        try:
            subnet = str(ip_network(address, strict=False))
            _local_network(subnet)
        except ValueError:
            continue
        networks[subnet] = None
        if len(networks) == MAX_NETWORKS:
            break
    return list(networks)


def _configuration(body):
    """Validate the complete network scope before persisting it."""
    if not isinstance(body, dict) or set(body) != {"local_only", "networks"}:
        raise ValueError(INVALID_NETWORK_POLICY)
    if type(body["local_only"]) is not bool:
        raise ValueError(INVALID_NETWORK_POLICY)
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
        document = network_document(_configuration(body))
        try:
            atomic_json(self.path, document, mode=0o600)
        except BootstrapDurabilityError:
            return {**document, "durability_uncertain": True}
        return document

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


def network_document(configuration):
    """Return policy status without credentials or request data."""
    local_only, networks = configuration
    return {"local_only": local_only, "networks": [str(network) for network in networks]}
