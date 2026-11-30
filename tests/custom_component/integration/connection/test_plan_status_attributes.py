"""Exercise diagnostic attributes on registered Home Assistant status entities."""

import asyncio

from tests.custom_component.support.chain import find, running_chain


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
            assert status.attributes["connection_type"] == "standalone"
            assert status.attributes["connection_issue"] == "bonus_counter_cache_unreadable"
            assert status.attributes["planning"] == planning
            assert status.attributes["observations"] == observations
            assert grid.attributes["measurement_side"] == "grid_ac"

            coordinator.refresh(plan.valid_until)
            await hass.async_block_till_done()

            expired = hass.states.get(status.entity_id)
            assert expired.state == "expired"
            for key in ("plan_id", "strategy", "connection_issue", "planning", "observations"):
                assert expired.attributes[key] == status.attributes[key]
            assert hass.states.get(generated.entity_id).state == "unavailable"
            assert hass.states.get(grid.entity_id).state == "unavailable"
            assert coordinator.projection.command is None

    asyncio.run(scenario())
