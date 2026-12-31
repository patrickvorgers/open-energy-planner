"""Strict JSON boundary for app-owned source configuration and HA reports."""

import re
from dataclasses import asdict
from datetime import UTC, datetime
from math import isfinite
from uuid import uuid4

from open_energy_planner.core.units import FULL_SOC_PERCENT
from open_energy_planner.home_assistant.observations import (
    Observation,
    ObservationIssue,
    ObservationReport,
    SourceConfiguration,
    SourceSpec,
)
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.installation.power_schedule import (
    BATTERY_OVERRIDE_ENTITY,
    battery_override_key,
)

MAX_IDENTIFIER_LENGTH = 128
MAX_READING_AGE_SECONDS = 300
MAX_SOURCE_AGE_SECONDS = 3600
MAX_REPORT_TRANSPORT_AGE_SECONDS = 30

UNITS = {"power": "W", "energy": "kWh", "soc": "%", "binary": "binary"}


class RepeatedGridMeter(ValueError):
    """A physical meter cannot supply two roles in the same grid measurement group."""


def identifier(value):
    """Return a nonblank bounded string identity or reject malformed input."""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_IDENTIFIER_LENGTH:
        raise ValueError("Invalid identifier")
    return value


def number(value, *, minimum=None, maximum=None):
    """Require a finite non-boolean number within any inclusive supplied bounds."""
    try:
        valid = type(value) in (int, float) and isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("Invalid finite number")
    below_minimum = minimum is not None and value < minimum
    if below_minimum or (maximum is not None and value > maximum):
        raise ValueError("Invalid finite number")
    return value


def stamp(value, now):
    """Parse an aware timestamp as UTC and reject values later than the supplied clock."""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError
        parsed = parsed.astimezone(UTC)
        if parsed > now:
            raise ValueError
        return parsed
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Invalid observation timestamp") from None


def parse_configuration(body, *, revision=None):
    """Validate unique supported sensor roles and create an app-owned source revision.

    Grid power is required. Only power and binary sources permit inversion.
    Maximum ages are seconds and normalized quantities are W, kWh or percent.
    """
    if not isinstance(body, dict) or not isinstance(body.get("bindings"), list):
        raise TypeError("Source bindings are required")
    if not body["bindings"]:
        raise ValueError("Select at least one source")
    specs = tuple(_parse_source_binding(raw) for raw in body["bindings"])
    _validate_source_roles(specs)
    _validate_distinct_grid_meters(specs)
    _validate_distinct_binary_controls(specs)
    return SourceConfiguration(revision or str(uuid4()), specs)


def _parse_source_binding(raw):
    """Validate one bound sensor's identity, direction and maximum age."""
    if not isinstance(raw, dict):
        raise TypeError("Invalid source binding")
    key, entity = identifier(raw.get("key")), identifier(raw.get("entity_id"))
    quantity = _sensor_quantity(raw.get("quantity"), entity, key)
    age = number(
        raw.get("maximum_age_s", MAX_READING_AGE_SECONDS),
        minimum=1,
        maximum=MAX_SOURCE_AGE_SECONDS,
    )
    attribute = raw.get("timestamp_attribute")
    required, multiplier = _source_direction(raw, quantity)
    _validate_binary_role(key, quantity, required, attribute)
    if battery_override_key(key) and multiplier != 1:
        raise ValueError("Battery power override must use the entity's on state")
    if attribute is not None:
        identifier(attribute)
    return SourceSpec(key, entity, quantity, required, multiplier, age, attribute)


def _sensor_quantity(quantity, entity, key):
    """Match the quantity with its Home Assistant entity domain."""
    if quantity == "binary" and battery_override_key(key):
        if BATTERY_OVERRIDE_ENTITY.fullmatch(entity):
            return quantity
        raise ValueError("Select a supported battery override entity")
    domain = "binary_sensor" if quantity == "binary" else "sensor"
    if (
        not isinstance(quantity, str)
        or quantity not in UNITS
        or not re.fullmatch(rf"{domain}\.[a-z0-9_]+", entity)
    ):
        raise ValueError("Select a supported sensor quantity")
    return quantity


def _validate_binary_role(key, quantity, required, attribute):
    """Reserve unitless binary observations for the optional grid and battery states."""
    binary = quantity == "binary"
    override = battery_override_key(key)
    if ((key == "grid.island_mode" or override) != binary) or (
        binary and (required or attribute is not None)
    ):
        role = (
            "battery power override"
            if override
            else "island mode"
            if key == "grid.island_mode"
            else "binary"
        )
        raise ValueError(f"Invalid {role} source binding")


def _source_direction(raw, quantity):
    """Validate presence and direction together before accepting source metadata."""
    required, multiplier = raw.get("required", True), raw.get("multiplier", 1)
    if type(required) is not bool or type(multiplier) is not int or multiplier not in (-1, 1):
        raise ValueError("Invalid source direction or required flag")
    if quantity not in ("power", "binary") and multiplier != 1:
        raise ValueError("Only power and binary sources support state inversion")
    return required, multiplier


def _validate_source_roles(specs):
    """Require the primary grid and validate quantity and presence rules across sensors."""
    _require_source_keys(specs)
    expected = {
        "grid.power": "power",
        "battery.power": "power",
        "battery.soc": "soc",
        "household.power": "power",
        "pv.power": "power",
        "grid.export_energy": "energy",
    }
    if any(spec.key in expected and spec.quantity != expected[spec.key] for spec in specs):
        raise ValueError("Source role has an incompatible quantity")
    _validate_grid_extension(
        specs, "grid.power.", "power", "Every additional grid power source must be required power"
    )
    _validate_grid_extension(
        specs,
        "grid.export_energy.",
        "energy",
        "Every additional export meter must be required energy",
    )


