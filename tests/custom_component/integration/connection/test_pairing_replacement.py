"""Verify verified installation replacement, interruption, retirement and retry in real HA."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)

from aiohttp import ClientConnectionError, ClientSession, web
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from custom_components.open_energy_planner import appliance_history, client
from custom_components.open_energy_planner.const import DOMAIN
from open_energy_planner.app import create_app
from open_energy_planner.pairing import PAIRING_KEY, Pairing
from tests.custom_component.integration.connection.pairing_test_support import (
    PinnedEndpoint,
    discover_zeroconf,
    pinned_gateway,
)
from tests.custom_component.support.chain import TOKEN, running_chain


@dataclass(frozen=True)
class PreviousRegistry:
    """Capture identities before upgrade or replacement for independent assertions."""

    obsolete: ConfigEntry
    stale_device_id: str
    current_device_id: str
    current_entities: set[str]


@dataclass(frozen=True)
class InstalledFixture:
    """Identify the existing installation and its registry before testing replacement."""

    hass: HomeAssistant
    entry: ConfigEntry
    root: Path
    previous: PreviousRegistry


@dataclass(frozen=True)
class ReplacementApp:
    """Keep the replacement application and its live pinned listener together."""

    upstream: str
    pairing: Pairing
    endpoint: PinnedEndpoint


def _registered_entity_ids(registry, entry):
    """List actual HA registry identities attached to the supplied entry."""
    return {entity.id for entity in er.async_entries_for_config_entry(registry, entry.entry_id)}


async def _previous_registry(hass, entry, current_url):
    """Create the old identities and one independently loaded obsolete installation."""
    manager = hass.config_entries
    registry = dr.async_get(hass)
    current_device = registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_ems"), entry.entry_id
    )
    registry.async_update_device(current_device.id, name_by_user="Previous EMS")
    current_entities = _registered_entity_ids(er.async_get(hass), entry)
    obsolete = ConfigEntry(
        data={"url": current_url, "token": TOKEN},
        options={},
        domain=DOMAIN,
        entry_id="obsolete-synthetic-installation",
        source="integration_discovery",
        title="Obsolete synthetic installation",
        unique_id=str(uuid4()),
        version=1,
        minor_version=1,
        state=ConfigEntryState.NOT_LOADED,
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
    )
    manager._entries[obsolete.entry_id] = obsolete
    assert await manager.async_setup(obsolete.entry_id)
    stale_device = registry.async_get_device_by_identifier(
        (DOMAIN, f"{obsolete.entry_id}_ems"), obsolete.entry_id
    )
    assert stale_device
    return PreviousRegistry(obsolete, stale_device.id, current_device.id, current_entities)


async def _verify_same_installation_upgrade(hass, entry, current_url, previous):
    """A same-installation update retires only the obsolete entry and preserves user edits."""
    manager = hass.config_entries
    flow = await manager.flow.async_init(DOMAIN, context={"source": "user"})
    result = await manager.flow.async_configure(
        flow["flow_id"], {"url": current_url, "token": TOKEN}
    )
    assert result["reason"] == "already_configured"
    assert manager.async_entries(DOMAIN) == [entry]
    registry = dr.async_get(hass)
    assert registry.async_get(previous.stale_device_id) is None
    assert registry.async_get(previous.current_device_id).name_by_user == "Previous EMS"
    assert previous.current_entities == _registered_entity_ids(er.async_get(hass), entry)


@asynccontextmanager
async def _replacement_gateway(root):
    """Run a second real app installation and its pinned gateway together."""
    directory = root / "replacement"
    app = create_app(directory, TOKEN, source="home_assistant")
    replacement = web.AppRunner(app)
    await replacement.setup()
    try:
        await web.TCPSite(replacement, "127.0.0.1", 0).start()
        upstream = f"http://127.0.0.1:{replacement.addresses[0][1]}"
        pairing = app[PAIRING_KEY]
        pairing.supervisor_secret = "synthetic-replacement-proof"
        async with pinned_gateway(pairing, directory, upstream, "/app/test_oep") as endpoint:
            yield ReplacementApp(upstream, pairing, endpoint)
    finally:
        await replacement.cleanup()


async def _prepare_unload_history(coordinator, monkeypatch, malformed_history):
    """Keep the original failed transport and malformed payload unload scenarios."""
    coordinator.schedule.resume_after = datetime(2040, 1, 1, tzinfo=UTC)
    if coordinator.appliance_history_task:
        coordinator.appliance_history_task.cancel()
        await asyncio.gather(coordinator.appliance_history_task, return_exceptions=True)

    async def failed_history():
        """Record a connection error just before the old coordinator unloads."""
        raise ClientConnectionError("Synthetic app disconnection")

    if not malformed_history:
        coordinator.appliance_history_task = asyncio.create_task(failed_history())
        await asyncio.wait([coordinator.appliance_history_task])
        return

    read_response = client._read_response_object

    async def invalid_history_response(response, path):
        """Fail decoding the old coordinator's actual appliance request."""
        if path == "/v1/appliances":
            raise ValueError("Invalid app response")
        return await read_response(response, path)

    with monkeypatch.context() as patch:
        patch.setattr(client, "_read_response_object", invalid_history_response)
        await appliance_history.synchronize(coordinator)
        await asyncio.wait([coordinator.appliance_history_task])
        assert isinstance(coordinator.appliance_history_task.exception(), ValueError)


