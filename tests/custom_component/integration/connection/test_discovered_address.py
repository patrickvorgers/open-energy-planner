"""Verify standalone rediscovery using authenticated real HA and TLS exchanges."""

import asyncio
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

pytest.importorskip("homeassistant", reason="Run in the pinned real-HA test image")

from aiohttp import web

from custom_components.open_energy_planner.const import DOMAIN, RELEASE, projection_id
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS
from open_energy_planner.discovery import certificate
from tests.custom_component.support.chain import running_chain


async def persist_fixture_pairing(hass, entry):
    """Persist the synthetic peer's existing credentials and reload from the config entry."""
    client = entry.runtime_data.client
    saved = {
        "url": client.url,
        "token": client.token,
        "fingerprint": client.fingerprint.fingerprint.hex(),
        "ui_url": "/setup",
        "projection_id": projection_id(entry),
    }
    manager = hass.config_entries
    manager.async_update_entry(entry, data=saved)
    assert await manager.async_reload(entry.entry_id)
    live = entry.runtime_data.client
    assert (await live.plan_status())["instance_id"] == entry.unique_id
    return saved, live


async def announce_address(manager, entry, saved, url):
    """Deliver the normal standalone rediscovery hint through the real config flow."""
    address = urlsplit(url)
    result = await manager.flow.async_init(
        DOMAIN,
        context={"source": "zeroconf"},
        data=SimpleNamespace(
            ip_address=address.hostname,
            port=address.port,
            properties={
                "instance_id": entry.unique_id,
                "fingerprint": saved["fingerprint"],
                "release": RELEASE,
            },
        ),
    )
    assert result["type"] == "abort"
    return result["reason"]


@asynccontextmanager
async def authenticated_candidate(root, entry, saved, live, *, started, release):
    """Open a second address with the original TLS pin and read-only app status proof."""
    tls, pin = certificate(root / "app", entry.unique_id)
    assert pin == saved["fingerprint"]
    headers = {header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()}
    requests = []

    async def status(request):
        """Only release the authentic status after the test permits this response."""
        assert request.headers["Authorization"] == "Bearer " + saved["token"]
        requests.append(request.path)
        document = await live.plan_status()
        started.set()
        await release.wait()
        return web.json_response(document, headers=headers)

    app = web.Application()
    app.router.add_get("/v1/ha/plan-status", status)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls).start()
        yield f"https://127.0.0.1:{runner.addresses[0][1]}", requests
    finally:
        await runner.cleanup()


def test_unavailable_discovered_address_keeps_working_entry(monkeypatch):
    """A stale hint must leave the authenticated address, credentials and projection intact."""

    async def scenario():
        """Reproduce rediscovery of an unavailable address while the saved peer works."""
        async with running_chain(peer_gateway=True) as (hass, entry, _, _):
            saved, live = await persist_fixture_pairing(hass, entry)
            manager = hass.config_entries
            reload = Mock()
            monkeypatch.setattr(manager, "async_schedule_reload", reload)
            with socket.socket() as unavailable:
                unavailable.bind(("127.0.0.1", 0))
                candidate = f"https://127.0.0.1:{unavailable.getsockname()[1]}"
                assert candidate != live.url
                assert await announce_address(manager, entry, saved, candidate) == "pairing_failed"
            assert entry.data == saved
            assert (await live.plan_status())["instance_id"] == entry.unique_id
            reload.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("change_while_waiting", [False, True])
def test_changed_discovered_address_requires_current_authenticated_status(
    monkeypatch, change_while_waiting
):
    """Verify a changed address once and discard proof for a superseded config entry."""

    async def scenario():
        """Hold an authentic response through either normal rediscovery or a newer credential."""
        async with running_chain(peer_gateway=True) as (hass, entry, _, root):
            saved, live = await persist_fixture_pairing(hass, entry)
            manager = hass.config_entries
            reload = Mock()
            monkeypatch.setattr(manager, "async_schedule_reload", reload)
            started, release = asyncio.Event(), asyncio.Event()
            async with authenticated_candidate(
                root, entry, saved, live, started=started, release=release
            ) as (candidate, requests):
                pending = asyncio.create_task(announce_address(manager, entry, saved, candidate))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    assert entry.data == saved
                    reload.assert_not_called()
                    if change_while_waiting:
                        newer = {**saved, "token": "new-synthetic-config-token"}
                        manager.async_update_entry(entry, data=newer)
                finally:
                    release.set()
                    outcome = await pending
                if change_while_waiting:
                    assert outcome == "pairing_failed"
                    assert entry.data == newer
                    reload.assert_not_called()
                else:
                    assert outcome == "already_configured"
                    assert entry.data == {**saved, "url": candidate}
                    assert await announce_address(manager, entry, saved, candidate) == (
                        "already_configured"
                    )
                    reload.assert_called_once_with(entry.entry_id)
                assert requests == ["/v1/ha/plan-status"]

    asyncio.run(scenario())
