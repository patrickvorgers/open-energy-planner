"""Verify real HA entities, command freshness, controls and safe state transitions."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)

from aiohttp import ClientSession, web
from homeassistant.components.energy.data import async_get_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.const import DOMAIN
from script.provisioning.automations import simulator_automation
from test_environment.oep_test_fixture.ev import DATA_KEY, setup_ev
from tests.app.ev.support.devices import CAR, OTHER_CAR, POINT
from tests.custom_component.support.chain import (
    COMPONENT,
    TOKEN,
    configure_energy,
    find,
    replan_isolated,
    running_chain,
    states,
)
from tests.ha_contract.support.commands import accept_fixture, command_plan


@dataclass(frozen=True)
class _FixtureEv:
    """Bind the simulated wallbox and registry to the running native entry."""

    hass: HomeAssistant
    entry: ConfigEntry

    @property
    def coordinator(self):
        """Return the installed integration coordinator for this entry."""
        return self.entry.runtime_data

    @property
    def fixture(self):
        """Read only the simulated vehicle and wallbox meters."""
        return self.hass.data[DATA_KEY]

    @property
    def registry(self):
        """Return the real HA entity registry."""
        return er.async_get(self.hass)

    def entity(self, domain, identity, key):
        """Resolve the virtual identity independently of HA-generated display names."""
        value = self.registry.async_get_entity_id(
            domain, DOMAIN, f"{self.entry.entry_id}_ev_{identity}_{key}"
        )
        assert value is not None
        return value


@dataclass(frozen=True)
class _ActiveEvPlan:
    """Keep the plan and entity identities used through cancellation and reconnect."""

    plan: dict
    now: datetime
    nonce: str
    permission: str
    power: str
    retained_battery: object


async def _seed_ev_fixture(hass, entry):
    """Register synthetic Recorder and EV sources for the test entry."""
    hass.states.async_set(
        "sensor.ev_grid", 0, {"unit_of_measurement": "W", "device_class": "power"}
    )
    hass.states.async_set(
        "sensor.ev_import",
        100,
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        },
    )
    await configure_energy(
        hass,
        entry,
        [
            {
                "type": "grid",
                "stat_energy_from": "sensor.ev_import",
                "stat_rate": "sensor.ev_grid",
            }
        ],
    )
    await setup_ev(hass, entry)


async def _configure_fixture_ev(native, url):
    """Load the live catalogue before committing both vehicle identities and the paired wallbox."""
    coordinator, hass, fixture = native.coordinator, native.hass, native.fixture
    async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
        async with session.post(url + "/v1/ha/source-choices/ev", json={}) as response:
            assert response.status == 200
            assert (await response.json())["pending"]
        await coordinator.sync()
        async with session.get(url + "/v1/ha/source-choices/ev") as response:
            assert response.status == 200
            choices = await response.json()
        assert not choices["pending"] and not choices["failed"]
        assert {car["soc"] for car in fixture["cars"]} <= {
            entity["entity_id"] for entity in choices["catalogue"]["entities"]
        }
        async with session.get(url + "/v1/ev") as response:
            state = await response.json()
        configuration = {
            "vehicles": [
                {
                    "id": vehicle_id,
                    "soc_entity": fixture["cars"][vehicle_index]["soc"],
                    "capacity_kwh": capacity_kwh,
                    "maximum_w": maximum_w,
                    "target_soc": 80,
                    "departure_time": "07:00",
                }
                for vehicle_index, (vehicle_id, capacity_kwh, maximum_w) in enumerate(
                    ((CAR, 60, 11000), (OTHER_CAR, 40, 7400))
                )
            ],
            "points": [
                {
                    "id": POINT,
                    "energy_entity": fixture["points"][0]["energy"],
                    "power_entity": fixture["points"][0]["power"],
                    "connected_entity": fixture["points"][0]["connected"],
                    "minimum_w": 1400,
                    "maximum_w": 11000,
                    "control": "variable",
                    "vehicle_ids": [CAR, OTHER_CAR],
                }
            ],
        }
        async with session.post(
            url + "/v1/ev/configuration",
            json={
                "configuration": configuration,
                "expected_version": state["configuration_version"],
            },
        ) as response:
            assert response.status == 200, await response.text()
    await coordinator.sync()
    await hass.async_block_till_done()


async def _assert_charge_request_controls(native):
    """Preserve defaults while native controls edit, cancel and repeat the same charge request."""
    hass, coordinator = native.hass, native.coordinator
    registry, entity = native.registry, native.entity
    target = entity("number", OTHER_CAR, "target_soc")
    daily = entity("time", OTHER_CAR, "departure_time")
    assert hass.states.get(target).state == "unavailable"
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity("button", OTHER_CAR, "schedule_charging")},
        blocking=True,
    )
    vehicle = next(car for car in coordinator.ev["vehicles"] if car["id"] == OTHER_CAR)
    assert vehicle["charging_request"]["repeat_weekdays"] == []
    await hass.services.async_call(
        "number", "set_value", {"entity_id": target, "value": 85}, blocking=True
    )
    # Move the 07:00 default later so the saved date still has a future deadline.
    await hass.services.async_call(
        "time", "set_value", {"entity_id": daily, "time": "07:30:00"}, blocking=True
    )
    assert hass.states.get(target).state == "85.0"
    assert hass.states.get(daily).state == "07:30:00"
    vehicle = next(car for car in coordinator.ev["vehicles"] if car["id"] == OTHER_CAR)
    assert vehicle["target_soc"] == 80
    assert vehicle["departure_time"] == "07:00"
    assert vehicle["charging_request"]["target_soc"] == 85
    device_id = registry.async_get(target).device_id
    request = vehicle["charging_request"]
    await hass.services.async_call(
        DOMAIN,
        "ev_cancel",
        {
            "device_id": device_id,
            "request_id": request["id"],
            "expected_version": request["version"],
        },
        blocking=True,
    )
    assert hass.states.get(target).state == "unavailable"
    request_id = str(uuid4())
    schedule = {
        "device_id": device_id,
        "request_id": request_id,
        "target_soc": 85,
        "departure": (dt_util.utcnow() + timedelta(hours=12)).isoformat(),
        "repeat_weekdays": [0, 2, 4],
    }
    for _ in range(2):
        await hass.services.async_call(DOMAIN, "ev_schedule", schedule, blocking=True)
    vehicle = next(car for car in coordinator.ev["vehicles"] if car["id"] == OTHER_CAR)
    assert vehicle["charging_request"]["id"] == request_id
    assert vehicle["charging_request"]["repeat_weekdays"] == [0, 2, 4]
    assert vehicle["target_soc"] == 80
    return device_id


async def _assert_selected_vehicle_identity(native):
    """Keep car B selected even when both devices have the same user-facing name."""
    hass, coordinator, fixture = native.hass, native.coordinator, native.fixture
    registry, entity = native.registry, native.entity
    car_select = entity("select", POINT, "vehicle")
    await hass.services.async_call(
        "oep_test_fixture",
        "ev_connect",
        {"point": 0, "vehicle": 1, "connected": True},
        blocking=True,
    )
    await coordinator.sync()
    await hass.async_block_till_done()
    assert hass.states.get(car_select).state == "Test car B"
    assert hass.states.get(car_select).attributes["options"] == [
        "Unknown",
        "Test car A",
        "Test car B",
    ]
    devices = dr.async_get(hass)
    for car in fixture["cars"]:
        registered = registry.async_get(car["soc"])
        assert registered is not None and registered.device_id is not None
        devices.async_update_device(registered.device_id, name_by_user="Shared car")
    await hass.async_block_till_done()
    await coordinator.sync()
    await hass.async_block_till_done()
    car_a = f"Shared car ({fixture['cars'][0]['soc']})"
    car_b = f"Shared car ({fixture['cars'][1]['soc']})"
    assert hass.states.get(car_select).state == car_b
    assert car_a != car_b
    assert hass.states.get(car_select).attributes["options"] == ["Unknown", car_a, car_b]
    await hass.services.async_call(
        "select", "select_option", {"entity_id": car_select, "option": car_b}, blocking=True
    )
    await hass.async_block_till_done()
    assert coordinator.ev["points"][0]["vehicle_id"] == OTHER_CAR


async def _install_ev_automation(native):
    """Apply the simulator automation to the exclusively simulated wallbox."""
    hass, entity = native.hass, native.entity
    permission, power = (
        entity("binary_sensor", POINT, "charging"),
        entity("sensor", POINT, "power"),
    )
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "simulated_ev_chain",
                    "alias": "Simulated EV chain",
                    **simulator_automation(
                        "ev",
                        permission=permission,
                        power=power,
                        charge_action=[
                            {
                                "action": "oep_test_fixture.ev_power",
                                "data": {
                                    "point": 0,
                                    "power_w": "{{ requested_power_w }}",
                                },
                            }
                        ],
                        stop_action=[
                            {
                                "action": "oep_test_fixture.ev_power",
                                "data": {"point": 0, "power_w": 0},
                            }
                        ],
                    ),
                }
            ]
        },
    )
    await hass.async_block_till_done()
    return permission, power


def _ev_and_battery_plan(coordinator):
    """Build the currently admitted EV nonce and two independent battery intervals."""
    now = dt_util.utcnow()
    plan = command_plan(now, powers=(0, 0))
    plan["config_revision"] = coordinator.schedule.config_revision
    nonce = coordinator.ev["points"][0]["actual"]["session_id"]
    plan["ev_context"] = {
        "revision": coordinator.ev["revision"],
        "work": [
            {
                "point_id": POINT,
                "vehicle_id": OTHER_CAR,
                "session_id": nonce,
                "maximum_w": 7400,
                "minimum_w": 1400,
                "control": "variable",
                "ready_at": now.isoformat(),
                "deadline": plan["valid_until"],
            }
        ],
    }
    for step in plan["steps"]:
        step["devices"] = {
            POINT: {
                "kind": "ev",
                "power_w": 2000,
                "vehicle_id": OTHER_CAR,
                "session_id": nonce,
            }
        }
    for step in plan["steps"]:
        step["devices"]["battery"] = {
            "kind": "battery",
            "mode": "fixed_power",
            "power_w": -1000,
        }
    plan["steps"][1]["devices"]["battery"]["power_w"] = -900
    return plan, now, nonce


def _assert_ev_entity_icons(native, charging_icon):
    """Check explicit EV control and measurement icons while translated or plain power sensors keep defaults."""
    hass, entity = native.hass, native.entity
    expected = {
        ("number", OTHER_CAR, "target_soc"): "mdi:battery-charging",
        ("time", OTHER_CAR, "departure_time"): "mdi:clock-outline",
        ("date", OTHER_CAR, "departure_date"): "mdi:calendar",
        ("button", OTHER_CAR, "schedule_charging"): "mdi:calendar-plus",
        ("button", OTHER_CAR, "cancel_charging"): "mdi:calendar-remove",
        ("select", POINT, "vehicle"): "mdi:car",
        ("binary_sensor", POINT, "charging"): charging_icon,
        ("sensor", POINT, "power"): "mdi:ev-station",
        ("sensor", POINT, "actual_power"): "mdi:meter-electric",
        ("sensor", POINT, "shortfall"): "mdi:battery-alert",
        ("sensor", POINT, "predicted_soc"): "mdi:battery-sync",
        ("sensor", OTHER_CAR, "actual_soc"): "mdi:battery-charging",
        ("sensor", OTHER_CAR, "capacity_kwh"): "mdi:battery-high",
        ("sensor", OTHER_CAR, "next_departure"): "mdi:calendar-clock",
    }
    for (domain, identity, key), icon in expected.items():
        state = hass.states.get(entity(domain, identity, key))
        assert state is not None
        assert state.attributes.get("icon") == icon
    for domain, identity, key in (
        ("sensor", POINT, "status"),
        ("sensor", POINT, "control"),
        ("sensor", POINT, "maximum_w"),
        ("sensor", POINT, "minimum_w"),
    ):
        assert "icon" not in hass.states.get(entity(domain, identity, key)).attributes


async def _start_fixture_ev_plan(native):
    """Only the selected connected wallbox receives charging power while the battery stays independent."""
    hass, coordinator, fixture = native.hass, native.coordinator, native.fixture
    permission, power = await _install_ev_automation(native)
    plan, now, nonce = _ev_and_battery_plan(coordinator)
    accept_fixture(coordinator.schedule, plan, now)
    coordinator.refresh(now)
    await hass.async_block_till_done()
    assert hass.states.get(permission).state == "on"
    assert hass.states.get(power).state == "2000"
    assert fixture["data"]["points"][0]["power_w"] == 2000
    assert fixture["data"]["points"][1]["power_w"] == 0
    retained_battery = next(
        target for target in coordinator.projection.command.devices if target.kind == "battery"
    )
    assert retained_battery.power_w == -1000
    _assert_ev_entity_icons(native, "mdi:ev-station")
    return _ActiveEvPlan(plan, now, nonce, permission, power, retained_battery)


@dataclass(frozen=True)
class _CancelInterleave:
    """Carry the paused old snapshot and independently confirmed durable write."""

    snapshot_started: asyncio.Event
    release_snapshot: asyncio.Event
    accepted_cancel: asyncio.Event
    original_snapshot: Callable
    original_status: Callable
    original_request: Callable
    pending_write_permissions: list


async def _patch_cancel_interleave(native, active, monkeypatch, lost_reply):
    """Pause one pre-cancel response, then simulate the documented outage and optional lost reply."""
    hass, coordinator = native.hass, native.coordinator
    plan, permission = active.plan, active.permission
    from copy import deepcopy

    from aiohttp import ClientConnectionError

    original_snapshot, original_request = (
        coordinator.client.service_requests,
        coordinator.client.request,
    )
    original_status = coordinator.client.plan_status
    older = await original_snapshot()
    older.update(
        ev=deepcopy(coordinator.ev),
        source="demo",
        installation={},
    )
    earlier_status = {
        **await original_status(),
        "enabled": True,
        "plan_id": plan["plan_id"],
        "acknowledged_plan": plan["plan_id"],
    }
    snapshot_started, release_snapshot, accepted_cancel = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def delayed_then_disconnected():
        """Retain one pre-cancel snapshot and fail the subsequent post-write refresh."""
        if not snapshot_started.is_set():
            snapshot_started.set()
            await release_snapshot.wait()
            return older
        raise ClientConnectionError("Synthetic app outage after accepted cancel")

    async def status_then_disconnected():
        """Keep the fixture plan authoritative until the same simulated app outage."""
        if accepted_cancel.is_set():
            raise ClientConnectionError("Synthetic command outage after accepted cancel")
        return earlier_status

    pending_write_permissions = []

    async def confirmed_request(method, path, body=None):
        """Record durable cancellation acceptance without changing the authentic response."""
        if lost_reply and path == "/v1/ev/cancel":
            # A poll can expose still-current server state while the write is pending.
            coordinator.ev = deepcopy(older["ev"])
            coordinator.refresh()
            pending_write_permissions.append(hass.states.get(permission).state)
        result = await original_request(method, path, body)
        if path == "/v1/ev/cancel":
            accepted_cancel.set()
            if lost_reply:
                raise ClientConnectionError("Synthetic committed cancellation reply loss")
        return result

    monkeypatch.setattr(coordinator.client, "service_requests", delayed_then_disconnected)
    monkeypatch.setattr(coordinator.client, "plan_status", status_then_disconnected)
    monkeypatch.setattr(coordinator.client, "request", confirmed_request)
    return _CancelInterleave(
        snapshot_started,
        release_snapshot,
        accepted_cancel,
        original_snapshot,
        original_status,
        original_request,
        pending_write_permissions,
    )


@dataclass(frozen=True)
class _EvStopEvidence:
    """Observe actual wallbox zero power and the independent battery transition."""

    stopped: asyncio.Event
    boundary: asyncio.Event
    commands: list
    stop_watch: Callable
    command_watch: Callable


def _watch_ev_stop(native):
    """Observe real events while the cancelled EV write is accepted."""
    hass, fixture = native.hass, native.fixture
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_track_state_change_event

    stopped, boundary_event = asyncio.Event(), asyncio.Event()
    command_events = []

    @callback
    def observe_stop(event):
        """A measured zero-power transition proves the asynchronous simulated stop ran."""
        state = event.data.get("new_state")
        if state is not None and float(state.state) == 0:
            stopped.set()

    @callback
    def observe_command(event):
        """Retain actual command events and identify the independent second battery interval."""
        command_events.append(event.data)
        if event.data.get("devices", {}).get("battery", {}).get("power_w") == -900:
            boundary_event.set()

    stop_watch = async_track_state_change_event(hass, [fixture["points"][0]["power"]], observe_stop)
    command_watch = hass.bus.async_listen(DOMAIN + "_command", observe_command)
    return _EvStopEvidence(stopped, boundary_event, command_events, stop_watch, command_watch)


def _cancel_request_from_native(native, cancel_path, device_id):
    """Use the exact native button identity or the same declared durable service request."""
    coordinator, entity = native.coordinator, native.entity
    vehicle = next(car for car in coordinator.ev["vehicles"] if car["id"] == OTHER_CAR)
    request = vehicle["charging_request"]
    if cancel_path == "button":
        domain, action, payload = (
            "button",
            "press",
            {"entity_id": entity("button", OTHER_CAR, "cancel_charging")},
        )
    else:
        domain, action, payload = (
            DOMAIN,
            "ev_cancel",
            {
                "device_id": device_id,
                "request_id": request["id"],
                "expected_version": request["version"],
            },
        )
    return domain, action, payload


async def _cancel_during_native_snapshot(native, active, interleave, request, lost_reply):
    """Prove local stop stays durable across a delayed read and an unrelated battery boundary."""
    hass, coordinator, fixture = native.hass, native.coordinator, native.fixture
    permission, retained_battery, now = active.permission, active.retained_battery, active.now
    evidence = _watch_ev_stop(native)
    command_events = evidence.commands
    pending_write_permissions = interleave.pending_write_permissions
    cancel_path, device_id = request
    tasks = []
    try:
        tasks.append(asyncio.create_task(coordinator.sync()))
        await asyncio.wait_for(interleave.snapshot_started.wait(), timeout=5)
        domain, action, payload = _cancel_request_from_native(native, cancel_path, device_id)
        tasks.append(
            asyncio.create_task(hass.services.async_call(domain, action, payload, blocking=True))
        )
        await asyncio.wait_for(interleave.accepted_cancel.wait(), timeout=5)
        assert hass.states.get(permission).state == "off"
        await asyncio.wait_for(evidence.stopped.wait(), timeout=5)
        assert fixture["data"]["points"][0]["power_w"] == 0
        assert retained_battery in coordinator.projection.command.devices
        assert command_events
        if lost_reply:
            assert pending_write_permissions == ["off"]
        assert all(
            event["devices"][POINT]["power_w"] is None
            for event in command_events
            if POINT in event.get("devices", {})
        )
        assert command_events[-1]["devices"][POINT]["power_w"] is None
        coordinator.refresh(now + timedelta(seconds=31))
        await asyncio.wait_for(evidence.boundary.wait(), timeout=5)
        assert command_events[-1]["devices"][POINT]["power_w"] is None
        assert command_events[-1]["devices"]["battery"]["power_w"] == -900
        assert fixture["data"]["points"][0]["power_w"] == 0
        coordinator.refresh()
    finally:
        interleave.release_snapshot.set()
        try:
            outcomes = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=5
            )
        finally:
            evidence.stop_watch()
            evidence.command_watch()
    return outcomes


async def _assert_durable_ev_cancellation(native, active, monkeypatch, request, lost_reply):
    """Check accepted cancellation with and without the reply and restore actual transport."""
    hass, coordinator, fixture = native.hass, native.coordinator, native.fixture
    permission, retained_battery = active.permission, active.retained_battery
    interleave = await _patch_cancel_interleave(native, active, monkeypatch, lost_reply)
    outcomes = await _cancel_during_native_snapshot(native, active, interleave, request, lost_reply)
    assert outcomes[0] is None
    if lost_reply:
        assert isinstance(outcomes[1], HomeAssistantError)
    else:
        assert outcomes[1] is None
    assert hass.states.get(permission).state == "off"
    assert fixture["data"]["points"][0]["power_w"] == 0
    assert retained_battery in coordinator.projection.command.devices
    monkeypatch.setattr(coordinator.client, "service_requests", interleave.original_snapshot)
    monkeypatch.setattr(coordinator.client, "plan_status", interleave.original_status)
    monkeypatch.setattr(coordinator.client, "request", interleave.original_request)
    await coordinator.sync()
    assert (
        next(car for car in coordinator.ev["vehicles"] if car["id"] == OTHER_CAR)[
            "charging_request"
        ]
        is None
    )


async def _resume_fixture_ev(native, active, device_id):
    """Restart only after the new departure request is represented by a fresh accepted plan."""
    hass, coordinator = native.hass, native.coordinator
    plan, permission, power = active.plan, active.permission, active.power
    await hass.services.async_call(
        DOMAIN,
        "ev_schedule",
        {
            "device_id": device_id,
            "request_id": str(uuid4()),
            "target_soc": 85,
            "departure": (dt_util.utcnow() + timedelta(hours=12)).isoformat(),
        },
        blocking=True,
    )
    assert hass.states.get(permission).state == "off"
    plan["ev_context"]["revision"] = coordinator.ev["revision"]
    plan["plan_id"] = str(uuid4())
    plan["generated_at"] = dt_util.utcnow().isoformat()
    accept_fixture(coordinator.schedule, plan, dt_util.utcnow())
    coordinator.refresh()
    await hass.async_block_till_done()
    assert hass.states.get(permission).state == "on"
    assert hass.states.get(power).state == "2000"


async def _withdraw_at_current_car_target(native, active):
    """Reject stale or other-car values and stop only when the current vehicle reaches its target."""
    hass, coordinator, fixture = native.hass, native.coordinator, native.fixture
    permission, power, nonce = active.permission, active.power, active.nonce
    coordinator.service_cancel()
    coordinator.service_cancel = None
    coordinator.plan_watch_task.cancel()
    await asyncio.gather(coordinator.plan_watch_task, return_exceptions=True)
    installed_plan = coordinator.schedule.plan
    vehicle = next(car for car in coordinator.ev["vehicles"] if car["id"] == OTHER_CAR)
    anchored_at = datetime.fromisoformat(vehicle["actual"]["observed_at"])
    old_sample = (anchored_at - timedelta(seconds=1)).isoformat()
    soc_entity = fixture["cars"][1]["soc"]
    for value in ("unavailable", "95"):
        hass.states.async_set(
            soc_entity, value, {"unit_of_measurement": "%", "Last updated": old_sample}
        )
        await hass.async_block_till_done()
        assert hass.states.get(permission).state == "on"
        assert hass.states.get(power).state == "2000"
    await hass.services.async_call(
        "oep_test_fixture", "ev_soc", {"vehicle": 0, "soc": 95}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(permission).state == "on"
    await hass.services.async_call(
        "oep_test_fixture", "ev_soc", {"vehicle": 1, "soc": 85}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(permission).state == "off"
    assert hass.states.get(power).state == "0"
    assert fixture["data"]["points"][0]["power_w"] == 0
    assert coordinator.schedule.plan is installed_plan
    assert coordinator.ev_sessions[POINT]["session_id"] == nonce
    return soc_entity, old_sample


async def _assert_ev_reconnect_rejects_old_nonce(native, active, sample):
    """Keep the old command unusable after a new physical session without an app sync."""
    hass, coordinator, fixture = native.hass, native.coordinator, native.fixture
    permission, power, nonce = active.permission, active.power, active.nonce
    soc_entity, old_sample = sample
    for value in ("unavailable", "50"):
        hass.states.async_set(
            soc_entity, value, {"unit_of_measurement": "%", "Last updated": old_sample}
        )
        await hass.async_block_till_done()
        assert hass.states.get(permission).state == "off"
        assert hass.states.get(power).state == "0"
    await hass.services.async_call(
        "oep_test_fixture", "ev_soc", {"vehicle": 1, "soc": 50}, blocking=True
    )
    await hass.services.async_call(
        "oep_test_fixture",
        "ev_connect",
        {"point": 0, "vehicle": 1, "connected": False},
        blocking=True,
    )
    coordinator.refresh()
    await hass.async_block_till_done()
    assert hass.states.get(permission).state == "off"
    assert fixture["data"]["points"][0]["power_w"] == 0
    assert len((await async_get_manager(hass)).data["device_consumption"]) == 2
    await hass.services.async_call(
        "oep_test_fixture",
        "ev_connect",
        {"point": 0, "vehicle": 1, "connected": True},
        blocking=True,
    )
    await hass.async_block_till_done()
    # No app sync occurs across the physical reconnect. The old nonce must stay unusable.
    assert coordinator.ev_sessions[POINT]["session_id"] != nonce
    assert coordinator.ev_sessions[POINT]["connected"] is True
    coordinator.refresh()
    await hass.async_block_till_done()
    assert hass.states.get(permission).state == "off"
    assert fixture["data"]["points"][0]["power_w"] == 0


@pytest.mark.parametrize("cancel_path", ["button", "service"])
@pytest.mark.parametrize("lost_reply", [False, True])
def test_ev_native_controls_explicit_identity_automation_and_local_withdrawal(
    monkeypatch, cancel_path, lost_reply
):
    """Real HA selects car B, persists its target/departure and drives only a simulated wallbox. SoC/identity loss withdraw permission."""

    async def scenario():
        """Select, cancel and reconnect through the same actual paired native session."""
        async with running_chain(live=True, recorder=True, peer_gateway=True) as (
            hass,
            entry,
            url,
            _root,
        ):
            await _seed_ev_fixture(hass, entry)
            native = _FixtureEv(hass, entry)
            await _configure_fixture_ev(native, url)
            _assert_ev_entity_icons(native, "mdi:power-plug-off-outline")
            device_id = await _assert_charge_request_controls(native)
            await _assert_selected_vehicle_identity(native)
            active = await _start_fixture_ev_plan(native)
            await _assert_durable_ev_cancellation(
                native, active, monkeypatch, (cancel_path, device_id), lost_reply
            )
            await _resume_fixture_ev(native, active, device_id)
            sample = await _withdraw_at_current_car_target(native, active)
            await _assert_ev_reconnect_rejects_old_nonce(native, active, sample)

    asyncio.run(scenario())


def test_measurement_bridge_reads_real_ha_state_machine_without_rest():
    """Read a real HA kW state in process. Require 1500 normalized watts without REST or hardware access."""
    from custom_components.open_energy_planner.measurement_sources import (
        HomeAssistantMeasurementSource,
    )
    from custom_components.open_energy_planner.measurements import Quantity, SourceBinding

    async def scenario():
        """Read a real HA kW state through the in-process bridge and normalize it to watts."""
        async with running_chain() as (hass, _entry, _url, _root):
            hass.states.async_set("sensor.source_grid", "1.5", {"unit_of_measurement": "kW"})
            batch = HomeAssistantMeasurementSource(hass.states).read(
                [SourceBinding("grid.power", "sensor.source_grid", Quantity.POWER)],
                dt_util.utcnow(),
            )
            assert batch.ready
            assert batch.readings[0].value == 1500
            assert batch.readings[0].unit == "W"

    asyncio.run(scenario())


def test_known_local_fault_during_outage_requires_a_new_plan_after_sensor_recovery(monkeypatch):
    """Fault a required source during disconnection. Keep commands revoked after sensor recovery until a newer plan arrives."""
    from aiohttp import ClientConnectionError

    from custom_components.open_energy_planner.observation_bridge import ObservationBridge

    async def scenario():
        """Recover a required source during an outage and keep the old commands revoked until a new plan arrives."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            assert coordinator.schedule.plan is not None
            original_id = coordinator.schedule.plan.plan_id
            snapshot = coordinator.client.plan_status
            config = {
                "revision": "selected-1",
                "bindings": [
                    {
                        "key": key,
                        "entity_id": entity,
                        "quantity": quantity,
                        "required": True,
                        "multiplier": 1,
                        "maximum_age_s": 300,
                        "timestamp_attribute": None,
                    }
                    for key, entity, quantity in (
                        ("grid.power", "sensor.grid", "power"),
                        ("battery.soc", "sensor.soc", "soc"),
                        ("battery.power", "sensor.battery", "power"),
                    )
                ],
            }
            coordinator.observation_bridge = ObservationBridge(hass.states, config)
            hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
            hass.states.async_set("sensor.soc", "unavailable", {"unit_of_measurement": "%"})
            hass.states.async_set("sensor.battery", "0", {"unit_of_measurement": "W"})

            async def disconnected():
                """Simulate an unavailable app transport while the coordinator handles a locally known source fault."""
                raise ClientConnectionError("Test connection loss")

            monkeypatch.setattr(coordinator.client, "plan_status", disconnected)
            await coordinator.sync()
            assert coordinator.schedule.plan is None
            assert find(hass, "battery_power_target").state == "unavailable"
            # Recovery before reconnect must not reactivate the app's unchanged old plan.
            hass.states.async_set("sensor.soc", "50", {"unit_of_measurement": "%"})
            monkeypatch.setattr(coordinator.client, "plan_status", snapshot)
            assert (await snapshot())["plan_id"] == original_id
            await coordinator.sync()
            assert coordinator.schedule.plan is None
            assert coordinator.issue is None
            assert find(hass, "battery_power_target").state == "unavailable"
            await coordinator.client.enabled(True, str(uuid4()))
            async with asyncio.timeout(2):
                while (await coordinator.client.plan_status())["plan_id"] in (None, original_id):
                    await asyncio.sleep(0.01)
            assert await coordinator.sync_plan()
            assert coordinator.schedule.plan.plan_id != original_id
            assert find(hass, "battery_power_target").state == "-1000"

    asyncio.run(scenario())


