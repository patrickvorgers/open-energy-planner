"""Interpret bounded original Recorder events without inventing counter samples or scaling measured power."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from itertools import groupby, pairwise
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
from .pauses import PauseDecision, quiet_decision
from .report_coverage import covers_cycle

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
    resumed_at: datetime | None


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


@dataclass
class _RunBoundary:
    """Track one run between quiet periods without attributing unknown samples."""

    quiet_seconds: float = 0.0
    active_seconds: float = 0.0
    started: datetime | None = None
    last_active: datetime | None = None
    pause_pending: bool = False
    resumed_at: datetime | None = None
    pause_splits: list = field(default_factory=list)

    def reset(self):
        """Discard the candidate after an unknown power interval."""
        self.quiet_seconds = self.active_seconds = 0.0
        self.started = self.last_active = self.resumed_at = None
        self.pause_pending = False
        self.pause_splits.clear()

    def is_quiet(self, quiet_minimum):
        """Require observed quiet and no still-open run."""
        return self.quiet_seconds >= quiet_minimum and self.started is None

    def add_activity(self, start, finish, quiet_minimum):
        """Start only after enough observed quiet and otherwise extend an open run."""
        if self.started is None and self.quiet_seconds >= quiet_minimum:
            self.started = start
        if self.started is not None:
            self.active_seconds += (finish - start).total_seconds()
            self.last_active = finish
        self.quiet_seconds = 0.0

    def defer_close(self, decision, resume_at):
        """Remember the ordinary boundary before a confirmed resumption."""
        self.pause_pending = decision is PauseDecision.WAIT
        if not self.pause_pending:
            self.resumed_at = resume_at
            self.pause_splits.append((self.last_active, self.active_seconds, resume_at))

    def ordinary_runs(self, *, closed):
        """Recover original quiet-bracketed parts without crossing a power gap."""
        first, previous_active = self.started, 0.0
        for last, active, resume_at in self.pause_splits:
            yield first, last, active - previous_active
            first, previous_active = resume_at, active
        if closed:
            yield first, self.last_active, self.active_seconds - previous_active

    def closed_parts(self):
        """Keep the original quiet-bracketed parts when a join can no longer be followed."""
        return tuple((run, ()) for run in self.ordinary_runs(closed=False))

    def split_overlong_run(self):
        """Release closed parts as soon as the join exceeds the maximum duration."""
        if not self.pause_splits or self.last_active - self.started <= timedelta(
            hours=MAX_CYCLE_HOURS
        ):
            return ()
        closed = self.closed_parts()
        _, previous_active, self.started = self.pause_splits[-1]
        self.active_seconds -= previous_active
        self.pause_splits.clear()
        return closed

    def add_quiet(self, seconds, quiet_minimum):
        """Return bracketed runs and retain their observed quiet tail for the next run."""
        self.quiet_seconds += seconds
        if self.started is None or self.quiet_seconds < quiet_minimum:
            return ()
        combined = self.started, self.last_active, self.active_seconds
        alternatives = tuple(self.ordinary_runs(closed=True)) if self.pause_splits else ()
        runs = ((combined, alternatives),)
        quiet = self.quiet_seconds
        self.reset()
        self.quiet_seconds = quiet
        return runs


def _bracketed_runs(timeline, pause_history, boundary):
    """Yield candidate runs when a fully observed quiet period closes them."""
    quiet_minimum = QUIET_SAMPLES * SAMPLE_SECONDS
    threshold = timeline.activity_threshold

    def activity(segment):
        power = segment[2]
        return None if power is None else power > threshold

    for active, group in groupby(timeline.segments, key=activity):
        period = tuple(group)
        start, finish = period[0][0], period[-1][1]
        if active is None:
            yield from boundary.closed_parts()
            boundary.reset()
            continue
        if active:
            boundary.add_activity(start, finish, quiet_minimum)
            yield from boundary.split_overlong_run()
            continue
        seconds = (finish - start).total_seconds()
        if boundary.started is not None and seconds >= quiet_minimum:
            decision = quiet_decision(timeline, pause_history, boundary.started, (start, finish))
            if decision is not PauseDecision.CLOSE:
                boundary.defer_close(decision, finish)
                continue
        yield from boundary.add_quiet(seconds, quiet_minimum)


def _evaluate_run(timeline, run, minimum, synthetic):
    """Retain the observed boundary and attach a profile only when energy conserves."""
    first, last, active = run
    if not _usable_run(first, last, active, minimum):
        return None
    profile = (
        _completed_profile(timeline.segments, first, last, synthetic)
        if timeline.conserved(first, last)
        else None
    )
    return _run_document(first, last, profile)


def _conserved_and_followed(run, coverage):
    """Require both meter conservation and live coverage for a joined profile."""
    return (
        run is not None
        and run["profile"] is not None
        and (
            coverage is None
            or covers_cycle(coverage, instant(run["started_at"]), instant(run["completed_at"]))
        )
    )


def _ordinary_profiles(timeline, alternatives, minimum, synthetic):
    """Evaluate each original quiet-bracketed part on its own measurements."""
    return [
        part
        for span in alternatives
        if (part := _evaluate_run(timeline, span, minimum, synthetic)) is not None
    ]


def _evaluated_runs(timeline, boundary_group, detection):
    """Prefer one followed combined cycle, otherwise test original parts independently."""
    combined, alternatives = boundary_group
    minimum, synthetic, coverage = detection
    run = _evaluate_run(timeline, combined, minimum, synthetic)
    whole = [run] if run is not None else []
    if not alternatives or _conserved_and_followed(run, coverage):
        return whole
    ordinary = _ordinary_profiles(timeline, alternatives, minimum, synthetic)
    if run is None or run["profile"] is None:
        return ordinary
    return ordinary if any(_conserved_and_followed(part, coverage) for part in ordinary) else whole


def _detect_completed_cycles(timeline, pause_history, *, synthetic, coverage):
    """Learn only quiet-bracketed profiles with independently conserved energy."""
    quiet_minimum = QUIET_SAMPLES * SAMPLE_SECONDS
    active_minimum = MIN_ACTIVE_SAMPLES * SAMPLE_SECONDS
    boundary = _RunBoundary()
    runs = [
        run
        for group in _bracketed_runs(timeline, pause_history, boundary)
        for run in _evaluated_runs(timeline, group, (active_minimum, synthetic, coverage))
    ]
    return CycleScan(
        [run for run in runs if run["profile"] is not None],
        runs,
        None if boundary.pause_pending else boundary.started,
        boundary.active_seconds,
        boundary.is_quiet(quiet_minimum),
        boundary.resumed_at,
    )


def _fresh_report(body, field, end):
    """Use only the separately reported HA timestamp as proof of fresh state coverage."""
    reported = body.get(field)
    return reported is not None and timedelta(0) <= end - instant(reported) <= timedelta(
        seconds=2 * SAMPLE_SECONDS
    )


def _current_energy_end(body, timeline, window, resumed_at):
    """Require fresh reports and a recent counter anchor covering any resumption."""
    first, end = window
    if not all(
        _fresh_report(body, field, end) for field in ("power_reported_at", "energy_reported_at")
    ):
        return None
    energy_until = timeline.counters[-1][0] if timeline.counters else first
    if resumed_at is not None and energy_until <= resumed_at:
        return None
    return energy_until if end - energy_until <= timedelta(seconds=2 * SAMPLE_SECONDS) else None


def _running_observation(body, scan, timeline, window):
    """Admit current activity only with fresh reports and independent conserved energy."""
    started = scan.started
    active_minimum = MIN_ACTIVE_SAMPLES * SAMPLE_SECONDS
    if started is None or scan.active_seconds < active_minimum:
        return None
    energy_until = _current_energy_end(body, timeline, window, scan.resumed_at)
    if energy_until is None or energy_until < started:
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

    @cached_property
    def activity_threshold(self):
        """Raise the minimum activity threshold above the observed standby floor."""
        finite = (power for _, _, power in self.segments if power is not None)
        return max(MIN_ACTIVITY_W, min(finite, default=0) + 5)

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


def analyze(body, *, pause_history=None, coverage=None):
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
        timeline, pause_history, synthetic=body["synthetic"], coverage=coverage
    )
    running = _running_observation(body, scan, timeline, (first, end))
    return {
        "cycles": scan.cycles,
        "runs": scan.runs,
        "running": running,
        "pause_resumed": scan.resumed_at is not None,
        "quiet": scan.quiet,
        "observed_until": power_end.isoformat(),
        "status": _capture_status(body, scan, running),
        "power_curve": [{"at": at.isoformat(), "power_w": value} for at, value in powers],
        "energy_curve": [{"at": at.isoformat(), "kwh": value} for at, value in counters],
    }
