"""Supervisor-authenticated bootstrap and app network information."""

import asyncio
import logging
import os
import secrets
from dataclasses import dataclass
from itertools import count

from aiohttp import ClientError, ClientSession, ClientTimeout, UnixConnector

from open_energy_planner.runtime.diagnostics.logging import failure_reason

CREDENTIAL_ENTROPY_BYTES = 48
SUPERVISOR_TIMEOUT_SECONDS = 15
WEBSOCKET_HEARTBEAT_SECONDS = 20
MAX_SUPERVISOR_RESPONSE_BYTES = 262144
NETWORK_LOOKUP_TIMEOUT_SECONDS = 2
MAX_TCP_PORT = 65535
PAIRING_RETRY_SECONDS = 10
INTEGRATION_DISCOVERY_RETRY_SECONDS = 30
SOCKET_ENV = "SUPERVISOR_SOCKET"
TOKEN_ENV = "SUPERVISOR_TOKEN"
SOCKET_BASE_URL = "http://localhost"
TCP_BASE_URL = "http://supervisor"

LOG = logging.getLogger(__name__)


class SupervisorAuthenticationRejected(ValueError):
    """The Supervisor explicitly rejected the app authentication."""


@dataclass(frozen=True, slots=True)
class SupervisorAccess:
    """Reach the Supervisor API over the app socket or the legacy TCP token."""

    base_url: str
    token: str | None = None
    socket_path: str | None = None

    def url(self, path):
        """Build an API URL for the selected transport."""
        return self.base_url + path

    def headers(self):
        """Send the app token only on the legacy TCP transport."""
        if self.socket_path is not None or not self.token:
            return {}
        return {"Authorization": "Bearer " + self.token}

    def session(self, timeout):
        """Open a session on the app socket when Supervisor provides one."""
        if self.socket_path is not None:
            return ClientSession(connector=UnixConnector(path=self.socket_path), timeout=timeout)
        return ClientSession(timeout=timeout)


def _socket_usable(socket_path):
    """Check whether the current app user can connect to the Supervisor socket."""
    return os.access(socket_path, os.W_OK)


def supervisor_access():
    """Prefer the usable per-app Supervisor socket, else fall back to the legacy TCP token.

    Supervisor creates the app socket for the root container user, while the app
    drops root before serving requests. A token remains available on the legacy
    TCP API for a runtime user that cannot open the socket. No access is reported
    when neither transport is usable.
    """
    socket_path = os.environ.get(SOCKET_ENV)
    token = os.environ.get(TOKEN_ENV)
    if socket_path and _socket_usable(socket_path):
        return SupervisorAccess(SOCKET_BASE_URL, socket_path=socket_path)
    if token:
        return SupervisorAccess(TCP_BASE_URL, token=token)
    return None


async def _supervisor_app_info(session, access):
    """Read this app's own information through the Supervisor API."""
    async with session.get(
        access.url("/addons/self/info"),
        headers=access.headers(),
        allow_redirects=False,
    ) as response:
        response.raise_for_status()
        return (await response.json())["data"]


async def _supervisor_ui_url(session, access):
    """Read the installation link from the Supervisor app identity."""
    slug = (await _supervisor_app_info(session, access))["slug"]
    if not isinstance(slug, str) or not slug.replace("_", "").replace("-", "").isalnum():
        raise ValueError("Invalid Supervisor app identity")
    return "/app/" + slug


async def mcp_host_port(container_port, *, access=None):
    """Read the chosen LAN port and leave it unknown when Supervisor cannot confirm it."""
    access = access or await asyncio.to_thread(supervisor_access)
    if access is None:
        return None
    try:
        async with access.session(ClientTimeout(total=NETWORK_LOOKUP_TIMEOUT_SECONDS)) as session:
            network = (await _supervisor_app_info(session, access))["network"]
    except (ClientError, TimeoutError, KeyError, TypeError, ValueError):
        return None
    port = network.get(f"{container_port}/tcp") if isinstance(network, dict) else None
    return port if type(port) is int and 1 <= port <= MAX_TCP_PORT else None


async def primary_network_addresses(*, access=None):
    """Read the host's active primary interface addresses with their real prefixes."""
    access = access or await asyncio.to_thread(supervisor_access)
    if access is None:
        return ()
    try:
        async with (
            access.session(ClientTimeout(total=NETWORK_LOOKUP_TIMEOUT_SECONDS)) as session,
            session.get(
                access.url("/network/interface/default/info"),
                headers=access.headers(),
                allow_redirects=False,
            ) as response,
        ):
            response.raise_for_status()
            interface = (await response.json())["data"]
            if not isinstance(interface, dict) or interface.get("connected") is not True:
                return ()
            addresses = []
            for family in ("ipv4", "ipv6"):
                config = interface.get(family)
                if isinstance(config, dict) and isinstance(config.get("address"), list):
                    addresses.extend(config["address"])
            return addresses
    except (ClientError, TimeoutError, KeyError, TypeError, ValueError):
        return ()