def _verify_original_installation(installed, current_id):
    """Verify an untrusted request has not changed the original identity or its device."""
    assert installed.entry.unique_id == current_id
    assert dr.async_get(installed.hass).async_get(installed.previous.current_device_id)


async def _interrupt_standalone(discover, replacement, installed, current_id):
    """Require authenticated consent before withdrawing the original installation."""
    pairing = replacement.pairing
    manager = installed.hass.config_entries
    upstream = replacement.upstream
    result = await discover(None)
    assert result["type"] == "progress"
    async with asyncio.timeout(10):
        while not pairing.pending:
            await asyncio.sleep(0.01)
        consent = {"request_id": pairing.summary()["pending"][0]["request_id"]}
        async with ClientSession() as session:
            async with session.post(upstream + "/v1/pairing/approve", json=consent) as response:
                assert response.status == 401
            assert pairing.summary()["pending"][0]["request_id"] == consent["request_id"]
            _verify_original_installation(installed, current_id)
            async with session.post(
                upstream + "/v1/pairing/approve",
                json=consent,
                headers={"Authorization": "Bearer " + TOKEN},
            ) as response:
                assert response.status == 200
                assert await response.json() == {"status": "paired"}
        while any(item["flow_id"] == result["flow_id"] for item in manager.flow.async_progress()):
            await asyncio.sleep(0.01)


