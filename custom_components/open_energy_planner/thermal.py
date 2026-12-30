"""Resolve bounded thermal permissions and expose the adapter's public thermal API."""

from datetime import timedelta

from homeassistant.util import dt as dt_util

from .protocol import timestamp
from .thermal_entities import register_entities
from .thermal_observations import capture as capture_measurements
from .thermal_observations import read_climate, reading
from .thermal_projection import (
    BUFFER_SAMPLE_MAX_AGE_SECONDS,
    SPACE_TARGET_TOLERANCE_C,
    receive,
)

__all__ = [
    "buffer_command",
    "capture",
    "command",
    "next_thermal_boundary",
    "reading",
    "receive",
    "register_entities",
    "room_command",
]


def capture(coordinator, projection, now):
    """Report a still-authorized heat request with its current thermostat measurement."""
    body = capture_measurements(coordinator, projection, now)
    plan = getattr(getattr(coordinator, "schedule", None), "document", None)
    if not plan or not plan.get("plan_id"):
        return body
    for observed in body.get("climate", []):
        mode = _active_room_mode(coordinator, observed["id"], now)
        if mode and _thermostat_evidence_fresh(observed, now):
            observed.update(active_mode=mode, active_plan_id=plan["plan_id"])
    return body


def _active_room_mode(coordinator, identity, now):
    """Distinguish accepted heat from an idle or unavailable virtual command."""
    binding = _thermal_binding(coordinator, identity)
    if not binding:
        return None
    if "buffer" in binding:
        request = buffer_command(coordinator, identity, now)
        return request[0] if request and (request[1] or request[2]) else None
    room = room_command(coordinator, identity, now)
    return "direct_heating" if room and room[0] else None


def command(coordinator, device_id):
    """Return current heating permission only while plan, ownership and local evidence agree."""
    try:
        binding = _thermal_binding(coordinator, device_id)
        if binding is not None:
            return _binding_heating_permission(coordinator, binding)
        return _boiler_heating_permission(coordinator, device_id)
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration, OverflowError):
        return None


def _thermal_binding(coordinator, identity):
    """Find a published climate binding by identity without failing when none exists."""
    return next(
        (row for row in coordinator.thermal.get("climate_bindings", []) if row["id"] == identity),
        None,
    )


def _binding_heating_permission(coordinator, binding):
    """Resolve the permission for a published buffer or room binding."""
    if "buffer" in binding:
        request = buffer_command(coordinator, binding["id"])
        return request[1] > 0 if request else None
    room = room_command(coordinator, binding["id"])
    return room[0] if room else None


def _boiler_heating_permission(coordinator, device_id):
    """Resolve boiler permission from current readings and the published heater target."""
    now = dt_util.utcnow()
    device = _current_boiler_binding(coordinator, device_id)
    if device is None:
        return None
    measured = reading(coordinator.hass, device, now)
    if measured is None or measured["temperature_c"] >= device["maximum_c"]:
        return None
    power = _requested_thermal_power(
        coordinator.schedule.project(now), device_id, device["heater_w"]
    )
    return power > 0 if power is not None else None


def room_command(coordinator, identity, now=None):
    """Resolve a confirmed room request only while the original HA thermostat target is current."""
    try:
        document = coordinator.thermal
        binding = next(row for row in document.get("climate_bindings", []) if row["id"] == identity)
        if "buffer" in binding:
            return None
        frozen = _frozen_room_binding(coordinator, document, binding)
        if frozen is None:
            return None
        return _admitted_room_request(coordinator, binding, frozen, now or dt_util.utcnow())
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration, OverflowError):
        return None


