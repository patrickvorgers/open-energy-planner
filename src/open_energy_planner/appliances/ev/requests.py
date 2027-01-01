"""Own explicit charging requests, opt-in weekday recurrence and retained request history."""

from copy import deepcopy
from datetime import datetime, time, timedelta
from enum import StrEnum
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.ev.configuration import identity
from open_energy_planner.appliances.ev.model import number
from open_energy_planner.core.units import FULL_SOC_PERCENT
from open_energy_planner.demand.calculation.model import digest

MAX_REQUEST_DAYS = 30
DAYS_PER_WEEK = 7
RECURRENCE_LOOKAHEAD_DAYS = 2 * DAYS_PER_WEEK
REQUEST_HISTORY_PAGE_SIZE = 25


class RequestStatus(StrEnum):
    """Keep durable request outcomes independent of live physical charging status."""

    PLANNED = "planned"
    COMPLETED = "completed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RequestPlanningStatus(StrEnum):
    """Describe whether the saved request is represented in current planning evidence."""

    WAITING = "waiting"
    CALCULATING = "calculating"
    APPLIED = "applied"


def departure(settings, now, timezone, weekdays=()):
    """Resolve the next HA-local departure, skipping nonexistent spring-forward times."""
    zone = ZoneInfo(timezone)
    local_day = now.astimezone(zone).date()
    for offset in range(RECURRENCE_LOOKAHEAD_DAYS + 1):
        day = local_day + timedelta(days=offset)
        if weekdays and day.weekday() not in weekdays:
            continue
        local = datetime.combine(day, time.fromisoformat(settings["departure_time"]), zone)
        candidate = local.astimezone(now.tzinfo)
        if candidate > now and candidate.astimezone(zone).replace(tzinfo=None) == local.replace(
            tzinfo=None
        ):
            return candidate
    raise ValueError("No valid charging departure in the next two weeks")


def active_request(state, vehicle_id):
    """Read the single current request without creating a request from defaults or history."""
    request_id = state.get("active_requests", {}).get(vehicle_id)
    request = state.get("requests", {}).get(request_id)
    return request if request and request["status"] == RequestStatus.PLANNED else None


def request_document(request):
    """Bind optimistic writes to the exact saved request, independent of sensor refreshes."""
    if request is None:
        return None
    fields = (
        "id",
        "vehicle_id",
        "target_soc",
        "departure",
        "ready_at",
        "repeat_weekdays",
        "status",
        "created_at",
        "updated_at",
        "previous_request_id",
        "continued_by",
        "completion_soc_basis",
    )
    return {
        **{field: request[field] for field in fields if field in request},
        "version": digest(request),
    }


def planning_request_states(now, plan, calculating):
    """Match saved request versions to current calculation and publication evidence."""
    states = {
        row["request_version"]: RequestPlanningStatus.CALCULATING
        for row in calculating
        if "request_version" in row
    }
    if plan and instant(plan["valid_until"]) > now:
        evidence = (plan.get("input_snapshot") or {}).get("ev_evidence", ())
        states.update(
            (row["request_version"], RequestPlanningStatus.APPLIED)
            for row in evidence
            if "request_version" in row
        )
    return states


def _creation_digest(body):
    """Validate the request envelope and identify a creation independently of its edit version."""
    allowed = {
        "request_id",
        "vehicle_id",
        "target_soc",
        "departure",
        "repeat_weekdays",
        "expected_version",
    }
    if (
        not isinstance(body, dict)
        or not {"request_id", "vehicle_id"} <= set(body)
        or set(body) - allowed
    ):
        raise ValueError("Invalid charging request fields")
    identity(body["request_id"])
    return digest({key: value for key, value in body.items() if key != "expected_version"})


