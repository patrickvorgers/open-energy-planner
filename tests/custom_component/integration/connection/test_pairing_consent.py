"""Exercise the actual standalone consent and administrator bootstrap flows."""

import asyncio
import json
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)

from aiohttp import ClientSession, web
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import device_registry as dr

from custom_components.open_energy_planner.const import DOMAIN
from custom_components.open_energy_planner.supervisor import supervisor_link
from open_energy_planner.pairing import Pairing
from tests.custom_component.integration.connection.pairing_test_support import (
    discover_zeroconf,
    pinned_gateway,
    unload_paired_entries,
    wait_for_pairing,
)
from tests.custom_component.support.chain import TOKEN, running_chain


async def _standalone_consent(hass, entry, pairing, endpoint):
    """Verify consent migrates the existing entry and rejects a conflicting advertised pin."""
    result = await discover_zeroconf(hass, pairing.instance_id, endpoint.port, endpoint.pin)
    assert result["type"] == "progress"
    await wait_for_pairing(lambda: pairing.pending, 100)
    candidate = pairing.summary()["pending"][0]
    assert candidate["verification"] == result["description_placeholders"]["verification"]
    assert "fingerprint" not in entry.data
    await pairing.approve(candidate["request_id"])
    await wait_for_pairing(lambda: entry.data.get("fingerprint"), 700)
    assert entry.data["fingerprint"] == endpoint.pin
    assert urlsplit(entry.data["url"]).scheme == "https"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert pairing.authorized("Bearer " + entry.data["token"])
    await wait_for_pairing(
        lambda: (
            not any(
                item["flow_id"] == result["flow_id"]
                for item in hass.config_entries.flow.async_progress()
            )
        ),
        100,
    )
    changed = await discover_zeroconf(hass, pairing.instance_id, endpoint.port, "a" * 64)
    assert changed["reason"] == "identity_changed"
    assert entry.data["fingerprint"] == endpoint.pin


async def _standalone_reauth(hass, entry, pairing, pin):
    """Verify revocation starts fresh consent while retaining the original identity."""
    previous_token = entry.data["token"]
    await pairing.reset()
    entry.async_start_reauth(hass)
    await wait_for_pairing(lambda: pairing.pending, 700)
    candidate = pairing.summary()["pending"][0]
    await pairing.approve(candidate["request_id"])
    await wait_for_pairing(lambda: entry.data["token"] != previous_token, 400)
    assert entry.data["token"] != previous_token
    assert entry.data["fingerprint"] == pin
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert pairing.authorized("Bearer " + entry.data["token"])


def test_discovery_pairs_after_app_consent_and_migrates_existing_entry(tmp_path):
    """Actual HA discovery waits for app consent, then migrates the same entry to pinned TLS."""

    async def scenario():
        """Use a real TLS listener and HA progress flow with no copied credential."""
        async with running_chain() as (hass, entry, upstream, _root):
            async with (
                ClientSession() as client,
                client.get(
                    upstream + "/v1/snapshot", headers={"Authorization": "Bearer " + TOKEN}
                ) as response,
            ):
                instance = (await response.json())["instance_id"]
            pairing = Pairing(tmp_path, instance)
            async with (
                pinned_gateway(pairing, tmp_path, upstream, upstream + "/setup") as endpoint,
                unload_paired_entries(hass),
            ):
                await _standalone_consent(hass, entry, pairing, endpoint)
                await _standalone_reauth(hass, entry, pairing, endpoint.pin)

    asyncio.run(scenario())


async def _configure_catalogue_probe(hass):
    """Expose an actual configured Energy power source to the new HA connection."""
    from homeassistant.components.energy.data import async_get_manager

    power = "sensor.pairing_catalogue_probe"
    cumulative = "sensor.pairing_catalogue_energy"
    hass.states.async_set(
        power,
        125,
        {"unit_of_measurement": "W", "device_class": "power", "state_class": "measurement"},
    )
    hass.states.async_set(
        cumulative,
        12,
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        },
    )
    manager = await async_get_manager(hass)
    await manager.async_update(
        {
            "energy_sources": [
                {"type": "grid", "stat_energy_from": cumulative, "stat_rate": power},
            ],
            "device_consumption": [],
        }
    )
    return power