def _validate_distinct_binary_controls(specs):
    """Grid mode and battery limit overrides need separate on/off inputs."""
    island = next((spec.entity_id for spec in specs if spec.key == "grid.island_mode"), None)
    if any(battery_override_key(spec.key) and spec.entity_id == island for spec in specs):
        raise ValueError(
            "Choose different Home Assistant entities for island mode and the battery time limit override."
        )


def _require_source_keys(specs):
    """Ensure every source has its own key and the installation has required grid power."""
    if len({spec.key for spec in specs}) != len(specs) or not any(
        source.required for source in specs
    ):
        raise ValueError("Unique source keys and at least one required source are needed")
    if not any(spec.key == "grid.power" and spec.required for spec in specs):
        raise ValueError("The grid power source is required")


def _validate_grid_extension(specs, prefix, quantity, error_message):
    """Require each secondary grid meter to provide its assigned quantity."""
    if any(
        spec.key.startswith(prefix) and (spec.quantity != quantity or not spec.required)
        for spec in specs
    ):
        raise ValueError(error_message)


def _validate_distinct_grid_meters(specs):
    """One physical meter may contribute only once to grid power or export energy."""
    for primary_role in ("grid.power", "grid.export_energy"):
        entities = [
            spec.entity_id
            for spec in specs
            if spec.key == primary_role or spec.key.startswith(primary_role + ".")
        ]
        if len(set(entities)) != len(entities):
            raise RepeatedGridMeter("Grid measurement roles must use distinct meters")


def configuration_document(configuration):
    """Serialize the app-owned revision and immutable source bindings for transport/storage."""
    return {
        "revision": configuration.revision,
        "bindings": [asdict(spec) for spec in configuration.bindings],
    }


def observation_status(configuration, report):
    """Expose report identity, capture time and source issues without fabricating measurements."""
    return {
        "config_revision": configuration.revision if configuration else None,
        "measurement_version": report.version if report else None,
        "captured_at": report.captured_at.isoformat() if report else None,
        "issues": [asdict(issue) for issue in report.issues] if report else [],
    }


def parse_report(body, configuration, now):
    """Validate complete normalized readings/issues against the current source revision.

    Every source appears exactly once with the expected entity and normalized unit.
    Capture must arrive within 30 seconds. Device/report timestamps cannot exceed it.
    Per-source freshness is checked separately during snapshot assembly.
    """
    if not isinstance(body, dict) or body.get("config_revision") != configuration.revision:
        raise ValueError("Observation configuration mismatch")
    captured = stamp(body.get("captured_at"), now)
    if (now - captured).total_seconds() >= MAX_REPORT_TRANSPORT_AGE_SECONDS:
        raise ValueError("Observation report expired")
    raw_readings, raw_issues = body.get("readings"), body.get("issues")
    if not isinstance(raw_readings, list) or not isinstance(raw_issues, list):
        raise TypeError("Readings and issues must be lists")
    specs = {spec.key: spec for spec in configuration.bindings}
    _validate_observation_membership([*raw_readings, *raw_issues], specs)
    readings = tuple(_parse_reading(raw, specs[raw["key"]], captured) for raw in raw_readings)
    issues = tuple(
        ObservationIssue(raw["key"], raw["entity_id"], identifier(raw.get("reason")))
        for raw in raw_issues
    )
    location = _parse_report_location(body.get("location"))
    boundary = body.get("battery_override_boundary")
    if boundary is not None:
        if not any(battery_override_key(key) for key in specs):
            raise ValueError("Battery power override boundary requires a configured source")
        boundary = stamp(boundary, captured).isoformat()
    return ObservationReport(
        str(uuid4()), configuration.revision, captured, readings, issues, location, boundary
    )


def _validate_observation_membership(entries, specs):
    """Check the complete report's source identities before reading any values."""
    seen = set()
    for raw in entries:
        if not isinstance(raw, dict) or not isinstance(raw.get("key"), str):
            raise TypeError("Invalid observation entry")
        spec = specs.get(raw["key"])
        if spec is None or raw.get("entity_id") != spec.entity_id or spec.key in seen:
            raise ValueError("Unexpected, duplicate or mismatched observation")
        seen.add(spec.key)
    if seen != set(specs):
        raise ValueError("Every configured source requires a reading or issue")


def _parse_reading(raw, spec, captured):
    """Validate one measurement's units, bounds and timestamp provenance."""
    value = number(raw.get("value"))
    if raw.get("unit") != UNITS[spec.quantity]:
        raise ValueError("Expected normalized observation units")
    if spec.quantity == "soc" and not 0 <= value <= FULL_SOC_PERCENT:
        raise ValueError("Invalid battery SoC")
    if spec.quantity == "energy" and value < 0:
        raise ValueError("Invalid cumulative energy")
    if spec.quantity == "binary" and value not in (0, 1):
        raise ValueError("Invalid binary state")
    kind = raw.get("timestamp_kind")
    if kind not in (("device_sample",) if spec.timestamp_attribute else ("ha_report", "ha_state")):
        raise ValueError("Observation timestamp provenance mismatch")
    observed = stamp(raw.get("observed_at"), captured)
    reported = stamp(raw.get("reported_at"), captured)
    return Observation(spec.key, spec.entity_id, value, raw["unit"], observed, reported, kind)


def _parse_report_location(raw):
    """Validate the optional location's exact fields before constructing it."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"latitude", "longitude", "timezone"}:
        raise ValueError("Invalid Home Assistant location")
    return SiteLocation(**raw)
