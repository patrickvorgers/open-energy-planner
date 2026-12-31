"""Characterize the current EV command admission through both native HA projections."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant", reason="Run in the pinned real-HA test image")

from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner import ev
from custom_components.open_energy_planner.ev_controls import EVCharging, EVSensor
from custom_components.open_energy_planner.protocol import Command, DeviceCommand, Projection
from tests.custom_component.support.chain import running_chain


def test_ev_native_power_and_permission_share_current_session_and_request_guard(monkeypatch):
    """Use a coherent current target or withdraw both native outputs without physical actions."""

    async def scenario():
        """Exercise actual HA state reads and native entity projections with a deterministic clock."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            connected, soc = "binary_sensor.ev_connection_fixture", "sensor.ev_soc_fixture"
            hass.states.async_set(connected, "on")
            hass.states.async_set(soc, "30", {"unit_of_measurement": "%"})
            ready = dt_util.utcnow()
            departure = ready + timedelta(minutes=10)
            clock = [ready]
            target = DeviceCommand(
                "point", "ev", power_w=2000, vehicle_id="car", session_id="nonce"
            )
            request = {
                "status": "planned",
                "ready_at": ready.isoformat(),
                "departure": departure.isoformat(),
                "target_soc": 85,
            }
            point = {
                "id": "point",
                "name": "Fixture charge point",
                "vehicle_id": "car",
                "connected_entity": connected,
                "control": "variable",
                "maximum_w": 2000,
            }
            vehicle = {
                "id": "car",
                "soc_entity": soc,
                "charging_request": request,
                "maximum_w": 2000,
            }
            session = {"session_id": "nonce", "connected": True}
            context = {"revision": "current"}
            coordinator = SimpleNamespace(
                hass=hass,
                entry=entry,
                closed=False,
                ev_writes_pending=0,
                ev_sessions={"point": session},
                ev={"points": [point], "vehicles": [vehicle], "revision": "current"},
                schedule=SimpleNamespace(document={"ev_context": context}),
                projection=Projection("active", Command("inactive", (target,))),
            )
            power = EVSensor(coordinator, "points", point, "power")
            permission = EVCharging(coordinator, "points", point, "charging")

            def outputs():
                """Read both native outputs through their actual properties."""
                return power.native_value, permission.is_on

            with monkeypatch.context() as patch:
                patch.setattr(ev.dt_util, "utcnow", lambda: clock[0])
                assert outputs() == (2000, True)
                clock[0] = ready - timedelta(microseconds=1)
                assert outputs() == (0, False)
                clock[0] = departure
                assert outputs() == (0, False)
                clock[0] = ready
                for owner, key, value in (
                    (session, "session_id", "superseded"),
                    (session, "connected", False),
                    (point, "vehicle_id", "other-car"),
                    (point, "control", "read_only"),
                    (point, "maximum_w", 1999),
                    (vehicle, "maximum_w", 1999),
                    (context, "revision", "superseded"),
                    (request, "target_soc", 30),
                ):
                    previous = owner[key]
                    owner[key] = value
                    assert outputs() == (0, False), key
                    owner[key] = previous
                    assert outputs() == (2000, True), key
                coordinator.ev_writes_pending = 1
                assert outputs() == (0, False)
                coordinator.ev_writes_pending = 0
                hass.states.async_set(connected, "off")
                assert outputs() == (0, False)
                hass.states.async_set(connected, "on")
                other_point = replace(target, device_id="other-point")
                coordinator.projection = Projection("active", Command("inactive", (other_point,)))
                assert outputs() == (0, False)
                coordinator.projection = Projection("paused", None)
                assert outputs() == (0, False)
                zero = replace(target, power_w=0)
                coordinator.projection = Projection("active", Command("inactive", (zero,)))
                assert ev.command(coordinator, point) is zero
                assert outputs() == (0, False)

    asyncio.run(scenario())


