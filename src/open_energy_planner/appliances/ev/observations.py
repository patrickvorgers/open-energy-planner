"""Admit bounded Home Assistant EV evidence before applying any session or meter updates."""

from datetime import timedelta

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.ev.configuration import identity
from open_energy_planner.appliances.ev.model import MAX_EV_POWER_W, number
from open_energy_planner.core.units import FULL_SOC_PERCENT
from open_energy_planner.demand.calculation.model import digest

REPORT_MAX_AGE_SECONDS = 120
EV_STARTUP_GRACE_SECONDS = 60
CLOCK_SKEW_SECONDS = 5
_TIMESTAMP_KINDS = ("device_sample", "ha_report", "ha_state")
_RECOGNITION_SOURCES = {
    "connected": "connected_entity",
    "charging": "charging_entity",
    "home": "location_entity",
}


def observation_configuration_version(state):
    """Identify the exact configured vehicles and points used to produce each capture."""
    return digest({key: state[key] for key in ("vehicles", "points")})


def validate_observation_report(body, state, previous, now):
    """Return the current capture time after checking every observation and its provenance."""
    if not isinstance(body, dict) or set(body) != {
        "configuration_version",
        "at",
        "vehicles",
        "points",
    }:
        raise ValueError("Invalid EV observation report")
    if body["configuration_version"] != observation_configuration_version(state):
        raise ValueError("EV configuration changed. Refresh before reporting")
    at = instant(body["at"])
    if not -CLOCK_SKEW_SECONDS <= (now - at).total_seconds() < REPORT_MAX_AGE_SECONDS:
        raise ValueError("EV report is stale or from the future")
    if previous and at <= instant(previous["at"]):
        raise ValueError("EV reports must advance chronologically")

    _validate_report_membership(body, state)
    vehicles = {vehicle["id"]: vehicle for vehicle in state["vehicles"]}
    for row in body["vehicles"]:
        configured = vehicles[row["id"]]
        _validate_soc_reading(row, configured, at)
        _validate_recognition_readings(row, configured, at)
    _validate_point_readings(body["points"], at)
    return at


def _validate_report_membership(body, state):
    """Require all configured vehicles and points exactly once with only supported fields."""
    for kind, fields, optional in (
        (
            "vehicles",
            {"id", "soc", "observed_at", "reported_at", "timestamp_kind"},
            {"connected", "charging", "home", "source_timestamp_attribute"},
        ),
        (
            "points",
            {"id", "session_id", "connected", "power_w"},
            {"energy_kwh", "energy_observed_at", "power_reported_at", "startup"},
        ),
    ):
        rows = body[kind]
        expected = {row["id"] for row in state[kind]}
        if not isinstance(rows, list) or len(rows) != len(expected):
            raise ValueError("EV report membership mismatch")
        if any(not isinstance(row, dict) or set(row) - optional != fields for row in rows):
            raise ValueError("Invalid EV reading fields")
        if {row["id"] for row in rows} != expected:
            raise ValueError("EV reading identity mismatch")


def _validate_soc_reading(row, configured, at):
    """Keep the meter's actual sample and HA report clocks tied to the configured SoC source."""
    if row["soc"] is None:
        if any(
            row.get(key) is not None
            for key in (
                "observed_at",
                "reported_at",
                "timestamp_kind",
                "source_timestamp_attribute",
            )
        ):
            raise ValueError("Unknown SoC cannot have a claimed measurement timestamp")
        return
    number(row["soc"], 0, FULL_SOC_PERCENT)
    observed = instant(row["observed_at"])
    reported = instant(row["reported_at"])
    configured_attribute = configured.get("soc_timestamp_attribute")
    attribute = row.get("source_timestamp_attribute", configured_attribute)
    latest = at + timedelta(seconds=CLOCK_SKEW_SECONDS)
    if (
        not _valid_soc_source(row["timestamp_kind"], configured_attribute, attribute)
        or observed > latest
        or reported > latest
    ):
        raise ValueError("Vehicle SoC provenance is invalid or its timestamp is in the future")


def _valid_soc_source(kind, configured_attribute, attribute):
    """Match an original sample to its configured attribute or require no attribute for an HA report."""
    if kind == "device_sample":
        return (
            isinstance(attribute, str)
            and 1 <= len(attribute) <= 64
            and attribute.isprintable()
            and configured_attribute in (None, attribute)
        )
    return kind in _TIMESTAMP_KINDS and not configured_attribute and attribute is None


def _validate_recognition_readings(row, configured, at):
    """Accept only Home Assistant's privacy-filtered booleans from configured sources."""
    for field, source in _RECOGNITION_SOURCES.items():
        status = row.get(field)
        if status is not None:
            _validate_recognition_status(status, configured.get(source), at)


def _validate_recognition_status(status, source, at):
    """Validate the Boolean signal separately from its sample and report clocks."""
    if (
        not isinstance(status, dict)
        or set(status) != {"value", "observed_at", "reported_at", "timestamp_kind"}
        or type(status["value"]) is not bool
        or status["timestamp_kind"] not in _TIMESTAMP_KINDS
    ):
        raise ValueError("Invalid vehicle recognition evidence")
    latest = at + timedelta(seconds=CLOCK_SKEW_SECONDS)
    if (
        instant(status["observed_at"]) > latest
        or instant(status["reported_at"]) > latest
        or not source
    ):
        raise ValueError("Invalid vehicle recognition evidence")


def _validate_point_readings(rows, at):
    """Admit explicit connection identity and bounded power with original meter sample time."""
    for row in rows:
        identity(row["session_id"])
        if row["connected"] is not None and type(row["connected"]) is not bool:
            raise ValueError("Connection must be explicitly true, false or unknown")
        if row["power_w"] is not None:
            number(row["power_w"], 0, MAX_EV_POWER_W)
        reported_at = row.get("power_reported_at")
        if reported_at is not None and (
            row["power_w"] is None
            or instant(reported_at) > at + timedelta(seconds=CLOCK_SKEW_SECONDS)
        ):
            raise ValueError("Invalid EV power report time")
        _validate_meter_sample(row, at)
        _validate_startup(row, at)


def _validate_meter_sample(row, at):
    """Require a bounded reading whenever an original meter timestamp is supplied."""
    energy = row.get("energy_kwh")
    if energy is not None:
        number(energy, 0, float("inf"))
    observed_at = row.get("energy_observed_at")
    if observed_at is None:
        return
    if energy is None or instant(observed_at) > at + timedelta(seconds=CLOCK_SKEW_SECONDS):
        raise ValueError("Invalid EV meter provenance")


def _validate_startup(row, at):
    """Admit only time-bounded startup evidence for a connected physical session."""
    startup = row.get("startup")
    if startup is None:
        return
    if not isinstance(startup, dict) or set(startup) != {"vehicle_id", "started_at"}:
        raise ValueError("Invalid EV startup evidence")
    identity(startup["vehicle_id"])
    if row["connected"] is not True or not (
        0 <= (at - instant(startup["started_at"])).total_seconds() < EV_STARTUP_GRACE_SECONDS
    ):
        raise ValueError("EV startup evidence is outside the grace period")
