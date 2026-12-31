"""Use bounded battery timing evidence only for the measured cash comparison."""

from dataclasses import replace
from datetime import UTC, datetime
from math import isclose, isfinite

from open_energy_planner.history.model import MAX_CUMULATIVE_ENERGY_KWH

from .accounting import measured_cash_flows
from .model import ENERGY_TOLERANCE_KWH, MAX_ENERGY_KWH, SETTLEMENT_INTERVAL, energy

TIMING_DOCUMENT = "meter-timing.json"
MAX_TIMING_BOUNDARIES = 6 * 96
TIMING_GAP = (
    "The energy meters imply negative household consumption. "
    "Check that the battery, grid and solar counters cover the same interval."
)
TIMING_ISSUE = "Measured household balance is negative"
COUNTER_MATCH_KWH = 0.001
MIN_COUNTER_STEP_KWH = 0.1
POWER_MATCH_FRACTION = 0.15


def charge_meters(bindings):
    """Only pair distinct charge counters with their configured battery power sensor."""
    terms = {term["entity_id"]: term["sign"] for term in bindings["terms"]}
    selected = {}
    powers = set()
    for battery in bindings["batteries"]:
        charge, power = battery.get("charge_energy_entity"), battery.get("power_entity")
        if not charge or not power or terms.get(charge) != -1:
            continue
        if charge in selected or power in powers:
            return {}
        selected[charge] = [power, battery.get("power_inverted", False)]
        powers.add(power)
    return selected


def read_timing(documents):
    """Borrow the latest bounded auxiliary evidence without changing the quarter archive."""
    if documents is None or not documents.exists(TIMING_DOCUMENT):
        return {}
    return documents.read(TIMING_DOCUMENT)


def boundary_key(instant):
    """Use one UTC key for the adjacent historical quarters."""
    return instant.astimezone(UTC).isoformat()


def _witness_datetime(value):
    """Accept an aware observation timestamp from the companion."""
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("Invalid battery timing observation")
    return timestamp


def _timing_amount(row, pair_start, boundary, pair_end):
    """Verify one counter increment and require independent power corroboration."""
    start, end = map(_witness_datetime, row[1:3])
    if not pair_start <= start < boundary < end <= pair_end or end - start > SETTLEMENT_INTERVAL:
        return None
    counter_before, counter_after = (energy(value, MAX_CUMULATIVE_ENERGY_KWH) for value in row[3:5])
    before_kwh, after_kwh = map(energy, row[5:])
    delta = counter_after - counter_before
    observed = before_kwh + after_kwh
    if not MIN_COUNTER_STEP_KWH <= delta <= MAX_ENERGY_KWH or before_kwh == 0:
        return None
    if abs(delta - observed) > POWER_MATCH_FRACTION * delta:
        return None
    return [counter_before, delta, delta * (before_kwh / observed)]


def admit_timing(pending, rows, pair_start, pair_end):
    """Accept only the requested, configured meter witnesses for one complete pair."""
    boundary = pair_start + SETTLEMENT_INTERVAL
    meters = pending["battery_timing"]
    if not isinstance(rows, list) or len(rows) > len(meters):
        raise ValueError("Invalid battery timing evidence")
    admitted, seen = {}, set()
    for row in rows:
        meter = _witness_meter(row, meters, seen)
        seen.add(meter)
        amount = _timing_amount(row, pair_start, boundary, pair_end)
        if amount is not None:
            admitted[meter] = [meters[meter], *amount]
    return admitted


def _witness_meter(row, meters, seen):
    """Reject malformed rows and unrequested or repeated sensors before reading their values."""
    if not isinstance(row, list) or len(row) != 7 or not isinstance(row[0], str):
        raise ValueError("Invalid battery timing evidence")
    meter = row[0]
    if meter not in meters or meter in seen:
        raise ValueError("Invalid battery timing meter")
    return meter


