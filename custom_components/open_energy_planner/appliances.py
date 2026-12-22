"""Thin device-targeted appliance actions and read-only task projection. The app owns all decisions."""

import hashlib
import logging
from asyncio import CancelledError
from datetime import timedelta
from functools import partial
from itertools import pairwise
from math import isfinite

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .appliance_events import ApplianceEvents
from .appliance_profiles import MAX_CYCLE_HISTORY_HOURS, profile_duration, profile_energy
from .appliance_profiles import profile_phase_limit as profile_phase_limit  # noqa: PLC0414 - Preserve existing imports.
from .appliance_profiles import profile_phase_seconds as profile_phase_seconds  # noqa: PLC0414 - Preserve existing imports.
from .appliance_projection import TASK_STATUSES, validated_appliances
from .const import DOMAIN, projection_id
from .consumer_sensors import CONSUMER_ID_HEX_LENGTH, ConsumerSensor
from .protocol import timestamp
from .subentries import add_grouped_entities, retire_empty_groups

FINE_STATISTIC_MINUTES = 5
MAX_CYCLE_READING_GAP_SECONDS = 900
ENERGY_UNIT_FACTORS = {"Wh": 0.001, "kWh": 1, "MWh": 1000}
_LOGGER = logging.getLogger(__name__)


def consumer_identity(entity):
    """Use the same stable Energy identity as existing forecast devices."""
    return "consumer_" + hashlib.sha256(entity.encode()).hexdigest()[:CONSUMER_ID_HEX_LENGTH]


def register_services(hass):
    """Register helper-free actions once. Resolve the selected virtual device to its owning entry."""
    if hass.services.has_service(DOMAIN, "appliance_ready"):
        return

    async def handle(call):
        """Validate device ownership and forward typed operations over the existing authenticated client."""
        coordinator, entity = _service_owner(hass, call.data["device_id"])
        try:
            if call.service == "appliance_context":
                return await _attempt_context(coordinator, entity)
            body = {key: value for key, value in call.data.items() if key != "device_id"}
            body["entity_id"] = entity
            operation = {
                "appliance_ready": "tasks",
                "appliance_claim": "claim",
                "appliance_feedback": "feedback",
                "appliance_record_cycle": "cycles",
            }[call.service]
            if operation == "claim":
                return await _claim(coordinator, body)
            if operation == "tasks":
                body.setdefault("ready_at", dt_util.utcnow().isoformat())
            if operation == "feedback":
                body.setdefault("at", dt_util.utcnow().isoformat())
                body.setdefault("cancelled", False)
            if operation == "cycles":
                body["points"], body["synthetic"] = await _completed_cycle_evidence(
                    hass, entity, body
                )
            result = await coordinator.client.request("POST", "/v1/appliances/" + operation, body)
            await coordinator.sync()
            return result
        except (ValueError, KeyError, TypeError) as error:
            raise HomeAssistantError(str(error)) from None

    schemas = {
        "appliance_context": {},
        "appliance_ready": {
            vol.Required("request_id"): cv.string,
            vol.Optional("ready_at"): cv.string,
            vol.Required("deadline"): cv.string,
        },
        "appliance_claim": {
            vol.Required("task_id"): cv.string,
            vol.Required("attempt_id"): cv.string,
        },
        "appliance_feedback": {
            vol.Required("task_id"): cv.string,
            vol.Required("attempt_id"): cv.string,
            vol.Required("event"): vol.In(("started", "not_started", "completed")),
            vol.Optional("at"): cv.string,
            vol.Optional("cancelled"): cv.boolean,
        },
        "appliance_record_cycle": {
            vol.Required("cycle_id"): cv.string,
            vol.Required("started_at"): cv.string,
            vol.Required("completed_at"): cv.string,
        },
    }
    for name, fields in schemas.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handle,
            schema=vol.Schema({vol.Required("device_id"): cv.string, **fields}),
            supports_response=SupportsResponse.OPTIONAL,
        )


