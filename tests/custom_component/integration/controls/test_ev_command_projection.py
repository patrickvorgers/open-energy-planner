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