def retain_timing(documents, frame, admitted, oldest_provisional_start):
    """Keep accepted witnesses for open days, without evicting them to admit another boundary."""
    matched = {
        meter: witness
        for meter, witness in admitted.items()
        if meter in frame.channels and _matches_counter(frame, meter, witness[1:])
    }
    if not matched or frame.start < oldest_provisional_start:
        return
    cutoff = boundary_key(oldest_provisional_start)
    retained = {key: value for key, value in read_timing(documents).items() if key >= cutoff}
    boundary = boundary_key(frame.start)
    if boundary not in retained and len(retained) >= MAX_TIMING_BOUNDARIES:
        return
    retained[boundary] = {**matched, **retained.get(boundary, {})}
    documents.write(TIMING_DOCUMENT, retained)


def _apply_charge_shift(before, after, bindings, evidence):
    """Match the witness to immutable meter readings before shifting its supported portion."""
    left, right = before.channels.copy(), after.channels.copy()
    meters = charge_meters(bindings)
    for meter, (power, counter, step, shift) in evidence.items():
        if meters.get(meter) != power or meter not in left or meter not in right:
            continue
        if not _matches_counter(after, meter, (counter, step, shift)):
            continue
        moved = min(shift, right[meter])
        left[meter] += moved
        right[meter] -= moved
    return left, right


def _matches_counter(frame, meter, increment):
    """Match the original counter and limit the move to the retained channel delta."""
    counter, step, shift = increment
    original = frame.meter_start.get(meter)
    if original is None or not isclose(original, counter, rel_tol=0, abs_tol=COUNTER_MATCH_KWH):
        return False
    if not all(isfinite(value) for value in (step, shift)):
        return False
    return ENERGY_TOLERANCE_KWH < shift <= step <= frame.channels[meter] + ENERGY_TOLERANCE_KWH


def is_recorded_quarter(frame):
    """Timing evidence may only modify a full quarter built from native meter endpoints."""
    return frame.end - frame.start == SETTLEMENT_INTERVAL and frame.quality == "recorded"


def comparison_pair(before, after, bindings, evidence):
    """Return adjusted comparison frames only for a proven negative right-hand balance."""
    if before.end != after.start or not all(map(is_recorded_quarter, (before, after))):
        return None
    try:
        measured_cash_flows(before, bindings)
    except (ValueError, KeyError, TypeError):
        return None
    if not _negative_household(after, bindings):
        return None
    try:
        left, right = _apply_charge_shift(before, after, bindings, evidence)
        corrected = replace(before, channels=left), replace(after, channels=right)
        for frame in corrected:
            measured_cash_flows(frame, bindings)
    except (ValueError, KeyError, TypeError):
        return None
    return corrected


def _negative_household(frame, bindings):
    """Restrict timing recovery to the specific negative household balance issue."""
    try:
        measured_cash_flows(frame, bindings)
    except (ValueError, KeyError, TypeError) as error:
        return str(error) == TIMING_ISSUE
    return False


def timed_rows(rows, evidence, priceable):
    """Yield disjoint, same-context repairs while retaining the original rows for actual cash."""
    before = None
    for after in rows:
        if before is None:
            before = after
            continue
        corrected = _priced_pair(before, after, evidence, priceable)
        if corrected is not None:
            yield *before, corrected[0]
            yield *after, corrected[1]
            before = None
            continue
        yield *before, None
        before = after
    if before is not None:
        yield *before, None


def _priced_pair(before, after, evidence, priceable):
    """Require matching historical context and complete price evidence for the entire pair."""
    frame, row = before
    next_frame, next_row = after
    context = row["context"]
    boundary_evidence = evidence.get(boundary_key(next_frame.start))
    if not boundary_evidence or context != next_row["context"]:
        return None
    adjusted = comparison_pair(frame, next_frame, context["bindings"], boundary_evidence)
    return (
        adjusted
        if adjusted and all(priceable(candidate, context) for candidate in adjusted)
        else None
    )