async def _authenticate_supervisor_websocket(websocket, access):
    """Complete the Supervisor challenge; a socket caller sends no app token.

    The socket already identifies the app. Supervisor keeps the auth_required and
    auth_ok exchange for protocol compatibility and ignores the token value there.

    Raises:
        SupervisorAuthenticationRejected: Supervisor explicitly rejects the connection.
        ValueError: The challenge or reply has an unexpected message type.
    """
    if (await websocket.receive_json())["type"] != "auth_required":
        raise ValueError("Unexpected Supervisor authentication handshake")
    await websocket.send_json({"type": "auth", "access_token": access.token or ""})
    authentication = await websocket.receive_json()
    if authentication["type"] == "auth_invalid":
        raise SupervisorAuthenticationRejected
    if authentication["type"] != "auth_ok":
        raise ValueError("Unexpected Supervisor authentication result")


def _link_rejection(result):
    """Report recognizable HA responses without exposing private provider text."""
    error = result.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    if error_code == "unknown_command":
        return (
            "integration not loaded",
            (
                "The OEP integration is not loaded in Home Assistant. "
                "Its installation cannot be verified. Install the matching "
                "integration if needed, then restart Home Assistant Core. "
                "Automatic pairing remains pending."
            ),
        )
    if error_code == "link_failed":
        return (
            "integration link failed",
            (
                "The OEP integration is loaded in Home Assistant, but "
                "automatic pairing was not completed. Check the OEP "
                "integration logs in Home Assistant."
            ),
        )
    return (
        "connection request rejected",
        (
            "Home Assistant rejected the automatic OEP connection request. "
            "The integration's loaded state could not be verified. "
            "Check the Home Assistant logs."
        ),
    )


@dataclass(frozen=True, slots=True)
class SupervisorEndpoint:
    """Identify the same local TLS endpoint in both Supervisor exchanges."""

    address: str
    port: int
    fingerprint: str


class _LinkStatus:
    """Report one failure per episode and report recovery on acceptance."""

    def __init__(self):
        self.last_issue = None
        self.connected_once = False

    def report_problem(
        self, reason, advice, *, boundary="Automatic Home Assistant connection unavailable"
    ):
        """Deduplicate unsuccessful attempts without exposing provider replies."""
        LOG.log(
            logging.WARNING if reason != self.last_issue else logging.DEBUG,
            "%s (%s). %s Retrying in %d seconds.",
            boundary,
            reason,
            advice,
            PAIRING_RETRY_SECONDS,
        )
        self.last_issue = reason

    def report_accepted(self):
        """Report the first accepted request and recovery after a failed attempt."""
        if self.connected_once and self.last_issue is None:
            return
        LOG.info(
            "The OEP integration is loaded in Home Assistant. "
            "The automatic connection request was accepted. Normal discovery checks continue"
        )
        self.connected_once, self.last_issue = True, None


async def _refresh_link(websocket, pairing, endpoint, status):
    """Repeat one authenticated session until an integration request is rejected."""
    for number in count(1):
        await websocket.send_json(
            {
                "id": number,
                "type": "open_energy_planner/supervisor_link",
                "host": endpoint.address,
                "port": endpoint.port,
                "instance_id": pairing.instance_id,
                "fingerprint": endpoint.fingerprint,
                "secret": pairing.supervisor_secret,
            }
        )
        result = await asyncio.wait_for(websocket.receive_json(), SUPERVISOR_TIMEOUT_SECONDS)
        if not isinstance(result, dict):
            raise TypeError("Invalid Supervisor connection result")
        if not result.get("success"):
            status.report_problem(*_link_rejection(result))
            return
        if number == 1:
            status.report_accepted()
        await asyncio.sleep(INTEGRATION_DISCOVERY_RETRY_SECONDS)


async def connect(pairing, access: SupervisorAccess, endpoint: SupervisorEndpoint, *, ui_url=None):
    """Retry the custom integration bootstrap through Supervisor, retaining no user HA token.

    The app reaches Supervisor over its own socket or, on an older Supervisor,
    the legacy app-token TCP API. The random proof travels only through
    Supervisor's authenticated WebSocket proxy and the pinned TLS reply. Public
    discovery never carries this proof. Repeated handshakes recover lost HA
    credentials without changing ownership.
    """
    pairing.supervisor_secret = secrets.token_urlsafe(CREDENTIAL_ENTROPY_BYTES)
    status = _LinkStatus()
    async with access.session(ClientTimeout(total=SUPERVISOR_TIMEOUT_SECONDS)) as session:
        while True:
            try:
                if not ui_url:
                    pairing.ui_url = await _supervisor_ui_url(session, access)
                async with session.ws_connect(
                    access.url("/core/websocket"),
                    heartbeat=WEBSOCKET_HEARTBEAT_SECONDS,
                    max_msg_size=MAX_SUPERVISOR_RESPONSE_BYTES,
                ) as websocket:
                    async with asyncio.timeout(SUPERVISOR_TIMEOUT_SECONDS):
                        await _authenticate_supervisor_websocket(websocket, access)
                    await _refresh_link(websocket, pairing, endpoint, status)
            except SupervisorAuthenticationRejected:
                status.report_problem(
                    "Supervisor authentication rejected",
                    "Automatic pairing is pending. Check the app's Supervisor API access and permissions, then restart the app if they changed.",
                    boundary="Supervisor authentication unavailable",
                )
            except (ClientError, TimeoutError, ValueError, KeyError, TypeError) as error:
                status.report_problem(
                    failure_reason(error) or "invalid Supervisor response",
                    "Automatic pairing is pending. Check Supervisor connectivity and the matching OEP integration.",
                    boundary="Supervisor connection unavailable",
                )
            await asyncio.sleep(PAIRING_RETRY_SECONDS)