def test_real_ha_unchanged_state_report_updates_freshness():
    """Report the same sensor value again. Require updated last_reported despite unchanged last_updated."""
    from custom_components.open_energy_planner.measurement_sources import (
        HomeAssistantMeasurementSource,
    )
    from custom_components.open_energy_planner.measurements import Quantity, SourceBinding

    async def scenario():
        """Report an unchanged sensor value and compare its real HA report and update timestamps."""
        async with running_chain() as (hass, _entry, _url, _root):
            hass.states.async_set("sensor.stable_grid", "0", {"unit_of_measurement": "W"})
            first = hass.states.get("sensor.stable_grid")
            await asyncio.sleep(0.01)
            hass.states.async_set("sensor.stable_grid", "0", {"unit_of_measurement": "W"})
            current = hass.states.get("sensor.stable_grid")
            assert current.last_updated == first.last_updated
            assert current.last_reported > first.last_updated
            batch = HomeAssistantMeasurementSource(hass.states).read(
                [SourceBinding("grid.power", "sensor.stable_grid", Quantity.POWER)],
                dt_util.utcnow(),
            )
            assert batch.ready
            assert batch.readings[0].timestamp_kind == "ha_report"
            assert batch.readings[0].observed_at == current.last_reported

    asyncio.run(scenario())


