"""Source-bound hourly and fine backfill checkpoints with atomic evidence refinement."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .learning import (
    HOURLY_SAMPLE_SECONDS,
    SAMPLE_SECONDS,
    detect_cycles,
    history_evidence,
)
from .model import MAX_CYCLE_HOURS, instant

HISTORY_BATCH_DAYS = 7
HISTORY_LOOKAHEAD_HOURS = 1
HISTORY_OVERLAP_HOURS = MAX_CYCLE_HOURS + HISTORY_LOOKAHEAD_HOURS


class HistoryPhase(StrEnum):
    """Durable source-bound scan phases exposed over the appliance API."""

    DISCOVERING = "discovering"
    PROCESSING = "processing"
    COMPLETE = "complete"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True)
class ScanUpdate:
    """One phase update for the selected Recorder pair and its requested scan window."""

    pair: tuple[str, str]
    phase: str
    bounds: tuple[str | None, str | None]
    resolution: str = "hour"


@dataclass(frozen=True)
class SampledRead:
    """Carry one source-bound Recorder batch and its original app-issued bounds."""

    pair: tuple[str, str]
    rows: list
    synthetic: bool
    bounds: dict[str, str]


@dataclass(frozen=True)
class SampledBatch:
    """Hold admitted scan bounds, checkpoint owner and sampling resolution."""

    field: str
    sample_seconds: int
    first: datetime
    last: datetime
    forward_boundary: datetime | None
    resolution: str
    read_start: str
    read_end: str

    @property
    def fine(self):
        """Return whether both fine-resolution cursors apply."""
        return self.resolution == "5minute"


def member(service, entity, power_entity):
    """Require the current selected Energy pair before accepting progress or measurements."""
    service.member(entity)
    if not power_entity or power_entity != service.source(entity):
        raise ValueError("History must use the current Home Assistant Energy power sensor")


def scan(service, update, now):
    """Persist discovery, resumable processing or failure without inventing available coverage.

    Processing bounds are aware, UTC-hour-aligned and exclusive at the end.
    Their first boundary is stable for the current source. A later target may
    extend the range, but neither a retry nor a failure resets its cursor.
    Discovery and failure carry no caller-supplied progress percentage.

    Raises:
        ValueError: The source, phase or chronological bounds are invalid.
        OSError: Persistence fails, retaining the previous checkpoint.
    """
    entity, power_entity = update.pair
    start, end = update.bounds
    member(service, entity, power_entity)
    field, sample_seconds = scan_settings(update.resolution)
    phase = HistoryPhase(update.phase)
    if phase == HistoryPhase.COMPLETE:
        raise ValueError("Invalid history scan phase")
    service.sync_sources()
    data = deepcopy(service.state)
    settings = data["devices"].setdefault(entity, {"shiftable": False})
    previous = settings.get(field, {})
    current = {**previous, "phase": phase, "power_entity": power_entity}
    if phase == HistoryPhase.PROCESSING:
        bounds = _checked_scan_bounds(start, end, now, sample_seconds)
        _processing_checkpoint(previous, current, bounds, update.resolution)
    elif start is not None or end is not None:
        raise ValueError("Only processing accepts history bounds")
    settings[field] = current
    service.commit(data)


def _checked_scan_bounds(start, end, now, sample_seconds):
    """Require a grid-aligned history range ending within measured time."""
    first, last = instant(start), instant(end)
    if (
        first.timestamp() < 0
        or not first < last <= now
        or any(value.timestamp() % sample_seconds for value in (first, last))
    ):
        raise ValueError("Invalid hourly history bounds")
    return first, last


def _require_scan_extension(previous, first, last):
    """Keep the original start and extend the same verified scan target."""
    if previous.get("start") and previous["start"] != first.isoformat():
        raise ValueError("History source range changed. Retained learning is unchanged")
    if previous.get("end") and last < instant(previous["end"]):
        raise ValueError("History target cannot move backwards")


def _processing_checkpoint(previous, current, bounds, resolution):
    """Advance the validated scan target without regressing either cursor."""
    first, last = bounds
    _require_scan_extension(previous, first, last)
    fine = resolution == "5minute"
    current.update(
        start=first.isoformat(),
        end=last.isoformat(),
        cursor=previous.get("cursor", (last if fine else first).isoformat()),
    )
    if fine:
        initial_end = previous.get("end", last.isoformat())
        current.update(
            backfill_end=previous.get("backfill_end", initial_end),
            forward_cursor=previous.get("forward_cursor", initial_end),
        )
    if (
        instant(current["cursor"]) <= first and instant(current["forward_cursor"]) >= last
        if fine
        else instant(current["cursor"]) >= last
    ):
        current["phase"] = HistoryPhase.COMPLETE


def scan_settings(resolution):
    """Select the explicitly supported progress contract and sampling grid."""
    if resolution not in ("hour", "5minute"):
        raise ValueError("Unsupported cycle history resolution")
    return (
        ("history_import", HOURLY_SAMPLE_SECONDS)
        if resolution == "hour"
        else ("fine_import", SAMPLE_SECONDS)
    )


def request(settings, *, resolution="hour"):
    """Project the next bounded core range from durable progress. No history is queried by the app."""
    field, _ = scan_settings(resolution)
    progress = settings.get(field, {})
    if progress.get("phase") != HistoryPhase.PROCESSING:
        return None
    if resolution == "5minute":
        forward = instant(progress.get("forward_cursor", progress["end"]))
        if forward < instant(progress["end"]):
            start = forward
            core_end = min(start + timedelta(days=HISTORY_BATCH_DAYS), instant(progress["end"]))
        else:
            end = instant(progress["cursor"])
            start = max(instant(progress["start"]), end - timedelta(days=HISTORY_BATCH_DAYS))
            core_end = end
    else:
        start, end = instant(progress["cursor"]), instant(progress["end"])
        core_end = min(start + timedelta(days=HISTORY_BATCH_DAYS), end)
    return {
        "start": start.isoformat(),
        "end": core_end.isoformat(),
        "read_start": (start - timedelta(hours=HISTORY_OVERLAP_HOURS)).isoformat(),
        "read_end": (core_end + timedelta(hours=HISTORY_LOOKAHEAD_HOURS)).isoformat(),
    }


def _batch_already_examined(progress, first, last, resolution):
    """Deduplicate completed ranges against the correct fine or hourly cursor."""
    if resolution == "5minute":
        boundary = instant(progress.get("backfill_end", progress["end"]))
        backward_examined = instant(progress["cursor"]) <= first < last <= boundary
        forward_examined = (
            boundary <= first < last <= instant(progress.get("forward_cursor", progress["end"]))
        )
        return backward_examined or forward_examined, boundary
    return last <= instant(progress["cursor"]), None


def _complete_batch_checkpoint(updated, evidence, admitted):
    """Record verified coverage and complete only after the full requested scan."""
    updated["last_batch"] = evidence
    for field in ("expected_intervals", "usable_intervals", "detected_cycles"):
        updated[field] = updated.get(field, 0) + evidence[field]
    if (
        instant(updated["cursor"]) == instant(updated["start"])
        and instant(updated.get("forward_cursor", updated["end"])) == instant(updated["end"])
        if admitted.fine
        else admitted.last == instant(updated["end"])
    ):
        updated["phase"] = HistoryPhase.COMPLETE


def _checked_batch_cycles(rows, now, admitted):
    """Detect completed runs within the original requested read bounds."""
    query_start, query_end = instant(admitted.read_start), min(instant(admitted.read_end), now)
    cycles = detect_cycles(rows, now, sample_seconds=admitted.sample_seconds)
    if any(not query_start <= instant(row["at"]) < query_end for row in rows):
        raise ValueError("Hourly samples exceed the requested batch")
    return cycles


def _advance_batch_cursor(updated, admitted):
    """Keep fine backfill and forward progress separate at the completed boundary."""
    if admitted.fine and admitted.first >= admitted.forward_boundary:
        updated["forward_cursor"] = admitted.last.isoformat()
    else:
        updated["cursor"] = (admitted.first if admitted.fine else admitted.last).isoformat()


def _admit_sampled_batch(settings, power_entity, bounds, resolution):
    """Verify the source and echoed bounds unless this batch was already examined."""
    field, sample_seconds = scan_settings(resolution)
    first, last = instant(bounds["start"]), instant(bounds["end"])
    progress = settings.get(field, {})
    if not progress or progress.get("power_entity") != power_entity or not first < last:
        raise ValueError("History scan must be initialized for this source")
    already_examined, boundary = _batch_already_examined(progress, first, last, resolution)
    if already_examined:
        return None
    if request(settings, resolution=resolution) != bounds:
        raise ValueError("History progress changed. Refresh before continuing")
    return SampledBatch(
        field,
        sample_seconds,
        first,
        last,
        boundary,
        resolution,
        bounds["read_start"],
        bounds["read_end"],
    )


def batch(service, reading, now, *, resolution="hour"):
    """Admit one requested hourly or fine batch and advance its checkpoint atomically.

    Candidate cycles retain their full occupied-hour duration and measured kWh,
    but their subhour shape is explicitly estimated. The first complete cycle
    is usable immediately. Fine evidence refines timing without double counting.
    User estimates and accepted task profiles retain their explicit ownership.

    The four bounds must echo the current app-owned request. Rows describe
    completed hourly mean W and cumulative end-of-hour kWh. Overlap supports
    detection, while only core hours contribute coverage. The application lock
    serializes callers and the SQL transaction joins archives with the cursor.

    Raises:
        ValueError: Source ownership, requested bounds or samples are invalid.
        OSError: The batch transaction fails without advancing live state.
    """
    entity, power_entity = reading.pair
    member(service, entity, power_entity)
    if type(reading.synthetic) is not bool:
        raise ValueError("Invalid history provenance")
    settings = service.state["devices"].get(entity, {})
    admitted = _admit_sampled_batch(settings, power_entity, reading.bounds, resolution)
    if admitted is None:
        return
    rows = reading.rows
    cycles = _checked_batch_cycles(rows, now, admitted)
    from .evidence import refine

    records, extra, changed = service.collect_cycles(
        entity,
        power_entity,
        [
            (started, completed, points)
            for started, completed, points in cycles
            if admitted.first < completed <= admitted.last
        ],
        reading.synthetic,
        hourly=not admitted.fine,
        rows=rows if admitted.fine else None,
    )
    data = deepcopy(service.state)
    target = data["devices"][entity]
    if changed:
        refine(target, list(records.values()))
    updated = target[admitted.field]
    _advance_batch_cursor(updated, admitted)
    evidence = history_evidence(
        rows,
        len(extra),
        sample_seconds=admitted.sample_seconds,
        start=admitted.first,
        end=admitted.last,
    )
    _complete_batch_checkpoint(updated, evidence, admitted)
    service._commit_sampled_history(data, (entity, power_entity), records, tuple(extra))
