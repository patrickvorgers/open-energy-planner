"""Verify real source-choice requests through native registry capture and app admission."""

import asyncio

import pytest

pytest.importorskip("homeassistant", reason="Run in the pinned real-HA test image")

from aiohttp import ClientSession
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.open_energy_planner.const import DOMAIN
from tests.custom_component.support.chain import TOKEN, configure_energy, running_chain


def test_scoped_metadata_requests_receive_only_supported_sensor_descriptors():
    """Apply the EV/thermal measurement gates before transmitting safe registry metadata."""

    async def configure_registry(hass, entry):
        """Create native registry descriptors and the configured Energy grid source."""
        area = ar.async_get(hass).async_create("Equipment area")
        devices = dr.async_get(hass)
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("demo", "catalogue-scope-fixture")},
            name="Fixture thermometer",
        )
        devices.async_update_device(device.id, name_by_user="Native thermometer", area_id=area.id)
        registry = er.async_get(hass)
        thermometer = registry.async_get_or_create(
            "sensor", "demo", "catalogue-scope-thermometer", device_id=device.id
        ).entity_id
        virtual = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "catalogue-scope-virtual",
            suggested_object_id="catalogue_scope_virtual",
        ).entity_id
        soc = "sensor.catalogue_scope_soc"
        unsupported = "sensor.catalogue_scope_kelvin"
        for identity, kind, unit in (
            ("sensor.grid", "power", "W"),
            ("sensor.import", "energy", "kWh"),
            (thermometer, "temperature", "°C"),
            (soc, "battery", "%"),
            (unsupported, "temperature", "K"),
            (virtual, "power", "W"),
        ):
            hass.states.async_set(
                identity,
                "32",
                {
                    "device_class": kind,
                    "unit_of_measurement": unit,
                    "private": "hidden",
                    **({"state_class": "total_increasing"} if kind == "energy" else {}),
                },
            )
        await configure_energy(
            hass,
            entry,
            [{"type": "grid", "stat_energy_from": "sensor.import", "stat_rate": "sensor.grid"}],
        )
        return area.id, thermometer, soc, unsupported, virtual

    async def scenario():
        """Use the live app's request and peer endpoints with actual HA states and registries."""
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            entry,
            url,
            _,
        ):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            area_id, thermometer, soc, unsupported, virtual = await configure_registry(hass, entry)
            async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
                for scope in ("ev", "thermal"):
                    async with session.post(
                        f"{url}/v1/ha/source-choices/{scope}", json={}
                    ) as response:
                        assert response.status == 200
                        assert (await response.json())["pending"]
                await coordinator.sync()
                for scope, candidate, excluded in (
                    ("ev", soc, thermometer),
                    ("thermal", thermometer, soc),
                ):
                    async with session.get(f"{url}/v1/ha/source-choices/{scope}") as response:
                        assert response.status == 200
                        result = await response.json()
                    assert not result["pending"] and not result["failed"]
                    rows = {row["entity_id"]: row for row in result["catalogue"]["entities"]}
                    assert {candidate, "sensor.grid"} <= rows.keys()
                    assert {excluded, unsupported, virtual}.isdisjoint(rows)
                    assert {"state", "attributes", "private"}.isdisjoint(rows[candidate])
                    if scope == "thermal":
                        assert rows[candidate]["area_id"] == area_id
                        assert rows[candidate]["device_name"] == "Native thermometer"
                        assert rows[candidate]["unit"] == "°C"

    asyncio.run(scenario())