def test_large_command_and_ordinary_response_size_limits():
    """The command endpoint accepts a >256 KiB plan. Control receipts and ordinary settings retain the smaller bound."""
    import json

    from custom_components.open_energy_planner.client import LocalClient
    from custom_components.open_energy_planner.protocol import Plan

    async def scenario():
        """Serve real chunked HTTP responses and preserve the bounded per-response contract."""
        now = dt_util.utcnow()
        plan = command_plan(now, powers=(0, 0))
        plan["input_snapshot"] = {"evidence": "x" * 300000}
        for step in plan["steps"]:
            step["devices"] = {"battery": {"kind": "battery", "power_w": 0}}
        data = {"plan": plan, "enabled": True}
        assert 262144 < len(json.dumps(data)) < 4 * 1024 * 1024

        async def respond(_request):
            """Return the same oversized evidence to exercise snapshot versus ordinary limits."""
            from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS

            return web.json_response(
                data,
                headers={
                    header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()
                },
            )

        app = web.Application()
        app.router.add_get("/v1/ha/plan", respond)
        app.router.add_put("/v1/enabled", respond)
        app.router.add_get("/v1/solar", respond)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with ClientSession() as session:
                client = LocalClient(session, url, TOKEN)
                result = await client.plan(plan["plan_id"])
                assert Plan.parse(result["plan"], plan["config_revision"]).steps
                with pytest.raises(ValueError, match="size limit"):
                    await client.enabled(True, "resume-large")
                with pytest.raises(ValueError, match="size limit"):
                    await client.request("GET", "/v1/solar")
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_fixed_pv_export_warning_is_actionable_in_actual_ha(monkeypatch):
    """A fixed-PV/export-cap mismatch produces a deduplicated HA notification instead of silently assuming proportional curtailment."""
    from unittest.mock import patch

    from homeassistant.components import persistent_notification

    async def scenario():
        """Add the app-owned configuration warning to an otherwise valid real snapshot."""
        async with running_chain() as (_hass, entry, _url, _root):
            coordinator = entry.runtime_data
            snapshot = coordinator.client.service_requests

            async def warned():
                """Retain the genuine response and add only the declared warning code."""
                data = await snapshot()
                data["installation"]["warnings"] = ["fixed_pv_export_limit"]
                return data

            monkeypatch.setattr(coordinator.client, "service_requests", warned)
            with patch.object(
                persistent_notification, "async_create", wraps=persistent_notification.async_create
            ) as notify:
                await coordinator.sync()
                assert coordinator.issue == "fixed_pv_export_limit"
                notify.assert_called_once()
                assert "grid limit does not grant PV control permission" in notify.call_args.args[1]

    asyncio.run(scenario())


@dataclass(frozen=True)
class _CapabilityEntities:
    """Hold the registry identities observed before and after capability withdrawal."""

    battery: str
    solar: str
    solar_permission: str
    details: str
    fixed: str
    reserve: str
    capacity: str
    permission: str
    wear: str


def _independent_unit_capabilities(coordinator):
    """Define one controllable battery, one controllable PV and one fixed PV meter."""
    coordinator.devices = [
        {
            "id": "store_a",
            "kind": "battery",
            "name": "Store A",
            "reserve_status": "recovery_required",
            "configured": True,
            "configuration": {
                "capacity_kwh": 10,
                "recover_reserve": True,
                "calibration_enabled": True,
                "calibration_interval_days": 14,
                "calibration_hold_hours": 3,
                "can_follow_grid": True,
                "wear_cost_per_kwh": 0.025,
                "minimum_soc": 20,
                "maximum_soc": 100,
                "charge_limit_w": 2000,
                "inverter": {
                    "inverter_id": "hybrid",
                    "ac_limit_w": 3000,
                    "efficiency": 0.96,
                    "hybrid": True,
                },
            },
        },
        {"id": "roof_a", "kind": "solar", "name": "Roof A"},
        {
            "id": "fixed",
            "kind": "solar",
            "name": "Fixed PV",
            "energy_entity": "sensor.fixed_production",
            "can_curtail": False,
            "configured": True,
            "configuration": {"capacity_w": 1200},
        },
    ]


def _assert_battery_configuration(hass, entry, details_id, solar_id):
    """Expose the original capacity, inverter efficiency, permission and wear units."""
    registry = er.async_get(hass)
    capacity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_capacity_kwh"
    )
    efficiency_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_inverter_efficiency"
    )
    assert hass.states.get(capacity_id).state == "10"
    assert hass.states.get(capacity_id).attributes["unit_of_measurement"] == "kWh"
    assert hass.states.get(efficiency_id).state == "96.0"
    assert hass.states.get(efficiency_id).attributes["unit_of_measurement"] == "%"
    permission_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_can_follow_grid"
    )
    maximum_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_maximum_soc"
    )
    wear_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_wear_cost_per_kwh"
    )
    assert hass.states.get(maximum_id).state == "100"
    assert hass.states.get(maximum_id).attributes["unit_of_measurement"] == "%"
    assert hass.states.get(permission_id).state == "yes"
    assert registry.async_get(permission_id).translation_key == "permission"
    assert registry.async_get(details_id).translation_key == "setup_status"
    assert registry.async_get(solar_id).translation_key == "solar_enabled"
    mode_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_mode")
    assert registry.async_get(mode_id).translation_key == "battery_mode"
    assert hass.states.get(wear_id).state == "0.025"
    assert hass.states.get(wear_id).attributes["cost_basis"] == (
        "contract_currency_per_internal_discharged_kwh"
    )
    assert hass.states.get(capacity_id).attributes["icon"] == "mdi:battery-high"
    assert hass.states.get(efficiency_id).attributes["icon"] == "mdi:percent-outline"
    assert hass.states.get(maximum_id).attributes["icon"] == "mdi:battery-high"
    assert hass.states.get(wear_id).attributes["icon"] == "mdi:cash"
    inverter_limit_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_inverter_ac_limit_w"
    )
    assert hass.states.get(inverter_limit_id).state == "3000"
    assert hass.states.get(inverter_limit_id).attributes["icon"] == "mdi:solar-power"
    for translated_id in (permission_id, details_id, solar_id, mode_id):
        assert "icon" not in hass.states.get(translated_id).attributes
    return capacity_id, permission_id, wear_id


