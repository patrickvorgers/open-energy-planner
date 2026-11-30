"""Thin device-targeted appliance actions and read-only task projection. The app owns all decisions."""

import hashlib
from datetime import date, time, timedelta
from functools import partial
from itertools import accumulate, pairwise
from math import isfinite

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .const import DOMAIN, projection_id
from .consumer_sensors import CONSUMER_ID_HEX_LENGTH, ConsumerSensor
from .protocol import timestamp
from .subentries import add_grouped_entities, retire_empty_groups

MAX_CYCLE_HISTORY_HOURS = 12
FINE_STATISTIC_MINUTES = 5
MAX_CYCLE_READING_GAP_SECONDS = 900
FINE_PROFILE_SECONDS = 5 * 60
MAX_PROFILE_PHASES = MAX_CYCLE_HISTORY_HOURS * 3600 // FINE_PROFILE_SECONDS
MAX_IRREGULAR_PROFILE_PHASES = 2048
MAX_CYCLE_POWER_W = 20000
MAX_CORRELATION_LENGTH = 64
PROFILE_INTERVAL_HOURS = 0.25
WATTS_PER_KILOWATT = 1000
ENERGY_UNIT_FACTORS = {"Wh": 0.001, "kWh": 1, "MWh": 1000}
TASK_STATUSES = (
    "cancelled",
    "pending",
    "scheduled",
    "requested",
    "start_not_confirmed",
    "running",
    "execution_observed",
    "completed",
    "deadline_not_achievable",
    "forecast_not_ready",
)


def profile_phase_seconds(profile):
    """Admit measured five-minute and legacy estimated quarter-hour phases only."""
    seconds = profile.get("phase_seconds", int(PROFILE_INTERVAL_HOURS * 3600))
    if type(seconds) is not int or seconds not in (
        FINE_PROFILE_SECONDS,
        int(PROFILE_INTERVAL_HOURS * 3600),
    ):
        raise ValueError("Invalid cycle phase duration")
    return seconds


def profile_phase_limit(profile):
    """Keep explicit irregular and legacy uniform phase counts within their separate wire contracts."""
    return (
        MAX_IRREGULAR_PROFILE_PHASES
        if profile.get("phase_durations_seconds") is not None
        else MAX_PROFILE_PHASES
    )


def _irregular_profile_duration(profile):
    """Validate explicit elapsed phases and return the rounded total duration."""
    durations = profile["phase_durations_seconds"]
    if (
        not isinstance(durations, (list, tuple))
        or len(durations) != len(profile["power_w"])
        or not 1 <= len(durations) <= MAX_IRREGULAR_PROFILE_PHASES
        or profile.get("measured_duration_seconds") is not None
        or any(
            type(value) not in (int, float) or not isfinite(value) or value < 1e-6
            for value in durations
        )
    ):
        raise ValueError("Invalid measured cycle duration")
    duration = round(sum(durations), 6)
    if not 900 <= duration <= MAX_CYCLE_HISTORY_HOURS * 3600:
        raise ValueError("Invalid measured cycle duration")
    return duration


def profile_duration(profile):
    """Validate the nominal phase and either explicit elapsed phases or a partial ending."""
    phase_seconds = profile_phase_seconds(profile)
    if profile.get("phase_durations_seconds") is not None:
        return _irregular_profile_duration(profile)
    full = len(profile["power_w"]) * phase_seconds
    if full > MAX_CYCLE_HISTORY_HOURS * 3600:
        raise ValueError("Invalid measured cycle duration")
    measured = profile.get("measured_duration_seconds")
    if measured is None:
        return full
    if (
        type(measured) not in (int, float)
        or not isfinite(measured)
        or not full - phase_seconds < measured <= full
    ):
        raise ValueError("Invalid measured cycle duration")
    return measured


def profile_energy(profile):
    """Integrate admitted phase durations for the read-only cycle-energy sensor."""
    duration = profile_duration(profile)
    if profile.get("phase_durations_seconds") is not None:
        return (
            sum(
                power * (right - left)
                for power, (left, right) in zip(
                    profile["power_w"],
                    pairwise(
                        (
                            0,
                            *(
                                round(value, 6)
                                for value in accumulate(profile["phase_durations_seconds"])
                            ),
                        )
                    ),
                )
            )
            / 3600
            / WATTS_PER_KILOWATT
        )
    phase_seconds = profile_phase_seconds(profile)
    return (
        sum(
            power * min(phase_seconds, duration - index * phase_seconds)
            for index, power in enumerate(profile["power_w"])
        )
        / 3600
        / WATTS_PER_KILOWATT
    )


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
            if operation == "claim":
                _validate_claim(result, body)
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