def buffer_command(coordinator, identity, now=None):
    """Publish one current room/buffer mode with local comfort and temperature guards."""
    try:
        now = now or dt_util.utcnow()
        binding, buffer, frozen = _current_buffer_binding(coordinator, identity)
        if frozen is None or now < timestamp(frozen["ready_at"]):
            return None
        reading = read_climate(coordinator.hass, binding, now)
        limit = frozen["target_c"] + frozen["maximum_preheat_c"]
        if not _current_room_permission(reading, frozen, limit, now):
            return None
        target = _planned_thermal_target(coordinator, identity, now)
        mode = target.buffer_mode
        if _changes_active_buffer_mode(target, frozen, now):
            return None
        if not _buffer_mode_allowed(mode, buffer, reading, frozen["target_c"]):
            return None
        expires = _thermal_evidence_expiry(reading, frozen, now)
        boundary = _buffer_permission_boundary(coordinator, now, mode, buffer, expires)
        return mode, target.power_w, target.buffer_delivery_w, buffer["maximum_c"], boundary
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration, OverflowError):
        return None


def _changes_active_buffer_mode(target, frozen, now):
    """Keep the original hydraulic mode while bypassing the fresh-start boundary."""
    if not _before_new_start(frozen, now) or target.buffer_mode == frozen["continuation_mode"]:
        return False
    return bool(target.power_w or target.buffer_delivery_w)


def _current_buffer_binding(coordinator, identity):
    """Load the current buffer binding, its buffer settings and frozen accepted context."""
    document = coordinator.thermal
    binding = next(row for row in document.get("climate_bindings", []) if row["id"] == identity)
    frozen = _frozen_room_binding(coordinator, document, binding)
    return binding, binding["buffer"], frozen


def _planned_thermal_target(coordinator, identity, now):
    """Find the planned thermal target for one device at this instant."""
    projected = coordinator.schedule.project(now)
    return next(row for row in projected.command.devices if row.device_id == identity)


def _buffer_permission_boundary(coordinator, now, mode, buffer, thermostat_expiry):
    """Bound the published deadline by the plan and all currently required evidence."""
    boundaries = [coordinator.schedule.next_boundary(now), thermostat_expiry]
    if mode != "direct_heating":
        state = coordinator.hass.states.get(buffer["temperature_entity"])
        boundaries.append(state.last_reported + timedelta(seconds=BUFFER_SAMPLE_MAX_AGE_SECONDS))
    return min((boundary for boundary in boundaries if boundary is not None), default=None)


def _thermal_evidence_expiry(reading, frozen, now):
    """Use thermostat expiry only while permission depends on continuing heat."""
    if not reading or not _before_new_start(frozen, now):
        return None
    expires = timestamp(reading["observed_at"]) + timedelta(seconds=BUFFER_SAMPLE_MAX_AGE_SECONDS)
    return expires if now < expires < timestamp(frozen["continuation_until"]) else None


def next_thermal_boundary(coordinator, now):
    """Refresh thermal permission when a required water or thermostat report expires."""
    expiries = []
    for binding in coordinator.thermal.get("climate_bindings", []):
        if "buffer" in binding:
            request = buffer_command(coordinator, binding["id"], now)
            if request and request[-1] is not None:
                expiries.append(request[-1])
        transition = _continuation_refresh(coordinator, binding, now)
        if transition is not None:
            expiries.append(transition)
    return min(expiries, default=None)


def _continuation_refresh(coordinator, binding, now):
    """Refresh after old evidence expires or when the ordinary start rules resume."""
    try:
        frozen = _frozen_room_binding(coordinator, coordinator.thermal, binding)
        if frozen is None or not _before_new_start(frozen, now):
            return None
        reading = read_climate(coordinator.hass, binding, now)
        return _thermal_evidence_expiry(reading, frozen, now) or timestamp(
            frozen["continuation_until"]
        )
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration, OverflowError):
        return None


def _buffer_mode_allowed(mode, buffer, reading, target_c):
    """Check the local temperature required for the selected hydraulic mode."""
    if mode == "direct_heating":
        return True
    temperature = reading.get("buffer_temperature_c")
    if temperature is None:
        return False
    if mode == "charge_buffer":
        return temperature < buffer["maximum_c"] and reading["temperature_c"] >= target_c
    return mode == "use_buffer" and temperature >= buffer["minimum_c"]