def _assert_battery_reserve_and_calibration(hass, entry):
    """Keep battery recovery and calibration settings independently addressable."""
    registry = er.async_get(hass)
    reserve_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_reserve_status"
    )
    recovery_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_recover_reserve"
    )
    assert hass.states.get(reserve_id).state == "recovery_required"
    assert registry.async_get(reserve_id).translation_key == "reserve_status"
    assert hass.states.get(recovery_id).state == "yes"
    assert "icon" not in hass.states.get(reserve_id).attributes
    assert "icon" not in hass.states.get(recovery_id).attributes
    for setting_key, expected_state, measurement_unit in (
        ("calibration_enabled", "yes", None),
        ("calibration_interval_days", "14", "d"),
        ("calibration_hold_hours", "3", "h"),
    ):
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_{setting_key}"
        )
        assert hass.states.get(entity_id).state == expected_state
        assert hass.states.get(entity_id).attributes.get("unit_of_measurement") == measurement_unit
    interval_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_calibration_interval_days"
    )
    hold_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_config_calibration_hold_hours"
    )
    assert hass.states.get(interval_id).attributes["icon"] == "mdi:calendar-sync"
    assert hass.states.get(hold_id).attributes["icon"] == "mdi:timer-sand"
    return reserve_id


def _assert_capability_entities(hass, entry):
    """Validate original installation units, labels and fixed PV availability."""
    registry = er.async_get(hass)
    battery_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_power"
    )
    solar_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_roof_a_enabled"
    )
    solar_permission_id = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_unit_roof_a_enabled"
    )
    assert (
        registry.async_get(solar_permission_id).device_id == registry.async_get(solar_id).device_id
    )
    assert (
        registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_unit_fixed_enabled"
        )
        is None
    )
    details_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_store_a_setup_status"
    )
    fixed_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_fixed_config_capacity_w"
    )
    capacity_id, permission_id, wear_id = _assert_battery_configuration(
        hass, entry, details_id, solar_id
    )
    assert "capacity_kwh" not in hass.states.get(details_id).attributes
    assert hass.states.get(fixed_id).state == "1200"
    assert hass.states.get(fixed_id).attributes["icon"] == "mdi:solar-power"
    meter_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_unit_fixed_config_energy_entity"
    )
    assert hass.states.get(meter_id).state == "sensor.fixed_production"
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_unit_fixed_enabled")
        is None
    )
    reserve_id = _assert_battery_reserve_and_calibration(hass, entry)
    return _CapabilityEntities(
        battery_id,
        solar_id,
        solar_permission_id,
        details_id,
        fixed_id,
        reserve_id,
        capacity_id,
        permission_id,
        wear_id,
    )


def _assert_available_device_targets(hass, coordinator, now, entities):
    """Show independent battery and solar commands at the same admitted instant."""
    battery_id, solar_id = entities.battery, entities.solar
    assert hass.states.get(battery_id).state == "-500"
    solar = hass.states.get(solar_id)
    assert solar.state == "off"
    assert solar.attributes["mode"] == "on_off"
    assert solar.attributes["applicable"] is True
    assert solar.attributes["grid_device"] is None
    assert solar.attributes["measurement_side"] == "solar_production"
    assert hass.states.get(entities.solar_permission).state == "off"
    assert (
        hass.states.get(entities.solar_permission).attributes["icon"]
        == "mdi:solar-power-variant-outline"
    )
    assert hass.states.get(battery_id).attributes["icon"] == "mdi:battery-plus"
    assert "icon" not in hass.states.get(solar_id).attributes
    coordinator.refresh(now + timedelta(seconds=31))
    assert hass.states.get(entities.solar_permission).state == "on"
    assert hass.states.get(entities.solar_permission).attributes["icon"] == "mdi:solar-power"
    assert hass.states.get(solar_id).state == "on"


async def _assert_expired_device_targets(hass, coordinator, now, entities):
    """Expire commands without losing settings, then reconcile withdrawn PV capabilities."""
    battery_id, solar_id, details_id, fixed_id = (
        entities.battery,
        entities.solar,
        entities.details,
        entities.fixed,
    )
    reserve_id, capacity_id, permission_id, wear_id = (
        entities.reserve,
        entities.capacity,
        entities.permission,
        entities.wear,
    )
    registry = er.async_get(hass)
    coordinator.refresh(now + timedelta(hours=2))
    assert hass.states.get(battery_id).state == "unavailable"
    assert hass.states.get(entities.solar_permission).state == "unavailable"
    assert hass.states.get(details_id).state == "configured"
    assert hass.states.get(reserve_id).state == "recovery_required"
    coordinator.devices[0]["reserve_status"] = "reserve_satisfied"
    coordinator.devices[0]["configuration"]["capacity_kwh"] = 12
    coordinator.devices[0]["configuration"]["can_follow_grid"] = False
    coordinator.refresh(now + timedelta(hours=2))
    assert hass.states.get(reserve_id).state == "reserve_satisfied"
    assert hass.states.get(capacity_id).state == "12"
    assert hass.states.get(permission_id).state == "no"
    assert hass.states.get(wear_id).state == "0.025"
    assert hass.states.get(capacity_id).attributes["unit_of_measurement"] == "kWh"
    coordinator.devices[1]["can_curtail"] = False
    coordinator.refresh(now + timedelta(hours=2))
    await hass.async_block_till_done()
    assert registry.async_get(entities.solar_permission) is None
    assert hass.states.get(entities.solar_permission) is None
    assert registry.async_get(solar_id) is None
    assert hass.states.get(solar_id) is None
    coordinator.devices[1]["can_curtail"] = True
    coordinator.refresh(now + timedelta(hours=2))
    await hass.async_block_till_done()
    assert registry.async_get(entities.solar_permission) is not None
    assert hass.states.get(entities.solar_permission).state == "unavailable"
    assert (
        hass.states.get(entities.solar_permission).attributes["icon"]
        == "mdi:solar-power-variant-outline"
    )
    coordinator.devices = [coordinator.devices[0]]
    coordinator.refresh(now + timedelta(hours=2))
    await hass.async_block_till_done()
    assert registry.async_get(fixed_id) is None
    assert registry.async_get(entities.solar_permission) is None


def test_actual_ha_reconciles_per_device_capabilities_and_expires_targets():
    """Independent battery/PV commands create only their configured entities, become unavailable on expiry and are removed on capability withdrawal."""

    async def scenario():
        """Use the real HA entity platform with a validated local schedule, never hardware services."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            _independent_unit_capabilities(coordinator)
            now = dt_util.utcnow()
            plan = command_plan(now, powers=(0, 0))
            for step_index, step in enumerate(plan["steps"]):
                step["devices"] = {
                    "store_a": {"kind": "battery", "power_w": -500},
                    "roof_a": {"kind": "solar", "enabled": step_index == 1},
                }
            accept_fixture(coordinator.schedule, plan, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            entities = _assert_capability_entities(hass, entry)
            _assert_available_device_targets(hass, coordinator, now, entities)
            await _assert_expired_device_targets(hass, coordinator, now, entities)

    asyncio.run(scenario())


def test_solar_permission_returns_when_capability_is_restored_during_removal(monkeypatch):
    """Restore curtailment while removal is pending and recover the entity without another refresh."""
    from custom_components.open_energy_planner.device_sensors import SolarProductionPermitted

    async def scenario():
        """Pause the real binary entity removal while a fresh catalogue is published."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            _independent_unit_capabilities(coordinator)
            now = dt_util.utcnow()
            plan = command_plan(now, powers=(0, 0))
            for step in plan["steps"]:
                step["devices"] = {"roof_a": {"kind": "solar", "enabled": True}}
            accept_fixture(coordinator.schedule, plan, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            solar_permission_id = er.async_get(hass).async_get_entity_id(
                "binary_sensor", DOMAIN, f"{entry.entry_id}_unit_roof_a_enabled"
            )
            assert hass.states.get(solar_permission_id).state == "on"

            removal_started = asyncio.Event()
            allow_removal = asyncio.Event()
            original_remove = SolarProductionPermitted.async_remove

            async def delayed_remove(entity, *args, **kwargs):
                """Wait at the withdrawal boundary before removing the real HA entity."""
                removal_started.set()
                await allow_removal.wait()
                await original_remove(entity, *args, **kwargs)

            monkeypatch.setattr(SolarProductionPermitted, "async_remove", delayed_remove)
            try:
                coordinator.devices[1]["can_curtail"] = False
                coordinator.refresh(now)
                await asyncio.wait_for(removal_started.wait(), timeout=5)
                coordinator.devices[1]["can_curtail"] = True
                coordinator.refresh(now)
            finally:
                allow_removal.set()

            await hass.async_block_till_done()
            restored_state = hass.states.get(solar_permission_id)
            assert restored_state is not None
            assert restored_state.state == "on"

    asyncio.run(scenario())


def test_actual_config_flow_loads_virtual_devices_and_entities():
    """Configure the app through real HA flow. Require the expected virtual devices/entities and active command state."""

    async def scenario():
        """Load the integration through its real config flow and inspect virtual entities and active commands."""
        async with running_chain() as (hass, entry, _url, _root):
            assert find(hass, "battery_power_target").state == "-1000"
            assert find(hass, "battery_control_mode").state == "fixed_power"
            assert find(hass, "grid_power_target").state == "1000"
            assert find(hass, "open_energy_planner_status").state == "active"
            assert entry.runtime_data.schedule.plan is not None

    asyncio.run(scenario())


def test_unknown_and_zero_are_distinct_in_real_ha_states():
    """Project inactive and zero targets. Require unknown for inapplicable values and numeric zero for an applicable target."""

    async def scenario():
        """Project inactive and zero targets through real entities without conflating unknown and zero."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator_item = entry.runtime_data
            now = dt_util.utcnow()
            accept_fixture(coordinator_item.schedule, command_plan(now, powers=(None, 0)), now)
            coordinator_item.refresh(now)
            assert find(hass, "battery_power_target").state == "unknown"
            assert find(hass, "battery_power_target").attributes["applicable"] is False
            assert find(hass, "grid_power_target").state == "0"
            coordinator_item.refresh(now + timedelta(seconds=30))
            assert find(hass, "battery_power_target").state == "0"
            assert find(hass, "battery_power_target").attributes["applicable"] is True
            assert find(hass, "grid_power_target").state == "unknown"

    asyncio.run(scenario())


def test_english_state_labels_load_through_ha_without_changing_raw_states():
    """HA loads explicit readable labels for every enum option while entity IDs and automation-facing states remain unchanged."""
    import json

    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.translation import async_get_translations

    expected = {
        "status": {
            "active": "Active",
            "paused": "Paused",
            "waiting_for_new_plan": "Waiting for new plan",
            "not_ready": "Not ready",
            "expired": "Expired",
        },
        "grid_mode": {
            "zero_grid": "Zero grid",
            "inactive": "Inactive",
        },
        "battery_mode": {
            "fixed_power": "Fixed power",
            "follow_grid_target": "Follow grid target",
            "dynamic_power": "Dynamic power",
        },
        "solar_enabled": {"on": "On", "off": "Off"},
        "setup_status": {"configured": "Configured", "setup_required": "Setup required"},
        "permission": {"yes": "Yes", "no": "No"},
        "reserve_status": {
            "measurement_unavailable": "Waiting for usable measurements",
            "reserve_satisfied": "Reserve satisfied",
            "recovery_required": "Recovery required",
            "below_reserve": "Below reserve",
        },
    }

    async def scenario():
        """Verify actual registry metadata and HA's translation loader rather than a custom formatting helper."""
        async with running_chain() as (hass, _entry, _url, _root):
            translations = await async_get_translations(hass, "en", "entity", {DOMAIN})
            source = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
            english = json.loads((COMPONENT / "translations/en.json").read_text(encoding="utf-8"))
            assert source["entity"] == english["entity"]
            for key, labels in expected.items():
                assert source["entity"]["sensor"][key]["state"] == labels
                for state, label in labels.items():
                    assert (
                        translations[f"component.{DOMAIN}.entity.sensor.{key}.state.{state}"]
                        == label
                    )
            registry = er.async_get(hass)
            for suffix, key, raw in (
                ("open_energy_planner_status", "status", "active"),
                ("grid_control_mode", "grid_mode", "inactive"),
                ("battery_control_mode", "battery_mode", "fixed_power"),
            ):
                state = find(hass, suffix)
                assert state.state == raw
                assert registry.async_get(state.entity_id).translation_key == key
                assert state.attributes["device_class"] == "enum"
                options = set(expected[key])
                if key == "battery_mode":
                    options.remove("follow_grid_target")
                assert set(state.attributes["options"]) == options

    asyncio.run(scenario())


def _assert_icon_resource_entries(expected, sensors):
    """Verify expected default and state icons loaded from the integration resource."""
    for key, specification in expected.items():
        assert sensors[key]["default"] == specification["default"]
        for state, icon in specification.get("state", {}).items():
            assert sensors[key]["state"][state] == icon


def _translated_enum_states(strings):
    """Return translated sensor enum states by sensor key."""
    return {
        key: tuple(definition["state"])
        for key, definition in strings["entity"]["sensor"].items()
        if definition.get("state")
    }


def _assert_translated_enum_icons_cover_states(strings, sensors):
    """Require every translated sensor state to have a state icon or default fallback."""
    for key, enum_states in _translated_enum_states(strings).items():
        assert key in sensors
        assert all(
            sensors[key].get("state", {}).get(state) or sensors[key].get("default")
            for state in enum_states
        )


def _assert_icon_resource_values_are_mdi(sensors):
    """Require every configured entity icon resource value to use an MDI name."""
    for definition in sensors.values():
        values = [definition.get("default"), *definition.get("state", {}).values()]
        assert all(icon is None or icon.startswith("mdi:") for icon in values)


async def _assert_grid_configuration_icons(hass, entry):
    """Check diagnostic link icon and device-class defaults on virtual grid configuration sensors."""
    coordinator = entry.runtime_data
    coordinator.grid_configuration = {
        "import_limit_w": 10000,
        "export_limit_w": 8000,
        "grid_power_entity": "sensor.grid_power",
        "grid_power_inverted": True,
    }
    coordinator.refresh()
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    grid_power_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_grid_config_grid_power_entity"
    )
    grid_limit_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_grid_config_import_limit_w"
    )
    grid_export_limit_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_grid_config_export_limit_w"
    )
    grid_inverted_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_grid_config_grid_power_inverted"
    )
    assert hass.states.get(grid_power_id).attributes["icon"] == "mdi:link-variant"
    assert hass.states.get(grid_limit_id).attributes["icon"] == "mdi:transmission-tower-import"
    assert (
        hass.states.get(grid_export_limit_id).attributes["icon"] == "mdi:transmission-tower-export"
    )
    assert "icon" not in hass.states.get(grid_inverted_id).attributes


