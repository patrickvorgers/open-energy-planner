"""Recognize repeatable internal pauses from earlier source-bound cycle measurements."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby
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

    completed: datetime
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


def references(records, *, synthetic):
    """Use distinct completed fine cycles from the same meter and evidence provenance."""
    eligible = [
        record
        for record in records
        if record.get("quality") in ("recorder_state", "five_minute_statistics")
        and record.get("training_usable", True)
        and record["synthetic"] == synthetic
    ]
    recent = evidence.distinct_ranges(eligible)[-MAX_RECENT_CYCLES:]
    result = []
    for record in recent:
        profile = evidence.measured(record)
        duration = int(profile.duration_seconds // FINE_PROFILE_SECONDS) * FINE_PROFILE_SECONDS
        result.append(
            PauseReference(instant(record["completed_at"]), profile_bins(profile, duration))
        )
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


def _expected_resume(references, measured, started, threshold):
    """Require two agreeing examples and reject a matching prefix with a different ending."""
    candidates = []
    for reference in references:
        if reference.completed >= started:
            continue
        if _matches(measured, reference.powers[: len(measured)], threshold):
            candidates.append(reference)
    if len(candidates) < MIN_AGREEING_CYCLES:
        return ()
    resume_bins = [reference.resume_bin(len(measured), threshold) for reference in candidates]
    if None in resume_bins or max(resume_bins) - min(resume_bins) > 2:
        return ()
    return tuple(
        (resume_bin, reference.powers[resume_bin])
        for reference, resume_bin in zip(candidates, resume_bins, strict=True)
    )


def extends_quiet(timeline, references, started, quiet_start, quiet_end, threshold):
    """Keep one open run only while repeated evidence supports a pause or its resumption."""
    count = (quiet_start - started) // STEP
    if not references or count < MIN_RECOGNITION_BINS:
        return False
    measured = _observed_prefix(timeline, started, count)
    if not measured:
        return False
    expected = _expected_resume(references, measured, started, threshold)
    if not expected or quiet_end > started + (max(offset for offset, _ in expected) + 2) * STEP:
        return False

    observed_end = timeline.segments[-1][1]
    if quiet_end == observed_end:
        return True
    if quiet_end < started + (min(offset for offset, _ in expected) - 2) * STEP:
        return False
    if quiet_end + STEP > observed_end:
        return timeline.integrate(quiet_end, observed_end) is not None
    resumed = _observed_prefix(timeline, quiet_end, 1)
    if not resumed:
        return False
    matches_resume = all(_matches(resumed, (power,), threshold) for _, power in expected)
    matches_start = any(
        _matches(resumed, reference.powers[:1], threshold)
        for reference in references
        if reference.completed < started
    )
    return matches_resume and not matches_start
