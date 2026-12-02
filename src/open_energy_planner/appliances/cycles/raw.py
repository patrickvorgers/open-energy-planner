"""Interpret bounded original Recorder events without inventing counter samples or scaling measured power."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from math import isfinite

from .learning import MIN_ACTIVE_SAMPLES, MIN_ACTIVITY_W, QUIET_SAMPLES, SAMPLE_SECONDS
from .model import (
    ENERGY_TOLERANCE_KWH,
    MAX_CYCLE_HOURS,
    MAX_CYCLE_POWER_W,
    MAX_ENERGY_COUNTER_KWH,
    CycleProfile,
    instant,
)

MAX_RAW_STATES = 2049
MAX_RAW_BODY_BYTES = 512 * 1024
MAX_RAW_WINDOW_SECONDS = (MAX_CYCLE_HOURS + 2) * 3600


def _state_value(row, factors, *, energy):
    """Normalize one finite original state or preserve a gap for invalid measurements."""
    if not isinstance(row["state"], str) or len(row["state"]) > 64:
        raise ValueError("Invalid original appliance state")
    try:
        value = float(row["state"]) * factors[row["unit"]]
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    minimum, maximum = (
        (-MAX_ENERGY_COUNTER_KWH, MAX_ENERGY_COUNTER_KWH) if energy else (0, MAX_CYCLE_POWER_W)
    )
    return value if isfinite(value) and minimum <= value <= maximum else None


def _original_state(row, previous, end):
    """Admit only well-shaped original states with chronologically ordered timestamps."""
    if not isinstance(row, dict) or set(row) != {"at", "state", "unit"}:
        raise ValueError("Invalid original appliance state")
    at = instant(row["at"])
    if at > end or (previous is not None and at <= previous):
        raise ValueError("Raw appliance states must retain ordered original timestamps")
    return at


def states(rows, end, *, energy=False):
    """Validate original ordered events and convert their individual recorded units once.

    Unknown/unavailable and numeric faults remain explicit breaks in coverage.
    A state continues until its next event under HA's state semantics. Absence
    of a changed state is not itself a measurement-frequency claim.
    """
    if not isinstance(rows, list) or len(rows) > MAX_RAW_STATES:
        raise ValueError("Raw appliance history exceeds bounded state count")
    result = []
    factors = {"Wh": 0.001, "kWh": 1, "MWh": 1000} if energy else {"W": 1, "kW": 1000}
    previous = None
    for row in rows:
        at = _original_state(row, previous, end)
        result.append((at, _state_value(row, factors, energy=energy)))
        previous = at
    return result


def _completed_profile(segments, started, last_active, synthetic):
    """Use original overlapping phase edges only after evidence confirms conservation."""
    parts = [
        (max(started, left), min(last_active, right), value)
        for left, right, value in segments
        if left < last_active and right > started
    ]
    return CycleProfile(
        tuple(value for _, _, value in parts),
        evidence="synthetic" if synthetic else "measured",
        phase_durations_seconds=tuple((right - left).total_seconds() for left, right, _ in parts),
    )


@dataclass(frozen=True)
class CycleScan:
    """Keep accepted cycles separately from candidate boundaries and current activity."""

    cycles: list
    runs: list
    started: datetime | None
    active_seconds: float
    quiet: bool


def _usable_run(started, last_active, active, minimum):
    """Require independently adequate activity and a physically bounded duration."""
    return active >= minimum and timedelta(seconds=minimum) <= last_active - started <= timedelta(
        hours=MAX_CYCLE_HOURS
    )


def _run_document(started, last_active, profile):
    """Represent a bracketed measured run with its optional conserved profile."""
    return {
        "started_at": started.isoformat(),
        "completed_at": last_active.isoformat(),
        "profile": profile,
    }


def _detect_completed_cycles(segments, conserved, *, synthetic):
    """Detect quiet-bracketed runs and learn only profiles with conserved energy."""
    quiet_seconds = QUIET_SAMPLES * SAMPLE_SECONDS
    active_minimum = MIN_ACTIVE_SAMPLES * SAMPLE_SECONDS
    quiet, active, started, last_active = 0.0, 0.0, None, None
    cycles, runs = [], []
    finite = [value for _, _, value in segments if value is not None]
    threshold = max(MIN_ACTIVITY_W, min(finite, default=0) + 5)
    for start, finish, power in segments:
        seconds = (finish - start).total_seconds()
        if power is None:
            quiet, active, started, last_active = 0.0, 0.0, None, None
            continue
        if power > threshold:
            if started is None and quiet >= quiet_seconds:
                started, active = start, 0.0
            if started is not None:
                active += seconds
                last_active = finish
            quiet = 0.0
            continue
        quiet += seconds
        if started is None or quiet < quiet_seconds:
            continue
        if _usable_run(started, last_active, active, active_minimum):
            profile = None
            if conserved(started, last_active):
                profile = _completed_profile(segments, started, last_active, synthetic)
                cycles.append(_run_document(started, last_active, profile))
            runs.append(_run_document(started, last_active, profile))
        started, active, last_active = None, 0.0, None
    return CycleScan(cycles, runs, started, active, quiet >= quiet_seconds and started is None)


def _fresh_report(body, field, end):
    """Use only the separately reported HA timestamp as proof of fresh state coverage."""
    reported = body.get(field)
    return reported is not None and timedelta(0) <= end - instant(reported) <= timedelta(
        seconds=2 * SAMPLE_SECONDS
    )


def _running_observation(body, scan, timeline, window):
    """Admit current activity only with fresh reports and independent conserved energy."""
    first, end = window
    started = scan.started
    active_minimum = MIN_ACTIVE_SAMPLES * SAMPLE_SECONDS
    if started is None or scan.active_seconds < active_minimum:
        return None
    if not all(
        _fresh_report(body, field, end) for field in ("power_reported_at", "energy_reported_at")
    ):
        return None
    energy_until = timeline.counters[-1][0] if timeline.counters else first
    if energy_until < started or end - energy_until > timedelta(seconds=2 * SAMPLE_SECONDS):
        return None
    measured = timeline.integrate(started, energy_until)
    if measured is None or not timeline.conserved(started, energy_until):
        return None
    return {
        "started_at": started.isoformat(),
        "observed_until": energy_until.isoformat(),
        "energy_kwh": measured,
        "status": "observed",
    }


@dataclass(frozen=True)
class RecorderTimeline:
    """Carry the two independent series used to prove energy conservation."""

    segments: list
    counters: list

    def integrate(self, left, right):
        """Integrate only a completely covered span, preserving original phase edges."""
        occupied, energy = 0.0, 0.0
        for start, finish, power in self.segments:
            seconds = max(0, (min(right, finish) - max(left, start)).total_seconds())
            if seconds and power is None:
                return None
            occupied += seconds
            energy += (power or 0) * seconds / 3600000
        return energy if abs(occupied - (right - left).total_seconds()) <= 1e-6 else None

    def conserved(self, start, finish):
        """Compare original bracketing counters with independent power integration."""
        times = [at for at, _ in self.counters]
        left, right = bisect_right(times, start) - 1, bisect_left(times, finish)
        if left < 0 or right >= len(self.counters):
            return False
        anchors = self.counters[left : right + 1]
        if any(value is None for _, value in anchors) or any(
            later_counter[1] < earlier_counter[1]
            for earlier_counter, later_counter in pairwise(anchors)
        ):
            return False
        measured = anchors[-1][1] - anchors[0][1]
        integrated = self.integrate(anchors[0][0], anchors[-1][0])
        return integrated is not None and abs(integrated - measured) <= ENERGY_TOLERANCE_KWH


def _capture_window(body):
    """Require valid coverage bounds and explicit identities for raw evidence."""
    first, end = instant(body["start"]), instant(body["end"])
    if not 0 < (end - first).total_seconds() <= MAX_RAW_WINDOW_SECONDS:
        raise ValueError("Invalid bounded raw appliance history window")
    if type(body["limited"]) is not bool or type(body["synthetic"]) is not bool:
        raise ValueError("Invalid raw appliance history provenance")
    return first, end


def _power_segments(powers, first, power_end):
    """Clip zero-order holds to observed times and the selected capture window."""
    return [
        (max(at, first), min(until, power_end), value)
        for (at, value), until in zip(powers, [at for at, _ in powers[1:]] + [power_end])
        if max(at, first) < min(until, power_end)
    ]


def _capture_status(body, scan, running):
    """Rank live measurement before completed, unverified and limited evidence."""
    if running:
        return "running"
    if scan.cycles:
        return "complete"
    if scan.runs:
        return "unverified"
    return "limited" if body["limited"] else "no_complete_cycle"


def analyze(body):
    """Keep actual curves visible and train only fully bracketed, independently conserved runs.

    Power uses zero-order hold between actual Recorder state events. Extension
    to the capture boundary additionally requires a separately reported fresh
    current HA state. Counter values are never interpolated. Actual bracketing
    counter anchors must conserve the independently integrated power over their
    complete covered span, including measured quiet flanks. Unknowns and resets
    reject training while preserving original visible state points.
    """
    first, end = _capture_window(body)
    powers = states(body["power_states"], end)
    counters = states(body["energy_states"], end, energy=True)
    power_end = powers[-1][0] if powers else first
    if _fresh_report(body, "power_reported_at", end):
        power_end = end
    timeline = RecorderTimeline(_power_segments(powers, first, power_end), counters)
    scan = _detect_completed_cycles(
        timeline.segments, timeline.conserved, synthetic=body["synthetic"]
    )
    running = _running_observation(body, scan, timeline, (first, end))
    return {
        "cycles": scan.cycles,
        "runs": scan.runs,
        "running": running,
        "quiet": scan.quiet,
        "observed_until": power_end.isoformat(),
        "status": _capture_status(body, scan, running),
        "power_curve": [{"at": at.isoformat(), "power_w": value} for at, value in powers],
        "energy_curve": [{"at": at.isoformat(), "kwh": value} for at, value in counters],
    }
