"""Transport-independent source bindings and immutable normalized measurements."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite

MAX_READING_AGE_SECONDS = 300
BATTERY_OVERRIDE_SUFFIX = ".skip"
BATTERY_OVERRIDE_DOMAINS = "(?:binary_sensor|input_boolean|switch)"


def battery_override_id(key):
    """Return the battery identity encoded in the optional override observation role."""
    if key.startswith("battery.") and key.endswith(BATTERY_OVERRIDE_SUFFIX):
        return key[len("battery.") : -len(BATTERY_OVERRIDE_SUFFIX)]
    return ""


def _validate_source_identity(key, entity_id, quantity):
    """Require a named binding and an explicit Home Assistant sensor identity."""
    named_binding = isinstance(key, str) and bool(key.strip())
    domain = "sensor"
    if quantity == Quantity.BINARY:
        domain = (
            BATTERY_OVERRIDE_DOMAINS
            if named_binding and battery_override_id(key)
            else "binary_sensor"
        )
    explicit_sensor = isinstance(entity_id, str) and re.fullmatch(
        rf"{domain}\.[a-z0-9_]+", entity_id
    )
    if not (named_binding and explicit_sensor):
        raise ValueError("An explicit key and sensor entity ID are required")


def _validate_maximum_age(maximum_age_s):
    """Require a positive finite age representable in seconds."""
    try:
        valid_age = (
            type(maximum_age_s) in (int, float) and isfinite(maximum_age_s) and maximum_age_s > 0
        )
    except OverflowError:
        valid_age = False
    if not valid_age:
        raise ValueError("Source maximum age must be finite and positive")


def _validate_timestamp_attribute(attribute):
    """Allow missing sample-time evidence or an explicit attribute name."""
    if attribute is not None and (not isinstance(attribute, str) or not attribute.strip()):
        raise ValueError("Timestamp attribute must be named explicitly")


def _validate_binary_role(key, quantity, required, timestamp_attribute):
    """Allow optional binary states only for grid mode and battery overrides."""
    binary = quantity == Quantity.BINARY
    override = bool(battery_override_id(key))
    if ((key == "grid.island_mode" or override) != binary) or (
        binary and (required or timestamp_attribute is not None)
    ):
        role = (
            "battery power override"
            if override
            else "island mode"
            if key == "grid.island_mode"
            else "binary"
        )
        raise ValueError(f"Invalid {role} source binding")


class Quantity(StrEnum):
    """Identify supported normalized power, cumulative energy and state-of-charge measurements."""

    POWER = "power"
    ENERGY = "energy"
    SOC = "soc"
    BINARY = "binary"


@dataclass(frozen=True)
class SourceBinding:
    """App-owned link. Direction is confirmed when the source is selected."""

    key: str
    entity_id: str
    quantity: Quantity
    required: bool = True
    multiplier: int = 1
    maximum_age_s: float = MAX_READING_AGE_SECONDS
    timestamp_attribute: str | None = None

    def __post_init__(self):
        """Validate sensor identity, quantity, sign, positive freshness and optional timestamp key."""
        _validate_source_identity(self.key, self.entity_id, self.quantity)
        _validate_binary_role(self.key, self.quantity, self.required, self.timestamp_attribute)
        if battery_override_id(self.key) and self.multiplier != 1:
            raise ValueError("Battery power override must use the entity's on state")
        if not isinstance(self.quantity, Quantity) or type(self.required) is not bool:
            raise ValueError("Invalid quantity or required flag")
        if type(self.multiplier) is not int or self.multiplier not in (-1, 1):
            raise ValueError("Source direction must be +1 or -1")
        if self.quantity not in (Quantity.POWER, Quantity.BINARY) and self.multiplier != 1:
            raise ValueError("Only power and binary sources may invert direction")
        _validate_maximum_age(self.maximum_age_s)
        _validate_timestamp_attribute(self.timestamp_attribute)


@dataclass(frozen=True)
class Measurement:
    """Preserve a normalized value and its sample/report times with explicit timestamp provenance."""

    key: str
    entity_id: str
    value: float
    unit: str
    observed_at: datetime
    reported_at: datetime | None = None
    timestamp_kind: str = "ha_state"


@dataclass(frozen=True)
class SourceIssue:
    """Describe a safe source fault and whether it blocks required-input readiness."""

    key: str
    entity_id: str
    reason: str
    required: bool


@dataclass(frozen=True)
class MeasurementBatch:
    """Freeze one HA capture's readings and issues without substituting missing values."""

    captured_at: datetime
    readings: tuple[Measurement, ...]
    issues: tuple[SourceIssue, ...]

    @property
    def ready(self):
        """Return whether the capture has no required-source issues. Optional faults remain visible."""
        return not any(issue.required for issue in self.issues)
