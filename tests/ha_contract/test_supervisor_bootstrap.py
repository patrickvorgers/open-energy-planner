"""Distinguish integration admission from Supervisor transport failures over real HTTP/WebSocket exchanges."""

import asyncio
import logging
import sys

import pytest
from aiohttp import web

from open_energy_planner import supervisor
from open_energy_planner.pairing import Pairing
from tests.ha_contract.support.connection import server
from tests.ha_contract.support.supervisor import supervisor_session


async def _authenticate_test_connection(connection, active_failure, token, private_error):
    """Emit the requested handshake outcome before observing any integration command."""
    if active_failure == "challenge_timeout":
        await connection.receive()
        return False
    if active_failure == "handshake":
        await connection.send_json({"type": "unexpected", "message": private_error})
        await connection.close()
        return False
    await connection.send_json({"type": "auth_required"})
    assert await connection.receive_json() == {"type": "auth", "access_token": token}
    if active_failure == "auth_timeout":
        await connection.receive()
        return False
    if active_failure in {"auth_invalid", "auth_malformed"}:
        await connection.send_json(
            {
                "type": "auth_invalid" if active_failure == "auth_invalid" else "unexpected",
                "message": private_error,
            }
        )
        await connection.close()
        return False
    await connection.send_json({"type": "auth_ok"})
    return True


def _assert_supervisor_diagnostics(caplog, failure, recovery, requests, connections):
    """Distinguish public failure messages and the exact recovery exchange counts."""
    messages = "\n".join(
        record.message for record in caplog.records if record.name == supervisor.__name__
    )
    expected = {
        "unknown_command": ("installation cannot be verified", "restart Home Assistant Core"),
        "auth_invalid": ("Supervisor API access and permissions", "restart the app"),
    }
    rejected_auth = ("Supervisor API access and permissions", "authentication rejected")
    forbidden = {
        "handshake": rejected_auth,
        "auth_malformed": rejected_auth,
        "transport": (),
        "malformed": (),
        "challenge_timeout": rejected_auth,
        "auth_timeout": rejected_auth,
    }
    for text in expected.get(failure, ()):
        assert text in messages
    for text in forbidden.get(failure, ("Supervisor connection unavailable",)):
        assert text not in messages
    if recovery:
        assert len(connections) == 2
        assert len(requests) == (
            1 if failure in {"auth_invalid", "challenge_timeout", "auth_timeout"} else 2
        )
        if failure in {"challenge_timeout", "auth_timeout"}:
            assert "Supervisor connection unavailable (request timed out)" in messages
    elif failure in {"auth_invalid", "handshake", "auth_malformed"}:
        assert not requests
        assert "Retrying in 10 seconds" in messages


@pytest.mark.parametrize(
    ("failure", "expected", "recovery"),
    [
        ("unknown_command", "integration is not loaded", False),
        ("link_failed", "integration is loaded", False),
        ("unauthorized", "Home Assistant rejected", False),
        ("transport", "Supervisor connection unavailable", False),
        ("malformed", "Supervisor connection unavailable", False),
        ("auth_invalid", "Supervisor authentication rejected", False),
        ("handshake", "invalid Supervisor response", False),
        ("auth_malformed", "invalid Supervisor response", False),
        (None, "automatic connection request was accepted", False),
        ("unknown_command", "automatic connection request was accepted", True),
        ("auth_invalid", "automatic connection request was accepted", True),
        ("challenge_timeout", "automatic connection request was accepted", True),
        ("auth_timeout", "automatic connection request was accepted", True),
    ],
)
def test_supervisor_diagnostics_identify_the_failed_boundary_and_retry(
    tmp_path, monkeypatch, caplog, failure, expected, recovery
):
    """Unknown commands cannot prove files absent. Recognized failures, transport and accepted requests have distinct messages.

    Recovery cases reject an integration command or authentication once, then
    accept the next actual WebSocket request. No response creates a peer without the separate TLS
    pairing exchange. Provider error text contains a private sentinel that must
    never reach diagnostics.
    """
    caplog.set_level(logging.INFO, logger=supervisor.__name__)

    async def scenario():
        """Exercise real protocol messages, substituting only the Supervisor hostname for a local fixture."""
        token = "private-supervisor-token"
        private_error = "private-provider-error"
        requests = []
        connections = []
        pairing = Pairing(tmp_path, "test-installation")
        access = supervisor.SupervisorAccess("http://supervisor", token=token)

        async def info(request):
            """Require the normal app identity request to retain its authenticated transport."""
            assert request.headers["Authorization"] == "Bearer " + token
            return web.json_response({"data": {"slug": "local_open_energy_planner"}})

        async def websocket(request):
            """Act as the Supervisor proxy and return independently specified HA result codes."""
            if failure == "transport":
                raise web.HTTPUnauthorized()
            connection = web.WebSocketResponse()
            await connection.prepare(request)
            connections.append(connection)
            active_failure = None if recovery and len(connections) > 1 else failure
            if not await _authenticate_test_connection(
                connection, active_failure, token, private_error
            ):
                return connection
            command = await connection.receive_json()
            assert command["type"] == "open_energy_planner/supervisor_link"
            assert command["secret"] == pairing.supervisor_secret
            assert command["instance_id"] == "test-installation"
            assert (command["host"], command["port"], command["fingerprint"]) == (
                "127.0.0.1",
                8099,
                "a" * 64,
            )
            requests.append(command)
            code = active_failure
            response = {"id": command["id"], "type": "result", "success": code is None}
            response.update(
                {"error": {"code": code, "message": private_error}}
                if code
                else {"result": {"status": "create_entry"}}
            )
            await connection.send_json([] if failure == "malformed" else response)
            await connection.close()
            return connection

        app = web.Application()
        app.router.add_get("/addons/self/info", info)
        app.router.add_get("/core/websocket", websocket)
        async with server(app) as url:
            monkeypatch.setattr(supervisor, "ClientSession", supervisor_session(url))
            if recovery:
                monkeypatch.setattr(supervisor, "PAIRING_RETRY_SECONDS", 0)
            if failure in {"challenge_timeout", "auth_timeout"}:
                monkeypatch.setattr(supervisor, "SUPERVISOR_TIMEOUT_SECONDS", 0.25)
            endpoint = supervisor.SupervisorEndpoint("127.0.0.1", 8099, "a" * 64)
            task = asyncio.create_task(supervisor.connect(pairing, access, endpoint))
            try:
                async with asyncio.timeout(3):
                    while not any(expected in record.message for record in caplog.records):
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert token not in caplog.text and private_error not in caplog.text
        assert pairing.supervisor_secret not in caplog.text
        assert pairing.peer is None
        assert pairing.ui_url == "/app/local_open_energy_planner"
        _assert_supervisor_diagnostics(caplog, failure, recovery, requests, connections)

    asyncio.run(scenario())