def _requested_schedule(body, vehicle, now, timezone):
    """Validate the target, bounded departure and normalized repeat weekdays in order."""
    target = number(body.get("target_soc", vehicle["target_soc"]), 0, FULL_SOC_PERCENT)
    deadline = (
        instant(body["departure"]) if body.get("departure") else departure(vehicle, now, timezone)
    )
    if not now < deadline <= now + timedelta(days=MAX_REQUEST_DAYS):
        raise ValueError("Charging departure must be in the next thirty days")
    weekdays = body.get("repeat_weekdays", [])
    valid_days = isinstance(weekdays, list) and all(
        type(day) is int and 0 <= day < DAYS_PER_WEEK for day in weekdays
    )
    if not valid_days or len(set(weekdays)) != len(weekdays):
        raise ValueError("Choose distinct repeat weekdays between zero and six")
    return target, deadline, sorted(weekdays)


def _request_edit_needed(existing, expected, vehicle_id, schedule):
    """Require the current planned revision before treating an edit as a no-op."""
    if existing["vehicle_id"] != vehicle_id or existing["status"] != RequestStatus.PLANNED:
        raise ValueError("Only a planned charging request can be edited")
    if expected != digest(existing):
        raise ValueError("Charging request changed. Refresh before saving")
    target, deadline, weekdays = schedule
    return not (
        existing["target_soc"] == target
        and instant(existing["departure"]) == deadline
        and existing["repeat_weekdays"] == weekdays
    )


def _request_write_needed(state, existing, body, schedule):
    """Admit an edit at the saved revision or a new request for an idle vehicle."""
    expected = body.get("expected_version")
    vehicle_id = body["vehicle_id"]
    if existing:
        return _request_edit_needed(existing, expected, vehicle_id, schedule)
    if expected is not None:
        raise ValueError("Charging request no longer exists")
    if active_request(state, vehicle_id):
        raise ValueError("This vehicle already has a planned charging request")
    return True


def _request_ready_at(existing, now, deadline):
    """Keep edits from consuming evidence collected before their valid readiness window."""
    ready_at = max(now, instant(existing["ready_at"])) if existing else now
    if deadline <= ready_at:
        raise ValueError("Charging departure must be after this request's readiness")
    return ready_at


def _request_origin(existing, now, creation_digest):
    """Preserve the creation receipt and preceding occurrence through later edits."""
    origin = {
        "created_at": existing["created_at"] if existing else now.isoformat(),
        "updated_at": now.isoformat(),
        "creation_digest": existing["creation_digest"] if existing else creation_digest,
    }
    if existing and existing.get("previous_request_id"):
        origin["previous_request_id"] = existing["previous_request_id"]
    return origin


def save_request(state, body, now, timezone):
    """Create or atomically edit one request. Retried creation never revives a terminal request."""
    creation_digest = _creation_digest(body)
    existing = state.get("requests", {}).get(body["request_id"])
    expected = body.get("expected_version")
    if existing and expected is None:
        if existing["creation_digest"] == creation_digest:
            return state
        raise ValueError("Charging request ID was already used")
    vehicle = next((car for car in state["vehicles"] if car["id"] == body["vehicle_id"]), None)
    if vehicle is None:
        raise ValueError("Unknown vehicle")
    schedule = _requested_schedule(body, vehicle, now, timezone)
    if not _request_write_needed(state, existing, body, schedule):
        return state
    target, deadline, weekdays = schedule
    ready_at = _request_ready_at(existing, now, deadline)
    updated = deepcopy(state)
    record = {
        "id": body["request_id"],
        "vehicle_id": vehicle["id"],
        "target_soc": target,
        "departure": deadline.isoformat(),
        "ready_at": ready_at.isoformat(),
        "repeat_weekdays": weekdays,
        "repeat_time": deadline.astimezone(ZoneInfo(timezone)).strftime("%H:%M"),
        "timezone": timezone,
        "status": RequestStatus.PLANNED,
        **_request_origin(existing, now, creation_digest),
    }
    updated.setdefault("requests", {})[record["id"]] = record
    updated.setdefault("active_requests", {})[vehicle["id"]] = record["id"]
    return updated


