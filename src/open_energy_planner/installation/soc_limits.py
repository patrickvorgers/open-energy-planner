"""Translate state-of-charge limits into directional terminal power bands."""

from dataclasses import dataclass

from open_energy_planner.core.units import FULL_SOC_PERCENT
from open_energy_planner.solar.calculation.model import number

MAX_SOC_LIMITS = 12


@dataclass(frozen=True)
class SocPowerLimit:
    """One SoC threshold in percent and a terminal power limit in watts."""

    soc_percent: float
    power_w: float


def normalize_soc_limits(values, maximum_w, *, charging):
    """Require successive thresholds to tighten power toward the relevant battery extreme."""
    if not isinstance(values, (tuple, list)) or len(values) > MAX_SOC_LIMITS:
        raise ValueError("Invalid battery SoC power limits")
    limits = []
    previous_soc, previous_w = 0, maximum_w if charging else 0
    for value in values:
        point = SocPowerLimit(**value) if isinstance(value, dict) else value
        if not isinstance(point, SocPowerLimit):
            raise TypeError("Invalid battery SoC power limit")
        number(point.soc_percent, 0, FULL_SOC_PERCENT)
        number(point.power_w, 0, maximum_w)
        if not previous_soc < point.soc_percent < FULL_SOC_PERCENT:
            raise ValueError("Battery SoC thresholds must increase between zero and full")
        if charging and point.power_w > previous_w or not charging and point.power_w < previous_w:
            raise ValueError("Battery SoC power limits must tighten near the battery extreme")
        limits.append(SocPowerLimit(float(point.soc_percent), float(point.power_w)))
        previous_soc, previous_w = point.soc_percent, point.power_w
    return tuple(limits)


def power_bands(limits, capacity_kwh, maximum_w, *, charging):
    """Express tightening bands in stored energy for charge, and depleted energy for discharge."""
    thresholds = (
        [(point.soc_percent, point.power_w) for point in limits]
        if charging
        else [(FULL_SOC_PERCENT - point.soc_percent, point.power_w) for point in reversed(limits)]
    )
    start, cap = 0.0, maximum_w
    bands = []
    for threshold, tightened in thresholds:
        boundary = threshold * capacity_kwh / FULL_SOC_PERCENT
        bands.append((start, boundary, cap))
        start, cap = boundary, tightened
    return (*bands, (start, capacity_kwh, cap))


def applicable_power_caps(bands, directional_kwh, tolerance):
    """Allow an interval to end on either adjacent band at the exact threshold."""
    return tuple(
        watts
        for start, end, watts in bands
        if start - tolerance <= directional_kwh <= end + tolerance
    )
