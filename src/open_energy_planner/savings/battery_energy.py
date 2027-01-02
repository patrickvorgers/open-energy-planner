"""Validate and sum the two measured battery flows independently of stored charge."""

from datetime import datetime
from math import fsum

MISSING_ENERGY = "Battery energy history is unavailable for this period."
UNCONFIGURED_METERS = "The battery charge or discharge meters were not configured for this period."
CHANGED_METERS = "Historical battery energy meters are unavailable or changed in this period."
NO_METERS = "No home batteries were configured for this period."
MAX_METER_KWH = 1_000_000


def _valid_energy(value):
    """Keep boolean, nonfinite and unphysical meter deltas out of the archive."""
    return type(value) in (int, float) and 0 <= value <= MAX_METER_KWH


def _validate_meter_receipt(observations, channels):
    """Match the exact requested counters before using any numeric value."""
    if not isinstance(observations, dict) or set(observations) != set(channels):
        raise ValueError("Invalid battery energy response")
    if any(value is not None and not _valid_energy(value) for value in observations.values()):
        raise ValueError("Invalid battery energy response")


def _meter_issue(meters, channels, *, changed):
    """Require full, nonoverlapping meter bindings for the historical configuration."""
    if meters is None:
        return CHANGED_METERS if changed else MISSING_ENERGY
    if not meters:
        return NO_METERS
    if len(set(channels)) != len(meters) * 2:
        return UNCONFIGURED_METERS
    return None


def energy_result(details, observations, boundaries):
    """Require one valid charge and discharge delta for each distinct home battery meter."""
    meters = details["energy_meters"]
    channels = [entity for pair in (meters or {}).values() for entity in pair if entity]
    _validate_meter_receipt(observations, channels)
    if issue := _meter_issue(meters, channels, changed=details.get("meters_changed", False)):
        return {"issue": issue}
    missing = sorted(entity for entity, value in observations.items() if value is None)
    if missing:
        return {"missing": missing}
    incoming = fsum(observations[charge] for charge, _discharge in meters.values())
    outgoing = fsum(observations[discharge] for _charge, discharge in meters.values())
    estimated = any(datetime.fromisoformat(edge).timestamp() % 3600 for edge in boundaries.values())
    return {"in_kwh": incoming, "out_kwh": outgoing, "estimated": estimated}


def _archived_energy(result):
    """Validate the optional stored answer before it can affect the explanation."""
    if result.get("issue") in (MISSING_ENERGY, CHANGED_METERS, NO_METERS, UNCONFIGURED_METERS):
        return {"issue": result["issue"]}
    if "missing" in result:
        sensors = result["missing"]
        if (
            isinstance(sensors, list)
            and sensors
            and all(isinstance(sensor, str) for sensor in sensors)
        ):
            return {"missing": sensors}
    elif _valid_energy(result.get("in_kwh")) and _valid_energy(result.get("out_kwh")):
        return result
    return {"issue": MISSING_ENERGY}


def bin_energy(days):
    """Combine whole measured days and retain affected meter names for incomplete bins."""
    results = [_archived_energy(day.get("energy", {})) for day in days]
    for result in results:
        if issue := result.get("issue"):
            return {"issue": issue}
    missing = {sensor for result in results for sensor in result.get("missing", ())}
    if missing:
        return {"missing": sorted(missing)}
    incoming = fsum(result["in_kwh"] for result in results)
    outgoing = fsum(result["out_kwh"] for result in results)
    return {
        "in_kwh": incoming,
        "out_kwh": outgoing,
        "kwh": incoming - outgoing,
        "estimated": any(result.get("estimated") is True for result in results),
    }
