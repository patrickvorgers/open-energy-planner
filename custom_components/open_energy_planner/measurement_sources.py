"""In-process HA measurement bridge. No app-to-HA connection or HA API token."""

from datetime import UTC, datetime
from math import isfinite

from .measurements import Measurement, MeasurementBatch, Quantity, SourceIssue

FULL_SOC_PERCENT = 100

_UNITS = {
    Quantity.POWER: {"W": (1, "W"), "kW": (1000, "W")},
    Quantity.ENERGY: {"Wh": (0.001, "kWh"), "kWh": (1, "kWh"), "MWh": (1000, "kWh")},
    Quantity.SOC: {"%": (1, "%")},
}
_DEVICE_CLASSES = {Quantity.POWER: "power", Quantity.ENERGY: "energy", Quantity.SOC: "battery"}


class SourceReadError(ValueError):
    """Safe diagnostics omit URLs, tokens, response bodies and raw state values."""


def _finite_reading(raw, factor, multiplier):
    """Apply unit and direction to a finite numeric state."""
    if isinstance(raw, bool):
        raise SourceReadError("invalid_number")
    try:
        value = float(raw) * factor * multiplier
    except (ValueError, TypeError, OverflowError):
        raise SourceReadError("invalid_number") from None
    if not isfinite(value):
        raise SourceReadError("invalid_number")
    return value


def _numeric_unit(attributes, quantity):
    """Resolve the unit conversion and validate any declared numeric device class."""
    try:
        factor, unit = _UNITS[quantity][attributes.get("unit_of_measurement")]
    except (KeyError, TypeError):
        raise SourceReadError("unsupported_unit") from None
    if attributes.get("device_class") not in (None, "", _DEVICE_CLASSES[quantity]):
        raise SourceReadError("incompatible_device_class")
    return factor, unit


def _normalize_value(raw, attributes, binding):
    """Apply the selected quantity, unit and direction to a usable numeric reading."""
    if binding.quantity == Quantity.BINARY:
        if raw not in ("on", "off"):
            raise SourceReadError("invalid_binary_state")
        return int((raw == "on") ^ (binding.multiplier == -1)), "binary"
    factor, unit = _numeric_unit(attributes, binding.quantity)
    value = _finite_reading(raw, factor, binding.multiplier)
    if binding.quantity == Quantity.SOC and not 0 <= value <= FULL_SOC_PERCENT:
        raise SourceReadError("invalid_soc")
    if binding.quantity == Quantity.ENERGY and value < 0:
        raise SourceReadError("negative_energy")
    return value, unit


def _utc_timestamp(stamp):
    """Normalize one original timestamp and reject missing or invalid timezone evidence."""
    try:
        instant = datetime.fromisoformat(stamp)
        if instant.utcoffset() is None:
            raise ValueError
        return instant.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        raise SourceReadError("invalid_timestamp") from None


def _reading_timestamps(state, attributes, timestamp_attribute, now):
    """Resolve the sample and HA report times with their original provenance."""
    # An explicit device sample time takes precedence. Never replace it with receipt time.
    stamp = (
        attributes.get(timestamp_attribute)
        if timestamp_attribute
        else state.get("last_reported", state.get("last_updated"))
    )
    observed = _utc_timestamp(stamp)
    reported = _utc_timestamp(state.get("last_reported", state.get("last_updated")))
    if observed > now or reported > now:
        raise SourceReadError("future_measurement")
    kind = (
        "device_sample"
        if timestamp_attribute
        else ("ha_report" if "last_reported" in state else "ha_state")
    )
    return observed, reported, kind


def _index_states(states):
    """Validate each state identity and reject duplicate readings in the same capture."""
    indexed = {}
    for state in states:
        if not isinstance(state, dict) or not isinstance(state.get("entity_id"), str):
            raise SourceReadError("invalid_state_response")
        entity_id = state["entity_id"]
        if entity_id in indexed:
            raise SourceReadError("duplicate_entity")
        indexed[entity_id] = state
    return indexed


class StateNormalizer:
    """Convert selected HA states into immutable normalized readings and explicit source issues."""

    def normalize(self, states, bindings, now):
        """Validate state identity and emit one reading or issue per selected source."""
        if now.utcoffset() is None:
            raise ValueError("Capture time requires a timezone")
        if not isinstance(states, list):
            raise SourceReadError("invalid_state_response")
        bindings = tuple(bindings)
        if len({binding.key for binding in bindings}) != len(bindings):
            raise ValueError("Source keys must be unique")
        indexed = _index_states(states)
        readings, issues = [], []
        for binding in bindings:
            try:
                readings.append(self._reading(indexed.get(binding.entity_id), binding, now))
            except SourceReadError as error:
                issues.append(
                    SourceIssue(binding.key, binding.entity_id, str(error), binding.required)
                )
        return MeasurementBatch(now, tuple(readings), tuple(issues))

    def _reading(self, state, binding, now):
        """Normalize units/signs and preserve valid original sample/report timestamps.

        An explicitly configured device timestamp takes precedence over HA report time.
        Neither state age nor an old sample attribute proves that a current available HA value is invalid.
        """
        if state is None:
            raise SourceReadError("missing_entity")
        raw = state.get("state")
        if raw in (None, "unknown", "unavailable"):
            raise SourceReadError("unavailable")
        attributes = state.get("attributes")
        if not isinstance(attributes, dict):
            raise SourceReadError("invalid_attributes")
        value, unit = _normalize_value(raw, attributes, binding)
        observed, reported, kind = _reading_timestamps(
            state, attributes, binding.timestamp_attribute, now
        )
        return Measurement(binding.key, binding.entity_id, value, unit, observed, reported, kind)


class HomeAssistantMeasurementSource:
    """Read only selected HA states inside the integration. Never call HA over HTTP."""

    def __init__(self, states):
        """Read from the supplied in-process HA state registry without network credentials."""
        self._states = states

    def read(self, bindings, now):
        """Copy only selected states, preserve last_reported and normalize without mutating HA state."""
        bindings = tuple(bindings)
        selected = []
        for entity_id in dict.fromkeys(binding.entity_id for binding in bindings):
            state = self._states.get(entity_id)
            if state is not None:
                document = dict(state.as_dict())
                reported = getattr(state, "last_reported", None)
                if isinstance(reported, datetime):
                    document["last_reported"] = reported.isoformat()
                selected.append(document)
        return StateNormalizer().normalize(selected, bindings, now)
