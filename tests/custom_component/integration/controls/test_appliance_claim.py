"""Exercise real HA service responses and blueprint admission before simulated physical starts."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant", reason="Run in the pinned real-HA test image")

from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.appliances import consumer_identity
from custom_components.open_energy_planner.const import DOMAIN
from tests.custom_component.support.chain import running_chain


@pytest.mark.parametrize("device_state", ["removed", "present", "late"])
def test_appliance_event_and_expiry_notice_follow_admitted_attempt(device_state):
    """Emit fresh requests, report expiry once and clear the notice on recovery."""
    from homeassistant.components import persistent_notification
    from homeassistant.core import callback

    from custom_components.open_energy_planner.appliances import receive
    from custom_components.open_energy_planner.const import projection_id

    async def scenario():
        """Exercise the actual receiver, device registry and event bus without a physical action."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            entity = "sensor.synthetic_appliance_attempt"
            identity = consumer_identity(entity)
            registry = dr.async_get(hass)

            def register_device():
                """Register the device before or after the first projection."""
                return registry.async_get_or_create(
                    config_entry_id=entry.entry_id,
                    identifiers={(DOMAIN, projection_id(entry) + "_" + identity)},
                    name="Synthetic appliance attempt",
                )

            device = register_device() if device_state != "late" else None
            coordinator = SimpleNamespace(
                hass=hass, entry=entry, consumer_forecasts={"options": [{"entity_id": entity}]}
            )
            now = dt_util.utcnow()
            active = (now + timedelta(hours=1)).isoformat()
            expired = (now - timedelta(seconds=1)).isoformat()
            events = []

            @callback
            def collect(event):
                """Retain only the three appliance events exercised by this fixture."""
                events.append((event.event_type, event.data))

            for event in ("request", "expired", "cancelled"):
                hass.bus.async_listen(f"{DOMAIN}_appliance_{event}", collect)

            def publish(status, expires_at, *, requested=False):
                """Deliver one stable task ID and attempt through application projection validation."""
                task = {
                    "id": "task",
                    "status": status,
                    "deadline": active,
                    "profile": {"power_w": [1000]},
                    "attempt": {"id": "attempt", "expires_at": expires_at},
                }
                row = {"entity_id": entity, "shiftable": True, "task": task}
                if requested:
                    row["request"] = {
                        "task_id": "task",
                        "attempt_id": "attempt",
                        "expires_at": expires_at,
                    }
                receive(coordinator, {"devices": [row]})

            with (
                patch.object(
                    persistent_notification,
                    "async_create",
                    wraps=persistent_notification.async_create,
                ) as create,
                patch.object(
                    persistent_notification,
                    "async_dismiss",
                    wraps=persistent_notification.async_dismiss,
                ) as dismiss,
            ):
                publish("requested", active, requested=True)
                publish("requested", expired, requested=True)
                publish("start_not_confirmed", expired)
                if device_state == "late":
                    await hass.async_block_till_done()
                    assert create.call_count == 1
                    assert not events
                    device = register_device()
                publish("start_not_confirmed", expired)
                publish("start_not_confirmed", expired)
                if device_state == "removed":
                    registry.async_remove_device(device.id)
                publish("cancelled", expired)
                publish("cancelled", expired)
                assert create.call_count == 1
                notification_id = f"{DOMAIN}.appliance.{identity}"
                assert create.call_args.kwargs["notification_id"] == notification_id
                dismiss.assert_called_once_with(hass, notification_id)
            await hass.async_block_till_done()
            attempt = {"device_id": device.id, "task_id": "task", "attempt_id": "attempt"}
            expected = []
            if device_state != "late":
                expected.append((f"{DOMAIN}_appliance_request", {**attempt, "expires_at": active}))
            expected.append((f"{DOMAIN}_appliance_expired", attempt))
            if device_state != "removed":
                expected.append(
                    (
                        f"{DOMAIN}_appliance_cancelled",
                        {**attempt, "previous_status": "start_not_confirmed"},
                    )
                )
            assert events == expected

    asyncio.run(scenario())


