"""Validate bounded thermal projections before exposing entities or controls."""

import re
from copy import deepcopy
from hashlib import sha256
from math import isfinite

from .protocol import (
    MAX_THERMAL_HOURLY_DRAW_KWH,
    THERMAL_CONFIGURATION_BOUNDS,
    THERMAL_PROFILE_HOURS,
    identifier,
    timestamp,
    validate_space_heating_buffer,
)
from .wire_limits import MAX_API_RESPONSE_BYTES, validate_projection_size

MAX_THERMAL_STEPS = 1024
MAX_THERMAL_POWER_W = 30000
MAX_THERMAL_ENERGY_KWH = 10000
MAX_THERMAL_TEXT_LENGTH = 160
MIN_TEMPERATURE_C = 0
MAX_TEMPERATURE_C = 120
MAX_SPACE_TEMPERATURE_C = 50
SPACE_TARGET_TOLERANCE_C = 0.01
BUFFER_SAMPLE_MAX_AGE_SECONDS = 300
SENSOR_PATTERN = re.compile(r"sensor\.[a-z0-9_]+")
TEMPERATURE_ENTITY_PATTERN = re.compile(r"(?:sensor|water_heater)\.[a-z0-9_]+")
HASH_PATTERN = re.compile(r"[0-9a-f]{64}")


def number(value, minimum, maximum):
    """Reject boolean, nonfinite and out-of-range quantities at the peer boundary."""
    if type(value) not in (int, float) or not minimum <= value <= maximum or not isfinite(value):
        raise ValueError("Invalid thermal quantity")
    return value


def _validate_projection_header(document):
    """Require the known projection fields and a revision, with a nullable configuration version."""
    required = {"configuration_version", "revision", "devices"}
    if (
        not isinstance(document, dict)
        or not required <= document.keys()
        or document.keys()
        - required
        - {
            "configuration",
            "catalogue",
            "energy_consumers",
            "issue",
            "applications",
            "shared_sources",
            "source_modes",
        }
    ):
        raise ValueError("Invalid thermal projection")
    version = document["configuration_version"]
    if version is not None:
        _validate_revision(version)
    _validate_revision(document["revision"])


def _validate_revision(value):
    """Reject values other than a lowercase, 64-character hexadecimal revision."""
    if not isinstance(value, str) or not HASH_PATTERN.fullmatch(value):
        raise ValueError("Invalid thermal revision")


def receive(document):
    """Validate bounded app metadata and plans before creating entities or exposing control."""
    validate_projection_size(document, MAX_API_RESPONSE_BYTES)
    _validate_projection_header(document)
    normalized = receive_boiler_devices(document["devices"])
    shared_sources = receive_shared_sources(
        document.get("shared_sources", {}), document.get("source_modes", {})
    )
    climate_bindings = receive_climate_bindings(document.get("applications", []))
    return {
        "configuration_version": document["configuration_version"],
        "revision": document["revision"],
        "devices": normalized,
        **({"shared_sources": shared_sources} if shared_sources else {}),
        **({"climate_bindings": climate_bindings} if climate_bindings else {}),
    }


def receive_boiler_devices(devices):
    """Validate each projected boiler before exposing its measurements or plan."""
    if not isinstance(devices, list):
        raise TypeError("Invalid thermal device list")
    seen_ids, seen_meters = set(), set()
    return [_receive_boiler_device(device, seen_ids, seen_meters) for device in devices]


def _receive_boiler_device(device, seen_ids, seen_meters):
    """Validate and normalize one boiler projection."""
    required_fields = {
        "id",
        "energy_entity",
        "temperature_entity",
        "power_entity",
        "minimum_c",
        "maximum_c",
        "heater_w",
        "enabled",
        "name",
        "actual",
        "issue",
        "planned",
    }
    physical_fields = {"volume_litres", "ambient_c", "loss_w_per_c", "draw_profile_kwh"}
    display_fields = {
        "ending_target_c",
        "ending_stock_shortfall_kwh",
        "comfort_shortfall_kwh",
        "unmet_draw_kwh",
    }
    if (
        not isinstance(device, dict)
        or not required_fields <= device.keys()
        or device.keys() - required_fields - physical_fields - display_fields
    ):
        raise ValueError("Invalid thermal device")
    validate_boiler_details(device, physical_fields, display_fields)
    identity = identifier(device["id"])
    if identity in seen_ids or device["energy_entity"] in seen_meters:
        raise ValueError("Duplicate thermal identity or meter")
    seen_ids.add(identity)
    _validate_boiler_sensors(device)
    seen_meters.add(device["energy_entity"])
    number(device["minimum_c"], MIN_TEMPERATURE_C, MAX_TEMPERATURE_C)
    number(device["maximum_c"], device["minimum_c"], MAX_TEMPERATURE_C)
    number(device["heater_w"], 1, MAX_THERMAL_POWER_W)
    if type(device["enabled"]) is not bool:
        raise ValueError("Invalid thermal enable state")
    _validate_boiler_text(device)
    actual = receive_boiler_actual(device["actual"], identity)
    validate_boiler_schedule(device)
    accepted = {field: deepcopy(device[field]) for field in required_fields}
    if actual is not None:
        accepted["actual"] = actual
    return accepted


