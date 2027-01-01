"""Native Recorder evidence for appliance profiles and HA controls."""

from datetime import timedelta

import pytest
from aiohttp import ClientSession
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.appliance_history import synchronize
from custom_components.open_energy_planner.appliances import consumer_identity
from custom_components.open_energy_planner.catalogue import setup_catalogue
from custom_components.open_energy_planner.const import DOMAIN
from script.provisioning.automations import simulator_automation
from test_environment.oep_test_fixture.dishwasher import DATA_KEY, setup_dishwasher
from tests.custom_component.support.chain import TOKEN, configure_energy


async def configure_shiftable_dishwasher(hass, entry, url):
    """Publish the fixture dishwasher and select it through the app."""
    hass.states.async_set(
        "sensor.appliance_grid", 0, {"device_class": "power", "unit_of_measurement": "W"}
    )
    hass.states.async_set(
        "sensor.appliance_import",
        100,
        {
            "device_class": "energy",
            "state_class": "total_increasing",
            "unit_of_measurement": "kWh",
        },
    )
    await configure_energy(
        hass,
        entry,
        [
            {
                "type": "grid",
                "stat_energy_from": "sensor.appliance_import",
                "stat_rate": "sensor.appliance_grid",
            }
        ],
    )
    await setup_dishwasher(hass, entry)
    entry.runtime_data.catalogue_sent = None
    await entry.runtime_data.sync()
    await hass.async_block_till_done()
    entity = hass.data[DATA_KEY]["ids"]["energy"]
    async with ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as session:
        async with session.get(url + "/v1/consumers") as response:
            consumers = await response.json()
        async with session.put(
            url + "/v1/consumers",
            json={
                "expected_version": consumers["version"],
                "selected": [{"entity_id": entity, "weather_sensitive": False}],
            },
        ) as response:
            assert response.status == 200, await response.text()
        async with session.post(
            url + "/v1/appliances/device", json={"entity_id": entity, "shiftable": True}
        ) as response:
            assert response.status == 200, await response.text()
    await entry.runtime_data.sync()
    await hass.async_block_till_done()
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id + "_" + consumer_identity(entity)), entry.entry_id
    )
    assert device and device.name == "Test dishwasher"
    return entity, device


async def assert_dishwasher_cycle_measurements(hass, entry, entity, device, end):
    """Verify the learned cycle and its native HA measurements."""
    start = end - timedelta(hours=2)
    result = await hass.services.async_call(
        DOMAIN,
        "appliance_record_cycle",
        {
            "device_id": device.id,
            "cycle_id": "completed-night",
            "started_at": start.isoformat(),
            "completed_at": end.isoformat(),
        },
        blocking=True,
        return_response=True,
    )
    learned = result["appliances"]["devices"][0]["profile"]
    assert learned["phase_seconds"] == 300
    assert learned["power_w"] == pytest.approx(
        [power for power in [1800, 80, 80, 0, 80, 1200, 80, 0] for _ in range(3)]
    )
    assert learned["samples"] == 1 and learned["evidence"] == "synthetic"
    await hass.async_block_till_done()
    from homeassistant.helpers import entity_registry as er

    energy_entity = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, entry.entry_id + "_" + consumer_identity(entity) + "_cycle_energy"
    )
    assert energy_entity is not None
    assert float(hass.states.get(energy_entity).state) == pytest.approx(0.83)
    assert "Test dishwasher" in hass.states.get(energy_entity).name
    duration_entity = er.async_get(hass).async_get_entity_id(
        "sensor",
        DOMAIN,
        entry.entry_id + "_" + consumer_identity(entity) + "_cycle_duration",
    )
    assert hass.states.get(duration_entity).state == "120.0"
    assert hass.states.get(duration_entity).attributes["unit_of_measurement"] == "min"