def test_icon_resources_load_through_ha_and_cover_state_icons():
    """Load the icon catalogue through HA and verify default, state and enum parity coverage."""
    import json

    from homeassistant.helpers.icon import async_get_icons

    expected = {
        "status": {
            "default": "mdi:home-lightning-bolt-outline",
            "state": {
                "active": "mdi:home-lightning-bolt",
                "paused": "mdi:pause-circle-outline",
                "waiting_for_new_plan": "mdi:timer-sand",
                "not_ready": "mdi:alert-circle-outline",
            },
        },
        "grid_mode": {
            "default": "mdi:transmission-tower",
            "state": {"zero_grid": "mdi:meter-electric", "inactive": "mdi:transmission-tower"},
        },
        "battery_mode": {
            "default": "mdi:auto-mode",
            "state": {
                "fixed_power": "mdi:flash",
                "dynamic_power": "mdi:auto-mode",
                "follow_grid_target": "mdi:transmission-tower",
            },
        },
        "solar_enabled": {
            "default": "mdi:solar-power",
            "state": {"on": "mdi:solar-power", "off": "mdi:solar-power-variant-outline"},
        },
        "objective": {
            "default": "mdi:target",
            "state": {
                "follow_grid_target": "mdi:transmission-tower",
                "charge_from_surplus": "mdi:solar-power",
                "not_applicable": "mdi:cancel",
            },
        },
        "charge_source": {
            "default": "mdi:battery-charging-outline",
            "state": {
                "disabled": "mdi:battery-off-outline",
                "surplus_only": "mdi:solar-power",
                "grid_allowed": "mdi:transmission-tower-import",
            },
        },
        "discharge_destination": {
            "default": "mdi:battery-minus",
            "state": {
                "disabled": "mdi:battery-off-outline",
                "self_consumption_only": "mdi:home-lightning-bolt-outline",
                "export_allowed": "mdi:transmission-tower-export",
            },
        },
        "charge_limit_w": {"default": "mdi:battery-plus"},
        "discharge_limit_w": {"default": "mdi:battery-minus"},
        "effective_charge_limit": {"default": "mdi:battery-plus"},
        "effective_discharge_limit": {"default": "mdi:battery-minus"},
        "setup_status": {
            "default": "mdi:help-circle-outline",
            "state": {
                "configured": "mdi:check-circle-outline",
                "setup_required": "mdi:alert-circle-outline",
            },
        },
        "reserve_status": {
            "default": "mdi:battery-outline",
            "state": {
                "measurement_unavailable": "mdi:timer-sand",
                "reserve_satisfied": "mdi:battery-check",
                "recovery_required": "mdi:battery-sync",
                "below_reserve": "mdi:battery-alert",
            },
        },
        "permission": {
            "default": "mdi:help-circle-outline",
            "state": {
                "yes": "mdi:check-circle-outline",
                "no": "mdi:close-circle-outline",
            },
        },
        "consumer_forecast_status": {
            "default": "mdi:chart-timeline-variant",
            "state": {
                "accuracy_validated": "mdi:check-circle-outline",
                "partial_history": "mdi:alert-circle-outline",
                "waiting_for_history": "mdi:timer-sand",
            },
        },
        "appliance_task_status": {
            "default": "mdi:calendar-blank-outline",
            "state": {
                "idle": "mdi:calendar-blank-outline",
                "scheduled": "mdi:calendar-clock",
                "running": "mdi:play-circle-outline",
                "cancelled": "mdi:cancel",
            },
        },
        "appliance_start_request": {
            "default": "mdi:timer-sand",
            "state": {"idle": "mdi:timer-sand", "start": "mdi:play-circle-outline"},
        },
        "appliance_planned_start": {"default": "mdi:calendar-clock"},
        "appliance_planned_completion": {"default": "mdi:calendar-check"},
        "appliance_cycle_energy": {"default": "mdi:meter-electric"},
        "appliance_cycle_duration": {"default": "mdi:timer-sand"},
        "ev_status": {
            "default": "mdi:ev-station",
            "state": {
                "ready": "mdi:check-circle-outline",
                "disconnected": "mdi:power-plug-off-outline",
                "request_finished": "mdi:information-outline",
            },
        },
        "ev_control": {
            "default": "mdi:tune-variant",
            "state": {
                "read_only": "mdi:information-outline",
                "on_off": "mdi:toggle-switch",
                "variable": "mdi:tune-variant",
            },
        },
    }

    async def scenario():
        """Read icons through HA's icon cache and check that every enum state has an icon fallback."""
        async with running_chain() as (hass, entry, _url, _root):
            resources = await async_get_icons(hass, "entity", {DOMAIN})
            sensors = resources[DOMAIN]["sensor"]
            strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
            _assert_icon_resource_entries(expected, sensors)
            _assert_translated_enum_icons_cover_states(strings, sensors)
            _assert_icon_resource_values_are_mdi(sensors)
            await _assert_grid_configuration_icons(hass, entry)

    asyncio.run(scenario())


def test_active_plan_time_tracks_accepted_execution_not_sync_or_rejected_candidates():
    """Expose the accepted plan's original generation time. Polls, step changes and rejected plans cannot replace it, and revocation removes it."""

    async def scenario():
        """Exercise actual timestamp entities and local schedule projection without physical control."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator_item = entry.runtime_data
            current = coordinator_item.schedule.plan
            sensor = find(hass, "open_energy_planner_active_plan_generated_at")
            entity_id = sensor.entity_id
            assert sensor.attributes["device_class"] == "timestamp"
            assert dt_util.parse_datetime(sensor.state) == current.generated_at.replace(
                microsecond=0
            )
            assert sensor.attributes["plan_id"] == current.plan_id
            await coordinator_item.sync()
            assert hass.states.get(entity_id).state == sensor.state

            now = dt_util.utcnow()
            replacement = command_plan(now, powers=(-1000, 0), seconds=60)
            assert accept_fixture(coordinator_item.schedule, replacement, now)
            coordinator_item.refresh(now)
            await hass.async_block_till_done()
            updated = hass.states.get(entity_id)
            assert dt_util.parse_datetime(updated.state) == now.replace(microsecond=0)
            assert updated.attributes["plan_id"] == replacement["plan_id"]
            assert updated.attributes["plan_id"] != sensor.attributes["plan_id"]

            with pytest.raises(ValueError, match="Future generation"):
                accept_fixture(
                    coordinator_item.schedule, command_plan(now + timedelta(seconds=1)), now
                )
            coordinator_item.refresh(now + timedelta(seconds=61))
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).state == updated.state
            coordinator_item.schedule.invalidate()
            coordinator_item.refresh(now + timedelta(seconds=61))
            await hass.async_block_till_done()
            assert hass.states.get(entity_id).state == "unavailable"
            assert hass.states.get(entity_id).attributes.get("plan_id") is None

    asyncio.run(scenario())


def test_pause_resume_goes_through_http_and_persists_intent():
    """Toggle the virtual switch. Require authenticated app intent updates and a fresh plan before resumed commands."""

    async def scenario():
        """Toggle the actual virtual switch and verify persisted app intent and a newly accepted plan."""
        async with running_chain() as (hass, entry, _url, _root):
            entry.runtime_data.plan_watch_task.cancel()
            old = entry.runtime_data.schedule.plan.plan_id
            enabled = find(hass, "open_energy_planner_enabled")
            assert enabled.state == "on"
            assert enabled.attributes["icon"] == "mdi:home-lightning-bolt"
            await hass.services.async_call(
                "switch",
                "turn_off",
                {
                    "entity_id": enabled.entity_id,
                },
                blocking=True,
            )
            assert find(hass, "battery_power_target").state == "unavailable"
            assert find(hass, "open_energy_planner_status").state == "paused"
            assert find(hass, "open_energy_planner_enabled").state == "off"
            assert (
                find(hass, "open_energy_planner_enabled").attributes["icon"]
                == "mdi:home-lightning-bolt-outline"
            )
            assert find(hass, "open_energy_planner_active_plan_generated_at").state == "unavailable"
            await hass.services.async_call(
                "switch",
                "turn_on",
                {
                    "entity_id": enabled.entity_id,
                },
                blocking=True,
            )
            assert entry.runtime_data.pending_enabled is None
            assert find(hass, "open_energy_planner_enabled").state == "on"
            assert (
                find(hass, "open_energy_planner_enabled").attributes["icon"]
                == "mdi:home-lightning-bolt"
            )
            assert find(hass, "battery_power_target").state == "unavailable"
            async with asyncio.timeout(2):
                while (await entry.runtime_data.client.plan_status())["plan_id"] in (None, old):
                    await asyncio.sleep(0.01)
            assert await entry.runtime_data.sync_plan()
            assert entry.runtime_data.schedule.plan.plan_id != old
            assert find(hass, "battery_power_target").state == "-1000"
            assert dt_util.parse_datetime(
                find(hass, "open_energy_planner_active_plan_generated_at").state
            ) == entry.runtime_data.schedule.plan.generated_at.replace(microsecond=0)

    asyncio.run(scenario())


def test_unchanged_plan_replacement_does_not_repeat_command_or_power_state_event(monkeypatch):
    """Replace a plan without changing current commands. Require no duplicate command or power-state event."""

    async def scenario():
        """Replace an accepted plan with equal commands and count actual HA command and state events."""
        async with running_chain() as (hass, entry, url, _root):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            coordinator.service_cancel()
            coordinator.service_cancel = None
            async with coordinator.services_lock:
                pass
            request = coordinator.client.request
            exchanges = []

            async def observed_request(method, path, body=None):
                """Count actual HTTP requests while keeping the real plan authority."""
                exchanges.append((method, path.partition("?")[0]))
                return await request(method, path, body)

            monkeypatch.setattr(coordinator.client, "request", observed_request)
            for _ in range(3):
                assert await coordinator.sync_plan()
            assert exchanges == [("GET", "/v1/ha/plan-status")] * 3
            exchanges.clear()
            command_events, power_events = [], []
            power_id = find(hass, "battery_power_target").entity_id
            hass.bus.async_listen(
                f"{DOMAIN}_command", lambda event_item: command_events.append(event_item.data)
            )
            hass.bus.async_listen(
                "state_changed",
                lambda event_item: (
                    power_events.append(event_item.data)
                    if event_item.data["entity_id"] == power_id
                    else None
                ),
            )
            old = entry.runtime_data.schedule.plan.plan_id
            async with (
                ClientSession() as session,
                session.put(
                    url + "/v1/enabled",
                    json={
                        "enabled": True,
                        "request_id": "replace-with-same-command",
                    },
                    headers={"Authorization": f"Bearer {TOKEN}"},
                ) as response,
            ):
                assert response.status == 200
            async with asyncio.timeout(2):
                while (await request("GET", "/v1/ha/plan-status"))["plan_id"] == old:
                    await asyncio.sleep(0.01)
            assert await coordinator.sync_plan()
            assert exchanges == [
                ("GET", "/v1/ha/plan-status"),
                ("GET", "/v1/ha/plan"),
                ("POST", "/v1/ack"),
                ("GET", "/v1/ha/plan-status"),
            ]
            await hass.async_block_till_done()
            assert entry.runtime_data.schedule.plan.plan_id != old
            assert command_events == [] and power_events == []

    asyncio.run(scenario())


def test_actual_boundary_timer_expires_without_app_polling():
    """Advance to an accepted plan boundary without synchronization. Require timer-driven command expiry."""

    async def scenario():
        """Advance HA time beyond command validity without polling and inspect timer-driven expiry."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator_item = entry.runtime_data
            now = dt_util.utcnow()
            accept_fixture(
                coordinator_item.schedule, command_plan(now, powers=(-50, 0), seconds=0.05), now
            )
            coordinator_item.refresh(now)
            await asyncio.sleep(0.2)
            assert find(hass, "battery_power_target").state == "unavailable"
            assert find(hass, "open_energy_planner_status").state == "expired"
            assert find(hass, "open_energy_planner_active_plan_generated_at").state == "unavailable"

    asyncio.run(scenario())