def _validate_boiler_sensors(device):
    """Check the allowed Home Assistant entity domain for each boiler input."""
    for field in ("energy_entity", "temperature_entity", "power_entity"):
        entity = identifier(device[field])
        pattern = TEMPERATURE_ENTITY_PATTERN if field == "temperature_entity" else SENSOR_PATTERN
        if not pattern.fullmatch(entity):
            raise ValueError("Invalid thermal sensor identity")


def _validate_boiler_text(device):
    """Check the display name and optional readiness message."""
    for field in ("name", "issue"):
        value = device[field]
        if value is None and field == "issue":
            continue
        if not isinstance(value, str) or len(value) > MAX_THERMAL_TEXT_LENGTH:
            raise ValueError("Invalid thermal text")


def _validate_boiler_physics(device):
    """Validate measurements, configured heater power and a declared demand profile."""
    for field, (minimum, maximum) in THERMAL_CONFIGURATION_BOUNDS.items():
        number(device[field], minimum, maximum)
    if device["ambient_c"] > device["maximum_c"]:
        raise ValueError("Tank surroundings exceed the supported planning maximum")
    if not float(device["heater_w"]).is_integer():
        raise ValueError("Thermal heater power must use whole watts")
    profile = device["draw_profile_kwh"]
    if not isinstance(profile, list) or len(profile) != THERMAL_PROFILE_HOURS:
        raise ValueError("Invalid thermal demand profile")
    for quantity in profile:
        number(quantity, 0, MAX_THERMAL_HOURLY_DRAW_KWH)
    if sum(profile) <= 0:
        raise ValueError("Thermal demand profile must include heat demand")


def validate_boiler_details(device, physical_fields, display_fields):
    """Check optional boiler physics and display summaries."""
    if physical_fields & device.keys():
        if not physical_fields <= device.keys():
            raise ValueError("Incomplete thermal physical configuration")
        _validate_boiler_physics(device)
    for field in display_fields & device.keys():
        if device[field] is not None:
            number(
                device[field],
                0,
                MAX_TEMPERATURE_C if field == "ending_target_c" else MAX_THERMAL_ENERGY_KWH,
            )


def receive_boiler_actual(actual, identity):
    """Keep only validated measurement fields from a boiler observation."""
    if actual is not None:
        actual_fields = {
            "temperature_c",
            "power_w",
            "observed_at",
        }
        if (
            not isinstance(actual, dict)
            or not actual_fields <= actual.keys()
            or actual.keys() - actual_fields - {"id"}
        ):
            raise ValueError("Invalid thermal actuals")
        if "id" in actual and actual["id"] != identity:
            raise ValueError("Thermal actual identity differs from configured device")
        number(actual["temperature_c"], MIN_TEMPERATURE_C, MAX_TEMPERATURE_C)
        number(actual["power_w"], 0, MAX_THERMAL_POWER_W)
        timestamp(actual["observed_at"])
        return {field: deepcopy(actual[field]) for field in actual_fields}
    return None


def validate_boiler_schedule(device):
    """Check chronological order, fixed power and temperatures of scheduled intervals."""
    planned = device["planned"]
    if not isinstance(planned, list) or len(planned) > MAX_THERMAL_STEPS:
        raise ValueError("Invalid thermal schedule")
    previous_end = None
    for step in planned:
        previous_end = _validate_step_times(step, previous_end)
        _validate_step_physics(device, step)


def _validate_step_times(step, previous_end):
    """Validate a plan step's shape and admit only adjacent increasing intervals."""
    if not isinstance(step, dict) or set(step) != {
        "start",
        "end",
        "power_w",
        "end_c",
        "shortfall_kwh",
    }:
        raise ValueError("Invalid thermal step")
    start, end = timestamp(step["start"]), timestamp(step["end"])
    if start >= end or previous_end is not None and start != previous_end:
        raise ValueError("Invalid thermal interval order")
    return end


