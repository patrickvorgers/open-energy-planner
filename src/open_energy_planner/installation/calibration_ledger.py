"""Validate immutable battery calibration progress before the runtime adopts it."""

from datetime import UTC, datetime, timedelta
from math import isfinite

MIN_CALIBRATION_HOLD_HOURS = 0.25
MAX_CALIBRATION_INTERVAL_DAYS = 180
MAX_CALIBRATION_HOLD_HOURS = 24
CALIBRATION_WINDOW_MARGIN_HOURS = 24
CALIBRATION_DOCUMENT = "battery-calibration.json"
RECOVERY_DOCUMENT = "battery-calibration-recovery.json"
RECOVERY_STARTED_AT = "recovery_window_started_at"


def instant(value):
    """Decode an aware ledger timestamp without accepting naive calendar times."""
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Calibration timestamps require a timezone")
    return parsed.astimezone(UTC)


def restore_ledger(body):
    """Check the durable envelope, then validate every row before making it available."""
    error_message = "Invalid calibration ledger"
    if not isinstance(body, dict) or set(body) != {"schema", "batteries"}:
        raise ValueError(error_message)
    if type(body["schema"]) is not int or body["schema"] != 1:
        raise ValueError(error_message)
    rows = body["batteries"]
    if not isinstance(rows, dict):
        raise TypeError("Invalid calibration batteries")
    for row in rows.values():
        _validate_row(row)
    return rows


def _validate_row(row):
    """Require the stored fields and validate the frozen policy before reading its evidence."""
    if set(row) != {
        "definition",
        "enabled_at",
        "completed_at",
        "hold_started_at",
        "observed_at",
    } or not isinstance(row["definition"], list):
        raise ValueError("Invalid calibration progress")
    interval_days, hold_hours = _policy_durations(row["definition"])
    _validate_evidence(row, interval_days, hold_hours)


def read_recovery_progress(documents):
    """Restore measured progress even when optional recovery evidence is stale or absent."""
    snapshots = documents.read_many((CALIBRATION_DOCUMENT, RECOVERY_DOCUMENT))
    if CALIBRATION_DOCUMENT not in snapshots:
        return {}
    rows = restore_ledger(snapshots[CALIBRATION_DOCUMENT])
    recovery = snapshots.get(RECOVERY_DOCUMENT)
    if not isinstance(recovery, dict) or type(recovery.get("schema")) is not int:
        return rows
    records = recovery.get("batteries")
    if recovery["schema"] != 1 or not isinstance(records, dict):
        return rows
    for identity, row in rows.items():
        started = _matching_recovery_start(row, records.get(identity))
        if started is not None:
            row[RECOVERY_STARTED_AT] = started
    return rows


def _matching_recovery_start(row, evidence):
    """Restore only a representable start tied to the same policy and completion."""
    keys = ("enabled_at", "completed_at")
    if not isinstance(evidence, dict) or set(evidence) != {*keys, RECOVERY_STARTED_AT}:
        return None
    if any(evidence[key] != row[key] for key in keys):
        return None
    try:
        started = instant(evidence[RECOVERY_STARTED_AT])
        interval_days, _ = _policy_durations(row["definition"])
        due = instant(row["completed_at"] or row["enabled_at"]) + timedelta(days=interval_days)
        window = timedelta(hours=CALIBRATION_WINDOW_MARGIN_HOURS)
        _validate_transition(started, instant(row["observed_at"]), window)
        return evidence[RECOVERY_STARTED_AT] if started >= due + window else None
    except (ValueError, TypeError, OverflowError):
        return None


def write_recovery_progress(documents, rows):
    """Commit the legacy progress and optional recovery anchors together."""
    active = {
        identity: {field: value for field, value in row.items() if field != RECOVERY_STARTED_AT}
        for identity, row in rows.items()
    }
    recovery = {
        identity: {
            field: row[field] for field in ("enabled_at", "completed_at", RECOVERY_STARTED_AT)
        }
        for identity, row in rows.items()
        if RECOVERY_STARTED_AT in row
    }
    with documents.transaction():
        documents.write(CALIBRATION_DOCUMENT, {"schema": 1, "batteries": active})
        if recovery or documents.exists(RECOVERY_DOCUMENT):
            documents.write(RECOVERY_DOCUMENT, {"schema": 1, "batteries": recovery})


def _finite_number(value):
    """Exclude booleans and non-finite quantities from the persisted policy."""
    return type(value) in (int, float) and isfinite(value)


def _policy_durations(policy):
    """Validate the positional policy in its persisted shape and return its durations."""
    error_message = "Invalid calibration policy"
    if len(policy) != 6:
        raise ValueError(error_message)
    soc_entity, power_entity, inverted, capacity, interval_days, hold_hours = policy
    if not all(isinstance(value, str) for value in (soc_entity, power_entity)):
        raise ValueError(error_message)
    if type(inverted) is not bool or not _finite_number(capacity) or capacity <= 0:
        raise ValueError(error_message)
    if not _valid_durations(interval_days, hold_hours):
        raise ValueError(error_message)
    return interval_days, hold_hours


def _valid_durations(interval_days, hold_hours):
    """Check the independent whole-day interval and fractional-hour hold."""
    return (
        type(interval_days) is int
        and 1 <= interval_days <= MAX_CALIBRATION_INTERVAL_DAYS
        and _finite_number(hold_hours)
        and MIN_CALIBRATION_HOLD_HOURS <= hold_hours <= MAX_CALIBRATION_HOLD_HOURS
    )


def _evidence_instant(value, enabled):
    """Allow absent evidence and reject timestamps that predate the policy."""
    if value is None:
        return None
    recorded = instant(value)
    if recorded < enabled:
        raise ValueError("Calibration evidence precedes enabling")
    return recorded


def _validate_transition(transition, observed, duration):
    """Require a representable deadline and evidence from a current or later capture."""
    if transition is None:
        return
    transition + duration
    if observed is None or transition > observed:
        raise ValueError("Calibration evidence exceeds its observation")


def _validate_evidence(row, interval_days, hold_hours):
    """Require ordered aware evidence and deadlines representable after a restart."""
    enabled = instant(row["enabled_at"])
    interval = timedelta(days=interval_days)
    enabled + interval
    completed = _evidence_instant(row["completed_at"], enabled)
    started = _evidence_instant(row["hold_started_at"], enabled)
    observed = _evidence_instant(row["observed_at"], enabled)
    _validate_transition(completed, observed, interval)
    _validate_transition(started, observed, timedelta(hours=hold_hours))