def _service_owner(hass, device_id):
    """Resolve only an Energy-owned virtual device to its current integration entry and sensor."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise HomeAssistantError("Unknown OEP appliance")
    coordinator = entity = None
    for entry in hass.config_entries.async_entries(DOMAIN):
        current = getattr(entry, "runtime_data", None)
        if not current:
            continue
        for row in current.consumer_forecasts.get("options", []):
            if (
                DOMAIN,
                projection_id(entry) + "_" + consumer_identity(row["entity_id"]),
            ) in device.identifiers:
                coordinator, entity = current, row["entity_id"]
    if coordinator is None:
        raise HomeAssistantError("Choose an Energy-owned OEP consumer device")
    return coordinator, entity


async def _attempt_context(coordinator, entity):
    """Return the current execution identity only after refreshing the accepted task projection."""
    await coordinator.sync()
    row = next(
        (item for item in coordinator.appliances.get("devices", []) if item["entity_id"] == entity),
        None,
    )
    task = row.get("task") if row else None
    attempt = task.get("attempt") if task else None
    if not attempt:
        raise ValueError("No matching execution attempt")
    return {
        "entity_id": entity,
        "task_id": task["id"],
        "attempt_id": attempt["id"],
        "status": attempt["status"],
        "started_at": attempt.get("started_at"),
        "issued_at": attempt["issued_at"],
    }


async def _completed_cycle_evidence(hass, entity, body):
    """Read the completed cycle from Recorder, falling back to available fine statistics."""
    start, end = timestamp(body["started_at"]), timestamp(body["completed_at"])
    if not timedelta(0) < end - start <= timedelta(hours=MAX_CYCLE_HISTORY_HOURS):
        raise ValueError("Completed cycle range is invalid")
    await get_instance(hass).async_block_till_done()
    states = await get_instance(hass).async_add_executor_job(
        partial(
            get_significant_states,
            hass,
            start,
            end + timedelta(seconds=1),
            [entity],
            significant_changes_only=False,
        )
    )
    current = hass.states.get(entity)
    points = _cycle_state_points(states.get(entity, []), current, start, end)
    if not _cycle_points_cover(points, start, end):
        points = await _fine_cycle_points(hass, entity, start, end)
    return points, bool(current and current.attributes.get("synthetic"))


def _cycle_state_points(readings, current, start, end):
    """Normalize retained cumulative states and use a real current endpoint when available."""
    points = []
    for state in readings:
        unit = state.attributes.get("unit_of_measurement")
        if unit not in ENERGY_UNIT_FACTORS or state.state in ("unknown", "unavailable"):
            raise ValueError("Fine cumulative cycle readings are unavailable")
        amount = float(state.state) * ENERGY_UNIT_FACTORS[unit]
        if not isfinite(amount):
            raise ValueError("Invalid cumulative cycle reading")
        points.append({"at": max(start, state.last_updated).isoformat(), "kwh": amount})
    # The current state contributes only when actually updated at or after completion.
    if (
        current
        and current.last_updated >= end
        and current.attributes.get("unit_of_measurement") in ENERGY_UNIT_FACTORS
    ):
        points.append(
            {
                "at": current.last_updated.isoformat(),
                "kwh": float(current.state)
                * ENERGY_UNIT_FACTORS[current.attributes["unit_of_measurement"]],
            }
        )
    return sorted(
        {point["at"]: point for point in points}.values(),
        key=lambda point: timestamp(point["at"]),
    )


def _cycle_points_cover(points, start, end):
    """Require both cycle endpoints with no gap larger than the admitted reading interval."""
    return (
        len(points) >= 2
        and timestamp(points[0]["at"]) <= start
        and timestamp(points[-1]["at"]) >= end
        and all(
            (timestamp(right["at"]) - timestamp(left["at"])).total_seconds()
            <= MAX_CYCLE_READING_GAP_SECONDS
            for left, right in pairwise(points)
        )
    )


async def _fine_cycle_points(hass, entity, start, end):
    """Normalize available five-minute Recorder states at their interval-end timestamps."""
    fine = await get_instance(hass).async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            start - timedelta(minutes=FINE_STATISTIC_MINUTES),
            end,
            {entity},
            "5minute",
            {"energy": "kWh"},
            {"state"},
        )
    )
    return [
        {
            "at": (
                dt_util.utc_from_timestamp(row["start"]) + timedelta(minutes=FINE_STATISTIC_MINUTES)
            ).isoformat(),
            "kwh": row["state"],
        }
        for row in fine.get(entity, [])
        if row.get("state") is not None
    ]


async def _claim(coordinator, body):
    """Bind the claim to local authority and release only a provably undelivered lease."""
    plan_id = _island_claim_plan(coordinator)
    authority = coordinator.observation_generation
    requested = {**body, "plan_id": plan_id} if plan_id is not None else body
    result = await coordinator.client.request("POST", "/v1/appliances/claim", requested)
    expires = _claim_expiry(result, body)
    try:
        await coordinator.sync()
        _require_claim_authority(coordinator, authority, plan_id)
        if expires <= dt_util.utcnow():
            raise ValueError("Start claim is invalid or expired")
    except (ValueError, CancelledError) as delivery_error:
        try:
            await _release_undelivered_claim(coordinator, body)
        except ValueError as release_error:
            if not isinstance(delivery_error, CancelledError):
                raise
            _LOGGER.warning("%s", release_error)
        raise
    return result


def _island_claim_plan(coordinator):
    """Read fresh local plan authority before the app can consume an attempt."""
    bridge = coordinator.observation_bridge
    if bridge is None or bridge.island_entity is None:
        return None
    schedule = coordinator.schedule
    if (
        not coordinator._capture_required_sources()
        or not schedule.project(dt_util.utcnow()).command
    ):
        raise ValueError("No current grid plan authorizes this start")
    if not bridge.admits_grid_mode(schedule.document):
        raise ValueError("No current grid plan authorizes this start")
    return schedule.plan.plan_id


def _require_claim_authority(coordinator, authority, plan_id):
    """Keep the original plan and local measurement authority after the network round trip."""
    if coordinator.closed or coordinator.observation_generation != authority:
        raise ValueError("Start authority changed while confirming the claim")
    if _island_claim_plan(coordinator) != plan_id:
        raise ValueError("Start authority changed while confirming the claim")


async def _release_undelivered_claim(coordinator, body):
    """Report exact nonexecution before handing any response to the automation."""
    feedback = {
        **body,
        "event": "not_started",
        "cancelled": True,
        "at": dt_util.utcnow().isoformat(),
    }
    try:
        await coordinator.client.request("POST", "/v1/appliances/feedback", feedback)
    except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as error:
        raise ValueError(
            "Start was withheld. Confirm cancellation of this attempt before retrying"
        ) from error


def _claim_expiry(result, body):
    """Accept feedback eligibility only for a matching, explicitly authorized lease."""
    claimed = result.get("result") if isinstance(result, dict) else None
    if (
        not isinstance(claimed, dict)
        or claimed.get("authorized") is not True
        or (claimed.get("task_id"), claimed.get("attempt_id"))
        != (body["task_id"], body["attempt_id"])
    ):
        raise ValueError("Start claim is invalid or expired")
    return timestamp(claimed.get("expires_at"))


def receive(coordinator, value):
    """Validate optional task projection and emit request/expiry events once per state transition."""
    from .wire_limits import MAX_APPLIANCE_RESPONSE_BYTES, validate_projection_size

    validate_projection_size(value, MAX_APPLIANCE_RESPONSE_BYTES)
    if not isinstance(value, dict) or not isinstance(value.get("devices", []), list):
        raise TypeError("Invalid appliance projection")
    previous = getattr(coordinator, "appliances", {})
    old = {row["entity_id"]: row for row in previous.get("devices", [])}
    known = {item["entity_id"] for item in coordinator.consumer_forecasts.get("options", [])}
    rows = validated_appliances(value.get("devices", []), known)
    # Validate the entire optional document before publishing any event.
    previously_pending = getattr(coordinator, "pending_appliance_expiry_events", set())
    still_pending = set()
    for row in rows:
        entity_id = row["entity_id"]
        identity = consumer_identity(entity_id)
        if ApplianceEvents.for_device(coordinator, identity).publish(
            row, old.get(entity_id, {}), expiry_event_pending=entity_id in previously_pending
        ):
            still_pending.add(entity_id)
    coordinator.pending_appliance_expiry_events = still_pending
    coordinator.appliances = {**value, "devices": rows}


_APPLIANCE_SENSOR_NAMES = {
    "task_status": "Task status",
    "planned_start": "Planned start",
    "start_request": "Start request",
    "cycle_energy": "Average cycle energy",
    "cycle_duration": "Expected cycle duration",
    "planned_completion": "Planned completion",
}


class ApplianceSensor(ConsumerSensor):
    """Publish task status, planned start and current start request on the existing virtual consumer."""

    def __init__(self, coordinator, entity, name, key):
        """Keep source identity unchanged when granting or withdrawing shift permission."""
        super().__init__(coordinator, entity, name, "status")
        from homeassistant.components.sensor import SensorDeviceClass

        self.key = key
        self._attr_unique_id = (
            f"{projection_id(coordinator.entry)}_{consumer_identity(entity)}_{key}"
        )
        # Home Assistant resolves the translated entity name only when no explicit name is set.
        del self._attr_name
        self._attr_translation_key = "appliance_" + key
        self._attr_device_class = (
            SensorDeviceClass.TIMESTAMP
            if key in ("planned_start", "planned_completion")
            else SensorDeviceClass.ENERGY
            if key == "cycle_energy"
            else SensorDeviceClass.DURATION
            if key == "cycle_duration"
            else SensorDeviceClass.ENUM
        )
        self._attr_options = (
            list(TASK_STATUSES) + ["idle"]
            if key == "task_status"
            else ["idle", "start"]
            if key == "start_request"
            else None
        )
        self._attr_native_unit_of_measurement = (
            "kWh" if key == "cycle_energy" else "min" if key == "cycle_duration" else None
        )

    @property
    def suggested_object_id(self):
        """Keep the English entity ID base stable while the display name is translated."""
        return _APPLIANCE_SENSOR_NAMES[self.key]

    def row(self):
        """Read only this device's app-owned task projection."""
        return next(
            (
                item
                for item in self.coordinator.appliances.get("devices", [])
                if item["entity_id"] == self.entity_id_source
            ),
            {},
        )

    @property
    def available(self):
        """Task evidence remains visible during plan outages. Commands require current authorization."""
        return bool(self.row()) and (
            self.key != "start_request" or self.coordinator.projection.command is not None
        )

    @property
    def native_value(self):
        """Project read-only task facts and expose a start only with command authority."""
        row = self.row()
        task = row.get("task") or {}
        match self.key:
            case "task_status":
                return task.get("status", "idle")
            case "planned_start":
                scheduled = task.get("scheduled_start")
                return timestamp(scheduled) if scheduled else None
            case "cycle_duration" | "planned_completion":
                return self._cycle_time(row, task)
            case "start_request":
                return self._start_request_value(row.get("request"))
        return profile_energy(row["profile"]) if row.get("profile") else None

    def _cycle_time(self, row, task):
        """Use the frozen task profile when present and the learned profile otherwise."""
        learned = task.get("profile") or row.get("profile")
        if not learned:
            return None
        if self.key == "cycle_duration":
            return profile_duration(learned) / 60
        scheduled = task.get("scheduled_start")
        if not scheduled:
            return None
        return timestamp(scheduled) + timedelta(seconds=profile_duration(learned))

    def _start_request_value(self, request):
        """A projected request can surface only before expiry with a current command."""
        if not request or dt_util.utcnow() >= timestamp(request["expires_at"]):
            return "idle"
        return "start" if self.coordinator.projection.command is not None else "idle"

    @property
    def extra_state_attributes(self):
        """Expose durable correlation for automation inspection without requiring helpers."""
        task = self.row().get("task") or {}
        attempt = task.get("attempt") or {}
        return {
            "source_entity": self.entity_id_source,
            "task_id": task.get("id"),
            "attempt_id": attempt.get("id"),
            "expires_at": attempt.get("expires_at"),
            "deadline": task.get("deadline"),
        }


