"""Exercise current EV service data through real registered command entities."""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.const import DOMAIN
from tests.app.ev.support.devices import CAR, POINT, SESSION, settings
from tests.custom_component.support.chain import find, running_chain
from tests.ha_contract.support.commands import accept_fixture, command_plan

REVISION = "synthetic-ev-revision"


def _install_ev_fixture(coordinator, now):
    """Pair a real local connection and current request with an admitted fixture plan."""
    configuration = settings()
    vehicle = configuration["vehicles"][0]
    point = configuration["points"][0]
    deadline = (now + timedelta(hours=1)).isoformat()
    vehicle.update(
        name="Synthetic vehicle",
        next_departure=deadline,
        charging_request={
            "id": "request",
            "version": "request-version",
            "vehicle_id": CAR,
            "status": "planned",
            "ready_at": now.isoformat(),
            "departure": deadline,
            "target_soc": 80,
            "repeat_weekdays": [],
        },
    )
    point.update(
        name="Synthetic wallbox",
        vehicle_ids=[CAR],
        vehicle_id=CAR,
        actual={"session_id": SESSION, "connected": True},
    )
    coordinator.hass.states.async_set(point["connected_entity"], "on")
    coordinator.hass.states.async_set(vehicle["soc_entity"], "50", {"unit_of_measurement": "%"})
    coordinator.ev_sessions[POINT] = dict(point["actual"])
    snapshot = {
        "configuration_version": "ev-configuration",
        "revision": REVISION,
        "vehicles": [vehicle],
        "points": [point],
    }
    plan = command_plan(now, powers=(-1000,), seconds=180)
    plan["ev_context"] = {
        "revision": REVISION,
        "work": [
            {
                "point_id": POINT,
                "vehicle_id": CAR,
                "session_id": SESSION,
                "minimum_w": point["minimum_w"],
                "maximum_w": vehicle["maximum_w"],
                "control": "variable",
                "ready_at": now.isoformat(),
                "deadline": deadline,
            }
        ],
    }
    plan["steps"][0]["devices"][POINT] = {
        "kind": "ev",
        "power_w": 2000,
        "vehicle_id": CAR,
        "session_id": SESSION,
    }
    assert accept_fixture(coordinator.schedule, plan, now)
    return snapshot, plan


@pytest.mark.parametrize("boundary", ["service", "observations"])
def test_malformed_current_ev_projection_withdraws_only_charging(boundary, monkeypatch):
    """A malformed current EV reply withdraws charging until valid data recovers it."""

    async def scenario():
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            valid, plan = _install_ev_fixture(coordinator, dt_util.utcnow())
            malformed = {**valid, "points": None}
            read_services = coordinator.client.service_requests
            send = coordinator.client.request
            fault = None
            consumers = {"options": [{"entity_id": "sensor.retained_meter", "name": "Meter"}]}

            async def service_requests():
                """Keep the authenticated installation and supply optional service payloads."""
                reply = await read_services()
                reply["ev"] = malformed if fault == "service" else valid
                reply["consumers"] = consumers
                return reply

            async def post(method, path, body=None):
                """Corrupt only the EV payload, leaving the remaining transport unchanged."""
                if method == "POST" and path == "/v1/ev/observations":
                    return malformed if fault == "observations" else valid
                return await send(method, path, body)

            async def sync():
                """Run the actual optional service pass and drain its entity events."""
                await coordinator.sync_services()
                await hass.async_block_till_done()
                assert coordinator.schedule.document == plan

            monkeypatch.setattr(coordinator.client, "service_requests", service_requests)
            monkeypatch.setattr(coordinator.client, "request", post)
            await sync()
            registry = er.async_get(hass)
            power = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_ev_{POINT}_power"
            )
            charging = registry.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{entry.entry_id}_ev_{POINT}_charging"
            )
            assert float(hass.states.get(power).state) == 2000
            assert hass.states.get(charging).state == "on"

            fault = boundary
            consumers = {"options": [{"entity_id": "sensor.new_meter", "name": "New meter"}]}
            await sync()
            assert float(hass.states.get(power).state) == 0
            assert hass.states.get(charging).state == "off"
            assert find(hass, "battery_power_target").state == "-1000"
            assert coordinator.consumer_forecasts == consumers

            fault = None
            await sync()
            assert float(hass.states.get(power).state) == 2000
            assert hass.states.get(charging).state == "on"

    asyncio.run(scenario())