async def submit_dishwasher_task(hass, entry, entity, device):
    """Set the native deadline and verify duplicate presses preserve one task."""
    date_entity = er.async_get(hass).async_get_entity_id(
        "date",
        DOMAIN,
        entry.entry_id + "_" + consumer_identity(entity) + "_finish_date",
    )
    ready_entity = er.async_get(hass).async_get_entity_id(
        "button",
        DOMAIN,
        entry.entry_id + "_" + consumer_identity(entity) + "_ready_for_planning",
    )
    time_entity = er.async_get(hass).async_get_entity_id(
        "time", DOMAIN, entry.entry_id + "_" + consumer_identity(entity) + "_finish_time"
    )
    assert date_entity and time_entity and ready_entity
    cancel_entity = er.async_get(hass).async_get_entity_id(
        "button",
        DOMAIN,
        entry.entry_id + "_" + consumer_identity(entity) + "_cancel_planning",
    )
    assert cancel_entity and hass.states.get(cancel_entity).state == "unavailable"
    assert er.async_get(hass).async_get(date_entity).device_id == device.id
    assert er.async_get(hass).async_get(ready_entity).device_id == device.id
    assert hass.states.get(ready_entity).state == "unavailable"
    deadline = (dt_util.utcnow() + timedelta(hours=5)).replace(microsecond=0)
    local_deadline = dt_util.as_local(deadline)
    await hass.services.async_call(
        "date",
        "set_value",
        {"entity_id": date_entity, "date": local_deadline.date().isoformat()},
        blocking=True,
    )
    assert hass.states.get(ready_entity).state == "unavailable"
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": time_entity, "time": local_deadline.time().isoformat()},
        blocking=True,
    )
    assert hass.states.get(date_entity).state == local_deadline.date().isoformat()
    assert hass.states.get(time_entity).state == local_deadline.time().isoformat()
    assert hass.states.get(ready_entity).state != "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": ready_entity}, blocking=True)
    accepted_task = entry.runtime_data.appliances["devices"][0]["task"]
    assert dt_util.parse_datetime(accepted_task["deadline"]) == deadline
    assert accepted_task["status"] in (
        "pending",
        "scheduled",
        "forecast_not_ready",
        "deadline_not_achievable",
    )
    assert hass.states.get(ready_entity).state == "unavailable"
    assert hass.states.get(date_entity).state == "unavailable"
    assert hass.states.get(time_entity).state == "unavailable"
    assert hass.states.get(cancel_entity).state != "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": ready_entity}, blocking=True)
    assert entry.runtime_data.appliances["devices"][0]["task"]["id"] == accepted_task["id"]
    return date_entity, ready_entity, time_entity, cancel_entity, accepted_task


async def assert_stale_automation_does_not_start_dishwasher(hass, device):
    """Exercise the simulator automation with a stale request."""
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "alias": "Dishwasher OEP acceptance",
                    **simulator_automation(
                        "appliance",
                        appliance=device.id,
                        start_action=[{"action": "oep_test_fixture.dishwasher_start"}],
                        started_trigger=[
                            {
                                "trigger": "state",
                                "entity_id": "sensor.oep_test_dishwasher_status",
                                "to": "running",
                            }
                        ],
                        completed_trigger=[
                            {
                                "trigger": "state",
                                "entity_id": "sensor.oep_test_dishwasher_status",
                                "to": "completed",
                            }
                        ],
                        cancel_action=[{"action": "oep_test_fixture.dishwasher_cancel"}],
                        cancelled_trigger=[
                            {
                                "trigger": "state",
                                "entity_id": "sensor.oep_test_dishwasher_status",
                                "to": "cancelled",
                            }
                        ],
                    ),
                }
            ]
        },
    )
    await hass.async_block_till_done()
    assert hass.states.get("automation.dishwasher_oep_acceptance").state == "on"
    hass.bus.async_fire(
        DOMAIN + "_appliance_request",
        {"device_id": device.id, "task_id": "stale", "attempt_id": "stale"},
    )
    await hass.async_block_till_done()
    assert hass.data[DATA_KEY]["starts"] == 0


