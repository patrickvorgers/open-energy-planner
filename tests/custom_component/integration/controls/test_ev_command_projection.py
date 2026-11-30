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
    from tests.ha_contract.support.commands import command_plan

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
            coordinator.schedule.accept(plan, now)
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
