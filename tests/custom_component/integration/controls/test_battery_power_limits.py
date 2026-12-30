"""Verify the battery's live power caps on an isolated Home Assistant installation."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant", reason="Run the real Home Assistant integration suite")

from homeassistant.helpers import entity_registry as er
from homeassistant.util.dt import utcnow

from custom_components.open_energy_planner.command_projection import command_event
from custom_components.open_energy_planner.const import DOMAIN
from custom_components.open_energy_planner.service_projection import service_devices
from open_energy_planner.installation.api import catalogue
from open_energy_planner.installation.model import InstalledBattery
from tests.custom_component.support.chain import replan_isolated, running_chain
from tests.ha_contract.support.commands import accept_fixture, command_plan


@pytest.mark.parametrize("surplus", (False, True))
def test_battery_power_limits_track_measured_soc_without_replacing_the_plan(surplus):
    """Publish tighter whole-watt limits at each real SoC transition under one following plan."""

    async def scenario():
        """Run the app catalogue through protocol admission and observe the resulting HA entities."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            battery = InstalledBattery(
                "battery",
                "inverter-1",
                "sensor.live_battery_soc",
                "sensor.power",
                5,
                1000,
                1000,
                minimum_soc=10,
                maximum_soc=99,
                can_follow_grid=True,
                charge_soc_limits=({"soc_percent": 90, "power_w": 300.8},),
                discharge_soc_limits=({"soc_percent": 20, "power_w": 150.8},),
            )
            inverter = SimpleNamespace(
                inverter_id="inverter-1", ac_limit_w=1000, efficiency=0.96, hybrid=False
            )
            store = SimpleNamespace(
                current=SimpleNamespace(batteries=(battery,), inverters=(inverter,))
            )
            coordinator.devices = service_devices(
                catalogue(store, SimpleNamespace(configuration=None))
            )
            now = utcnow()
            command, expected_mode = _following_plan(now, surplus)
            accept_fixture(coordinator.schedule, command, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            registry = er.async_get(hass)
            charge, discharge, mode = (
                registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_unit_battery_{key}"
                )
                for key in ("effective_charge_limit", "effective_discharge_limit", "mode")
            )
            assert (
                hass.states.get(charge)
                .attributes["friendly_name"]
                .endswith("Effective charge power limit")
            )
            assert (
                hass.states.get(discharge)
                .attributes["friendly_name"]
                .endswith("Effective discharge power limit")
            )
            _assert_following_authority(hass, entry, mode, surplus)
            plan = coordinator.schedule.plan
            assert plan is not None
            assert hass.states.get(charge).state == "unavailable"
            assert hass.states.get(discharge).state == "unavailable"
            for soc, charge_w, discharge_w in (
                (89, "1000", "1000"),
                (90, "300", "1000"),
                (99, "0", "1000"),
                (20, "1000", "150"),
                (10, "1000", "0"),
                ("unavailable", "unavailable", "unavailable"),
                (91, "300", "1000"),
            ):
                hass.states.async_set("sensor.live_battery_soc", soc, {"unit_of_measurement": "%"})
                await hass.async_block_till_done()
                assert hass.states.get(charge).state == charge_w
                assert hass.states.get(discharge).state == discharge_w
                assert hass.states.get(mode).state == expected_mode
                assert coordinator.schedule.plan is plan
            hass.states.async_set("sensor.live_battery_soc", 90, {"unit_of_measurement": "W"})
            await hass.async_block_till_done()
            assert hass.states.get(charge).state == "unavailable"
            assert hass.states.get(discharge).state == "unavailable"

            store.current.batteries = (replace(battery, soc_entity="sensor.rebound_battery_soc"),)
            coordinator.devices = service_devices(
                catalogue(store, SimpleNamespace(configuration=None))
            )
            coordinator.refresh(utcnow())
            hass.states.async_set("sensor.rebound_battery_soc", 90, {"unit_of_measurement": "%"})
            await hass.async_block_till_done()
            assert hass.states.get(charge).state == "300"
            hass.states.async_set("sensor.live_battery_soc", 40, {"unit_of_measurement": "%"})
            await hass.async_block_till_done()
            assert hass.states.get(charge).state == "300"
            assert coordinator.schedule.plan is plan

    asyncio.run(scenario())


def _following_plan(now, surplus):
    """Supply normal following or the distinct charge-only wire contract."""
    command = command_plan(now, powers=(None,))
    if not surplus:
        return command, "follow_grid_target"
    step = command["steps"][0]
    step["grid_control_mode"] = "solar_surplus"
    step["devices"]["battery"].update(mode="follow_solar_surplus", fallback_power_w=-400)
    return command, "fixed_power"


