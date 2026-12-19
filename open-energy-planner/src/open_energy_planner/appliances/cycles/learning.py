"""Recognize bounded complete cycles from paired fine or hourly AC measurements.

This is conservative statistical segmentation, not a claim to know appliance
programs or readiness. Quiet periods bracket cycles. Gaps and counter resets
break evidence, while shorter zero-power pauses remain inside a cycle.
"""

from dataclasses import dataclass
from datetime import timedelta
from itertools import pairwise
from math import ceil, isfinite

from open_energy_planner.appliances.cycles.model import (
    FINE_PROFILE_SECONDS,
    MAX_CYCLE_HOURS,
    MAX_CYCLE_POWER_W,
    MAX_ENERGY_COUNTER_KWH,
    PROFILE_STEP_SECONDS,
    CycleProfile,
    instant,
)
from open_energy_planner.core.units import (
    MINUTES_PER_HOUR,
    SECONDS_PER_DAY,
    SECONDS_PER_MINUTE,
    WATTS_PER_KW,
)

SAMPLE_SECONDS = FINE_PROFILE_SECONDS
QUIET_SAMPLES = 6
MIN_ACTIVE_SAMPLES = 3
MIN_COMPLETE_CYCLES = 1
MIN_ACTIVITY_W = 10.0
STANDBY_MARGIN_W = 5.0
STANDBY_QUANTILE = 0.1
MAX_RECENT_CYCLES = 12
MAX_HISTORY_DAYS = 7
MAX_HISTORY_SAMPLES = (MAX_HISTORY_DAYS + 1) * SECONDS_PER_DAY // SAMPLE_SECONDS
RECENCY_HALF_LIFE_DAYS = 90
HOURLY_SAMPLE_SECONDS = 3600
PROFILE_MINUTES = PROFILE_STEP_SECONDS / SECONDS_PER_MINUTE


def retained_weight(weight, previous_end, completed_at):
    """Decay accumulated cycle weight by elapsed calendar time, not by how often the appliance runs."""
    elapsed = (completed_at - previous_end).total_seconds()
    if elapsed < 0:
        raise ValueError("Cycle weighting requires chronological evidence")
    return weight * 2 ** (-elapsed / (RECENCY_HALF_LIFE_DAYS * SECONDS_PER_DAY))


def history_quantities(row):
    """Treat numeric sensor faults as unknown W/kWh without hiding malformed transport types."""
    quantities = []
    for field, minimum, maximum in (
        ("power_w", 0, MAX_CYCLE_POWER_W),
        ("kwh", -MAX_ENERGY_COUNTER_KWH, MAX_ENERGY_COUNTER_KWH),
    ):
        value = row[field]
        if value is not None and type(value) not in (int, float):
            raise ValueError("Invalid appliance history quantity type")
        quantities.append(
            value if value is not None and minimum <= value <= maximum and isfinite(value) else None
        )
    return tuple(quantities)


def history_evidence(rows, detected, *, sample_seconds=SAMPLE_SECONDS, start=None, end=None):
    """Summarize already validated received data, without claiming unqueried HA coverage.

    A usable interval has paired, finite, within-bound power/energy and an adjacent nondecreasing
    energy predecessor. The first row supplies a baseline, not a usable delta.

    Args:
        rows: Validated interval starts with mean W and cumulative end kWh.
        detected: Caller-supplied cycle count, returned unchanged. Fine history
            reports all detected candidates, including skipped or rejected runs.
            Hourly batches report only newly accepted cycles.
        sample_seconds: Row resolution in seconds, matching the supplied rows.
        start: Inclusive core start, defaulting to the first received row.
        end: Exclusive core end, defaulting to one interval after the last row.

    Returns:
        Coverage within the received span, or the explicit requested core when
        bounds are supplied. Missing core timestamps count against coverage.
        Rows outside that core can supply baselines but never usable intervals.
        Empty unbounded input has unknown dates and zero intervals.
    """
    if not rows and start is None:
        return {
            "start": None,
            "end": None,
            "expected_intervals": 0,
            "usable_intervals": 0,
            "detected_cycles": detected,
        }
    first = start if start is not None else instant(rows[0]["at"])
    step = timedelta(seconds=sample_seconds)
    until = end if end is not None else instant(rows[-1]["at"]) + step
    checked = [(instant(row["at"]), *history_quantities(row)) for row in rows]
    usable = sum(
        first <= current[0] < until and _continuous_sample(previous, current, step)
        for previous, current in pairwise(checked)
    )
    return {
        "start": first.isoformat(),
        "end": until.isoformat(),
        "expected_intervals": int((until - first).total_seconds() / sample_seconds),
        "usable_intervals": usable,
        "detected_cycles": detected,
    }