def cancel_request(state, request_id, expected_version, now):
    """Cancel the concrete request and its repetition while retaining its history."""
    request = state.get("requests", {}).get(request_id)
    if request is None:
        raise ValueError("Charging request no longer exists")
    if request["status"] == RequestStatus.CANCELLED:
        return state
    if request["status"] != RequestStatus.PLANNED or expected_version != digest(request):
        raise ValueError("Charging request changed. Refresh before cancelling")
    updated = deepcopy(state)
    updated["requests"][request_id].update(
        status=RequestStatus.CANCELLED, updated_at=now.isoformat()
    )
    updated["active_requests"].pop(request["vehicle_id"], None)
    return updated


def _assigned_at_capture(state, points, vehicle_id):
    """Admit completion evidence only for the exact connected session assigned to the car."""
    return any(
        point["connected"] is True
        and state["assignments"].get(point["id"], {}).get("vehicle_id") == vehicle_id
        and state["assignments"].get(point["id"], {}).get("session_id") == point["session_id"]
        for point in points
    )


def _next_repeat_request(request, request_id, now, timezone):
    """Build the first future occurrence with a stable ID and its independent readiness boundary."""
    zone = timezone or request["timezone"]
    ready_at = max(now, instant(request["departure"]))
    following = departure(
        {"departure_time": request["repeat_time"]},
        ready_at,
        zone,
        request["repeat_weekdays"],
    )
    following_id = str(uuid5(UUID(request_id), following.isoformat()))
    return {
        **{
            key: request[key]
            for key in (
                "vehicle_id",
                "target_soc",
                "repeat_weekdays",
                "repeat_time",
                "creation_digest",
            )
        },
        "id": following_id,
        "departure": following.isoformat(),
        "ready_at": ready_at.isoformat(),
        "timezone": zone,
        "status": RequestStatus.PLANNED,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "previous_request_id": request_id,
    }


def _completion_observed(reading, request, captured_at, deadline):
    """Require enough stored SoC during this request's admitted observation window."""
    measured_soc = reading.get("soc")
    if measured_soc is None:
        return False
    return (
        instant(request["ready_at"]) <= captured_at < deadline
        and measured_soc >= request["target_soc"]
    )


def _install_repeat_occurrence(state, identity, now, timezone):
    """Keep the original terminal record linked to one independently ready next request."""
    vehicle_id, request_id = identity
    request = state["requests"][request_id]
    if not request["repeat_weekdays"]:
        return
    next_request = _next_repeat_request(request, request_id, now, timezone)
    next_id = next_request["id"]
    request["continued_by"] = next_id
    state["requests"][next_id] = next_request
    state["active_requests"][vehicle_id] = next_id


def _terminal_request_updates(state, report, now):
    """Translate captured completion and receipt-time expiry into detached request fields."""
    readings = {row["id"]: row for row in report["vehicles"]}
    captured_at = instant(report["at"])
    for vehicle_id, request_id in tuple(state["active_requests"].items()):
        request = state["requests"][request_id]
        deadline = instant(request["departure"])
        reading = readings.get(vehicle_id, {})
        completed = _assigned_at_capture(
            state, report["points"], vehicle_id
        ) and _completion_observed(reading, request, captured_at, deadline)
        if completed:
            yield (
                vehicle_id,
                request_id,
                {
                    "status": RequestStatus.COMPLETED,
                    "updated_at": captured_at.isoformat(),
                    "completion_soc_basis": reading.get("soc_basis", "measured"),
                },
            )
        elif deadline <= now:
            yield (
                vehicle_id,
                request_id,
                {
                    "status": RequestStatus.EXPIRED,
                    "updated_at": now.isoformat(),
                },
            )


def advance_requests(state, report, now, timezone=None):
    """Complete only from fresh identified evidence and create at most one next repeat occurrence."""
    if not state.get("active_requests"):
        return state
    updated = None
    for vehicle_id, request_id, changes in _terminal_request_updates(state, report, now):
        if updated is None:
            updated = deepcopy(state)
        updated["requests"][request_id].update(changes)
        updated["active_requests"].pop(vehicle_id, None)
        _install_repeat_occurrence(updated, (vehicle_id, request_id), now, timezone)
    return updated if updated is not None else state
