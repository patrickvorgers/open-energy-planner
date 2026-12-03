"""Admit and measure average or frozen appliance cycle profiles from the app."""

from itertools import accumulate, pairwise
from math import isfinite

MAX_CYCLE_HISTORY_HOURS = 12
FINE_PROFILE_SECONDS = 5 * 60
MAX_PROFILE_PHASES = MAX_CYCLE_HISTORY_HOURS * 3600 // FINE_PROFILE_SECONDS
MAX_IRREGULAR_PROFILE_PHASES = 2048
MAX_CYCLE_POWER_W = 20000
PROFILE_INTERVAL_HOURS = 0.25
WATTS_PER_KILOWATT = 1000


def profile_phase_seconds(profile):
    """Admit measured five-minute and legacy estimated quarter-hour phases only."""
    seconds = profile.get("phase_seconds", int(PROFILE_INTERVAL_HOURS * 3600))
    if type(seconds) is not int or seconds not in (
        FINE_PROFILE_SECONDS,
        int(PROFILE_INTERVAL_HOURS * 3600),
    ):
        raise ValueError("Invalid cycle phase duration")
    return seconds


def profile_phase_limit(profile):
    """Keep explicit irregular and legacy uniform phase counts within their separate wire contracts."""
    return (
        MAX_IRREGULAR_PROFILE_PHASES
        if profile.get("phase_durations_seconds") is not None
        else MAX_PROFILE_PHASES
    )


def _valid_elapsed_phase(value):
    """Accept only finite numeric durations at the wire's precision."""
    return type(value) in (int, float) and isfinite(value) and value >= 1e-6


def _irregular_profile_duration(profile):
    """Validate explicit elapsed phases and return the rounded total duration."""
    durations = profile["phase_durations_seconds"]
    if not isinstance(durations, (list, tuple)):
        raise ValueError("Invalid measured cycle duration")  # noqa: TRY004 - Preserve the existing ValueError contract.
    if (
        len(durations) != len(profile["power_w"])
        or not 1 <= len(durations) <= MAX_IRREGULAR_PROFILE_PHASES
    ):
        raise ValueError("Invalid measured cycle duration")
    if profile.get("measured_duration_seconds") is not None or not all(
        _valid_elapsed_phase(value) for value in durations
    ):
        raise ValueError("Invalid measured cycle duration")
    duration = round(sum(durations), 6)
    if not 900 <= duration <= MAX_CYCLE_HISTORY_HOURS * 3600:
        raise ValueError("Invalid measured cycle duration")
    return duration


def profile_duration(profile):
    """Validate the nominal phase and either explicit elapsed phases or a partial ending."""
    phase_seconds = profile_phase_seconds(profile)
    if profile.get("phase_durations_seconds") is not None:
        return _irregular_profile_duration(profile)
    full = len(profile["power_w"]) * phase_seconds
    if full > MAX_CYCLE_HISTORY_HOURS * 3600:
        raise ValueError("Invalid measured cycle duration")
    measured = profile.get("measured_duration_seconds")
    if measured is None:
        return full
    if (
        type(measured) not in (int, float)
        or not isfinite(measured)
        or not full - phase_seconds < measured <= full
    ):
        raise ValueError("Invalid measured cycle duration")
    return measured


def profile_energy(profile):
    """Integrate admitted phase durations for the read-only cycle-energy sensor."""
    duration = profile_duration(profile)
    if profile.get("phase_durations_seconds") is not None:
        return (
            sum(
                power * (right - left)
                for power, (left, right) in zip(
                    profile["power_w"],
                    pairwise(
                        (
                            0,
                            *(
                                round(value, 6)
                                for value in accumulate(profile["phase_durations_seconds"])
                            ),
                        )
                    ),
                )
            )
            / 3600
            / WATTS_PER_KILOWATT
        )
    phase_seconds = profile_phase_seconds(profile)
    return (
        sum(
            power * min(phase_seconds, duration - index * phase_seconds)
            for index, power in enumerate(profile["power_w"])
        )
        / 3600
        / WATTS_PER_KILOWATT
    )


def validate_cycle_profile(profile, reason):
    """Require a bounded optional cycle profile and validate its duration."""
    if profile is None:
        return
    powers = profile.get("power_w") if isinstance(profile, dict) else None
    if not isinstance(powers, list) or not 1 <= len(powers) <= profile_phase_limit(profile):
        raise ValueError(reason)
    if any(
        type(power) not in (int, float)
        or not isfinite(power)
        or not 0 <= power <= MAX_CYCLE_POWER_W
        for power in powers
    ):
        raise ValueError(reason)
    profile_duration(profile)
