"""Exercise the documented tariffs through Home Assistant's real script engine."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import yaml
from aiohttp import ClientSession

pytest.importorskip("homeassistant")

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.tariff_scripts import TariffScriptBridge
from tests.custom_component.support.chain import TOKEN, running_chain


def test_documented_script_rates_cross_the_night_boundary(tmp_path):
    """Call the installed HA script with two UTC quarters and read the actual response."""

    async def scenario():
        """Use a temporary Home Assistant test instance and the documented script."""
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        script = yaml.safe_load(
            Path("docs/assets/oep-night-and-day-tariffs.yaml").read_text(encoding="utf-8")
        )
        timezone = dt_util.DEFAULT_TIME_ZONE
        dt_util.set_default_time_zone(ZoneInfo("Europe/Amsterdam"))
        try:
            assert await async_setup_component(
                hass, "script", {"script": {"oep_tariff_test": script}}
            )
            await hass.async_block_till_done()
            slots = [
                {"start": "2027-01-08T04:45:00+00:00", "end": "2027-01-08T05:00:00+00:00"},
                {"start": "2027-01-08T05:00:00+00:00", "end": "2027-01-08T05:15:00+00:00"},
            ]
            registry = entity_registry.async_get(hass)
            registry.async_update_entity(
                "script.oep_tariff_test", new_entity_id="script.renamed_tariff"
            )
            await hass.async_block_till_done()
            assert not hass.services.has_service("script", "renamed_tariff")
            bridge = TariffScriptBridge(hass)
            job = {
                "entity_id": "script.renamed_tariff",
                "start": slots[0]["start"],
                "end": slots[-1]["end"],
                "currency": "EUR",
            }
            reply = await bridge.call(job)
            assert await bridge.call({**job, "start": "2027-01-08T04:46:00+00:00"}) is None
            assert await bridge.call({**job, "end": "2027-01-08T05:15:00"}) is None

            client = AsyncMock()
            request_id = "a" * 32
            work = {"jobs": [{**job, "request_id": request_id}, {"request_id": []}]}
            bridge.start(work, client)
            await bridge.task
            client.request.assert_awaited_once_with(
                "POST", "/v1/ha/tariff-scripts", {"request_id": request_id, "response": reply}
            )
            previous_task = bridge.task
            bridge.start(work, client)
            assert bridge.task is previous_task
            assert reply == {
                # The fixed-rate template uses the Home Assistant currency.
                "prices": [
                    {**slots[0], "import": 0.18, "export": 0.08},
                    {**slots[1], "import": 0.27, "export": 0.08},
                ],
            }
        finally:
            dt_util.set_default_time_zone(timezone)
            await hass.async_stop(force=True)

    asyncio.run(scenario())


def test_paired_gateway_delivers_home_assistant_tariff_catalogue():
    """Publish the real integration currency and script names through the paired TLS gateway."""

    async def scenario():
        """Compare paired discovery with the unpaired app administrator route."""
        async with (
            running_chain(live=True, peer_gateway=True) as (hass, entry, url, _root),
            ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as session,
        ):
            hass.config.currency = "DKK"
            hass.states.async_set(
                "script.fixture_tariff", "off", {"friendly_name": "Fixture tariff"}
            )
            coordinator = entry.runtime_data
            await coordinator.tariff_scripts.transfer(True, (), coordinator.client)

            async with session.get(url + "/v1/contracts") as response:
                assert response.ok, await response.text()
                contract = await response.json()
            assert contract["home_assistant_currency"] == "DKK"
            assert {"entity_id": "script.fixture_tariff", "name": "Fixture tariff"} in contract[
                "tariff_scripts"
            ]

            async with session.post(
                url + "/v1/ha/tariff-scripts", json={"scripts": [], "currency": "EUR"}
            ) as response:
                assert response.status == 403

    asyncio.run(scenario())


async def _start_contract_script_test(session, url, entity, currency):
    """Queue the same manual test used by the contract editor."""
    async with session.get(url + "/v1/contracts") as response:
        version = (await response.json())["version"]
    async with session.post(
        url + "/v1/contracts/script-test",
        json={"entity_id": entity, "currency": currency, "expected_version": version},
    ) as response:
        assert response.ok, await response.text()
        return (await response.json())["request_id"]


def test_manual_tariff_test_wakes_paired_peer_once_without_service_poll(monkeypatch):
    """Wake through paired TLS while the service lock is held and deduplicate a competing offer."""

    async def scenario():
        async with (
            running_chain(live=True, peer_gateway=True) as (hass, entry, url, _root),
            ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as session,
        ):
            hass.config.currency = "EUR"
            script = yaml.safe_load(
                Path("docs/assets/oep-night-and-day-tariffs.yaml").read_text(encoding="utf-8")
            )
            assert await async_setup_component(hass, "script", {"script": {"wake_tariff": script}})
            await hass.async_block_till_done()
            coordinator = entry.runtime_data
            bridge = coordinator.tariff_scripts
            await bridge.transfer(True, (), coordinator.client)
            async with session.get(url + "/v1/ha/tariff-scripts/test/watch") as response:
                assert response.status == 403

            entered, release = asyncio.Event(), asyncio.Event()
            call = AsyncMock(side_effect=bridge.call)

            async def hold_action(job):
                """Allow the timer's matching offer to arrive while the real action is running."""
                entered.set()
                await release.wait()
                return await call(job)

            monkeypatch.setattr(bridge, "call", hold_action)
            async with coordinator.services_lock:
                test_id = await _start_contract_script_test(
                    session, url, "script.wake_tariff", "EUR"
                )
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    offered = (await coordinator.client.service_requests())["tariff_script_request"]
                    running = bridge.task
                    bridge.start(offered, coordinator.client)
                    assert bridge.task is running
                finally:
                    release.set()
                await asyncio.wait_for(running, 5)
                bridge.start({"jobs": []}, coordinator.client)
                bridge.start(offered, coordinator.client)
                assert bridge.task is running
                call.assert_awaited_once()
                async with session.get(url + "/v1/contracts/script-test/" + test_id) as response:
                    assert len((await response.json())["prices"]) == 4

    asyncio.run(scenario())