@pytest.mark.parametrize(
    ("power", "objective", "source", "destination", "charge_cap", "discharge_cap"),
    [
        (0, None, "disabled", "disabled", 0, 0),
        (-500, None, "grid_allowed", "disabled", 500, 0),
        (500, None, "disabled", "self_consumption_only", 0, 500),
        (500, None, "disabled", "export_allowed", 0, 500),
        (None, "follow_grid_target", "surplus_only", "self_consumption_only", 500, 500),
        (None, "charge_from_surplus", "surplus_only", "disabled", 400, 0),
    ],
    ids=("idle", "grid-charge", "home-discharge", "export", "zero-grid", "surplus"),
)
def test_explicit_battery_sensors_and_event_are_published_and_withdrawn(
    power, objective, source, destination, charge_cap, discharge_cap
):
    """Expose the accepted permissions and target in the individual sensors and event."""

    async def scenario():
        """Use a real HA entity registry and active schedule."""
        async with running_chain() as (hass, entry, _app_url, _runtime_root):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            now = utcnow()
            document = command_plan(now, powers=(power or 0,))
            mode = "dynamic_power" if objective else "fixed_power"
            instruction = {
                "mode": mode,
                "power_w": power,
                "objective": objective,
                "charge_source": source,
                "discharge_destination": destination,
                "charge_limit_w": charge_cap,
                "discharge_limit_w": discharge_cap,
            }
            step = document["steps"][0]
            step["grid_control_mode"] = (
                "zero_grid" if objective == "follow_grid_target" else "inactive"
            )
            step["devices"]["battery"].update(instruction)
            accept_fixture(coordinator.schedule, document, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()

            def read(key):
                """Resolve the actual integration entity for this battery."""
                entity_id = er.async_get(hass).async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_unit_battery_{key}"
                )
                return hass.states.get(entity_id)

            assert read("mode").state == mode
            assert read("objective").state == (objective or "not_applicable")
            target = read("power")
            assert target.state == str(power if power is not None else 0)
            assert target.attributes["applicable"] is (power is not None)
            assert read("charge_source").state == source
            assert read("discharge_destination").state == destination
            assert read("charge_limit_w").state == str(charge_cap)
            assert read("discharge_limit_w").state == str(discharge_cap)
            event = command_event(coordinator)["devices"]["battery"]
            assert {key: event[key] for key in instruction} == instruction

            coordinator.schedule.pause(now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            assert read("mode").state == "unavailable"
            assert read("objective").state == "unavailable"
            assert read("power").state == "unavailable"
            assert read("discharge_destination").state == "unavailable"

    asyncio.run(scenario())


def _assert_following_authority(hass, entry, mode, surplus):
    """Keep the original automation inputs intact and expose an optional proposal."""
    registry = er.async_get(hass)
    zero_grid = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_grid_zero_grid_requested"
    )
    grid_mode = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_grid_mode")
    power = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_unit_battery_power")
    expected = (
        ("off", "inactive", "-400", True, -400)
        if surplus
        else ("on", "zero_grid", "unknown", None, None)
    )
    zero_state, grid_state, power_state, proposal, event_power = expected
    assert hass.states.get(zero_grid).state == zero_state
    assert hass.states.get(grid_mode).state == grid_state
    assert hass.states.get(mode).attributes.get("solar_surplus") is proposal
    assert hass.states.get(grid_mode).attributes.get("solar_surplus") is proposal
    assert hass.states.get(power).state == power_state
    assert hass.states.get(power).attributes["applicable"] is surplus
    event = command_event(entry.runtime_data)
    assert event["grid_control_mode"] == grid_state
    assert event["devices"]["battery"]["power_w"] == event_power
    assert event["devices"]["battery"].get("solar_surplus") is proposal


def test_matching_updates_use_the_explicit_contract_without_a_local_option():
    """Expose a fresh command after a matched app and HA update without renewing an old receipt."""

    async def scenario():
        """Verify the real default route after loading the entry in Dutch."""
        async with running_chain() as (hass, entry, _app_url, _runtime_root):
            assert not entry.options
            hass.config.language = "nl"
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data
            assert not await coordinator.sync_plan()
            assert coordinator.schedule.plan is None
            await replan_isolated(coordinator.client)
            assert await coordinator.sync_plan()
            assert coordinator.schedule.plan.steps[0].command.devices[0].dispatch is not None
            registry = er.async_get(hass)
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_unit_battery_charge_source"
            )
            assert hass.states.get(entity_id).name.endswith("Laadbron")
            assert (
                registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_unit_battery_battery_command"
                )
                is None
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("old_wire", (False, True), ids=("no-projection", "legacy-packet"))
def test_legacy_archive_projection_waits_and_accepts_a_fresh_plan(monkeypatch, old_wire):
    """Keep the coordinator command-free when the server has no explicit dispatch evidence."""

    async def scenario():
        """Deliver a null projection once, then recover through the real app endpoint."""
        async with running_chain() as (_, entry, _app_url, _runtime_root):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            await asyncio.gather(coordinator.plan_watch_task, return_exceptions=True)
            coordinator.schedule.plan = None
            coordinator.schedule.document = None
            await replan_isolated(coordinator.client)
            request = coordinator.client.plan

            async def missing_dispatch(plan_id):
                """Match the null projection of an archived plan from before this feature."""
                response = await request(plan_id)
                if old_wire:
                    for step in response["plan"]["steps"]:
                        target = step["devices"]["battery"]
                        for field in (
                            "objective",
                            "charge_source",
                            "discharge_destination",
                            "charge_limit_w",
                            "discharge_limit_w",
                        ):
                            target.pop(field)
                    return response
                return {**response, "plan": None}

            with monkeypatch.context() as scoped:
                scoped.setattr(coordinator.client, "plan", missing_dispatch)
                assert not await coordinator.sync_plan()
                assert coordinator.schedule.plan is None
                assert coordinator.projection.command is None
                if not old_wire:
                    assert coordinator.issue != "synchronization_failed"
            assert await coordinator.sync_plan()
            assert coordinator.projection.command is not None

    asyncio.run(scenario())