def test_ev_soc_event_only_withdraws_its_previously_granted_command():
    """Keep a previously stopped point stopped when a different vehicle reaches its target."""
    from custom_components.open_energy_planner.coordinator import PlanCoordinator
    from tests.ha_contract.support.commands import accept_fixture, command_plan

    async def scenario():
        """Let both cars reach target independently and keep their original plan and sessions."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            coordinator = PlanCoordinator(hass, entry, None)
            now = dt_util.utcnow()
            departure = now + timedelta(minutes=5)
            plan = command_plan(now, powers=(0, 0))
            plan["ev_context"] = {"revision": "current", "work": []}
            coordinator.ev = {"points": [], "vehicles": [], "revision": "current"}
            targets = {}
            for suffix in ("first", "second"):
                point_id, vehicle_id, nonce = f"point-{suffix}", f"car-{suffix}", f"nonce-{suffix}"
                connected = f"binary_sensor.connected_{suffix}"
                soc = f"sensor.soc_{suffix}"
                hass.states.async_set(connected, "on")
                hass.states.async_set(soc, "30", {"unit_of_measurement": "%"})
                coordinator.ev_sessions[point_id] = {"session_id": nonce, "connected": True}
                coordinator.ev["points"].append(
                    {
                        "id": point_id,
                        "vehicle_id": vehicle_id,
                        "connected_entity": connected,
                        "control": "variable",
                        "maximum_w": 2000,
                    }
                )
                coordinator.ev["vehicles"].append(
                    {
                        "id": vehicle_id,
                        "soc_entity": soc,
                        "maximum_w": 2000,
                        "actual": {"soc": 40, "measured_soc": 30, "observed_at": now.isoformat()},
                        "charging_request": {
                            "status": "planned",
                            "ready_at": now.isoformat(),
                            "departure": departure.isoformat(),
                            "target_soc": 85,
                        },
                    }
                )
                plan["ev_context"]["work"].append(
                    {
                        "point_id": point_id,
                        "vehicle_id": vehicle_id,
                        "session_id": nonce,
                        "maximum_w": 2000,
                        "minimum_w": 0,
                        "control": "variable",
                        "ready_at": now.isoformat(),
                        "deadline": plan["valid_until"],
                    }
                )
                targets[point_id] = {
                    "kind": "ev",
                    "power_w": 2000,
                    "vehicle_id": vehicle_id,
                    "session_id": nonce,
                }
            for step in plan["steps"]:
                step["devices"].update(targets)
            accept_fixture(coordinator.schedule, plan, now)
            coordinator.refresh(now)
            installed_plan = coordinator.schedule.plan
            ev.watch_inputs(coordinator)

            def powers():
                """Read published EV targets in charge-point order."""
                return tuple(
                    target.power_w
                    for target in coordinator.projection.command.devices
                    if target.kind == "ev"
                )

            try:
                assert powers() == (2000, 2000)
                hass.states.async_set("sensor.soc_first", "85", {"unit_of_measurement": "%"})
                await hass.async_block_till_done()
                assert powers() == (None, 2000)
                hass.states.async_set("sensor.soc_first", "unavailable")
                await hass.async_block_till_done()
                assert powers() == (None, 2000)
                hass.states.async_set("sensor.soc_second", "85", {"unit_of_measurement": "%"})
                await hass.async_block_till_done()
                assert powers() == (None, None)
                assert coordinator.schedule.plan is installed_plan
                assert coordinator.ev_sessions["point-first"]["session_id"] == "nonce-first"
                assert coordinator.ev_sessions["point-second"]["session_id"] == "nonce-second"
            finally:
                coordinator.ev_cancel()
                coordinator.boundary_cancel()

    asyncio.run(scenario())


@pytest.mark.parametrize("lost_power", [0, "unavailable", 10500, 11500])
def test_early_ev_continuation_withdraws_on_power_loss_until_new_start_boundary(
    monkeypatch, lost_power
):
    """An on/off grant below the normal start time cannot restart after a confirmed dropout."""
    from custom_components.open_energy_planner.coordinator import PlanCoordinator
    from tests.ha_contract.support.commands import accept_fixture, command_plan

    async def verify():
        """Use a real accepted native plan, HA state notifications and both virtual outputs."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            coordinator = PlanCoordinator(hass, entry, None)
            real_now = dt_util.utcnow
            clock = [None]
            now = real_now()
            boundary = now + timedelta(seconds=155)
            plan = command_plan(now, powers=(0, 0), seconds=300)
            connected, soc, meter = (
                "binary_sensor.ev_continuing",
                "sensor.ev_charge_soc",
                "sensor.ev_charge_power",
            )
            point = {
                "id": "point",
                "name": "EV fixture",
                "vehicle_id": "car",
                "connected_entity": connected,
                "power_entity": meter,
                "energy_entity": "sensor.ev_charge_energy",
                "control": "on_off",
                "maximum_w": 11000,
            }
            vehicle = {
                "id": "car",
                "soc_entity": soc,
                "maximum_w": 11000,
                "charging_request": {
                    "status": "planned",
                    "ready_at": now.isoformat(),
                    "departure": plan["valid_until"],
                    "target_soc": 85,
                },
            }
            coordinator.ev = {"points": [point], "vehicles": [vehicle], "revision": "current"}
            coordinator.ev_sessions["point"] = {"session_id": "nonce", "connected": True}
            plan["ev_context"] = {
                "revision": "current",
                "work": [
                    {
                        "point_id": "point",
                        "vehicle_id": "car",
                        "session_id": "nonce",
                        "minimum_w": 11000,
                        "maximum_w": 11000,
                        "control": "on_off",
                        "ready_at": now.isoformat(),
                        "deadline": plan["valid_until"],
                        "continuation_until": boundary.isoformat(),
                    }
                ],
            }
            for step in plan["steps"]:
                step["devices"]["point"] = {
                    "kind": "ev",
                    "power_w": 11000,
                    "vehicle_id": "car",
                    "session_id": "nonce",
                }
            sensor = EVSensor(coordinator, "points", point, "power")
            permission = EVCharging(coordinator, "points", point, "charging")

            def outputs():
                """Read the same actual native EV sensor and permission as an automation."""
                return sensor.native_value, permission.is_on

            with monkeypatch.context() as patch:
                patch.setattr(ev.dt_util, "utcnow", lambda: clock[0] or real_now())
                hass.states.async_set(connected, "on")
                hass.states.async_set(soc, "30", {"unit_of_measurement": "%"})
                hass.states.async_set(meter, "10900", {"unit_of_measurement": "W"})
                hass.states.async_set(point["energy_entity"], "10", {"unit_of_measurement": "kWh"})
                capture_context = {
                    "configuration_version": "current",
                    "vehicles": [],
                    "points": [point],
                }
                assert (
                    ev.capture(coordinator, capture_context, real_now())["points"][0]["power_w"]
                    == 10900
                )
                accept_fixture(coordinator.schedule, plan, now)
                assert ev.power_reading(hass, point, real_now()) is not None
                coordinator.refresh(now)
                ev.watch_inputs(coordinator)
                try:
                    assert outputs() == (11000, True)
                    assert ev.next_continuation_boundary(coordinator, now) == boundary
                    for value in (10501, 11499):
                        hass.states.async_set(meter, str(value), {"unit_of_measurement": "W"})
                        await hass.async_block_till_done()
                        assert outputs() == (11000, True)
                    hass.states.async_set(meter, str(lost_power), {"unit_of_measurement": "W"})
                    await hass.async_block_till_done()
                    assert outputs() == (0, False)
                    hass.states.async_set(meter, "10900", {"unit_of_measurement": "W"})
                    await hass.async_block_till_done()
                    coordinator.refresh(now)
                    assert outputs() == (0, False)
                    clock[0] = boundary
                    coordinator.refresh(boundary)
                    assert outputs() == (11000, True)
                    hass.states.async_set(connected, "off")
                    await hass.async_block_till_done()
                    assert outputs() == (0, False)
                finally:
                    if coordinator.boundary_cancel:
                        coordinator.boundary_cancel()
                    if coordinator.ev_cancel:
                        coordinator.ev_cancel()

    asyncio.run(verify())


