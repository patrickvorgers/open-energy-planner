"""Preserve original observation times, capture ordering and durable history boundaries."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from open_energy_planner.appliances.thermal.applications import (
    MAXIMUM_SPACE_TEMPERATURE_C,
    ApplicationKind,
)
from open_energy_planner.appliances.thermal.buffer import BUFFER_COP_FIELDS
from open_energy_planner.appliances.thermal.model import (
    BUFFER_COP_BOUNDS,
    MAX_THERMAL_CLOCK_SKEW_SECONDS,
    TEMPERATURE_MAX_AGE_SECONDS,
    THERMAL_CONFIGURATION_BOUNDS,
    BufferMode,
    number,
)
from open_energy_planner.appliances.thermal.room import HOUR, INDOOR_HISTORY_HOURS
from open_energy_planner.demand.calculation.model import digest

ROOM_HOURLY_CAPTURE_SECONDS = 120
SOURCE_MODE_HISTORY_DAYS = 30
MAX_SOURCE_MODE_SAMPLES = 4096


def instant(value):
    """Parse only aware ISO timestamps and normalize comparison to UTC."""
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Thermal timestamps require a timezone")
    return parsed.astimezone(UTC)


def admit_boiler_readings(rows, allowed, reported, captured_at):
    """Validate one complete capture of configured boiler readings."""
    if not isinstance(rows, list):
        raise TypeError("Invalid thermal readings")
    admitted = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"id", "temperature_c", "power_w", "observed_at"}
            or row["id"] not in allowed
            or row["id"] in admitted
        ):
            raise ValueError("Invalid thermal reading identity")
        number(row["temperature_c"], *THERMAL_CONFIGURATION_BOUNDS["minimum_c"])
        number(row["power_w"], 0, THERMAL_CONFIGURATION_BOUNDS["heater_w"][1])
        observed = instant(row["observed_at"])
        if observed > reported + timedelta(seconds=MAX_THERMAL_CLOCK_SKEW_SECONDS):
            raise ValueError("Thermal observation expired")
        admitted[row["id"]] = {**deepcopy(row), "captured_at": captured_at}
    return admitted


def _validate_climate_observation(row, captured):
    """Admit bounded temperatures and reject observations ahead of the capture."""
    for field in ("temperature_c", "target_c"):
        number(row[field], 0, MAXIMUM_SPACE_TEMPERATURE_C)
    observed = instant(row["observed_at"])
    if observed > captured + timedelta(seconds=MAX_THERMAL_CLOCK_SKEW_SECONDS):
        raise ValueError("Thermal observation expired")


def _admit_buffer_observation(row, configuration):
    """Validate measurements only from enabled and explicitly configured buffer inputs."""
    buffer = configuration.get("buffer", {})
    if "buffer_temperature_c" in row:
        if buffer.get("enabled") is not True:
            raise ValueError("Invalid thermal reading identity")
        number(row["buffer_temperature_c"], *THERMAL_CONFIGURATION_BOUNDS["minimum_c"])
    for field in BUFFER_COP_FIELDS:
        if field in row:
            if buffer.get("enabled") is not True or not buffer.get(f"{field}_entity"):
                raise ValueError("Invalid thermal reading identity")
            number(row[field], *BUFFER_COP_BOUNDS)


def _validate_continuation_evidence(row, buffer_enabled):
    """Require an accepted-plan reference and an active mode for the configured heating source."""
    if "active_mode" not in row and "active_plan_id" not in row:
        return
    plan_id = row.get("active_plan_id")
    if row["heat_mode"] is not True or not isinstance(plan_id, str):
        raise ValueError("Invalid thermal continuation evidence")
    allowed_modes = tuple(BufferMode) if buffer_enabled else (BufferMode.DIRECT,)
    if not 1 <= len(plan_id) <= 128 or row.get("active_mode") not in allowed_modes:
        raise ValueError("Invalid thermal continuation evidence")


def admit_climate(applications, rows, captured):
    """Admit current thermostat values from an already validated integration capture."""
    if not isinstance(rows, list):
        raise TypeError("Invalid thermal readings")
    allowed = _climate_bindings(applications)
    admitted = {}
    for row in rows:
        if not _valid_climate_shape(row) or not _matches_climate_binding(row, allowed, admitted):
            raise ValueError("Invalid thermal reading identity")
        _validate_climate_observation(row, captured)
        configuration = allowed[row["id"]]
        _validate_continuation_evidence(row, configuration.get("buffer", {}).get("enabled") is True)
        _admit_buffer_observation(row, configuration)
        admitted[row["id"]] = {**row, "captured_at": captured.isoformat()}
    return admitted


def _climate_bindings(applications):
    """List the explicitly configured climate references for room applications."""
    return {
        application["id"]: application
        for application in applications
        if application["kind"] == ApplicationKind.SPACE_HEATING and application["climate_entity"]
    }


def restore_room_history(document):
    """Restore historical hour-boundary samples without creating current telemetry."""
    if not isinstance(document, dict):
        raise TypeError("Invalid room history")
    history = {}
    for identity, samples in document.items():
        if not isinstance(samples, dict):
            raise TypeError("Invalid indoor temperature samples")
        history[identity] = {
            instant(stamp): number(value, 0, MAXIMUM_SPACE_TEMPERATURE_C)
            for stamp, value in samples.items()
        }
    return history


def room_history_id(application):
    """Keep calibration evidence scoped to the original room, climate and source links."""
    return digest(
        [
            application["id"],
            application["area_id"],
            application["climate_entity"],
            sorted(row["energy_entity"] for row in application["sources"]),
        ]
    )


def updated_room_exclusions(previous, before, after, now):
    """Mark the UTC hour when an existing room's buffer permission changes."""

    def enabled_bindings(configuration):
        """Use thermostat and source identities to identify excluded transition hours."""
        return {
            room_history_id(row)
            for row in configuration.get("applications", [])
            if row.get("buffer", {}).get("enabled") is True
        }

    changed = enabled_bindings(before) ^ enabled_bindings(after)
    if not changed:
        return previous
    hour = now.replace(minute=0, second=0, microsecond=0)
    cutoff = hour - INDOOR_HISTORY_HOURS * HOUR
    retained = {identity: stamp for identity, stamp in previous.items() if stamp >= cutoff}
    return {**retained, **dict.fromkeys(changed, hour)}