def _requested_appliance(entity, attempt_id, expires_at):
    """Provide one app-owned request and the task that authorizes it."""
    return {
        "entity_id": entity,
        "shiftable": True,
        "task": {
            "id": "test-task",
            "status": "requested",
            "deadline": expires_at,
            "profile": {"power_w": [1000]},
            "attempt": {"id": attempt_id, "expires_at": expires_at},
        },
        "request": {"task_id": "test-task", "attempt_id": attempt_id, "expires_at": expires_at},
    }


def test_rejected_device_cannot_publish_new_attempt_and_valid_retry_adopts_it():
    """Keep the previous state and event history until every appliance row is admitted."""
    from homeassistant.core import callback

    from custom_components.open_energy_planner.appliances import receive
    from custom_components.open_energy_planner.const import projection_id

    async def scenario():
        """Use the actual device registry, receiver and event bus for both deliveries."""
        async with running_chain(fixture_devices=False) as (hass, entry, _url, _root):
            entity, other = "sensor.synthetic_appliance", "sensor.other_appliance"
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, projection_id(entry) + "_" + consumer_identity(entity))},
                name="Synthetic appliance",
            )
            coordinator = SimpleNamespace(
                hass=hass,
                entry=entry,
                consumer_forecasts={"options": [{"entity_id": entity}, {"entity_id": other}]},
            )
            expires_at = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
            events = []

            @callback
            def collect(event):
                """Capture each real bus request for this appliance."""
                events.append(event.data)

            hass.bus.async_listen(f"{DOMAIN}_appliance_request", collect)
            receive(
                coordinator,
                {"devices": [_requested_appliance(entity, "prior-attempt", expires_at)]},
            )
            await hass.async_block_till_done()
            before = coordinator.appliances
            assert [event["attempt_id"] for event in events] == ["prior-attempt"]

            current = _requested_appliance(entity, "current-attempt", expires_at)
            invalid = _requested_appliance(other, "other-attempt", expires_at)
            invalid["request"]["attempt_id"] = "wrong-attempt"
            with pytest.raises(ValueError, match="Start request does not match its task"):
                receive(coordinator, {"devices": [current, invalid]})
            await hass.async_block_till_done()
            assert coordinator.appliances is before
            assert [event["attempt_id"] for event in events] == ["prior-attempt"]

            receive(coordinator, {"devices": [current]})
            await hass.async_block_till_done()
            assert coordinator.appliances["devices"] == [current]
            assert events[1:] == [
                {
                    "device_id": device.id,
                    "task_id": "test-task",
                    "attempt_id": "current-attempt",
                    "expires_at": expires_at,
                }
            ]

    asyncio.run(scenario())