async def assert_dishwasher_cancellation(
    hass, entry, device, date_entity, ready_entity, cancel_entity, accepted_task
):
    """Verify simulated hardware and native planning cancellation."""
    # Explicit fixture-only controls prove cancellation survives advancing past the old delayed start.
    await hass.services.async_call(
        "oep_test_fixture", "dishwasher_options", {"delay_seconds": 600}, blocking=True
    )
    await hass.services.async_call("oep_test_fixture", "dishwasher_start", {}, blocking=True)
    await hass.services.async_call("oep_test_fixture", "dishwasher_cancel", {}, blocking=True)
    await hass.services.async_call(
        "oep_test_fixture", "dishwasher_advance", {"seconds": 7200}, blocking=True
    )
    assert hass.states.get("sensor.oep_test_dishwasher_status").state == "cancelled"
    assert hass.data[DATA_KEY]["data"]["progress"] == 0
    cancellations = []
    hass.bus.async_listen(
        DOMAIN + "_appliance_cancelled", lambda event: cancellations.append(event.data)
    )
    await hass.services.async_call("button", "press", {"entity_id": cancel_entity}, blocking=True)
    assert entry.runtime_data.appliances["devices"][0]["task"]["status"] == "cancelled"
    assert hass.states.get(date_entity).state != "unavailable"
    assert hass.states.get(ready_entity).state != "unavailable"
    assert hass.states.get(cancel_entity).state == "unavailable"
    await entry.runtime_data.sync()
    await hass.async_block_till_done()
    assert len(cancellations) == 1
    assert cancellations[0]["task_id"] == accepted_task["id"]
    assert cancellations[0]["device_id"] == device.id


async def assert_dishwasher_controls_removed(
    hass, entry, url, entity, device, date_entity, time_entity, ready_entity, cancel_entity
):
    """Confirm disabling planning removes controls and retains the device."""
    async with (
        ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as session,
        session.post(
            url + "/v1/appliances/device", json={"entity_id": entity, "shiftable": False}
        ) as response,
    ):
        assert response.status == 200
    await entry.runtime_data.sync()
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(date_entity) is None
    assert er.async_get(hass).async_get(time_entity) is None
    assert er.async_get(hass).async_get(ready_entity) is None
    assert er.async_get(hass).async_get(cancel_entity) is None
    assert dr.async_get(hass).async_get(device.id) is not None


async def configure_hourly_washer(hass, entry, entity, power):
    """Register the appliance and its grid with Energy Dashboard."""
    hass.states.async_set(
        entity,
        50,
        {
            "device_class": "energy",
            "state_class": "total_increasing",
            "unit_of_measurement": "kWh",
            "synthetic": True,
        },
    )
    hass.states.async_set(
        power,
        0,
        {
            "device_class": "power",
            "state_class": "measurement",
            "unit_of_measurement": "kW",
            "synthetic": True,
        },
    )
    hass.states.async_set(
        "sensor.history_grid_power",
        0,
        {"device_class": "power", "state_class": "measurement", "unit_of_measurement": "W"},
    )
    hass.states.async_set(
        "sensor.history_grid_import",
        100,
        {
            "device_class": "energy",
            "state_class": "total_increasing",
            "unit_of_measurement": "kWh",
        },
    )
    await configure_energy(
        hass,
        entry,
        [
            {
                "type": "grid",
                "stat_energy_from": "sensor.history_grid_import",
                "stat_rate": "sensor.history_grid_power",
            }
        ],
    )
    manager = await async_get_manager(hass)
    await manager.async_update(
        {"device_consumption": [{"stat_consumption": entity, "stat_rate": power}]}
    )


