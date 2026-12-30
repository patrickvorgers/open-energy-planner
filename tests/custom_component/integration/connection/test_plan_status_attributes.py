"""Exercise diagnostic attributes on registered Home Assistant status entities."""

import asyncio
from datetime import UTC, datetime, timedelta

from open_energy_planner.home_assistant import plan_api
from tests.custom_component.support.chain import find, replan_isolated, running_chain


def test_plan_status_attributes_retain_diagnostics_after_commands_expire(monkeypatch):
    """Recovery advice can change without granting authority or erasing the accepted plan's identity."""

    async def scenario():
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            plan = coordinator.schedule.plan
            service_requests = coordinator.client.service_requests
            planning = coordinator.planning_status
            observations = coordinator.observations

            async def with_recovery_advice():
                """Supply synthetic advice on top of the actual authenticated service reply."""
                reply = await service_requests()
                reply["bonus_history"] = {"issue": "bonus_counter_cache_unreadable"}
                return reply

            monkeypatch.setattr(coordinator.client, "service_requests", with_recovery_advice)
            await coordinator.sync_services()
            coordinator.refresh()
            await hass.async_block_till_done()

            status = find(hass, "open_energy_planner_status")
            generated = find(hass, "open_energy_planner_active_plan_generated_at")
            grid = find(hass, "grid_power_target")
            assert status.state == "active"
            assert status.attributes["plan_id"] == generated.attributes["plan_id"] == plan.plan_id
            assert status.attributes["strategy"] == plan.strategy
            assert status.attributes["execution_reason"] is None
            assert status.attributes["connection_type"] == "standalone"
            assert status.attributes["connection_issue"] == "bonus_counter_cache_unreadable"
            assert status.attributes["planning"] == planning
            assert status.attributes["observations"] == observations
            assert grid.attributes["measurement_side"] == "grid_ac"

            coordinator.refresh(plan.valid_until)
            await hass.async_block_till_done()

            expired = hass.states.get(status.entity_id)
            assert expired.state == "expired"
            assert expired.attributes["execution_reason"] == "expired"
            for key in ("plan_id", "strategy", "connection_issue", "planning", "observations"):
                assert expired.attributes[key] == status.attributes[key]
            assert hass.states.get(generated.entity_id).state == "unavailable"
            assert hass.states.get(grid.entity_id).state == "unavailable"
            assert coordinator.projection.command is None

    asyncio.run(scenario())


def test_expired_price_offer_keeps_battery_and_grid_commands(monkeypatch):
    """Cross the old app deadline through real HTTP while HA retains its accepted instructions."""

    class OfferClock(datetime):
        """Move the app offer clock without retiming Home Assistant's event loop."""

        @classmethod
        def now(cls, tz=None):
            """Read the fixed instant chosen from the archived plan."""
            return offer_now.astimezone(tz)

    async def scenario():
        """Keep virtual sensors available until the independent local deadline."""
        nonlocal offer_now
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            await coordinator.sync_services()
            accepted = coordinator.schedule.plan
            archive = await coordinator.client.plan_status()
            assert archive["acknowledged_plan"] == accepted.plan_id
            assert accepted.bounded_execution
            assert accepted.valid_until - accepted.steps[0].start == timedelta(minutes=30)
            offer_now = accepted.generated_at + timedelta(minutes=21)
            with monkeypatch.context() as patch:
                patch.setattr(plan_api, "datetime", OfferClock)
                status = await coordinator.client.plan_status()
                assert status["plan_id"] is None
                assert status["retain_local_commands"] is True
                await coordinator.sync_plan()
            assert coordinator.schedule.plan is accepted
            await hass.async_block_till_done()
            assert find(hass, "battery_power_target").state != "unavailable"
            assert find(hass, "grid_power_target").state != "unavailable"
            assert (
                find(hass, "open_energy_planner_status").attributes["execution_valid_until"]
                == accepted.valid_until.isoformat()
            )
            await replan_isolated(coordinator.client, initial_kwh=0.5)
            await coordinator.sync_plan()
            await hass.async_block_till_done()
            successor = coordinator.schedule.plan
            assert successor.plan_id != accepted.plan_id
            assert find(hass, "battery_power_target").state != "unavailable"
            assert find(hass, "grid_power_target").state != "unavailable"
            coordinator.refresh(successor.valid_until)
            await hass.async_block_till_done()
            assert find(hass, "battery_power_target").state == "unavailable"
            assert find(hass, "grid_power_target").state == "unavailable"
            assert find(hass, "open_energy_planner_status").state == "expired"

    offer_now = datetime.now(UTC)
    asyncio.run(scenario())