def test_disconnect_preserves_valid_plan_but_cannot_extend_validity():
    """Disconnect the app. Retain a locally valid target only until its original validity deadline."""

    async def scenario():
        """Disconnect transport and verify targets survive only until their original validity deadline."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator_item = entry.runtime_data
            coordinator_item.client.url = "http://127.0.0.1:1"
            await coordinator_item.sync()
            assert find(hass, "battery_power_target").state == "-1000"
            assert coordinator_item.issue == "synchronization_failed"
            assert dt_util.parse_datetime(
                find(hass, "open_energy_planner_active_plan_generated_at").state
            ) == coordinator_item.schedule.plan.generated_at.replace(microsecond=0)
            coordinator_item.refresh(coordinator_item.schedule.plan.valid_until)
            assert find(hass, "battery_power_target").state == "unavailable"

    asyncio.run(scenario())


def test_manual_pause_survives_entry_reload_and_same_entities_are_reused():
    """Reload a paused entry. Preserve disabled intent, reuse entity identities and keep commands unavailable."""

    async def scenario():
        """Reload a paused config entry and compare preserved intent, entity identity and unavailable commands."""
        async with running_chain() as (hass, entry, _url, _root):
            before = set(states(hass))
            await entry.runtime_data.set_enabled(False)
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert set(states(hass)) == before
            assert find(hass, "open_energy_planner_enabled").state == "off"
            assert find(hass, "open_energy_planner_status").state == "paused"
            assert find(hass, "battery_power_target").state == "unavailable"

    asyncio.run(scenario())


def test_ordinary_reload_requires_fresh_plan_over_http():
    """Reloading must not start a second execution window from the saved receipt."""

    async def scenario():
        """Receive a newly published plan through the actual app and HA transport."""
        async with running_chain() as (hass, entry, _url, _root):
            old = entry.runtime_data.schedule.plan.plan_id
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data
            assert (await coordinator.client.plan_status())["acknowledged_plan"] == old
            assert coordinator.schedule.plan is None
            assert find(hass, "battery_power_target").state == "unavailable"
            status = find(hass, "open_energy_planner_status")
            assert status.attributes["execution_reason"] == "not_ready"
            await replan_isolated(coordinator.client, initial_kwh=0.5)
            await coordinator.sync_plan()
            await hass.async_block_till_done()
            assert coordinator.schedule.plan.plan_id != old
            assert find(hass, "battery_power_target").state == "-1000"

    asyncio.run(scenario())


def test_mode_transition_event_contains_coherent_command_and_real_states():
    """Switch fixed/grid-following modes. Require one coherent event matching all actual projected HA states."""

    async def scenario():
        """Switch command modes and inspect actual entity states inside each emitted command event."""
        async with running_chain() as (hass, entry, _url, _root):
            received = []

            def capture(event):
                """Read actual entity states inside the command event listener to detect incoherent publication."""
                received.append(
                    (
                        event.data,
                        find(hass, "battery_power_target").state,
                        find(hass, "battery_control_mode").state,
                        find(hass, "grid_power_target").state,
                    )
                )

            hass.bus.async_listen(f"{DOMAIN}_command", capture)
            coordinator_item = entry.runtime_data
            now = dt_util.utcnow()
            accept_fixture(coordinator_item.schedule, command_plan(now, powers=(None,)), now)
            coordinator_item.refresh(now)
            await hass.async_block_till_done()
            assert received[-1][1:] == ("unknown", "follow_grid_target", "0")
            assert received[-1][0]["devices"]["battery"]["power_w"] is None
            now = dt_util.utcnow()
            accept_fixture(coordinator_item.schedule, command_plan(now, powers=(500,)), now)
            coordinator_item.refresh(now)
            await hass.async_block_till_done()
            assert received[-1][1:] == ("500", "fixed_power", "unknown")
            assert find(hass, "battery_power_target").attributes["icon"] == "mdi:battery-minus"

    asyncio.run(scenario())


def test_user_automation_can_capture_commands_and_fallback_without_hardware():
    """Run a capture-only HA automation. Require pause fallback and resumed command events without device actuation."""

    async def scenario():
        """Use a capture-only HA automation to observe pause and resume events without operating equipment."""
        async with running_chain() as (hass, entry, _url, _root):
            entry.runtime_data.plan_watch_task.cancel()
            old = entry.runtime_data.schedule.plan.plan_id
            captured = []
            hass.bus.async_listen(
                "oep_test_capture", lambda event_item: captured.append(event_item.data)
            )
            assert await async_setup_component(
                hass,
                "automation",
                {
                    "automation": [
                        {
                            "id": "oep_capture_only",
                            "alias": "Capture virtual EMS commands",
                            "triggers": [{"trigger": "event", "event_type": f"{DOMAIN}_command"}],
                            "actions": [
                                {
                                    "event": "oep_test_capture",
                                    "event_data": {
                                        "status": "{{ trigger.event.data.status }}",
                                        "available": "{{ trigger.event.data.available }}",
                                        "mode": "{{ trigger.event.data.mode }}",
                                    },
                                }
                            ],
                        }
                    ]
                },
            )
            await hass.async_block_till_done()
            await entry.runtime_data.set_enabled(False)
            await hass.async_block_till_done()
            assert captured[-1]["status"] == "paused"
            assert captured[-1]["available"] is False
            await entry.runtime_data.set_enabled(True)
            await hass.async_block_till_done()
            assert captured[-1]["status"] != "active"
            async with asyncio.timeout(2):
                while (await entry.runtime_data.client.plan_status())["plan_id"] in (None, old):
                    await asyncio.sleep(0.01)
            assert await entry.runtime_data.sync_plan()
            await hass.async_block_till_done()
            assert captured[-1]["status"] == "active"
            assert captured[-1]["mode"] == "fixed_power"

    asyncio.run(scenario())


def _assert_zero_grid_transition(hass, entry, coordinator, now, ids):
    """A following battery need not have an applicable power command while the independent fixed target stays positive."""
    registry = er.async_get(hass)
    assert hass.states.get(ids["power"]).state == "0"
    assert hass.states.get(ids["power"]).attributes["icon"] == "mdi:battery-outline"
    assert hass.states.get(ids["power"]).attributes["applicable"] is True
    assert hass.states.get(ids["power"]).attributes["grid_device"] is None
    assert hass.states.get(ids["power"]).attributes["measurement_side"] == "battery_terminal_dc"
    assert hass.states.get(ids["mode"]).state == "fixed_power"
    assert hass.states.get(ids["mode"]).attributes["device_class"] == "enum"
    assert hass.states.get(ids["zero_grid"]).state == "off"
    assert hass.states.get(ids["zero_grid"]).attributes["icon"] == "mdi:transmission-tower"
    assert hass.states.get(ids["mode"]).attributes.get("icon") is None
    assert find(hass, "grid_control_mode").state == "inactive"
    assert "icon" not in find(hass, "grid_control_mode").attributes
    assert find(hass, "grid_power_target").state == "unknown"
    assert "icon" not in find(hass, "grid_power_target").attributes
    coordinator.refresh(now + timedelta(seconds=31))
    assert hass.states.get(ids["zero_grid"]).state == "on"
    assert hass.states.get(ids["zero_grid"]).attributes["icon"] == "mdi:transmission-tower-off"
    assert find(hass, "grid_control_mode").state == "zero_grid"
    assert find(hass, "grid_power_target").state == "0"
    assert find(hass, "grid_power_target").attributes["icon"] == "mdi:meter-electric"
    assert hass.states.get(ids["power"]).state == "unknown"
    assert "icon" not in hass.states.get(ids["power"]).attributes
    assert hass.states.get(ids["power"]).attributes["applicable"] is False
    assert hass.states.get(ids["power"]).attributes["grid_device"] == "grid"
    mode = hass.states.get(ids["mode"])
    assert mode.state == "follow_grid_target"
    assert mode.attributes["applicable"] is True
    assert mode.attributes["grid_device"] == "grid"
    assert mode.attributes["measurement_side"] == "battery_terminal_dc"
    assert "plan_id" not in mode.attributes
    assert registry.async_get(ids["power"]).disabled_by is None
    fixed_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_unit_fixed_power")
    assert hass.states.get(fixed_id).state == "500"


def _assert_zero_grid_terminal_states(hass, coordinator, now, ids):
    """Keep historic targets unavailable after expiry or manual pause."""
    pause_at = now + timedelta(seconds=32)
    coordinator.refresh(coordinator.schedule.plan.valid_until)
    assert find(hass, "open_energy_planner_status").state == "expired"

    coordinator.schedule.pause(pause_at)
    coordinator.refresh(coordinator.schedule.plan.valid_until)
    assert find(hass, "open_energy_planner_status").state == "paused"
    assert hass.states.get(ids["power"]).state == "unavailable"
    assert hass.states.get(ids["mode"]).state == "unavailable"
    assert find(hass, "grid_control_mode").state == "unavailable"


def test_multi_device_zero_grid_modes_keep_power_enabled_but_inapplicable():
    """Following publishes grid zero and battery unknown/applicable=false. Fixed idle remains numeric zero, while pause makes all commands unavailable."""

    async def scenario():
        """Exercise actual HA enum sensors, stable registry identities and independent follower/fixed batteries."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.devices = [
                {"id": "follower", "kind": "battery", "name": "Follower", "can_follow_grid": True},
                {"id": "fixed", "kind": "battery", "name": "Fixed"},
            ]
            now = dt_util.utcnow()
            plan = command_plan(now, powers=(0, None, 0))
            for index, step in enumerate(plan["steps"]):
                step["devices"] = {
                    "follower": {
                        "kind": "battery",
                        "mode": "follow_grid_target" if index == 1 else "fixed_power",
                        "power_w": None if index == 1 else 0,
                    },
                    "fixed": {"kind": "battery", "mode": "fixed_power", "power_w": 500},
                }
            accept_fixture(coordinator.schedule, plan, now)
            coordinator.refresh(now)
            await hass.async_block_till_done()
            registry = er.async_get(hass)
            ids = {
                key: registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_unit_follower_{key}"
                )
                for key in ("power", "mode")
            }
            ids["zero_grid"] = registry.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{entry.entry_id}_grid_zero_grid_requested"
            )
            _assert_zero_grid_transition(hass, entry, coordinator, now, ids)
            _assert_zero_grid_terminal_states(hass, coordinator, now, ids)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "status",
    [
        "training_history_required",
        "forward_archive_required",
        "collecting_forward_accuracy",
        "no_consistent_accuracy_benefit",
        "accuracy_validated",
        "comparison_evidence_unreadable",
    ],
)
def test_consumer_daily_model_selection_states_are_valid_ha_estimates(status):
    """Daily model evidence states remain visible without discarding usable baseline forecasts."""
    from types import SimpleNamespace

    from custom_components.open_energy_planner.consumer_sensors import ConsumerSensor, validate

    now = dt_util.utcnow()
    document = {
        "selected": [{"entity_id": "sensor.synthetic_energy", "weather_sensitive": False}],
        "result": {
            "status": "active",
            "devices": [
                {
                    "entity_id": "sensor.synthetic_energy",
                    "status": status,
                    "forecast": {
                        "issued_at": now.isoformat(),
                        "model": "weekday-profile-v1",
                        "unit": "kWh",
                        "steps": [{"start": now.isoformat(), "duration_h": 1, "kwh": 0.5}],
                    },
                }
            ],
        },
    }
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="consumer-status", data={"url": "http://app"}),
        consumer_forecasts=validate(document),
    )
    sensor = ConsumerSensor(coordinator, "sensor.synthetic_energy", "Synthetic appliance", "status")
    assert sensor.native_value == status
    assert status in sensor.options
    power = ConsumerSensor(coordinator, "sensor.synthetic_energy", "Synthetic appliance", "power")
    assert power.available and power.native_value == 500


