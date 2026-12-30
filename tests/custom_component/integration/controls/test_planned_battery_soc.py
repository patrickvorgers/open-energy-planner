"""Verify the battery SoC forecast through authenticated plan handoff and real HA entities."""

import asyncio
from datetime import timedelta

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)

from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.const import DOMAIN
from tests.custom_component.support.chain import find, running_chain
from tests.ha_contract.support.commands import accept_fixture, command_plan


def test_published_plan_exposes_its_battery_points():
    """Charging 0.25 kWh into the empty 1 kWh fixture yields 25%, then selling it yields 0%."""

    async def scenario():
        """Read the forecast entity after the integration accepts the app's original plan."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            sensor = find(hass, "battery_planned_state_of_charge")
            assert float(sensor.state) == 25
            assert sensor.attributes["icon"] == "mdi:battery-sync"
            assert sensor.attributes["unit_of_measurement"] == "%"
            assert sensor.attributes["zero_on_meter_requested"] is False
            first, second = sensor.attributes["forecast"][:2]
            assert first == {
                "end": coordinator.schedule.plan.steps[0].end.isoformat(),
                "soc": 25,
                "zero_on_meter_requested": False,
            }
            assert second["soc"] == 0
            assert dt_util.parse_datetime(second["end"]) - dt_util.parse_datetime(
                first["end"]
            ) == timedelta(minutes=15)

    asyncio.run(scenario())


def test_planned_soc_advances_independently_of_commands():
    """Update a numeric zero forecast at its own boundary and show future NoM without firing a command."""

    async def scenario():
        """Exercise unchanged controls, NoM transition and normal expiry on the virtual battery."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            now = dt_util.utcnow()
            plan = command_plan(now, powers=(0, None), seconds=60)
            plan["battery_soc"] = {
                "ends": [
                    (now + timedelta(seconds=seconds)).isoformat() for seconds in (30, 60, 120)
                ],
                "percent": {"battery": [40, 0, 20]},
            }
            accept_fixture(coordinator.schedule, plan, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            events = []
            hass.bus.async_listen(f"{DOMAIN}_command", events.append)
            entity = find(hass, "battery_planned_state_of_charge").entity_id
            assert coordinator.schedule.next_boundary(now) == now + timedelta(seconds=30)
            assert [
                point["zero_on_meter_requested"]
                for point in hass.states.get(entity).attributes["forecast"]
            ] == [False, False, True]
            coordinator.refresh(now + timedelta(seconds=30))
            await hass.async_block_till_done()
            assert float(hass.states.get(entity).state) == 0
            assert not events
            coordinator.refresh(now + timedelta(seconds=60))
            await hass.async_block_till_done()
            assert float(hass.states.get(entity).state) == 20
            assert hass.states.get(entity).attributes["zero_on_meter_requested"] is True
            assert len(events) == 1
            coordinator.refresh(now + timedelta(seconds=120))
            assert hass.states.get(entity).state == "unavailable"

    asyncio.run(scenario())


def test_expected_grid_power_advances_without_a_new_command():
    """The Grid entity shows positive import, negative export and zero during zero-grid control."""

    async def scenario():
        """Advance the actual HA entity across independently timed forecast and command boundaries."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            now = dt_util.utcnow()
            plan = command_plan(now, powers=(0, None), seconds=60)
            plan["grid_power"] = {
                "ends": [
                    (now + timedelta(seconds=seconds)).isoformat() for seconds in (30, 60, 120)
                ],
                "watts": [300, -150, -5],
            }
            accept_fixture(coordinator.schedule, plan, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            entity_id = find(hass, "grid_power_target").entity_id
            assert hass.states.get(entity_id).state == "300"
            assert hass.states.get(entity_id).attributes["icon"] == "mdi:transmission-tower-import"
            assert hass.states.get(entity_id).attributes["applicable"] is False
            events = []
            hass.bus.async_listen(f"{DOMAIN}_command", events.append)

            coordinator.refresh(now + timedelta(seconds=30))
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).state == "-150"
            assert hass.states.get(entity_id).attributes["icon"] == "mdi:transmission-tower-export"
            assert not events

            coordinator.refresh(now + timedelta(seconds=60))
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).state == "0"
            assert hass.states.get(entity_id).attributes["icon"] == "mdi:meter-electric"
            assert hass.states.get(entity_id).attributes["applicable"] is True
            assert len(events) == 1

            coordinator.refresh(now + timedelta(seconds=120))
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).state == "unavailable"

    asyncio.run(scenario())