def _admitted_room_request(coordinator, binding, frozen, now):
    """Require readiness, a still-current reference and a valid control for this instant."""
    if now < timestamp(frozen["ready_at"]):
        return None
    reading = read_climate(coordinator.hass, binding, now)
    limit = frozen["target_c"] + frozen["maximum_preheat_c"]
    if not _current_room_permission(reading, frozen, limit, now):
        return None
    power = _requested_thermal_power(
        coordinator.schedule.project(now), binding["id"], frozen["heater_w"]
    )
    if power is None or (power == 0 and reading["temperature_c"] < reading["target_c"]):
        return None
    return power > 0, limit


def _current_boiler_binding(coordinator, device_id):
    """Require current ownership and the exact boiler binding frozen in the published plan."""
    document = coordinator.thermal
    device = next(row for row in document["devices"] if row["id"] == device_id)
    owned = _owns_thermal_meter(coordinator, device["energy_entity"])
    context = _current_thermal_context(coordinator, document)
    if context is None or not device["enabled"] or not owned:
        return None
    frozen = next(row for row in context.get("devices", []) if row.get("id") == device_id)
    if any(
        frozen.get(field) != device[field]
        for field in (
            "id",
            "energy_entity",
            "temperature_entity",
            "power_entity",
            "minimum_c",
            "maximum_c",
            "heater_w",
            "enabled",
        )
    ):
        return None
    return device


def _frozen_room_binding(coordinator, document, binding):
    """Use the accepted room binding only while its energy source remains dedicated."""
    context = _current_thermal_context(coordinator, document)
    if context is None:
        return None
    frozen = next(row for row in context["devices"] if row["id"] == binding["id"])
    if frozen.get("kind") != "space_heating" or any(
        frozen.get(field) != binding.get(field)
        for field in ("energy_entity", "climate_entity", "maximum_preheat_c", "buffer")
    ):
        return None
    meter = binding["energy_entity"]
    if not _owns_thermal_meter(coordinator, meter) or any(
        source["meter"] == meter for source in document.get("shared_sources", [])
    ):
        return None
    return frozen


def _current_thermal_context(coordinator, document):
    """Admit retained plan context only for the accepted thermal revision."""
    plan = coordinator.schedule.document
    if coordinator.closed or not plan:
        return None
    context = plan.get("thermal_context", {})
    return context if context.get("revision") == document["revision"] else None


def _owns_thermal_meter(coordinator, meter):
    """Check the complete accepted source list before granting a thermal command."""
    return meter in {row["entity_id"] for row in coordinator.consumer_forecasts.get("options", [])}


def _requested_thermal_power(projection, identity, heater_w):
    """Read the fixed heater target from the current command, if present and valid."""
    if projection.command is None:
        return None
    for target in projection.command.devices:
        if target.kind == "thermal" and target.device_id == identity:
            power = target.power_w
            return power if type(power) in (int, float) and power in (0, heater_w) else None
    return None


def _before_new_start(frozen, now):
    """Identify a replacement's opening permission before an ordinary new start."""
    until = frozen.get("continuation_until")
    return until is not None and now < timestamp(until)


def _current_room_permission(reading, frozen, limit, now):
    """Recheck the unchanged setpoint and fresh climate evidence during continuation."""
    if not _room_reading_allows_request(reading, frozen["target_c"], limit):
        return False
    return not _before_new_start(frozen, now) or _thermostat_evidence_fresh(reading, now)


def _thermostat_evidence_fresh(reading, now):
    """Preserve the thermostat's original timestamp across successive captures."""
    age = (now - timestamp(reading["observed_at"])).total_seconds()
    return 0 <= age < BUFFER_SAMPLE_MAX_AGE_SECONDS


def _room_reading_allows_request(reading, original_target, limit):
    """Require heating mode, an unchanged thermostat target and room below the ceiling."""
    return (
        reading
        and reading["heat_mode"]
        and abs(reading["target_c"] - original_target) < SPACE_TARGET_TOLERANCE_C
        and reading["temperature_c"] < limit
    )