def _finite_manual_quantities(duration_minutes, energy_kwh):
    """Treat booleans and nonfinite numbers as invalid user-supplied quantities."""
    values = (duration_minutes, energy_kwh)
    return all(type(value) in (int, float) for value in values) and all(map(isfinite, values))


def manual_profile(duration_minutes, energy_kwh):
    """Distribute manual kWh uniformly, retaining energy in a partial final quarter.

    Planning conservatively rounds duration up to a quarter. This estimate does
    not claim to capture heater peaks. Original duration and energy stay saved.
    """
    if (
        not _finite_manual_quantities(duration_minutes, energy_kwh)
        or not PROFILE_MINUTES <= duration_minutes <= MAX_CYCLE_HOURS * MINUTES_PER_HOUR
        or energy_kwh <= 0
    ):
        raise ValueError("Enter a duration of 15 to 720 minutes and positive energy in kWh")
    power = energy_kwh * WATTS_PER_KW * MINUTES_PER_HOUR / duration_minutes
    if power > MAX_CYCLE_POWER_W:
        raise ValueError("Manual average power exceeds 20000 W")
    powers = tuple(
        power * min(PROFILE_MINUTES, duration_minutes - index * PROFILE_MINUTES) / PROFILE_MINUTES
        for index in range(ceil(duration_minutes / PROFILE_MINUTES))
    )
    return CycleProfile(powers, evidence="manual")


def statistics_profile(rows, started, completed, points, *, synthetic=False):
    """Distribute the cycle counter total using observed interval means, never counter-step spikes.

    This is a provisional statistical estimate. Normalization conserves the
    counter total without claiming the resulting phases are original readings.
    """
    powers = tuple(row["power_w"] for row in rows if started <= instant(row["at"]) < completed)
    if len(powers) * SAMPLE_SECONDS != (completed - started).total_seconds():
        raise ValueError("Statistics do not cover the complete cycle")
    energy = points[-1]["kwh"] - points[0]["kwh"]
    integrated = sum(powers) * SAMPLE_SECONDS / 3600000
    if energy <= 0 or integrated <= 0:
        raise ValueError("Cycle energy must be positive")
    return CycleProfile(
        tuple(power * energy / integrated for power in powers),
        evidence="synthetic" if synthetic else "measured",
        phase_seconds=SAMPLE_SECONDS,
    )


def _checked_sample_start(row, now, step_seconds):
    """Require a complete sample on the declared measurement grid."""
    if not isinstance(row, dict) or set(row) != {"at", "power_w", "kwh"}:
        raise ValueError("Invalid appliance history sample")
    at = instant(row["at"])
    if at.timestamp() % step_seconds or at + timedelta(seconds=step_seconds) > now:
        raise ValueError("History needs ordered completed intervals at the declared resolution")
    return at


def _checked_history(rows, now, sample_seconds):
    """Validate sample shape and chronology before normalizing unavailable measurements."""
    if sample_seconds not in (SAMPLE_SECONDS, HOURLY_SAMPLE_SECONDS):
        raise ValueError("Unsupported cycle history resolution")
    if not isinstance(rows, list) or len(rows) > MAX_HISTORY_SAMPLES:
        raise ValueError("Too many appliance history samples")
    checked = []
    for row in rows:
        at = _checked_sample_start(row, now, sample_seconds)
        if checked and at <= checked[-1][0]:
            raise ValueError("History needs ordered completed intervals at the declared resolution")
        checked.append((at, *history_quantities(row)))
    return checked


