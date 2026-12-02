"""Run real pinned test gateways and wait for Home Assistant pairing effects."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import NamedTuple

from aiohttp import web
from homeassistant.config_entries import ConfigEntryState

from custom_components.open_energy_planner.const import DOMAIN
from open_energy_planner.discovery import certificate, connection_app
from tests.custom_component.support.chain import TOKEN


class PinnedEndpoint(NamedTuple):
    """Address and certificate pin of one synthetic TLS listener."""

    port: int
    pin: str


@asynccontextmanager
async def pinned_gateway(pairing, directory, upstream, ui_url):
    """Serve the synthetic app identity over a pinned local TLS connection."""
    context, pin = certificate(directory, pairing.instance_id)
    pairing.fingerprint = pin
    runner = web.AppRunner(connection_app(pairing, TOKEN, upstream, ui_url))
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context).start()
        yield PinnedEndpoint(runner.addresses[0][1], pin)
    finally:
        await runner.cleanup()


@asynccontextmanager
async def unload_paired_entries(hass):
    """Stop each synthetic integration before the pinned test gateway closes."""
    try:
        yield
    finally:
        manager = hass.config_entries
        for entry in manager.async_entries(DOMAIN):
            async with entry.setup_lock:
                if entry.state is ConfigEntryState.LOADED:
                    await manager.async_unload(entry.entry_id, _lock=False)


async def wait_for_pairing(predicate, attempts):
    """Return once a HA-visible pairing effect arrives or its bounded wait expires."""
    for attempt in range(attempts + 1):
        if attempt:
            await asyncio.sleep(0.01)
        if observed := predicate():
            return observed
    raise AssertionError("Expected Home Assistant pairing effect did not arrive")


async def discover_zeroconf(hass, instance, port, pin):
    """Submit the advertised properties through HA's real discovery step."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "zeroconf"},
        data=SimpleNamespace(
            ip_address="127.0.0.1",
            port=port,
            properties={"instance_id": instance, "fingerprint": pin, "release": "0.2.0"},
        ),
    )