def _variable_ev_plan(now, session, minimum, watts, *, continuation=True):
    """Build the exact command and execution evidence for one replacement."""
    from tests.ha_contract.support.commands import command_plan

    plan = command_plan(now, powers=(0, 0), seconds=900)
    plan["bounded_execution"] = True
    work = {
        "point_id": "point",
        "vehicle_id": "car",
        "session_id": session,
        "minimum_w": minimum,
        "maximum_w": 11000,
        "control": "variable",
        "ready_at": now.isoformat(),
        "deadline": plan["valid_until"],
    }
    if continuation:
        work["continuation_until"] = (now + timedelta(seconds=155)).isoformat()
    plan["ev_context"] = {"revision": "current", "work": [work]}
    for step in plan["steps"]:
        step["devices"]["point"] = {
            "kind": "ev",
            "power_w": watts,
            "vehicle_id": "car",
            "session_id": session,
        }
    return plan


def _variable_ev_fixture(hass, coordinator, now, departure):
    """Connect one identified variable charge point to real HA meter entities."""
    point = {
        "id": "point",
        "name": "Variable EV fixture",
        "vehicle_id": "car",
        "connected_entity": "binary_sensor.ev_variable_connected",
        "soc_entity": "sensor.ev_variable_soc",
        "power_entity": "sensor.ev_variable_meter",
        "energy_entity": "sensor.ev_variable_energy",
        "control": "variable",
        "minimum_w": 1400,
        "maximum_w": 11000,
    }
    vehicle = {
        "id": "car",
        "soc_entity": point["soc_entity"],
        "maximum_w": 11000,
        "charging_request": {
            "status": "planned",
            "ready_at": now.isoformat(),
            "departure": departure.isoformat(),
            "target_soc": 85,
        },
    }
    coordinator.ev = {"points": [point], "vehicles": [vehicle], "revision": "current"}
    coordinator.ev_sessions["point"] = {"session_id": "nonce", "connected": True}
    hass.states.async_set(point["connected_entity"], "on")
    hass.states.async_set(point["soc_entity"], "30", {"unit_of_measurement": "%"})
    hass.states.async_set(point["energy_entity"], "10", {"unit_of_measurement": "kWh"})
    hass.states.async_set(point["power_entity"], "7200", {"unit_of_measurement": "W"})
    return point