def _completed_cycle(checked, start_index, last_active, step):
    """Keep the exact bounding counter and every measured point of a complete cycle."""
    start = checked[start_index][0]
    end = checked[last_active][0] + step
    if (
        not timedelta(seconds=PROFILE_STEP_SECONDS)
        <= end - start
        <= timedelta(hours=MAX_CYCLE_HOURS)
    ):
        return None
    points = [
        {"at": (stamp + step).isoformat(), "kwh": value}
        for stamp, _, value in checked[start_index - 1 : last_active + 1]
    ]
    return start, end, points


@dataclass(frozen=True)
class SampledCycleRules:
    """Hold quiet and active requirements for one measured sampling grid."""

    step: timedelta
    threshold: float
    quiet_samples: int
    active_samples: int


@dataclass
class SampledCycleTail:
    """Track only the incomplete tail of one continuous sampled run."""

    quiet: int = 0
    active: int = 0
    start_index: int | None = None
    last_active: int | None = None

    def observe_active(self, index, rules):
        """Open a candidate only after enough independently quiet samples."""
        if self.start_index is None and self.quiet >= rules.quiet_samples:
            self.start_index, self.active = index, 0
        if self.start_index is not None:
            self.last_active, self.active = index, self.active + 1
        self.quiet = 0

    def clear_candidate(self):
        """Retire the current candidate while retaining any quiet evidence."""
        self.start_index, self.active, self.last_active = None, 0, None


def _live_activity(checked, now, step, tail):
    """Only describe a current running or quiet appliance from recent fine samples."""
    observed_until = checked[-1][0] + step
    recent = now - observed_until <= step
    start_index = tail.start_index
    activity = {}
    if (
        start_index is not None
        and tail.active >= MIN_ACTIVE_SAMPLES
        and recent
        and observed_until - checked[start_index][0] <= timedelta(hours=MAX_CYCLE_HOURS)
    ):
        activity["running"] = {
            "started_at": checked[start_index][0].isoformat(),
            "observed_until": observed_until.isoformat(),
            "energy_kwh": checked[-1][2] - checked[start_index - 1][2],
            "status": "observed",
        }
    activity["quiet"] = tail.quiet >= QUIET_SAMPLES and start_index is None and recent
    return activity


def _continuous_sample(previous, current, step):
    """A time gap, invalid quantity or counter reset breaks the sampled cycle."""
    at, power, energy = current
    return not (
        power is None
        or energy is None
        or previous[2] is None
        or at - previous[0] != step
        or energy < previous[2]
    )


def _first_quiet_sample(first, threshold):
    """Use measured quiet power even though the first counter has no predecessor."""
    _, power, energy = first
    return int(power is not None and power <= threshold and energy is not None)


def _scan_cycle_boundaries(checked, rules):
    """Track quiet boundaries, interruptions and the unfinished tail by sample index."""
    tail = SampledCycleTail(quiet=_first_quiet_sample(checked[0], rules.threshold))
    candidates = []
    for index, (previous, current) in enumerate(pairwise(checked), start=1):
        if not _continuous_sample(previous, current, rules.step):
            tail = SampledCycleTail()
            continue
        if current[1] > rules.threshold:
            tail.observe_active(index, rules)
            continue
        tail.quiet += 1
        if tail.start_index is None or tail.quiet < rules.quiet_samples:
            continue
        if tail.active >= rules.active_samples:
            candidates.append((tail.start_index, tail.last_active))
        tail.clear_candidate()
    return candidates, tail