def _desired_appliance_entities(coordinator, keys):
    """Select shiftable task entities only for devices still in the Energy dashboard."""
    names = {
        item["entity_id"]: item["name"]
        for item in coordinator.consumer_forecasts.get("options", [])
    }
    desired = {
        (row["entity_id"], key)
        for row in coordinator.appliances.get("devices", [])
        if row.get("shiftable") and row["entity_id"] in names
        for key in keys
    }
    return names, desired


def register_entities(
    hass,
    entry,
    async_add_entities,
    *,
    keys=(
        "task_status",
        "planned_start",
        "start_request",
        "cycle_energy",
        "cycle_duration",
        "planned_completion",
    ),
    factory=ApplianceSensor,
):
    """Register app-owned task sensors or supplied control factories on selected shiftable forecast devices."""
    coordinator, entities, pending_removal_keys = entry.runtime_data, {}, set()

    async def remove(key, entity):
        """Finish withdrawing an old entity before reconciling a replacement for the same key."""
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        registered = registry.async_get(entity.entity_id)
        device_id = registered.device_id if registered else None
        await entity.async_remove()
        if registry.async_get(entity.entity_id):
            registry.async_remove(entity.entity_id)
        if device_id and not er.async_entries_for_device(registry, device_id):
            devices = dr.async_get(hass)
            if devices.async_get(device_id):
                devices.async_remove_device(device_id)
        entities.pop(key, None)
        pending_removal_keys.discard(key)
        update()
        retire_empty_groups(coordinator)

    @callback
    def update():
        """Reconcile app-owned shift permissions without creating user helpers."""
        names, desired = _desired_appliance_entities(coordinator, keys)
        added = []
        for key in desired:
            if key not in entities and key not in pending_removal_keys:
                entities[key] = factory(coordinator, key[0], names[key[0]], key[1])
                added.append(entities[key])
        if added:
            add_grouped_entities(coordinator, async_add_entities, added)
        # The shared consumer lifecycle removes all entities when membership is withdrawn.
        for key, entity in list(entities.items()):
            if key not in desired and key not in pending_removal_keys:
                pending_removal_keys.add(key)
                entry.async_create_task(hass, remove(key, entity), "Remove appliance task entity")

    entry.async_on_unload(coordinator.subscribe(update))
    update()
