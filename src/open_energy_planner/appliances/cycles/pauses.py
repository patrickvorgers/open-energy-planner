"""Recognize repeatable internal pauses from earlier source-bound cycle measurements."""

from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, auto
from functools import cached_property
from itertools import groupby
from operator import itemgetter
from statistics import mean

from . import evidence
from .learning import MAX_RECENT_CYCLES, QUIET_SAMPLES
from .model import FINE_PROFILE_SECONDS, instant
from .programs import MAX_RELATIVE_ERROR, MIN_RECOGNITION_BINS, bin_power, profile_bins

STEP = timedelta(seconds=FINE_PROFILE_SECONDS)
MIN_REFERENCE_PAUSE_BINS = QUIET_SAMPLES - 1
MAX_REFERENCE_PAUSE_BINS = 10
MIN_AGREEING_CYCLES = 2


@dataclass(frozen=True)
class PauseReference:
    """One independently learned curve on the existing five-minute recognition grid."""

    powers: tuple[float, ...]

    def resume_bin(self, quiet_bin, threshold):
        """Find a bounded internal quiet spell near the measured quiet onset."""
        offset = 0
        for quiet, group in groupby(self.powers, key=lambda power: power <= threshold):
            length = sum(1 for _ in group)
            resume = offset + length
            if (
                quiet
                and abs(offset - quiet_bin) <= 1
                and MIN_REFERENCE_PAUSE_BINS <= length <= MAX_REFERENCE_PAUSE_BINS
                and resume < len(self.powers)
            ):
                return resume
            offset = resume
        return None


@dataclass(frozen=True)
class PauseHistory:
    """Select bounded source-bound references as of the candidate cycle start."""

    records: tuple
    synthetic: bool
    _recent_starts: dict = field(default_factory=dict, init=False, compare=False)

    @cached_property
    def _chronology(self):
        """Normalize and sort reference timestamps once per archive snapshot."""
        return sorted(
            (
                (instant(record["completed_at"]), record)
                for record in self.records
                if record.get("quality") in ("recorder_state", "five_minute_statistics")
                and record.get("training_usable", True)
                and record["synthetic"] == self.synthetic
            ),
            key=itemgetter(0),
        )

    def before(self, started):
        """Reuse recent queries while the same archived evidence remains current."""
        if started not in self._recent_starts:
            if len(self._recent_starts) == 2 * MAX_RECENT_CYCLES:
                self._recent_starts.pop(next(iter(self._recent_starts)))
            self._recent_starts[started] = self._select_before(started)
        return self._recent_starts[started]

    def _select_before(self, started):
        """Apply the time boundary before reconciling and limiting earlier fine evidence."""
        stop = bisect_left(self._chronology, started, key=itemgetter(0))
        eligible = (record for _, record in self._chronology[:stop])
        recent = evidence.distinct_ranges(eligible)[-MAX_RECENT_CYCLES:]
        result = []
        for record in recent:
            profile = evidence.measured(record)
            duration = int(profile.duration_seconds // FINE_PROFILE_SECONDS) * FINE_PROFILE_SECONDS
            result.append(PauseReference(profile_bins(profile, duration)))
        return tuple(result)


def _matches(measured, expected, threshold):
    """Apply the existing relative power error limit to a fully covered prefix."""
    return len(measured) == len(expected) and mean(
        abs(actual - reference) for actual, reference in zip(measured, expected)
    ) <= MAX_RELATIVE_ERROR * max(mean(measured), mean(expected), threshold)


def _observed_prefix(timeline, started, count):
    """Read only complete original power intervals before the suspected pause."""
    until = started + count * STEP
    phases = [
        ((max(first, started) - started).total_seconds(), power)
        for first, last, power in timeline.segments
        if first < until and last > started
    ]
    if not phases or timeline.segments[-1][1] < until:
        return ()
    offsets, powers = zip(*phases, strict=True)
    measured = bin_power(offsets, powers, count * FINE_PROFILE_SECONDS)
    return measured if len(measured) == count else ()


def _sustained_activity(timeline, start, threshold):
    """Require each original interval in the confirmation window to remain active."""
    end = start + STEP
    return all(
        power is not None and power > threshold
        for first, last, power in timeline.segments
        if first < end and start < last
    )


class PauseDecision(Enum):
    """Distinguish a provisional boundary from confirmed running evidence."""

    CLOSE = auto()
    WAIT = auto()
    CONTINUE = auto()


@dataclass(frozen=True)
class PauseExpectation:
    """Hold the observed range and distinguish the continuation from a fresh start."""

    earliest: datetime
    deadline: datetime
    resumed_powers: tuple[float, ...]
    starting_powers: tuple[float, ...]

    def decision(self, timeline, quiet_end, threshold):
        """Wait for actual resumed power before returning a confirmed continuation."""
        if quiet_end > self.deadline:
            return PauseDecision.CLOSE
        observed_end = timeline.segments[-1][1]
        if quiet_end == observed_end:
            return PauseDecision.WAIT
        if quiet_end < self.earliest:
            return PauseDecision.CLOSE
        if quiet_end + STEP > observed_end:
            covered = timeline.integrate(quiet_end, observed_end) is not None
            return PauseDecision.WAIT if covered else PauseDecision.CLOSE
        if self.confirms_resumption(timeline, quiet_end, threshold):
            return PauseDecision.CONTINUE
        return PauseDecision.CLOSE

    def confirms_resumption(self, timeline, quiet_end, threshold):
        """Match measured power only after a fully observed active window."""
        if not _sustained_activity(timeline, quiet_end, threshold):
            return False
        resumed = _observed_prefix(timeline, quiet_end, 1)
        return bool(resumed) and self.matches_power(resumed, threshold)

    def matches_power(self, resumed, threshold):
        """Recognize the expected continuation only if a fresh start fits worse."""
        matches_resume = all(
            _matches(resumed, (power,), threshold) for power in self.resumed_powers
        )
        matches_start = any(
            _matches(resumed, (power,), threshold) for power in self.starting_powers
        )
        return matches_resume and not matches_start


def _expected_resume(references, measured, started, threshold):
    """Require two agreeing examples and reject a matching prefix with a different ending."""
    candidates = [
        reference
        for reference in references
        if _matches(measured, reference.powers[: len(measured)], threshold)
    ]
    if len(candidates) < MIN_AGREEING_CYCLES:
        return None
    resume_bins = [reference.resume_bin(len(measured), threshold) for reference in candidates]
    if None in resume_bins or max(resume_bins) - min(resume_bins) > 2:
        return None
    return PauseExpectation(
        earliest=started + (min(resume_bins) - 2) * STEP,
        deadline=started + (max(resume_bins) + 2) * STEP,
        resumed_powers=tuple(
            reference.powers[resume_bin]
            for reference, resume_bin in zip(candidates, resume_bins, strict=True)
        ),
        starting_powers=tuple(reference.powers[0] for reference in references if reference.powers),
    )


def quiet_decision(timeline, history, started, quiet):
    """Distinguish a possible pause from a verified resumption or ordinary quiet."""
    quiet_start, quiet_end = quiet
    count = (quiet_start - started) // STEP
    if history is None or count < MIN_RECOGNITION_BINS:
        return PauseDecision.CLOSE
    earlier = history.before(started)
    if len(earlier) < MIN_AGREEING_CYCLES:
        return PauseDecision.CLOSE
    measured = _observed_prefix(timeline, started, count)
    threshold = timeline.activity_threshold
    expected = _expected_resume(earlier, measured, started, threshold) if measured else None
    return expected.decision(timeline, quiet_end, threshold) if expected else PauseDecision.CLOSE