def test_restarting_app_reannounces_without_replacing_installation_identity(tmp_path, monkeypatch):
    """HA restarting while the app is stopped must not suppress its next discovery as an identical announcement.

    Supervisor 2026.10.5 ignores identical app/service/config publications and
    excludes stopped apps from HA's startup discovery list. A fresh public
    announcement must therefore change only delivery metadata, never the app's
    certificate, installation identity or stored HA peer.
    """
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from uuid import UUID

    from open_energy_planner import discovery

    async def scenario():
        """Run both actual advertisement lifecycles with retained TLS files and captured transport calls."""
        client = MagicMock()
        client.__aenter__.return_value = client
        client.post.return_value.__aenter__.return_value = SimpleNamespace(
            raise_for_status=MagicMock()
        )
        zeroconf = MagicMock()
        for method in ("async_register_service", "async_unregister_service", "async_close"):
            setattr(zeroconf, method, AsyncMock())
        site = MagicMock()
        site.start = AsyncMock()
        monkeypatch.setenv("SUPERVISOR_SOCKET", "/run/supervisor/api/supervisor.sock")
        monkeypatch.setenv("SUPERVISOR_TOKEN", "private-supervisor-token")
        session_options = []

        def session_factory(**options):
            """Capture transport options while using the shared fake client session."""
            session_options.append(options)
            return client

        monkeypatch.setattr(supervisor, "UnixConnector", lambda path: ("unix", path))
        monkeypatch.setattr(supervisor, "ClientSession", session_factory)
        monkeypatch.setattr(supervisor, "_socket_usable", lambda _path: True)
        monkeypatch.setattr(discovery, "AsyncZeroconf", lambda: zeroconf)
        monkeypatch.setattr(discovery.socket, "gethostbyname", lambda _host: "192.0.2.10")
        monkeypatch.setattr(discovery.web, "TCPSite", lambda *_args, **_options: site)
        bootstrap = AsyncMock()
        monkeypatch.setattr(discovery, "connect_supervisor", bootstrap)
        peer = {"peer_id": "retained-ha-owner", "name": "HA", "token": "private-peer-token"}
        peer_file = tmp_path / "pairing.json"
        peer_file.write_text(json.dumps(peer))
        original_peer = peer_file.read_bytes()
        fingerprints = []
        for _ in range(2):
            pairing = Pairing(tmp_path, "retained-installation")
            pairing.supervisor_secret = "private-bootstrap-proof"
            app = web.Application()
            discovery.advertise(app, pairing, tmp_path, "private-admin-token")
            lifetime = app.cleanup_ctx[0](app)
            try:
                await anext(lifetime)
                fingerprints.append(pairing.fingerprint)
            finally:
                await lifetime.aclose()
            assert pairing.peer == peer and peer_file.read_bytes() == original_peer
        assert client.post.call_count == 2
        assert len(session_options) == 2
        for options in session_options:
            assert options["connector"] == ("unix", "/run/supervisor/api/supervisor.sock")
        for call in client.post.call_args_list:
            assert call.args[0] == "http://localhost/discovery"
            assert "Authorization" not in call.kwargs["headers"]
        first, second = [call.kwargs["json"] for call in client.post.call_args_list]
        assert first != second, (
            "Supervisor would suppress an identical publication after HA missed the first"
        )
        first_id = first["config"]["announcement_id"]
        second_id = second["config"]["announcement_id"]
        assert UUID(first_id).version == UUID(second_id).version == 4
        assert first_id != second_id
        assert {**first["config"], "announcement_id": None} == {
            **second["config"],
            "announcement_id": None,
        }
        assert first["service"] == second["service"] == "open_energy_planner"
        assert first["config"]["instance_id"] == "retained-installation"
        assert fingerprints[0] == fingerprints[1] == first["config"]["fingerprint"]
        assert [call.args[2] for call in bootstrap.call_args_list] == [
            supervisor.SupervisorEndpoint(config["host"], config["port"], config["fingerprint"])
            for config in (first["config"], second["config"])
        ]
        assert [call.args[1].socket_path for call in bootstrap.call_args_list] == [
            "/run/supervisor/api/supervisor.sock",
            "/run/supervisor/api/supervisor.sock",
        ]
        assert all(call.args[1].token is None for call in bootstrap.call_args_list)
        assert not any(
            secret in str([first, second])
            for secret in (
                "private-supervisor-token",
                "private-peer-token",
                "private-bootstrap-proof",
                "private-admin-token",
            )
        )

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX Unix domain sockets")
def test_app_socket_reaches_supervisor_api_and_websocket_without_token(tmp_path, monkeypatch):
    """Call Supervisor HTTP and WebSocket endpoints over SUPERVISOR_SOCKET without an app token."""
    from open_energy_planner import discovery

    async def scenario():
        """Exercise app info, network lookup, discovery announcement and bootstrap over one real socket."""
        socket_path = str(tmp_path / "supervisor.sock")
        announcements = []
        commands = []
        linked = asyncio.Event()

        async def info(request):
            """Require socket identity instead of an app-token header."""
            assert "Authorization" not in request.headers
            return web.json_response(
                {"data": {"slug": "local_open_energy_planner", "network": {"8100/tcp": 61542}}}
            )

        async def interface(request):
            """Return the connected primary interface over the socket."""
            assert "Authorization" not in request.headers
            return web.json_response(
                {
                    "data": {
                        "connected": True,
                        "ipv4": {"address": ["192.168.10.31/24"]},
                        "ipv6": {"address": ["fd12:3456::31/64"]},
                    }
                }
            )

        async def discovery_endpoint(request):
            """Accept the app discovery announcement without an Authorization header."""
            assert "Authorization" not in request.headers
            announcements.append(await request.json())
            return web.json_response({"result": "ok", "data": {}})

        async def websocket(request):
            """Keep the auth exchange for protocol compatibility but expect no app token."""
            connection = web.WebSocketResponse()
            await connection.prepare(request)
            await connection.send_json({"type": "auth_required"})
            assert await connection.receive_json() == {"type": "auth", "access_token": ""}
            await connection.send_json({"type": "auth_ok"})
            commands.append(await connection.receive_json())
            linked.set()
            await connection.receive()
            return connection

        app = web.Application()
        app.router.add_get("/addons/self/info", info)
        app.router.add_get("/network/interface/default/info", interface)
        app.router.add_post("/discovery", discovery_endpoint)
        app.router.add_get("/core/websocket", websocket)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.UnixSite(runner, socket_path)
        await site.start()
        try:
            monkeypatch.setenv("SUPERVISOR_SOCKET", socket_path)
            monkeypatch.setenv("SUPERVISOR_TOKEN", "unused-private-token")
            monkeypatch.setattr(supervisor, "PAIRING_RETRY_SECONDS", 0)
            access = supervisor.supervisor_access()
            assert access.socket_path == socket_path and access.token is None
            assert await supervisor.mcp_host_port(8100) == 61542
            assert await supervisor.primary_network_addresses() == [
                "192.168.10.31/24",
                "fd12:3456::31/64",
            ]
            data = tmp_path / "data"
            data.mkdir()
            pairing = Pairing(data, "socket-installation")
            endpoint = supervisor.SupervisorEndpoint("127.0.0.1", 8099, "a" * 64)
            await discovery._announce_supervisor(access, endpoint, pairing.instance_id)
            assert announcements[0]["config"]["instance_id"] == "socket-installation"
            task = asyncio.create_task(supervisor.connect(pairing, access, endpoint))
            try:
                await asyncio.wait_for(linked.wait(), 3)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert commands[0]["type"] == "open_energy_planner/supervisor_link"
            assert pairing.ui_url == "/app/local_open_energy_planner"
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