def detect_cycles(rows, now, *, sample_seconds=SAMPLE_SECONDS, activity=None):
    """Return complete ranges and cumulative kWh points, never fill missing samples.

    Each row contains the interval start, mean W, and cumulative kWh at its end.
    Five-minute rows require thirty quiet minutes on both sides and at least
    fifteen active minutes. Hourly rows conservatively round these thresholds
    to one quiet hour on each side and one active hour. Ten W or five W above
    the observed low decile defines activity. Requests are bounded by sample count,
    not evidence age, so retained fine history remains admissible after seven days.
    Continuous loads and ambiguous long pauses are not reliable program labels.
    Numeric power/counter faults become unknown samples. They break the affected
    run without preventing later valid cycles or historical checkpoint progress.

    Args:
        rows: Ordered completed interval means in W and cumulative end kWh.
        now: Aware admission time. Future or unfinished intervals are rejected.
        sample_seconds: SAMPLE_SECONDS (300) or HOURLY_SAMPLE_SECONDS (3600).

    Raises:
        ValueError: Resolution, chronology, sample shape or quantity type is invalid.
    """
    checked = _checked_history(rows, now, sample_seconds)
    powers = sorted(
        power for _, power, energy in checked if power is not None and energy is not None
    )
    if not powers:
        return []
    threshold = max(
        MIN_ACTIVITY_W, powers[int((len(powers) - 1) * STANDBY_QUANTILE)] + STANDBY_MARGIN_W
    )
    step = timedelta(seconds=sample_seconds)
    rules = SampledCycleRules(
        step,
        threshold,
        ceil(QUIET_SAMPLES * SAMPLE_SECONDS / sample_seconds),
        ceil(MIN_ACTIVE_SAMPLES * SAMPLE_SECONDS / sample_seconds),
    )
    candidates, tail = _scan_cycle_boundaries(checked, rules)
    cycles = []
    for start_index, last_active in candidates:
        completed = _completed_cycle(checked, start_index, last_active, step)
        if completed is not None:
            cycles.append(completed)
    if activity is not None and sample_seconds == SAMPLE_SECONDS:
        activity.update(_live_activity(checked, now, step, tail))
    return cycles


def _finite_meter_counter(point):
    """Accept only the existing numeric display bounds for an original meter value."""
    value = point["kwh"]
    return type(value) in (int, float) and isfinite(value) and abs(value) <= MAX_ENERGY_COUNTER_KWH


def _complete_hourly_counters(points, started_at, completed_at, duration):
    """Check that original meter counters cover both occupied-hour boundaries."""
    return (
        len(points) == int(duration / HOURLY_SAMPLE_SECONDS) + 1
        and instant(points[0]["at"]) == started_at
        and instant(points[-1]["at"]) == completed_at
        and all(_finite_meter_counter(point) for point in points)
    )


def _validate_hourly_bounds(points, started_at, completed_at):
    """Check the occupied hour span and its bounding meter counters."""
    duration = (completed_at - started_at).total_seconds()
    if not HOURLY_SAMPLE_SECONDS <= duration <= MAX_CYCLE_HOURS * HOURLY_SAMPLE_SECONDS:
        raise ValueError("Invalid hourly cycle duration")
    if (
        started_at.timestamp() % HOURLY_SAMPLE_SECONDS
        or duration % HOURLY_SAMPLE_SECONDS
        or not _complete_hourly_counters(points, started_at, completed_at, duration)
    ):
        raise ValueError("Hourly estimate needs complete finite hourly counter evidence")


def hourly_profile(points, started_at, completed_at):
    """Spread measured hourly energy uniformly into explicitly estimated quarter phases.

    The full occupied hours form a conservative duration. Subhour start times,
    heater peaks and multiple runs within an hour cannot be reconstructed.
    """
    _validate_hourly_bounds(points, started_at, completed_at)
    powers = []
    for previous, current in pairwise(points):
        if (
            instant(current["at"]) - instant(previous["at"])
        ).total_seconds() != HOURLY_SAMPLE_SECONDS:
            raise ValueError("Hourly estimate has a history gap")
        energy = current["kwh"] - previous["kwh"]
        if energy < 0:
            raise ValueError("Hourly estimate has a counter reset")
        powers.extend([energy * WATTS_PER_KW] * int(HOURLY_SAMPLE_SECONDS / PROFILE_STEP_SECONDS))
    return CycleProfile(tuple(powers), evidence="hourly_estimate")
