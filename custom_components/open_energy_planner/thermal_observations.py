"""Read bounded thermal observations from Home Assistant states."""

from datetime import datetime

from .protocol import BUFFER_COP_BOUNDS, BUFFER_COP_FIELDS
from .thermal_projection import (
    BUFFER_SAMPLE_MAX_AGE_SECONDS,
    MAX_SPACE_TEMPERATURE_C,
    MAX_TEMPERATURE_C,
    MAX_THERMAL_POWER_W,
    MIN_TEMPERATURE_C,
    number,
)


def _current_report_time(observed_at, now):
    """Require a timezone-aware Home Assistant report at or before capture time."""
    return observed_at.utcoffset() is not None and observed_at <= now


def _boiler_report_times(temperature, power, now):
    """Require both states before inspecting either report's timestamp."""
    if temperature is None or power is None:
        return None
    states = (temperature, power)
    if any(state.state in ("unknown", "unavailable") for state in states):
        return None
    reported = []
    for state in states:
        observed_at = state.last_reported
        if not isinstance(observed_at, datetime) or not _current_report_time(observed_at, now):
            return None
        reported.append(observed_at)
    return reported


def _boiler_temperature(hass, entity_id, state):
    """Use the boiler's current temperature from its linked sensor or water-heater entity."""
    if entity_id.startswith("water_heater."):
        value = state.attributes.get("current_temperature")
        unit = hass.config.units.temperature_unit
    else:
        if state.attributes.get("device_class") != "temperature":
            return None
        value = state.state
        unit = state.attributes.get("unit_of_measurement")
    if unit not in ("°C", "°F") or isinstance(value, bool):
        return None
    celsius = float(value)
    return (celsius - 32) * 5 / 9 if unit == "°F" else celsius


def _boiler_power(state):
    """Read active power in watts using the linked sensor's declared power unit."""
    if state.attributes.get("device_class") != "power":
        return None
    factor = {"W": 1, "kW": 1000}.get(state.attributes.get("unit_of_measurement"))
    return float(state.state) * factor if factor is not None else None


def reading(hass, device, now):
    """Read current HA reports in Celsius and watts without inventing missing measurements."""
    try:
        temperature_entity = device["temperature_entity"]
        temperature = hass.states.get(temperature_entity)
        power = hass.states.get(device["power_entity"])
        reported = _boiler_report_times(temperature, power, now)
        if reported is None:
            return None
        temperature_c = _boiler_temperature(hass, temperature_entity, temperature)
        if temperature_c is None:
            return None
        power_w = _boiler_power(power)
        if power_w is None:
            return None
        number(temperature_c, MIN_TEMPERATURE_C, MAX_TEMPERATURE_C)
        number(power_w, 0, MAX_THERMAL_POWER_W)
        return {
            "id": device["id"],
            "temperature_c": temperature_c,
            "power_w": power_w,
            "observed_at": min(reported).isoformat(),
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def capture(coordinator, projection, now):
    """Capture current valid HA states, retaining their original oldest report time as provenance."""
    readings = []
    for device in projection.get("devices", []):
        measured = reading(coordinator.hass, device, now)
        if measured is not None:
            readings.append(measured)
    body = {
        "configuration_version": projection.get("configuration_version"),
        "at": now.isoformat(),
        "readings": readings,
    }
    if applications := projection.get("climate_bindings"):
        body["climate"] = [
            observed
            for application in applications
            if (observed := read_climate(coordinator.hass, application, now)) is not None
        ]
    return body


def _climate_temperature(hass, state, attribute):
    """Accept only a numeric thermostat attribute and convert the installation unit to Celsius."""
    value = state.attributes[attribute]
    if type(value) not in (float, int):
        return None
    unit = hass.config.units.temperature_unit
    if unit == "°F":
        value = (value - 32) * 5 / 9
    elif unit != "°C":
        return None
    return number(value, MIN_TEMPERATURE_C, MAX_SPACE_TEMPERATURE_C)


def read_climate(hass, application, now):
    """Capture current temperature and a single active setpoint without assuming a schedule."""
    entity_id = application["climate_entity"]
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable", "off"):
        return None
    try:
        observed = state.last_reported
        if not _current_report_time(observed, now):
            return None
        values = _climate_values(hass, state)
        if values is None:
            return None
        if buffer := application.get("buffer"):
            values.update(_buffer_climate_values(hass, buffer, now))
        return {
            "id": application["id"],
            "entity_id": entity_id,
            "observed_at": observed.isoformat(),
            "heat_mode": state.state == "heat",
            **values,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _climate_values(hass, state):
    """Read the current and target temperatures, or reject an incomplete thermostat report."""
    values = {}
    for field, attribute in (("temperature_c", "current_temperature"), ("target_c", "temperature")):
        value = _climate_temperature(hass, state, attribute)
        if value is None:
            return None
        values[field] = value
    return values


def _buffer_climate_values(hass, buffer, now):
    """Add a fresh buffer temperature and separately fresh mode COP observations."""
    values = {}
    observed_buffer = buffer_temperature(hass, buffer, now)
    if observed_buffer is not None:
        values["buffer_temperature_c"] = observed_buffer
    values.update(_buffer_cop_observation(hass, buffer, now))
    return values


def _buffer_cop_observation(hass, buffer, now):
    """Use a fresh unitless COP for each mode independently of its fallback."""
    values = {}
    for field in BUFFER_COP_FIELDS:
        entity_id = buffer.get(f"{field}_entity")
        state = hass.states.get(entity_id) if entity_id else None
        if (
            state is None
            or state.attributes.get("unit_of_measurement") not in (None, "")
            or not 0 <= (now - state.last_reported).total_seconds() < BUFFER_SAMPLE_MAX_AGE_SECONDS
        ):
            continue
        try:
            values[field] = number(float(state.state), *BUFFER_COP_BOUNDS)
        except (TypeError, ValueError, OverflowError):
            continue
    return values


def buffer_temperature(hass, buffer, now):
    """Return a fresh local buffer temperature in Celsius for control and telemetry."""
    try:
        identity = buffer["temperature_entity"]
        state = hass.states.get(identity)
        if (
            state is None
            or not 0 <= (now - state.last_reported).total_seconds() < BUFFER_SAMPLE_MAX_AGE_SECONDS
        ):
            return None
        return number(_boiler_temperature(hass, identity, state), 0, MAX_TEMPERATURE_C)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