async def _block_obsolete_retirement(discover, installed, monkeypatch):
    """A retry can finish loading the new entry even while retiring the old one fails."""
    manager = installed.hass.config_entries
    previous = installed.previous
    original_unload = manager.async_unload

    async def blocked_retirement(target_entry_id, *args, **kwargs):
        """Let the replacement recover while the obsolete entry still cannot unload."""
        if target_entry_id == previous.obsolete.entry_id:
            return False
        return await original_unload(target_entry_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(manager, "async_unload", blocked_retirement)
        assert (await discover(None))["reason"] == "pairing_failed"
        assert installed.entry.state is ConfigEntryState.LOADED
        assert dr.async_get(installed.hass).async_get(previous.stale_device_id)


async def _verify_interrupted_replacement(installed, instance, mode):
    """The replacement persists recovery state before it can retire the obsolete entry."""
    hass, entry, previous = installed.hass, installed.entry, installed.previous
    registry = dr.async_get(hass)
    assert entry.unique_id == instance
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert bool(entry.data.get("replacement_pending")) is (mode == "standalone")
    assert hass.config_entries.async_get_entry(previous.obsolete.entry_id) is previous.obsolete
    assert registry.async_get(previous.stale_device_id)
    assert registry.async_get(previous.current_device_id) is None
    assert await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_load() is None


async def _verify_reconciled_replacement(hass, entry, previous):
    """A successful retry clears the recovery marker and leaves only the new projection."""
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.state is ConfigEntryState.LOADED
    assert "replacement_pending" not in entry.data
    registry = dr.async_get(hass)
    assert registry.async_get(previous.stale_device_id) is None
    assert entry.runtime_data.schedule.resume_after is None
    new_devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert new_devices and all(device.name_by_user is None for device in new_devices)
    assert not previous.current_entities & _registered_entity_ids(er.async_get(hass), entry)


async def _exercise_installation_replacement(installed, mode, malformed_history, monkeypatch):
    """Attempt untrusted and interrupted replacement, then recover with the real lifecycle."""
    hass, entry = installed.hass, installed.entry
    manager = hass.config_entries
    current_id = entry.unique_id
    original_setup = manager.async_setup

    async def interrupted_setup(target_entry_id, *args, **kwargs):
        """Simulate interruption after the new identity has been stored."""
        assert target_entry_id == entry.entry_id
        return False

    async with _replacement_gateway(installed.root) as replacement:
        pairing, endpoint = replacement.pairing, replacement.endpoint

        async def discover(secret):
            """Submit standalone or authenticated discovery through the real HA flow."""
            if mode == "standalone" and secret is None:
                return await discover_zeroconf(
                    hass, pairing.instance_id, endpoint.port, endpoint.pin
                )
            return await manager.flow.async_init(
                DOMAIN,
                context={"source": "integration_discovery"},
                data={
                    "host": "127.0.0.1",
                    "port": endpoint.port,
                    "instance_id": pairing.instance_id,
                    "fingerprint": endpoint.pin,
                    "secret": secret,
                },
            )

        try:
            assert (await discover("wrong"))["reason"] == "pairing_failed"
            _verify_original_installation(installed, current_id)
            if mode == "supervisor":
                assert (await discover(pairing.supervisor_secret))["reason"] == "pairing_failed"
                _verify_original_installation(installed, current_id)
                manager.async_update_entry(
                    entry, data={**entry.data, "supervisor": True, "ui_url": "/app/test_oep"}
                )
            await _prepare_unload_history(entry.runtime_data, monkeypatch, malformed_history)
            monkeypatch.setattr(manager, "async_setup", interrupted_setup)
            if mode == "standalone":
                await _interrupt_standalone(discover, replacement, installed, current_id)
            else:
                assert (await discover(pairing.supervisor_secret))["reason"] == "pairing_failed"
            await _verify_interrupted_replacement(installed, pairing.instance_id, mode)
            monkeypatch.setattr(manager, "async_setup", original_setup)
            if mode == "standalone":
                await _block_obsolete_retirement(discover, installed, monkeypatch)
            retry_secret = None if mode == "standalone" else pairing.supervisor_secret
            assert (await discover(retry_secret))["reason"] == "already_configured"
            await _verify_reconciled_replacement(hass, entry, installed.previous)
        finally:
            if entry.state is ConfigEntryState.LOADED:
                await manager.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("mode", "malformed_history"),
    [
        pytest.param("upgrade", False, id="upgrade"),
        pytest.param("supervisor", False, id="supervisor"),
        pytest.param("standalone", False, id="standalone"),
        pytest.param("supervisor", True, id="supervisor-malformed-history"),
        pytest.param("standalone", True, id="standalone-malformed-history"),
    ],
)
def test_authenticated_app_replacement_reconciles_one_entry(mode, malformed_history, monkeypatch):
    """Keep current registry identities on upgrade and rebuild them only for a trusted reset."""

    async def scenario():
        """Save the real old registry and exercise update or replacement against it."""
        async with running_chain() as (hass, entry, current_url, root):
            previous = await _previous_registry(hass, entry, current_url)
            if mode == "upgrade":
                await _verify_same_installation_upgrade(hass, entry, current_url, previous)
            else:
                installed = InstalledFixture(hass, entry, root, previous)
                await _exercise_installation_replacement(
                    installed, mode, malformed_history, monkeypatch
                )

    asyncio.run(scenario())
