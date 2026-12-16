"""Resolve bounded thermal permissions and expose the adapter's public thermal API."""

from datetime import timedelta

from homeassistant.util import dt as dt_util

from .protocol import timestamp
from .thermal_entities import register_entities
from .thermal_observations import capture, read_climate, reading
from .thermal_projection import (
    BUFFER_SAMPLE_MAX_AGE_SECONDS,
    SPACE_TARGET_TOLERANCE_C,
    receive,
)

__all__ = [
    "buffer_command",
    "capture",
    "command",
    "next_buffer_boundary",
    "reading",
    "receive",
    "register_entities",
    "room_command",
]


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


def room_command(coordinator, identity):
    """Resolve a confirmed room request only while the original HA thermostat target is current."""
    try:
        document = coordinator.thermal
        binding = next(row for row in document.get("climate_bindings", []) if row["id"] == identity)
        if "buffer" in binding:
            return None
        frozen = _frozen_room_binding(coordinator, document, binding)
        if frozen is None:
            return None
        return _admitted_room_request(coordinator, binding, frozen, dt_util.utcnow())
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
        if not _room_reading_allows_request(reading, frozen["target_c"], limit):
            return None
        target = _planned_thermal_target(coordinator, identity, now)
        mode = target.buffer_mode
        if not _buffer_mode_allowed(mode, buffer, reading, frozen["target_c"]):
            return None
        boundary = _buffer_permission_boundary(coordinator, now, mode, buffer)
        return mode, target.power_w, target.buffer_delivery_w, buffer["maximum_c"], boundary
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration, OverflowError):
        return None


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


def _buffer_permission_boundary(coordinator, now, mode, buffer):
    """Bound direct heating by the plan and water modes by the current buffer report expiry."""
    boundary = coordinator.schedule.next_boundary(now)
    if mode == "direct_heating":
        return boundary
    state = coordinator.hass.states.get(buffer["temperature_entity"])
    expires = state.last_reported + timedelta(seconds=BUFFER_SAMPLE_MAX_AGE_SECONDS)
    return min(boundary, expires) if boundary else expires


def next_buffer_boundary(coordinator, now):
    """Refresh active water-dependent permissions as soon as their source report expires."""
    commands = (
        buffer_command(coordinator, binding["id"], now)
        for binding in coordinator.thermal.get("climate_bindings", [])
        if "buffer" in binding
    )
    return min(
        (request[-1] for request in commands if request and request[0] != "direct_heating"),
        default=None,
    )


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
    if not _room_reading_allows_request(reading, frozen["target_c"], limit):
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


def _room_reading_allows_request(reading, original_target, limit):
    """Require heating mode, an unchanged thermostat target and room below the ceiling."""
    return (
        reading
        and reading["heat_mode"]
        and abs(reading["target_c"] - original_target) < SPACE_TARGET_TOLERANCE_C
        and reading["temperature_c"] < limit
    )
