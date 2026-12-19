"""Translate state-of-charge limits into directional terminal power bands."""

from dataclasses import dataclass
from math import floor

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
    previous_soc, previous_w = -1, maximum_w if charging else 0
    for value in values:
        point = _soc_limit_point(value)
        number(point.soc_percent, 0, FULL_SOC_PERCENT)
        number(point.power_w, 0, maximum_w)
        _validate_soc_threshold(point, previous_soc, charging=charging)
        _validate_soc_tightening(point, previous_w, charging=charging)
        limits.append(SocPowerLimit(float(point.soc_percent), float(point.power_w)))
        previous_soc, previous_w = point.soc_percent, point.power_w
    return tuple(limits)


def _soc_limit_point(value):
    """Accept one structured or typed SoC power limit before numeric validation."""
    point = SocPowerLimit(**value) if isinstance(value, dict) else value
    if not isinstance(point, SocPowerLimit):
        raise TypeError("Invalid battery SoC power limit")
    return point


def _validate_soc_threshold(point, previous_soc, *, charging):
    """Require an increasing threshold inside the direction-specific range."""
    in_range = (
        0 <= point.soc_percent < FULL_SOC_PERCENT
        if charging
        else 0 < point.soc_percent <= FULL_SOC_PERCENT
    )
    if not in_range or point.soc_percent <= previous_soc:
        raise ValueError("Battery SoC thresholds must increase in the permitted direction range")


def _validate_soc_tightening(point, previous_w, *, charging):
    """Require each limit to tighten toward the relevant battery extreme."""
    tightens = point.power_w <= previous_w if charging else point.power_w >= previous_w
    if not tightens:
        raise ValueError("Battery SoC power limits must tighten near the battery extreme")


def power_bands(limits, capacity_kwh, maximum_w, *, charging):
    """Translate SoC thresholds to stored or depleted kWh and executable whole watts."""
    thresholds = (
        [(point.soc_percent, point.power_w) for point in limits]
        if charging
        else [(FULL_SOC_PERCENT - point.soc_percent, point.power_w) for point in reversed(limits)]
    )
    start, cap = 0.0, floor(maximum_w)
    bands = []
    for threshold, tightened in thresholds:
        boundary = threshold * capacity_kwh / FULL_SOC_PERCENT
        if boundary > start:
            bands.append((start, boundary, cap))
        start, cap = boundary, floor(tightened)
    return (*bands, (start, capacity_kwh, cap))


def applicable_power_caps(bands, directional_kwh, tolerance):
    """Allow an interval to end on either adjacent band at the exact threshold."""
    return tuple(
        watts
        for start, end, watts in bands
        if start - tolerance <= directional_kwh <= end + tolerance
    )


def direction_caps(unit, end_kwh, tolerance, *, charging):
    """Select the band at the directional end of the battery interval."""
    energy = end_kwh if charging else unit.battery.capacity_kwh - end_kwh
    return applicable_power_caps(unit.soc_bands(charging=charging), energy, tolerance)


def soc_command_allowed(unit, power_w, end_kwh, tolerance):
    """Check a signed whole-watt command against its configured directional SoC limit."""
    if not power_w:
        return True
    charging = power_w < 0
    limits = unit.charge_soc_limits if charging else unit.discharge_soc_limits
    return not limits or abs(power_w) <= max(
        direction_caps(unit, end_kwh, tolerance, charging=charging), default=0
    )


def discharge_reserve_kwh(unit):
    """Include stored energy below a zero-watt band in the economic reserve."""
    battery = unit.battery
    blocked_percent = max(
        (point.soc_percent for point in unit.discharge_soc_limits if floor(point.power_w) == 0),
        default=0,
    )
    return max(battery.minimum_kwh, blocked_percent * battery.capacity_kwh / FULL_SOC_PERCENT)


def continuation_discharge_w(unit):
    """Bound a uniform terminal estimate by the tightest reachable discharge band.

    The valuation cannot know the closing SoC. Use only a power that is possible
    anywhere above the economic reserve, including at a partly charged endpoint.
    """
    if not unit.discharge_soc_limits:
        return unit.battery.discharge_limit_w
    depletion_limit = unit.battery.capacity_kwh - discharge_reserve_kwh(unit)
    return min(
        (
            watts
            for start, _, watts in unit.soc_bands(charging=False)
            if watts > 0 and start < depletion_limit
        ),
        default=0,
    )