def test_appliance_context_reads_latest_attempt_of_requested_device(monkeypatch):
    """The context service refreshes before returning the requested device's attempt."""
    from custom_components.open_energy_planner.const import projection_id

    async def scenario():
        """Call the actual HA service with one synthetic consumer selected."""
        async with running_chain(fixture_devices=False) as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            entity = "sensor.appliance_context_fixture"
            coordinator.consumer_forecasts = {"options": [{"entity_id": entity}]}
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, projection_id(entry) + "_" + consumer_identity(entity))},
                name="Context fixture",
            )
            coordinator.appliances = {"devices": []}
            issued = "2026-11-29T12:00:00+00:00"

            async def sync():
                """Make the matching attempt available only after the service refresh."""
                coordinator.appliances = {
                    "devices": [
                        {
                            "entity_id": entity,
                            "task": {
                                "id": "current-task",
                                "attempt": {
                                    "id": "current-attempt",
                                    "status": "issued",
                                    "issued_at": issued,
                                },
                            },
                        }
                    ]
                }

            monkeypatch.setattr(coordinator, "sync", sync)
            context = await hass.services.async_call(
                DOMAIN,
                "appliance_context",
                {"device_id": device.id},
                blocking=True,
                return_response=True,
            )
            assert context == {
                "entity_id": entity,
                "task_id": "current-task",
                "attempt_id": "current-attempt",
                "status": "issued",
                "started_at": None,
                "issued_at": issued,
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "reply_case",
    [
        "fresh",
        "expired",
        "boundary",
        "missing_expiry",
        "invalid_expiry",
        "denied",
        "string_authorization",
        "wrong_task",
        "wrong_attempt",
        "sync_expired",
        "delivery_expired",
    ],
)
def test_claim_and_blueprint_reject_unusable_or_late_responses(monkeypatch, reply_case):
    """Only a matching, strictly authorized future lease may reach the simulated start action.

    Controlled RPC responses isolate receiver admission from app-side task state.
    Real HA executes the bundled blueprint and the actual integration service.
    The delivery case expires after the service returns, so the blueprint must
    independently check the deadline immediately before invoking physical work.
    """

    async def scenario():
        """Run one isolated HA lifecycle with controlled claim timing and no physical equipment."""
        async with running_chain(fixture_devices=False) as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            entity = "sensor.claim_test_dishwasher"
            coordinator.consumer_forecasts = {"options": [{"entity_id": entity}]}
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, entry.entry_id + "_" + consumer_identity(entity))},
                name="Claim test dishwasher",
            )
            starts, requests = [], []

            async def physical_start(_call):
                """Count executed physical actions independently of the claim response contents."""
                starts.append("started")

            hass.services.async_register("appliance_fixture", "start", physical_start)
            assert await async_setup_component(
                hass,
                "automation",
                {
                    "automation": [
                        {
                            "alias": "Claim lease acceptance",
                            "use_blueprint": {
                                "path": "open_energy_planner/appliance.yaml",
                                "input": {
                                    "appliance": device.id,
                                    "start_action": [{"action": "appliance_fixture.start"}],
                                    "started_trigger": [
                                        {"trigger": "event", "event_type": "fixture_started"}
                                    ],
                                    "completed_trigger": [
                                        {"trigger": "event", "event_type": "fixture_completed"}
                                    ],
                                },
                            },
                        }
                    ]
                },
            )
            await hass.async_block_till_done()
            clock = [dt_util.utcnow()]
            response = {
                "authorized": True,
                "task_id": "task",
                "attempt_id": "attempt",
                "expires_at": (clock[0] + timedelta(seconds=60)).isoformat(),
            }
            if reply_case == "expired":
                response["expires_at"] = (clock[0] - timedelta(seconds=1)).isoformat()
            elif reply_case == "boundary":
                response["expires_at"] = clock[0].isoformat()
            elif reply_case == "missing_expiry":
                response.pop("expires_at")
            elif reply_case == "invalid_expiry":
                response["expires_at"] = "not-a-timestamp"
            elif reply_case == "denied":
                response["authorized"] = False
            elif reply_case == "string_authorization":
                response["authorized"] = "true"
            elif reply_case == "wrong_task":
                response["task_id"] = "other-task"
            elif reply_case == "wrong_attempt":
                response["attempt_id"] = "other-attempt"
            original_request = coordinator.client.request

            async def claim_response(method, path, body=None):
                """Expose a controlled app lease while other client requests keep their normal path."""
                if method == "POST" and path == "/v1/appliances/claim":
                    requests.append(body)
                    return {"result": deepcopy(response)}
                return await original_request(method, path, body)

            async def sync():
                """Keep the controlled projection and optionally consume the lease while syncing."""
                if reply_case == "sync_expired":
                    clock[0] += timedelta(seconds=120)

            registry_type = type(hass.services)
            original_call = registry_type.async_call

            async def deliver(registry, domain, service, *arguments, **keywords):
                """Simulate result-delivery latency after the actual claim handler has finished."""
                result = await original_call(registry, domain, service, *arguments, **keywords)
                if (
                    domain == DOMAIN
                    and service == "appliance_claim"
                    and reply_case == "delivery_expired"
                ):
                    clock[0] += timedelta(seconds=120)
                return result

            monkeypatch.setattr(coordinator.client, "request", claim_response)
            monkeypatch.setattr(coordinator, "sync", sync)
            # Templates use now(), while protocol admission uses utcnow().
            monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
            monkeypatch.setattr(
                dt_util,
                "now",
                lambda time_zone=None: clock[0].astimezone(time_zone or dt_util.DEFAULT_TIME_ZONE),
            )
            monkeypatch.setattr(registry_type, "async_call", deliver)
            hass.bus.async_fire(
                DOMAIN + "_appliance_request",
                {"device_id": device.id, "task_id": "task", "attempt_id": "attempt"},
            )
            await hass.async_block_till_done()
            assert requests == [{"entity_id": entity, "task_id": "task", "attempt_id": "attempt"}]
            assert starts == (["started"] if reply_case == "fresh" else [])

    asyncio.run(scenario())
