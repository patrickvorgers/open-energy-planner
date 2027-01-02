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


def energy_result(meters, observations, boundaries):
    """Require one valid charge and discharge delta for each distinct home battery meter."""
    channels = [entity for pair in (meters or {}).values() for entity in pair if entity]
    if not isinstance(observations, dict) or set(observations) != set(channels):
        raise ValueError("Invalid battery energy response")
    if meters is None:
        return {"issue": CHANGED_METERS}
    if not meters:
        return {"issue": NO_METERS}
    if len(set(channels)) != len(meters) * 2:
        return {"issue": UNCONFIGURED_METERS}
    if any(value is not None and not _valid_energy(value) for value in observations.values()):
        raise ValueError("Invalid battery energy response")
    missing = sorted(entity for entity, value in observations.items() if value is None)
    if missing:
        return {"missing": missing}
    incoming = fsum(observations[charge] for charge, _discharge in meters.values())
    outgoing = fsum(observations[discharge] for _charge, discharge in meters.values())
    estimated = any(datetime.fromisoformat(edge).timestamp() % 3600 for edge in boundaries.values())
    return {"in_kwh": incoming, "out_kwh": outgoing, "estimated": estimated}


def bin_energy(days):
    """Combine whole measured days and retain affected meter names for incomplete bins."""
    incoming, outgoing, missing = [], [], set()
    estimated = False
    for day in days:
        result = day["energy"]
        if result.get("issue") in (CHANGED_METERS, NO_METERS, UNCONFIGURED_METERS):
            return {"issue": result["issue"]}
        if "missing" in result:
            sensors = result["missing"]
            if (
                not isinstance(sensors, list)
                or not sensors
                or not all(isinstance(sensor, str) for sensor in sensors)
            ):
                return {"issue": MISSING_ENERGY}
            missing.update(sensors)
            continue
        if not (_valid_energy(result["in_kwh"]) and _valid_energy(result["out_kwh"])):
            return {"issue": MISSING_ENERGY}
        incoming.append(result["in_kwh"])
        outgoing.append(result["out_kwh"])
        estimated = estimated or result.get("estimated") is True
    if missing:
        return {"missing": sorted(missing)}
    charge, discharge = fsum(incoming), fsum(outgoing)
    return {
        "in_kwh": charge,
        "out_kwh": discharge,
        "kwh": charge - discharge,
        "estimated": estimated,
    }