@dataclass(frozen=True)
class RoomHistoryCapture:
    """Inputs for adding trustworthy UTC-hour room samples from one capture."""

    previous: dict
    applications: list
    readings: dict
    captured: datetime
    exclusions: dict


def room_history_after(capture):
    """Return a new room history only when the capture adds a trustworthy UTC-hour sample."""
    hour = capture.captured.replace(minute=0, second=0, microsecond=0)
    if (
        not capture.readings
        or (capture.captured - hour).total_seconds() > ROOM_HOURLY_CAPTURE_SECONDS
    ):
        return None
    history = _recent_room_history(capture.previous, hour - INDOOR_HISTORY_HOURS * HOUR)
    updated = _add_room_hour_samples(capture, hour, history)
    return history if updated else None


def _add_room_hour_samples(capture, hour, history):
    """Add each eligible room's hour sample once and report whether history changed."""
    updated = False
    for application in capture.applications:
        eligible = _hour_room_reading(application, capture, hour)
        if eligible is None:
            continue
        identity, reading = eligible
        samples = history.setdefault(identity, {})
        if hour not in samples:
            samples[hour] = reading["temperature_c"]
            updated = True
    return updated


def _hour_room_reading(application, capture, hour):
    """Return an eligible room identity and reading for this hour, excluding buffered rooms."""
    if application.get("buffer", {}).get("enabled") is True:
        return None
    reading = capture.readings.get(application["id"])
    if not reading or not _near_hour(reading, hour):
        return None
    identity = room_history_id(application)
    boundary = capture.exclusions.get(identity)
    if boundary is not None and hour <= boundary:
        return None
    return identity, reading


def _recent_room_history(previous, cutoff):
    """Copy the retained portion so a failed write cannot alter the live history."""
    return {
        identity: {stamp: value for stamp, value in samples.items() if stamp >= cutoff}
        for identity, samples in previous.items()
    }


def _near_hour(reading, hour):
    """Accept an original observation close enough to the UTC-hour boundary."""
    offset = abs((instant(reading["observed_at"]) - hour).total_seconds())
    return offset <= ROOM_HOURLY_CAPTURE_SECONDS


def room_history_document(history):
    """Serialize only populated binding histories for durable storage."""
    return {
        identity: {stamp.isoformat(): value for stamp, value in samples.items()}
        for identity, samples in history.items()
        if samples
    }


def fresh_reading(reading, now):
    """Return only readings with a bounded current capture time, preserving original timestamps."""
    if (
        reading
        and 0
        <= (now - instant(reading["captured_at"])).total_seconds()
        < TEMPERATURE_MAX_AGE_SECONDS
    ):
        return reading
    return None


def _valid_climate_shape(row):
    """Check the closed observation shape before using its identity or numeric values."""
    return (
        isinstance(row, dict)
        and set(row)
        - {"heat_mode", "buffer_temperature_c", "active_mode", "active_plan_id", *BUFFER_COP_FIELDS}
        == {
            "id",
            "entity_id",
            "temperature_c",
            "target_c",
            "observed_at",
        }
        and type(row.get("heat_mode", False)) is bool
    )


def _matches_climate_binding(row, allowed, admitted):
    """Admit each configured room only once and only from its saved climate entity."""
    identity = row["id"]
    return (
        identity in allowed
        and identity not in admitted
        and row["entity_id"] == allowed[identity]["climate_entity"]
    )


def source_mode_options(source):
    """Read the application identities permitted for a shared Energy meter."""
    return {option["id"] for option in source["options"]}


def updated_mode_history(previous, meter, mode, now):
    """Append one mode while retaining only recent valid bounded history rows."""
    oldest = (now - timedelta(days=SOURCE_MODE_HISTORY_DAYS)).isoformat()
    history = {
        identity: [sample for sample in samples if _retained_mode_sample(sample, oldest)]
        for identity, samples in previous.items()
    }
    history[meter] = [*history.get(meter, []), mode][-MAX_SOURCE_MODE_SAMPLES:]
    return {identity: rows for identity, rows in history.items() if rows}


def _retained_mode_sample(sample, oldest):
    """Admit only timestamped history rows at or after the retention boundary."""
    return (
        isinstance(sample, dict)
        and isinstance(sample.get("observed_at"), str)
        and sample["observed_at"] >= oldest
    )