def _accept_ev_replacement(coordinator, now, watts, *, session="nonce", continuation=True):
    """Accept an exact plan and publish its current native projection."""
    from tests.ha_contract.support.commands import accept_offer

    candidate = _variable_ev_plan(now, session, 1400, watts, continuation=continuation)
    assert accept_offer(coordinator.schedule, candidate, now)
    assert coordinator.schedule.document["plan_id"] == candidate["plan_id"]
    coordinator.refresh(now)


async def _assert_variable_meter_dropout(coordinator, meter, requested, charging):
    """Withdraw and latch the accepted early grant on a Home Assistant meter event."""
    hass = coordinator.hass
    ev.watch_inputs(coordinator)
    try:
        hass.states.async_set(meter, "0", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert "point" in coordinator.ev_continuation_blocks
        target = next(item for item in coordinator.projection.command.devices if item.kind == "ev")
        assert target.power_w is None
        assert (requested.native_value, charging.is_on) == (0, False)
        hass.states.async_set(meter, "7200", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert (requested.native_value, charging.is_on) == (0, False)
    finally:
        coordinator.ev_cancel()
        coordinator.ev_cancel = None
        coordinator.ev_watch = None


@pytest.mark.parametrize("dropout", ["meter_off", "stale", "disconnect", "different_session"])
def test_variable_ev_entity_continues_across_replacements(monkeypatch, dropout):
    """Three accepted plans can adjust a running charge without an intermediate off grant."""
    from custom_components.open_energy_planner.coordinator import PlanCoordinator

    async def verify():
        """Follow real native projected values and revoke an unproved early grant."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            coordinator = PlanCoordinator(hass, entry, None)
            current = dt_util.utcnow()
            point = _variable_ev_fixture(
                hass, coordinator, current, current + timedelta(minutes=45)
            )
            clock = [dt_util.utcnow()]
            monkeypatch.setattr(ev.dt_util, "utcnow", lambda: clock[0])
            requested = EVSensor(coordinator, "points", point, "power")
            charging = EVCharging(coordinator, "points", point, "charging")
            meter = point["power_entity"]
            evidence = ev.capture(
                coordinator,
                {"configuration_version": "current", "vehicles": [], "points": [point]},
                clock[0],
            )["points"][0]
            assert evidence["power_w"] == 7200
            assert evidence["power_reported_at"]
            try:
                for index, watts in enumerate((7200, 7200, 5000, 6500)):
                    clock[0] += timedelta(seconds=5)
                    _accept_ev_replacement(coordinator, clock[0], watts, continuation=bool(index))
                    assert (requested.native_value, charging.is_on) == (watts, True)
                if dropout == "meter_off":
                    await _assert_variable_meter_dropout(coordinator, meter, requested, charging)
                clock[0] += timedelta(seconds=5)
                _accept_ev_replacement(coordinator, clock[0], 0)
                assert (requested.native_value, charging.is_on) == (0, False)
                clock[0] += timedelta(seconds=5)
                if dropout == "meter_off":
                    hass.states.async_set(meter, "0", {"unit_of_measurement": "W"})
                if dropout == "stale":
                    measured = ev.power_reading(hass, point, clock[0])
                    clock[0] += timedelta(seconds=300)
                    monkeypatch.setattr(
                        ev,
                        "power_reading",
                        lambda *_: measured,
                    )
                if dropout == "disconnect":
                    hass.states.async_set(point["connected_entity"], "off")
                session = "different-nonce" if dropout == "different_session" else "nonce"
                _accept_ev_replacement(coordinator, clock[0], 6500, session=session)
                assert (requested.native_value, charging.is_on) == (
                    (6500, True) if dropout == "stale" else (0, False)
                )
            finally:
                if coordinator.boundary_cancel:
                    coordinator.boundary_cancel()

    asyncio.run(verify())


def test_ev_startup_uses_original_local_request_time_across_replacements(monkeypatch):
    """The two real HA outputs stay on while an already requested EV is still starting."""
    from custom_components.open_energy_planner.coordinator import PlanCoordinator

    async def verify():
        """Project three plans with no measured consumption and a configured off status."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            coordinator = PlanCoordinator(hass, entry, None)
            now = dt_util.utcnow()
            point = _variable_ev_fixture(hass, coordinator, now, now + timedelta(minutes=45))
            status = "binary_sensor.ev_charging"
            coordinator.ev["vehicles"][0]["charging_entity"] = status
            hass.states.async_set(status, "off")
            hass.states.async_set(point["power_entity"], "0", {"unit_of_measurement": "W"})
            clock = [dt_util.utcnow()]
            started = clock[0]
            monkeypatch.setattr(ev.dt_util, "utcnow", lambda: clock[0])
            requested = EVSensor(coordinator, "points", point, "power")
            charging = EVCharging(coordinator, "points", point, "charging")
            try:
                _accept_ev_replacement(coordinator, started, 7200, continuation=False)
                assert (requested.native_value, charging.is_on) == (7200, True)
                for seconds, watts in ((24, 7200), (44, 5000)):
                    clock[0] = started + timedelta(seconds=seconds)
                    _accept_ev_replacement(coordinator, clock[0], watts)
                    assert (requested.native_value, charging.is_on) == (watts, True)
                    assert coordinator.ev_startup["point"][2] == started
                clock[0] = started + timedelta(seconds=60)
                coordinator.refresh(clock[0])
                assert (requested.native_value, charging.is_on) == (0, False)
            finally:
                if coordinator.boundary_cancel:
                    coordinator.boundary_cancel()

    asyncio.run(verify())


@pytest.mark.parametrize("lost_status", ["off", "unknown", "unavailable"])
def test_configured_charging_status_vetoes_an_unchanged_positive_meter(monkeypatch, lost_status):
    """The charging-status guard catches a stop or source outage even with an unchanged AC meter."""
    from custom_components.open_energy_planner.coordinator import PlanCoordinator

    async def verify():
        """Project the same session through an early replacement and a status-only change."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            coordinator = PlanCoordinator(hass, entry, None)
            now = dt_util.utcnow()
            point = _variable_ev_fixture(hass, coordinator, now, now + timedelta(minutes=45))
            status = "binary_sensor.ev_charging"
            coordinator.ev["vehicles"][0]["charging_entity"] = status
            hass.states.async_set(status, "on")
            clock = [dt_util.utcnow()]
            monkeypatch.setattr(ev.dt_util, "utcnow", lambda: clock[0])
            requested = EVSensor(coordinator, "points", point, "power")
            charging = EVCharging(coordinator, "points", point, "charging")
            try:
                _accept_ev_replacement(coordinator, clock[0], 7200, continuation=False)
                clock[0] += timedelta(seconds=301)
                _accept_ev_replacement(coordinator, clock[0], 6500)
                assert (requested.native_value, charging.is_on) == (6500, True)
                ev.watch_inputs(coordinator)
                hass.states.async_set(status, lost_status)
                await hass.async_block_till_done()
                assert (requested.native_value, charging.is_on) == (0, False)
            finally:
                if coordinator.boundary_cancel:
                    coordinator.boundary_cancel()
                if coordinator.ev_cancel:
                    coordinator.ev_cancel()

    asyncio.run(verify())