async def seed_hourly_washer_history(hass, entity, power):
    """Import the two completed cycles as genuine hourly Recorder rows."""
    start = (dt_util.utcnow() - timedelta(days=12)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    powers = [0, 0, 0.5, 0, 0, 1, 0]
    total, energies = 1000, []
    for mean in powers:
        total += mean * 1000
        energies.append(total)
    for identity, unit, kind, sums in (
        (entity, "Wh", "energy", True),
        (power, "kW", "power", False),
    ):
        async_import_statistics(
            hass,
            {
                "statistic_id": identity,
                "source": "recorder",
                "name": "Old washer",
                "has_sum": sums,
                "mean_type": StatisticMeanType.NONE if sums else StatisticMeanType.ARITHMETIC,
                "unit_of_measurement": unit,
                "unit_class": kind,
            },
            [
                {
                    "start": start + timedelta(hours=index),
                    **(
                        {"sum": energies[index], "state": energies[index]}
                        if sums
                        else {"mean": value, "min": value, "max": value}
                    ),
                }
                for index, value in enumerate(powers)
            ],
        )
    await get_instance(hass).async_block_till_done()


async def select_hourly_washer(hass, coordinator, entity, power):
    """Select the discovered wash-load meter for app planning."""
    await coordinator.client.request("POST", "/v1/ha/catalogue", await setup_catalogue(hass))
    consumers = await coordinator.client.request("GET", "/v1/consumers")
    assert (
        next(row for row in consumers["options"] if row["entity_id"] == entity)["power_entity"]
        == power
    )
    await coordinator.client.request(
        "PUT",
        "/v1/consumers",
        {
            "expected_version": consumers["version"],
            "selected": [{"entity_id": entity, "weather_sensitive": False}],
        },
    )
    coordinator.consumer_forecasts = await coordinator.client.request("GET", "/v1/consumers")


async def assert_specialist_ownership_excludes_washer(
    monkeypatch, coordinator, entity, power, reads
):
    """Keep EV and thermal meters out of appliance discovery."""
    original_request = coordinator.client.request
    excluded_owner = [None]

    async def authoritative_membership(method, path, body=None):
        """Project specialist ownership through the genuine API response boundary."""
        result = await original_request(method, path, body)
        if path == "/v1/consumers?view=settings" and excluded_owner[0]:
            result[excluded_owner[0]] = [entity]
        return result

    monkeypatch.setattr(coordinator.client, "request", authoritative_membership)
    for owner in ("charging_meters", "thermal_meters"):
        excluded_owner[0] = owner
        await synchronize(coordinator)
        await coordinator.appliance_history_task
        assert (entity, power) not in coordinator.appliance_history_attempts
        assert not reads
        assert not (await coordinator.client.request("GET", "/v1/appliances"))["devices"]
        excluded_owner[0] = None


async def assert_hourly_backlog_admitted(coordinator, fine_fault, reads):
    """Verify provisional learning survives fine-history faults."""
    await synchronize(coordinator)
    await coordinator.appliance_history_task
    document = await coordinator.client.request("GET", "/v1/appliances")
    [row] = document["devices"]
    assert row["profile_kind"] == "Historical estimate"
    assert row["learning_status"] == "provisional"
    assert row["hourly_profile"]["samples"] == 2
    assert row["hourly_synthetic"] is True
    assert row["profile"]["evidence"] == "hourly_estimate"
    assert sum(row["profile"]["power_w"]) / 4000 == pytest.approx(0.75, abs=0.001)
    assert row["history_import"]["phase"] == "processing"
    # Each pass handles one week fairly. A second pass finishes this twelve-day backlog.
    from custom_components.open_energy_planner.appliance_history import (
        HistorySource,
        _learning_step,
        historical,
    )

    source = HistorySource(
        (row["entity_id"], row["power_entity"]),
        True,
        dt_util.utcnow().replace(minute=0, second=0, microsecond=0),
    )
    result = await _learning_step(historical(coordinator, row, source, daily=True))
    assert (result is None) is (fine_fault is not None)
    row = (await coordinator.client.request("GET", "/v1/appliances"))["devices"][0]
    assert row["history_import"]["phase"] == "complete"
    assert row["history_import"]["usable_intervals"] == 6
    if fine_fault is None:
        assert row["learning_history"]["usable_intervals"] == 0
    else:
        assert "learning_history" not in row
    assert not row["shiftable"] and row["task"] is None
    assert ("day", 60) in reads
    assert ("hour", 20) in reads and ("5minute", 20) in reads