def _validate_claim(result, body):
    """Require the returned lease to authorize this exact still-current request."""
    claimed = result.get("result") if isinstance(result, dict) else None
    if (
        not isinstance(claimed, dict)
        or claimed.get("authorized") is not True
        or claimed.get("task_id") != body["task_id"]
        or claimed.get("attempt_id") != body["attempt_id"]
        or timestamp(claimed.get("expires_at")) <= dt_util.utcnow()
    ):
        raise ValueError("Start claim is invalid or expired")


def _validate_cycle_profile(profile, reason):
    """Require a bounded optional cycle profile and validate its duration."""
    if profile is None:
        return
    powers = profile.get("power_w") if isinstance(profile, dict) else None
    if not isinstance(powers, list) or not 1 <= len(powers) <= profile_phase_limit(profile):
        raise ValueError(reason)
    if any(
        type(power) not in (int, float)
        or not isfinite(power)
        or not 0 <= power <= MAX_CYCLE_POWER_W
        for power in powers
    ):
        raise ValueError(reason)
    profile_duration(profile)


def _validate_task(row):
    """Validate accepted work and its correlated start request before any HA event."""
    task = row.get("task")
    if task is not None:
        _validate_accepted_task(task)
    request = row.get("request")
    if request:
        _validate_start_request(request, task)


def _validate_accepted_task(task):
    """Check the accepted work and its optional correlated execution attempt."""
    if (
        not isinstance(task, dict)
        or task.get("status") not in TASK_STATUSES
        or not isinstance(task.get("id"), str)
        or not 1 <= len(task["id"]) <= MAX_CORRELATION_LENGTH
    ):
        raise ValueError("Invalid appliance status")
    _validate_cycle_profile(task.get("profile"), "Invalid accepted cycle profile")
    timestamp(task["deadline"])
    if task.get("scheduled_start"):
        timestamp(task["scheduled_start"])
    attempt = task.get("attempt")
    if task["status"] in ("requested", "running", "start_not_confirmed") and attempt is None:
        raise ValueError("Execution status requires its correlated attempt")
    if attempt is not None:
        if (
            not isinstance(attempt, dict)
            or not isinstance(attempt.get("id"), str)
            or not 1 <= len(attempt["id"]) <= MAX_CORRELATION_LENGTH
        ):
            raise ValueError("Invalid appliance attempt")
        timestamp(attempt["expires_at"])


def _validate_start_request(request, task):
    """Admit a request only when its task, attempt and expiration are explicit and consistent."""
    if not isinstance(request, dict):
        raise ValueError("Invalid start request")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
    timestamp(request["expires_at"])
    if any(
        not isinstance(request.get(key), str)
        or not 1 <= len(request[key]) <= MAX_CORRELATION_LENGTH
        for key in ("task_id", "attempt_id")
    ):
        raise ValueError("Invalid appliance request identity")
    if (
        not task
        or not task.get("attempt")
        or request["task_id"] != task["id"]
        or request["attempt_id"] != task["attempt"]["id"]
    ):
        raise ValueError("Start request does not match its task")


def receive(coordinator, value):
    """Validate optional task projection and emit request/expiry events once per state transition."""
    from .wire_limits import MAX_APPLIANCE_RESPONSE_BYTES, validate_projection_size

    validate_projection_size(value, MAX_APPLIANCE_RESPONSE_BYTES)
    if not isinstance(value, dict) or not isinstance(value.get("devices", []), list):
        raise TypeError("Invalid appliance projection")
    previous = getattr(coordinator, "appliances", {})
    old = {row["entity_id"]: row for row in previous.get("devices", [])}
    known = {item["entity_id"] for item in coordinator.consumer_forecasts.get("options", [])}
    rows = _validated_appliances(value.get("devices", []), known)
    # Validate the entire optional document before publishing any event.
    for row in rows:
        _publish_task_events(coordinator, row, old.get(row["entity_id"], {}))
    coordinator.appliances = {**value, "devices": rows}