def _validate_step_physics(device, step):
    """Validate independently that the step uses the physical fixed heater and tank limits."""
    number(step["power_w"], 0, device["heater_w"])
    if step["power_w"] not in (0, device["heater_w"]):
        raise ValueError("Thermal heating must use fixed power")
    number(step["end_c"], MIN_TEMPERATURE_C, device["maximum_c"])
    number(step["shortfall_kwh"], 0, MAX_THERMAL_ENERGY_KWH)


def receive_shared_sources(shared, modes):
    """Validate shared Energy meters and their possible and reported modes."""
    if not isinstance(shared, dict) or not isinstance(modes, dict):
        raise TypeError("Invalid thermal source modes")
    return [_receive_shared_source(meter, source, modes) for meter, source in shared.items()]


def _receive_shared_source(meter, source, modes):
    """Validate one shared meter and the current reported mode."""
    if not SENSOR_PATTERN.fullmatch(identifier(meter)) or not _matches_shared_meter(source, meter):
        raise ValueError("Invalid shared thermal source")
    name, rows = source["name"], source["options"]
    if not isinstance(name, str) or len(name) > MAX_THERMAL_TEXT_LENGTH:
        raise ValueError("Invalid shared thermal source")
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError("Invalid shared thermal source")
    options = receive_mode_options(rows)
    mode = _receive_reported_mode(modes.get(meter), options)
    return {
        "id": "source_" + sha256(meter.encode()).hexdigest(),
        "meter": meter,
        "name": source["name"],
        "options": options,
        "mode": deepcopy(mode),
    }


def _matches_shared_meter(source, meter):
    """Require the documented source shape and the same reserved Energy meter."""
    return (
        isinstance(source, dict)
        and set(source) == {"meter", "name", "options"}
        and source["meter"] == meter
    )


def _receive_reported_mode(mode, options):
    """Accept no report or a timestamped report naming an available mode."""
    if mode is not None:
        if not isinstance(mode, dict) or set(mode) != {"application_id", "observed_at"}:
            raise ValueError("Invalid reported thermal mode")
        timestamp(mode["observed_at"])
        if mode["application_id"] not in options:
            raise ValueError("Unknown reported thermal mode")
    return mode


def receive_mode_options(rows):
    """Keep the stable identities and bounded display names of a shared source's modes."""
    options = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"id", "name"}
            or not isinstance(row["name"], str)
            or len(row["name"]) > MAX_THERMAL_TEXT_LENGTH
        ):
            raise ValueError("Invalid thermal mode option")
        option_id = identifier(row["id"])
        if option_id in options:
            raise ValueError("Duplicate thermal mode option")
        options[option_id] = row["name"]
    return options


def receive_climate_bindings(applications):
    """Extract the climate bindings admitted by the application projection."""
    if not isinstance(applications, list):
        raise TypeError("Invalid thermal applications")
    climate_bindings = []
    for application in applications:
        if not isinstance(application, dict):
            raise TypeError("Invalid thermal application")
        binding = _receive_climate_binding(application)
        if binding is not None:
            climate_bindings.append(binding)
    return climate_bindings


def _receive_climate_binding(application):
    """Validate one space-heating climate binding and its optional buffer."""
    if application.get("kind") != "space_heating" or application.get("climate_entity") is None:
        return None
    identity = identifier(application.get("id"))
    climate = identifier(application["climate_entity"])
    if not re.fullmatch(r"climate\.[a-z0-9_]+", climate):
        raise ValueError("Invalid climate entity")
    binding = {"id": identity, "climate_entity": climate}
    binding.update(_receive_room_scheduling(application))
    if (buffer := application.get("buffer")) and buffer.get("enabled") is True:
        validate_space_heating_buffer(buffer)
        binding["buffer"] = deepcopy(buffer)
    return binding


def _receive_room_scheduling(application):
    """Validate the additional fields required for active room scheduling."""
    sources = application.get("sources", [])
    if not isinstance(sources, list) or any(not isinstance(source, dict) for source in sources):
        raise TypeError("Invalid room heat sources")
    if len(sources) != 1 or sources[0].get("allow_scheduling") is not True:
        return {}
    meter = identifier(sources[0].get("energy_entity"))
    name = application.get("name")
    if not SENSOR_PATTERN.fullmatch(meter) or not _valid_room_name(name):
        raise ValueError("Invalid room energy meter")
    return {
        "name": name,
        "energy_entity": meter,
        "maximum_preheat_c": number(application["maximum_preheat_c"], 0, 3),
    }


def _valid_room_name(name):
    """Require a nonempty display name within the shared thermal text limit."""
    return isinstance(name, str) and bool(name.strip()) and len(name) <= MAX_THERMAL_TEXT_LENGTH