def test_discovery_consent_reaches_authenticated_catalogue(tmp_path, monkeypatch):
    """The paired TLS entry must publish a real catalogue through its newly authorized connection."""
    from tests.custom_component.integration.connection import pairing_test_support

    original_gateway = pairing_test_support.connection_app
    accepted = []

    @web.middleware
    async def record_catalogue(request, handler):
        """Collect successful catalogue traffic observed at the test TLS gateway."""
        response = await handler(request)
        if (request.method, request.path, response.status) == ("POST", "/v1/ha/catalogue", 200):
            result = json.loads(response.body)
            if result.get("accepted") is True:
                accepted.append(await request.json())
        return response

    def observed_gateway(*arguments):
        """Add a recorder without changing authorization or forwarding decisions."""
        app = original_gateway(*arguments)
        app.middlewares.append(record_catalogue)
        return app

    monkeypatch.setattr(pairing_test_support, "connection_app", observed_gateway)

    async def scenario():
        """Use actual consent, entry setup, service synchronization and metadata publication."""
        async with running_chain(live=True) as (hass, entry, upstream, _root):
            sensor = await _configure_catalogue_probe(hass)
            header = {"Authorization": "Bearer " + TOKEN}
            async with (
                ClientSession() as client,
                client.get(upstream + "/v1/snapshot", headers=header) as response,
            ):
                instance = (await response.json())["instance_id"]
            pairing = Pairing(tmp_path, instance)
            async with (
                pinned_gateway(pairing, tmp_path, upstream, upstream + "/setup") as endpoint,
                unload_paired_entries(hass),
            ):
                assert not accepted
                await _standalone_consent(hass, entry, pairing, endpoint)
                catalogue = (await wait_for_pairing(lambda: accepted, 700))[0]
                assert sensor in {entry["entity_id"] for entry in catalogue["entities"]}
                async with (
                    ClientSession() as client,
                    client.get(upstream + "/v1/setup", headers=header) as response,
                ):
                    assert response.status == 200
                    setup = await response.json()
                assert not setup["catalogue"]["stale"]
                assert setup["catalogue"]["data"] == catalogue
                assert catalogue["suggestions"]["grid_power_entities"] == [sensor]

    asyncio.run(scenario())


def _supervisor_status(hass):
    """Find the status entity only once it reports the expected connection type."""
    status = next(
        (
            state
            for state in hass.states.async_all()
            if state.entity_id.endswith("open_energy_planner_status")
        ),
        None,
    )
    if status and status.attributes.get("connection_type") == "supervisor":
        return status
    return None


@dataclass(frozen=True)
class SupervisorRequest:
    """Hold one synthetic admin connection, its request body, and observed replies."""

    connection: SimpleNamespace
    body: dict[str, object]
    results: list[tuple]
    errors: list[tuple]


def _supervisor_request(pairing, endpoint):
    """Create the authorized callback state for bootstrap and recovery requests."""
    results, errors = [], []
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=True),
        send_result=lambda *args: results.append(args),
        send_error=lambda *args: errors.append(args),
    )
    body = {
        "id": 1,
        "type": "open_energy_planner/supervisor_link",
        "host": "127.0.0.1",
        "port": endpoint.port,
        "fingerprint": endpoint.pin,
        "instance_id": pairing.instance_id,
        "secret": pairing.supervisor_secret,
    }
    return SupervisorRequest(connection, body, results, errors)


async def _supervisor_consent(hass, entry, request, pairing):
    """Verify private bootstrap binds the existing or new entry and projects its HA status."""
    supervisor_link(hass, request.connection, request.body)
    await wait_for_pairing(lambda: request.results or request.errors, 200)
    await hass.async_block_till_done()
    assert request.results and not request.errors
    if entry is None:
        entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data["supervisor"] is True
    status = await wait_for_pairing(lambda: _supervisor_status(hass), 100)
    assert status.attributes["connection_type"] == "supervisor"
    assert entry.data["fingerprint"] == request.body["fingerprint"]
    assert entry.data["ui_url"] == "/app/test_oep"
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_ems"), entry.entry_id
    )
    assert device.configuration_url == "homeassistant://app/test_oep"
    assert pairing.authorized("Bearer " + entry.data["token"])
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert not pairing.pending
    return entry


async def _supervisor_reauth(hass, entry, request, pairing):
    """Verify administrator bootstrap recovers credentials and rejects invalid or unauthorized requests."""
    previous = entry.data["token"]
    await pairing.reset()
    supervisor_link(hass, request.connection, {**request.body, "id": 2})
    await wait_for_pairing(lambda: len(request.results) >= 2 or request.errors, 200)
    await hass.async_block_till_done()
    assert entry.data["token"] != previous
    assert pairing.authorized("Bearer " + entry.data["token"])
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    supervisor_link(hass, request.connection, {**request.body, "id": 3, "secret": "wrong"})
    await wait_for_pairing(lambda: request.errors, 200)
    assert request.errors[-1][1] == "link_failed"
    request.connection.user.is_admin = False
    with pytest.raises(Unauthorized):
        supervisor_link(hass, request.connection, {**request.body, "id": 4})


@pytest.mark.parametrize("existing", [True, False])
def test_authenticated_supervisor_bootstrap_migrates_without_user_steps(tmp_path, existing):
    """Real HA accepts private admin bootstrap and recovers revoked credentials without consent."""

    async def scenario():
        """Use the actual config flow and pinned TLS callback for creation or migration."""
        async with running_chain() as (hass, entry, upstream, _root):
            instance = entry.unique_id
            if not existing:
                await hass.config_entries.async_remove(entry.entry_id)
                await hass.async_block_till_done()
                assert not hass.config_entries.async_entries(DOMAIN)
            pairing = Pairing(tmp_path, instance)
            pairing.supervisor_secret = "private-authenticated-supervisor-proof"
            async with (
                pinned_gateway(pairing, tmp_path, upstream, "/app/test_oep") as endpoint,
                unload_paired_entries(hass),
            ):
                request = _supervisor_request(pairing, endpoint)
                entry = await _supervisor_consent(
                    hass, entry if existing else None, request, pairing
                )
                await _supervisor_reauth(hass, entry, request, pairing)

    asyncio.run(scenario())