def _validated_appliances(devices, known):
    """Validate the complete projection and retain only current Energy appliances."""
    rows, seen = [], set()
    for row in devices:
        if not isinstance(row, dict) or not isinstance(row.get("entity_id"), str):
            raise TypeError("Invalid Energy appliance")
        if row["entity_id"] not in known:
            continue
        if row["entity_id"] in seen or type(row.get("shiftable")) is not bool:
            raise ValueError("Duplicate appliance or invalid permission")
        seen.add(row["entity_id"])
        _validate_cycle_profile(row.get("profile"), "Invalid average cycle profile")
        if row.get("finish_date") is not None:
            date.fromisoformat(row["finish_date"])
        if (
            row.get("finish_time") is not None
            and time.fromisoformat(row["finish_time"]).tzinfo is not None
        ):
            raise ValueError("Invalid local finish time")
        if row.get("finish_before") is not None:
            timestamp(row["finish_before"])
        _validate_task(row)
        rows.append(row)
    return rows


def _publish_task_events(coordinator, row, before):
    """Publish accepted task transitions and unexpired start requests for one appliance."""
    task = row.get("task")
    identity = consumer_identity(row["entity_id"])
    device = dr.async_get(coordinator.hass).async_get_device_by_identifier(
        (DOMAIN, projection_id(coordinator.entry) + "_" + identity), coordinator.entry.entry_id
    )
    previous_task = before.get("task")
    if (
        device
        and task
        and task["status"] == "cancelled"
        and previous_task
        and previous_task["id"] == task["id"]
        and previous_task["status"] != "cancelled"
    ):
        coordinator.hass.bus.async_fire(
            DOMAIN + "_appliance_cancelled",
            {
                "device_id": device.id,
                "task_id": task["id"],
                "attempt_id": (task.get("attempt") or {}).get("id"),
                "previous_status": previous_task["status"],
            },
        )
    if device and row.get("request") and dt_util.utcnow() < timestamp(row["request"]["expires_at"]):
        coordinator.hass.bus.async_fire(
            DOMAIN + "_appliance_request", {"device_id": device.id, **row["request"]}
        )
    _publish_start_expiry(coordinator.hass, device, identity, task, previous_task)


def _publish_start_expiry(hass, device, identity, task, previous_task):
    """Notify on entry into start-not-confirmed and clear the same notice on recovery."""
    previous_expired = (previous_task or {}).get("status") == "start_not_confirmed"
    notification_id = DOMAIN + ".appliance." + identity
    if device and task and task["status"] == "start_not_confirmed" and not previous_expired:
        persistent_notification.async_create(
            hass,
            "The appliance start was not confirmed. Verify physical execution or confirm cancellation before retrying.",
            title="Open Energy Planner: Start not confirmed",
            notification_id=notification_id,
        )
        hass.bus.async_fire(
            DOMAIN + "_appliance_expired",
            {
                "device_id": device.id,
                "task_id": task["id"],
                "attempt_id": task["attempt"]["id"],
            },
        )
    if previous_expired and task and task["status"] != "start_not_confirmed":
        persistent_notification.async_dismiss(hass, notification_id)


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
        self._attr_name = {
            "task_status": "Task status",
            "planned_start": "Planned start",
            "start_request": "Start request",
            "cycle_energy": "Average cycle energy",
            "cycle_duration": "Expected cycle duration",
            "planned_completion": "Planned completion",
        }[key]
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
        """Distinguish a current request from schedule/status facts. Never expose a writable physical switch."""
        row = self.row()
        task = row.get("task") or {}
        if self.key == "task_status":
            return task.get("status", "idle")
        if self.key == "planned_start":
            return timestamp(task["scheduled_start"]) if task.get("scheduled_start") else None
        learned = task.get("profile") or row.get("profile")
        if self.key == "cycle_duration":
            return profile_duration(learned) / 60 if learned else None
        if self.key == "planned_completion":
            return (
                timestamp(task["scheduled_start"]) + timedelta(seconds=profile_duration(learned))
                if learned and task.get("scheduled_start")
                else None
            )
        if self.key == "start_request":
            request = row.get("request")
            return (
                "start"
                if request
                and dt_util.utcnow() < timestamp(request["expires_at"])
                and self.coordinator.projection.command is not None
                else "idle"
            )
        return profile_energy(row["profile"]) if row.get("profile") else None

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