@pytest.mark.parametrize("duration_hours", [0.25, 0.5, 0.75, 1])
def test_consumer_forecast_projection_is_estimated_and_expires(duration_hours, monkeypatch):
    """HA exposes interval mean W and horizon kWh as estimates. Old forecasts are unavailable, not zero."""
    from types import SimpleNamespace

    from custom_components.open_energy_planner.consumer_sensors import ConsumerSensor, validate

    now = dt_util.utcnow()
    source = "sensor.heat"
    document = {
        "selected": [{"entity_id": source, "weather_sensitive": True}],
        "options": [{"entity_id": source, "name": "Heat pump", "upstream": None}],
        "result": {
            "status": "shadow_waiting_for_decision_evidence",
            "devices": [
                {
                    "entity_id": source,
                    "forecast": {
                        "issued_at": now.isoformat(),
                        "model": "ridge-v2",
                        "unit": "kWh",
                        "steps": [
                            {"start": now.isoformat(), "duration_h": duration_hours, "kwh": 0.125}
                        ],
                    },
                }
            ],
        },
    }
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="consumer-test", data={"url": "http://app"}),
        consumer_forecasts=validate(document),
    )
    power = ConsumerSensor(coordinator, source, "Heat pump", "power")
    energy = ConsumerSensor(coordinator, source, "Heat pump", "energy")
    assert power.native_value == pytest.approx(125 / duration_hours)
    assert energy.native_value == 0.125
    assert power.available and power.extra_state_attributes["estimated"]
    assert power.device_info.name == "Heat pump"
    status = ConsumerSensor(coordinator, source, "Heat pump", "status")
    document["result"]["status"] = "history_or_weather_not_ready"
    document["result"]["devices"][0]["status"] = "shadow_waiting_for_decision_evidence"
    assert status.native_value == "shadow_waiting_for_decision_evidence"
    document["result"]["devices"][0]["status"] = "invented_status"
    with pytest.raises(ValueError, match="status"):
        validate(document)
    document["result"]["devices"][0].pop("status")
    assert status.native_value == "history_or_weather_not_ready"
    document["result"]["devices"][0]["forecast"]["issued_at"] = (
        now - timedelta(hours=1)
    ).isoformat()
    assert not power.available
    forecast = document["result"]["devices"][0]["forecast"]
    deadline = now + timedelta(minutes=5)
    forecast["valid_until"] = deadline.isoformat()
    validate(document)
    assert power.available
    monkeypatch.setattr(dt_util, "utcnow", lambda: deadline)
    assert not power.available
    forecast["valid_until"] = (now - timedelta(hours=2)).isoformat()
    with pytest.raises(ValueError, match="deadline precedes issue"):
        validate(document)
    forecast.pop("valid_until")

    records = document["result"]["devices"]
    records.append(dict(records[0]))
    with pytest.raises(ValueError, match="Unexpected or duplicated consumer forecast"):
        validate(document)
    records.pop()

    document["result"]["devices"][0]["forecast"]["steps"][0]["kwh"] = float("nan")
    with pytest.raises(ValueError, match="quantity"):
        validate(document)


def test_consumer_forecast_accepts_half_open_intervals_across_dst_fallback():
    """A backward clock label still advances in elapsed time with explicit offsets."""
    from custom_components.open_energy_planner.consumer_sensors import validate

    source = "sensor.test_consumer"
    document = {
        "selected": [{"entity_id": source, "weather_sensitive": False}],
        "result": {
            "status": "active",
            "devices": [
                {
                    "entity_id": source,
                    "forecast": {
                        "issued_at": "2026-10-25T02:30:00+02:00",
                        "model": "weekday-profile-v1",
                        "unit": "kWh",
                        "steps": [
                            {
                                "start": "2026-10-25T02:45:00+02:00",
                                "duration_h": 0.25,
                                "kwh": 0.125,
                            },
                            {"start": "2026-10-25T02:00:00+01:00", "duration_h": 0.5, "kwh": 0.25},
                        ],
                    },
                }
            ],
        },
    }
    assert validate(document) is document


def _corrupt_consumer_projection(document, fault):
    """Change one independent part of the authenticated optional forecast fixture."""
    if fault == "status":
        document["result"]["status"] = True
        return
    if fault == "power_entity":
        document["options"][0]["power_entity"] = "binary_sensor.power"
        return
    device = document["result"]["devices"][0]
    if fault == "wrong_source":
        device["entity_id"] = "sensor.other_consumer"
        return

    rows = device["forecast"]["steps"]
    if fault == "duration_h":
        rows[0]["duration_h"] = True
    elif fault == "reordered":
        rows.reverse()
    elif fault == "invalid_start":
        rows[1]["start"] = "2026-10-25T02:00:00"
    else:
        start = datetime.fromisoformat(rows[0]["start"])
        if fault == "overlapping":
            start += timedelta(minutes=30)
        else:
            assert fault == "same_instant_other_offset"
            start = start.astimezone(timezone(timedelta(hours=1)))
        rows[1]["start"] = start.isoformat()


