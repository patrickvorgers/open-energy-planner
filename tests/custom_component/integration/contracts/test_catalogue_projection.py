"""Prove native HA registry fields and source-choice scope at their real entry points."""

import asyncio

import pytest

pytest.importorskip("homeassistant", reason="Run in the pinned real-HA test image")

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.open_energy_planner import catalogue
from tests.custom_component.support.chain import running_chain


def test_registry_metadata_uses_the_physical_name_and_most_specific_area():
    """Project linked user labels and registry-only metadata without writing a source state."""

    async def scenario():
        """Use the actual device and entity registries and an unreported power meter."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            areas = ar.async_get(hass)
            device_area = areas.async_create("Fixture installation area")
            entity_area = areas.async_create("Fixture meter area")
            devices = dr.async_get(hass)
            device = devices.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={("demo", "catalogue-metadata-fixture")},
                name="Provider device name",
            )
            devices.async_update_device(
                device.id, name_by_user="Native alias", area_id=device_area.id
            )
            entities = er.async_get(hass)
            meter = entities.async_get_or_create(
                "sensor", "demo", "catalogue-metadata-fixture", device_id=device.id
            )
            entities.async_update_entity(
                meter.entity_id, name="Named meter", area_id=entity_area.id
            )
            snapshot = await catalogue.setup_catalogue(
                hass, selected={meter.entity_id}, include_history=False
            )
            [row] = snapshot["entities"]
            assert row["entity_id"] == meter.entity_id
            assert row["device_id"] == device.id
            assert row["device_name"] == "Native alias"
            assert row["area_id"] == entity_area.id
            assert row["integration_domain"] == "demo"
            assert {"state", "attributes", "integration_id"}.isdisjoint(row)
            assert hass.states.get(meter.entity_id) is None

    asyncio.run(scenario())
