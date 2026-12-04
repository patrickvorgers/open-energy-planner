"""Validate app-owned appliance evidence before admitting any Home Assistant effects."""

from datetime import date, time

from .appliance_profiles import validate_cycle_profile
from .protocol import timestamp

MAX_CORRELATION_LENGTH = 64
TASK_STATUSES = (
    "cancelled",
    "pending",
    "scheduled",
    "requested",
    "start_not_confirmed",
    "running",
    "execution_observed",
    "completed",
    "deadline_not_achievable",
    "forecast_not_ready",
)


def _validate_task(row):
    """Validate accepted work and its correlated start request before any HA event."""
    task = row.get("task")
    if task is not None:
        _validate_accepted_task(task)
    request = row.get("request")
    if request:
        _validate_start_request(request, task)


def _valid_correlation(identity):
    """Accept nonempty bounded identifiers for tasks, attempts and requests."""
    return isinstance(identity, str) and 1 <= len(identity) <= MAX_CORRELATION_LENGTH


def _validate_accepted_task(task):
    """Check accepted work before checking its optional execution attempt."""
    if (
        not isinstance(task, dict)
        or task.get("status") not in TASK_STATUSES
        or not _valid_correlation(task.get("id"))
    ):
        raise ValueError("Invalid appliance status")
    validate_cycle_profile(task.get("profile"), "Invalid accepted cycle profile")
    timestamp(task["deadline"])
    if task.get("scheduled_start"):
        timestamp(task["scheduled_start"])
    _validate_attempt(task["status"], task.get("attempt"))


def _validate_attempt(status, attempt):
    """Require correlated attempts when the task claims execution status."""
    if attempt is None:
        if status in ("requested", "running", "start_not_confirmed"):
            raise ValueError("Execution status requires its correlated attempt")
        return
    if not isinstance(attempt, dict) or not _valid_correlation(attempt.get("id")):
        raise ValueError("Invalid appliance attempt")
    timestamp(attempt["expires_at"])


def _validate_start_request(request, task):
    """Admit a request only when its task, attempt and expiration are explicit and consistent."""
    if not isinstance(request, dict):
        raise ValueError("Invalid start request")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
    timestamp(request["expires_at"])
    if any(not _valid_correlation(request.get(key)) for key in ("task_id", "attempt_id")):
        raise ValueError("Invalid appliance request identity")
    if (
        not task
        or not task.get("attempt")
        or request["task_id"] != task["id"]
        or request["attempt_id"] != task["attempt"]["id"]
    ):
        raise ValueError("Start request does not match its task")


def validated_appliances(devices, known):
    """Validate the complete projection and retain only current Energy appliances."""
    rows, seen = [], set()
    for row in devices:
        if not isinstance(row, dict) or not isinstance(row.get("entity_id"), str):
            raise TypeError("Invalid Energy appliance")
        if row["entity_id"] not in known:
            continue
        if row["entity_id"] in seen or type(row.get("shiftable")) is not bool:
            raise ValueError("Duplicate appliance or invalid permission")
        seen.add(row["entity_id"])
        _validate_appliance_details(row)
        rows.append(row)
    return rows


def _validate_appliance_details(row):
    """Require profile, finish and execution evidence for a current device."""
    validate_cycle_profile(row.get("profile"), "Invalid average cycle profile")
    if row.get("finish_date") is not None:
        date.fromisoformat(row["finish_date"])
    if (
        row.get("finish_time") is not None
        and time.fromisoformat(row["finish_time"]).tzinfo is not None
    ):
        raise ValueError("Invalid local finish time")
    if row.get("finish_before") is not None:
        timestamp(row["finish_before"])
    _validate_task(row)