@pytest.mark.parametrize(
    "malformed_field",
    [
        "status",
        "power_entity",
        "duration_h",
        "wrong_source",
        "reordered",
        "overlapping",
        "same_instant_other_offset",
        "invalid_start",
    ],
)
def test_invalid_optional_consumer_projection_keeps_valid_plan(monkeypatch, malformed_field):
    """Malformed read-only forecast metadata cannot revoke or block the independent active command plan."""
    from copy import deepcopy

    from homeassistant.helpers import entity_registry as er

    async def scenario():
        """Publish, withdraw and recover a forecast through actual coordinator service refreshes."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            original = coordinator.client.service_requests
            plan_id = coordinator.schedule.plan.plan_id
            source = "sensor.test_consumer"
            now = dt_util.utcnow()
            later = now + timedelta(hours=2)
            healthy = {
                "options": [{"entity_id": source, "name": "Test consumer"}],
                "selected": [{"entity_id": source, "weather_sensitive": False}],
                "result": {
                    "status": "active",
                    "devices": [
                        {
                            "entity_id": source,
                            "forecast": {
                                "issued_at": now.isoformat(),
                                "model": "weekday-profile-v1",
                                "unit": "kWh",
                                "steps": [
                                    {"start": now.isoformat(), "duration_h": 1, "kwh": 0.25},
                                    {"start": later.isoformat(), "duration_h": 0.5, "kwh": 0.125},
                                ],
                            },
                        }
                    ],
                },
            }
            consumer_document = healthy

            async def service_requests():
                """Keep the real service envelope and replace only the optional forecast."""
                data = await original()
                data["consumers"] = deepcopy(consumer_document)
                return data

            async def read_consumer_sensors():
                """Read the resulting HA registrations and confirm independent command authority."""
                await coordinator.sync()
                await hass.async_block_till_done()
                assert coordinator.schedule.plan.plan_id == plan_id
                assert coordinator.projection.command is not None
                registry = er.async_get(hass)
                return {
                    item.unique_id.rsplit("_", 1)[-1]: hass.states.get(item.entity_id)
                    for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                    if "_consumer_" in item.unique_id
                }

            monkeypatch.setattr(coordinator.client, "service_requests", service_requests)
            initial = await read_consumer_sensors()
            assert set(initial) == {"power", "energy", "status"}
            assert initial["status"].state == "active"
            assert float(initial["power"].state) == 250

            consumer_document = deepcopy(healthy)
            _corrupt_consumer_projection(consumer_document, malformed_field)
            assert await read_consumer_sensors() == {}
            assert coordinator.consumer_forecasts == {}

            consumer_document = healthy
            recovered = await read_consumer_sensors()
            assert {name: state.entity_id for name, state in recovered.items()} == {
                name: state.entity_id for name, state in initial.items()
            }
            assert recovered["status"].state == "active"
            assert float(recovered["energy"].state) == 0.375

    asyncio.run(scenario())


def test_removed_appliance_is_isolated_and_malformed_projection_withdraws_only_task_commands(
    monkeypatch,
):
    """A withdrawn source cannot purge another forecast. Malformed task data clears stale requests while retaining a valid plan."""
    from custom_components.open_energy_planner.appliances import receive

    async def scenario():
        """Use actual coordinator sync to prove optional projection failures do not corrupt independent command/forecast state."""
        async with running_chain() as (_, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.consumer_forecasts = {
                "options": [{"entity_id": "sensor.healthy", "name": "Healthy"}],
                "selected": [],
            }
            receive(
                coordinator,
                {
                    "devices": [
                        {
                            "entity_id": "sensor.removed",
                            "shiftable": True,
                            "task": {"status": "start_not_confirmed"},
                        },
                        {"entity_id": "sensor.healthy", "shiftable": False, "task": None},
                    ]
                },
            )
            assert coordinator.appliances["devices"] == [
                {"entity_id": "sensor.healthy", "shiftable": False, "task": None}
            ]
            assert coordinator.consumer_forecasts["options"][0]["entity_id"] == "sensor.healthy"
            original = coordinator.client.service_requests
            plan_id = coordinator.schedule.plan.plan_id

            async def malformed():
                """Keep a valid forecast envelope while injecting a broken optional task list."""
                data = await original()
                data["consumers"] = {
                    "options": [{"entity_id": "sensor.healthy", "name": "Healthy"}],
                    "selected": [],
                    "result": None,
                }
                data["appliances"] = {"devices": [None]}
                return data

            monkeypatch.setattr(coordinator.client, "service_requests", malformed)
            await coordinator.sync()
            assert coordinator.appliances == {}
            assert coordinator.consumer_forecasts["options"][0]["entity_id"] == "sensor.healthy"
            assert coordinator.schedule.plan.plan_id == plan_id
            assert coordinator.projection.command is not None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "defect,reason",
    [
        ("permission", "invalid permission"),
        ("request_type", "Invalid start request"),
        ("request", "Start request does not match its task"),
        ("attempt_timestamp", "Timestamp must include a timezone"),
    ],
)
def test_appliance_projection_validates_every_row_before_publishing_a_request(defect, reason):
    """A malformed later row prevents any earlier start request or partial state change."""
    from homeassistant.core import callback
    from homeassistant.helpers import device_registry as dr

    from custom_components.open_energy_planner.appliances import consumer_identity, receive
    from custom_components.open_energy_planner.const import projection_id

    async def scenario():
        """Listen to the real HA bus before admitting invalid and valid documents."""
        async with running_chain(fixture_devices=False) as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            first = "sensor.first_appliance"
            second = "sensor.second_appliance"
            coordinator.consumer_forecasts = {
                "options": [{"entity_id": first}, {"entity_id": second}]
            }
            previous = {"devices": [{"entity_id": second, "shiftable": False}]}
            coordinator.appliances = previous
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, projection_id(entry) + "_" + consumer_identity(first))},
                name="First appliance",
            )
            requests = []

            @callback
            def collect_request(event):
                """Record published request fields without starting physical work."""
                requests.append(dict(event.data))

            hass.bus.async_listen(DOMAIN + "_appliance_request", collect_request)
            deadline = (dt_util.utcnow() + timedelta(minutes=5)).isoformat()
            request = {"task_id": "task", "attempt_id": "attempt", "expires_at": deadline}
            row = {
                "entity_id": first,
                "shiftable": True,
                "task": {
                    "id": "task",
                    "status": "requested",
                    "deadline": deadline,
                    "attempt": {"id": "attempt", "expires_at": deadline},
                },
                "request": request,
            }
            invalid = {**row, "entity_id": second}
            if defect == "permission":
                invalid["shiftable"] = "yes"
            elif defect == "request_type":
                invalid["request"] = ["invalid"]
            elif defect == "request":
                invalid["request"] = {**request, "attempt_id": "unrelated_attempt"}
            else:
                invalid["task"] = {
                    **row["task"],
                    "attempt": {"id": "attempt", "expires_at": "2026-11-29T12:00:00"},
                }
                invalid["request"] = {**request, "attempt_id": "unrelated_attempt"}
            with pytest.raises(ValueError, match=reason):
                receive(coordinator, {"devices": [row, invalid]})
            await hass.async_block_till_done()
            assert requests == []
            assert coordinator.appliances is previous

            receive(coordinator, {"devices": [row]})
            await hass.async_block_till_done()
            assert requests == [{"device_id": device.id, **request}]
            assert coordinator.appliances["devices"] == [row]

    asyncio.run(scenario())


def test_withdrawn_consumer_removes_its_empty_virtual_device():
    """Withdrawing an Energy forecast selection removes its three sensors and the now-empty virtual device."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    async def scenario():
        """Reconcile through actual HA registration/listeners, not mocked device removal calls."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.consumer_forecasts = {
                "options": [{"entity_id": "sensor.heat", "name": "Heat pump", "upstream": None}],
                "selected": [{"entity_id": "sensor.heat", "weather_sensitive": True}],
            }
            coordinator.refresh()
            await hass.async_block_till_done()
            registry = er.async_get(hass)
            consumer_entries = [
                item
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if "_consumer_" in item.unique_id
            ]
            assert len(consumer_entries) == 3
            device_id = consumer_entries[0].device_id
            assert dr.async_get(hass).async_get(device_id)
            coordinator.consumer_forecasts = {}
            coordinator.refresh()
            await hass.async_block_till_done()
            assert not [
                item
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if "_consumer_" in item.unique_id
            ]
            assert dr.async_get(hass).async_get(device_id) is None

    asyncio.run(scenario())


def test_appliance_schedule_sensors_use_the_accepted_profile_not_new_learning():
    """Four accepted quarter phases mean 60 minutes and 11:00 completion, even after the average grows to two hours."""
    from datetime import UTC
    from types import SimpleNamespace

    from custom_components.open_energy_planner.appliances import ApplianceSensor

    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="schedule-evidence", data={"url": "http://test"}),
        appliances={
            "devices": [
                {
                    "entity_id": "sensor.dishwasher",
                    "shiftable": True,
                    "profile": {"power_w": [1000] * 8},
                    "task": {
                        "scheduled_start": "2026-10-24T10:00:00+00:00",
                        "profile": {"power_w": [1000] * 4},
                    },
                }
            ]
        },
    )
    duration = ApplianceSensor(coordinator, "sensor.dishwasher", "Dishwasher", "cycle_duration")
    completion = ApplianceSensor(
        coordinator, "sensor.dishwasher", "Dishwasher", "planned_completion"
    )
    assert duration.native_value == 60
    assert completion.native_value == datetime(2026, 10, 24, 11, tzinfo=UTC)
    for sensor, key, object_id in (
        (duration, "appliance_cycle_duration", "Expected cycle duration"),
        (completion, "appliance_planned_completion", "Planned completion"),
    ):
        assert sensor.translation_key == key
        assert not hasattr(sensor, "_attr_name")
        assert sensor.suggested_object_id == object_id


@pytest.mark.parametrize("platform", ["date", "time", "button", "sensor"])
def _assert_appliance_entity_icons(hass, entry, source):
    """Verify explicit appliance action icons and translated or device-class sensor defaults."""
    from custom_components.open_energy_planner.appliances import consumer_identity

    registry = er.async_get(hass)
    identity = consumer_identity(source)
    expected = {
        ("date", "finish_date"): "mdi:calendar",
        ("time", "finish_time"): "mdi:clock-outline",
        ("button", "ready_for_planning"): "mdi:calendar-check",
        ("button", "cancel_planning"): "mdi:calendar-remove",
    }
    for (domain, key), icon in expected.items():
        entity_id = registry.async_get_entity_id(
            domain, DOMAIN, f"{entry.entry_id}_{identity}_{key}"
        )
        assert hass.states.get(entity_id).attributes.get("icon") == icon
    for domain, key in (
        ("sensor", "task_status"),
        ("sensor", "start_request"),
        ("sensor", "status"),
        ("sensor", "power"),
    ):
        entity_id = registry.async_get_entity_id(
            domain, DOMAIN, f"{entry.entry_id}_{identity}_{key}"
        )
        assert "icon" not in hass.states.get(entity_id).attributes


@pytest.mark.parametrize("platform", ["date", "time", "button", "sensor"])
def test_appliance_controls_reconcile_after_pending_removal(monkeypatch, platform):
    """Re-enabling shifting during removal preserves all replacement controls and task sensors."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.open_energy_planner.appliance_controls import ApplianceReady
    from custom_components.open_energy_planner.appliances import ApplianceSensor
    from custom_components.open_energy_planner.date import ApplianceDate
    from custom_components.open_energy_planner.time import ApplianceTime

    async def scenario():
        """Hold real HA entity removal across a newer coordinator update, then verify registry and states."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            source = "sensor.dishwasher_energy"
            coordinator.consumer_forecasts = {
                "options": [{"entity_id": source, "name": "Dishwasher", "upstream": None}],
                "selected": [{"entity_id": source, "weather_sensitive": False}],
            }
            row = {"entity_id": source, "shiftable": True}
            coordinator.appliances = {"devices": [row]}
            coordinator.refresh()
            await hass.async_block_till_done()
            _assert_appliance_entity_icons(hass, entry, source)
            registry = er.async_get(hass)
            original_entity_ids_by_unique_id = {
                item.unique_id: item.entity_id
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if item.domain == platform and "_consumer_" in item.unique_id
            }
            assert original_entity_ids_by_unique_id
            entity_type = {
                "date": ApplianceDate,
                "time": ApplianceTime,
                "button": ApplianceReady,
                "sensor": ApplianceSensor,
            }[platform]
            entered, release = asyncio.Event(), asyncio.Event()
            original_remove = entity_type.async_remove

            async def delayed_remove(entity, *args, **kwargs):
                """Pause the old entity before HA removes its state and registry association."""
                entered.set()
                await release.wait()
                return await original_remove(entity, *args, **kwargs)

            monkeypatch.setattr(entity_type, "async_remove", delayed_remove)
            row["shiftable"] = False
            coordinator.refresh()
            await asyncio.wait_for(entered.wait(), timeout=5)
            row["shiftable"] = True
            coordinator.refresh()
            await asyncio.sleep(0)
            release.set()
            await hass.async_block_till_done()
            for unique_id, entity_id in original_entity_ids_by_unique_id.items():
                assert registry.async_get_entity_id(platform, DOMAIN, unique_id) == entity_id
                assert hass.states.get(entity_id) is not None

    asyncio.run(scenario())


def test_dutch_appliance_sensor_names_keep_english_entity_ids_after_shift_toggle():
    """A Dutch display name never changes the entity ID base when shift permission is withdrawn and restored."""

    async def scenario():
        """Reconcile real HA entities in Dutch and compare registry IDs across a shift toggle."""
        from custom_components.open_energy_planner.appliances import consumer_identity

        async with running_chain() as (hass, entry, _url, _root):
            hass.config.language = "nl"
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data
            source = "sensor.dishwasher_energy"
            coordinator.consumer_forecasts = {
                "options": [{"entity_id": source, "name": "Dishwasher", "upstream": None}],
                "selected": [{"entity_id": source, "weather_sensitive": False}],
            }
            row = {"entity_id": source, "shiftable": True}
            coordinator.appliances = {"devices": [row]}
            coordinator.refresh()
            await hass.async_block_till_done()
            registry = er.async_get(hass)
            identity = consumer_identity(source)
            unique_id = f"{entry.entry_id}_{identity}_planned_completion"
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            assert entity_id is not None
            assert entity_id.endswith("_planned_completion")
            assert hass.states.get(entity_id).name.endswith("Geplande voltooiing")
            row["shiftable"] = False
            coordinator.refresh()
            await hass.async_block_till_done()
            assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
            row["shiftable"] = True
            coordinator.refresh()
            await hass.async_block_till_done()
            assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) == entity_id
            assert hass.states.get(entity_id).name.endswith("Geplande voltooiing")

    asyncio.run(scenario())


def test_mixed_consumer_history_keeps_the_ready_devices_forecast(tmp_path, monkeypatch):
    """The real mixed-history producer retains a ready forecast through the strict HA projection."""
    import json
    from dataclasses import replace
    from types import SimpleNamespace

    from custom_components.open_energy_planner.consumer_sensors import ConsumerSensor, validate
    from open_energy_planner.appliances.forecasting import (
        ConsumerForecasts,
        ForecastIssue,
        build_components,
        parse_selection,
    )
    from open_energy_planner.demand.storage import DemandStore
    from tests.app.demand.test_demand import START, channel, config
    from tests.database.support.archive import make_store

    consumers = ConsumerForecasts(make_store(tmp_path, DemandStore).documents)
    members = ("sensor.ready", "sensor.short")
    consumers.sync(
        {
            "entities": [{"entity_id": entity} for entity in members],
            "suggestions": {
                "consumers": [{"entity_id": entity, "upstream": None} for entity in members]
            },
        }
    )
    consumers.save(
        parse_selection([{"entity_id": entity, "weather_sensitive": False} for entity in members]),
        consumers.version,
    )
    hours = 35 * 24
    consumers.histories["sensor.ready"] = channel("sensor.ready", [0.2] * hours)
    short = channel("sensor.short", [0.1] * hours)
    consumers.histories["sensor.short"] = replace(short, hours=short.hours[-60:])
    now = START + timedelta(hours=hours)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    _, consumers.result = build_components(
        config(),
        (channel("sensor.house", [0.5] * hours),),
        ForecastIssue((), now),
        consumers.inputs(),
    )
    document = consumers.document()
    assert document["result"]["status"] == "partial_history"
    assert [item["entity_id"] for item in document["result"]["devices"]] == ["sensor.ready"]
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="mixed-history", data={"url": "http://app"}),
        consumer_forecasts=validate(document),
    )
    ready = ConsumerSensor(coordinator, "sensor.ready", "Ready appliance", "power")
    missing = ConsumerSensor(coordinator, "sensor.short", "Short-history appliance", "power")
    status = ConsumerSensor(coordinator, "sensor.ready", "Ready appliance", "status")
    for name in ("strings.json", "translations/en.json"):
        labels = json.loads((COMPONENT / name).read_text(encoding="utf-8"))["entity"]["sensor"]
        assert (
            labels[status.translation_key]["state"]["partial_history"] == "Some history unavailable"
        )
        assert "partial_history" not in labels["status"]["state"]
    assert ready.available and ready.native_value == pytest.approx(200)
    assert not missing.available
