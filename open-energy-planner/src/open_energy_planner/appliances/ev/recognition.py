"""Resolve session-local vehicle candidates without operating equipment or guessing a tie."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.ev.requests import active_request

STATUS_MAX_AGE_SECONDS = 300
POWER_MARGIN_W = 200
POWER_MARGIN_FRACTION = 0.1


def recognition_evidence(state, report, point_id):
    """Freeze bounded signal provenance for every allowed car, including excluded candidates.

    Configuration changes clear assignments and accepted reports share that
    configuration version. Copy only the boolean status contract and source IDs,
    never provider attributes or location details.
    """
    point = next(row for row in state["points"] if row["id"] == point_id)
    cars = {row["id"]: row for row in state["vehicles"]}
    readings = {row["id"]: row for row in report["vehicles"]}
    return {
        **deepcopy(state["assignments"][point_id]),
        "captured_at": report["at"],
        "inputs": [
            {
                "vehicle_id": vehicle_id,
                **{
                    field: {
                        "source_entity": cars[vehicle_id].get(source),
                        "observation": deepcopy(readings[vehicle_id].get(field)),
                    }
                    for field, source in (
                        ("connected", "connected_entity"),
                        ("charging", "charging_entity"),
                        ("home", "location_entity"),
                    )
                },
            }
            for vehicle_id in point["vehicle_ids"]
        ],
    }


class RecognitionReason(StrEnum):
    """Describe the evidence behind an assignment without claiming physical identity proof."""

    MANUAL = "manual"
    RETAINED = "retained_session"
    SINGLE = "only_allowed_vehicle"
    SIGNAL = "vehicle_status"
    ELIMINATION = "remaining_candidate"
    PLANNED = "planned_expectation"
    AMBIGUOUS = "ambiguous"
    CONFLICT = "conflicting_evidence"


@dataclass(frozen=True)
class VehicleEvidence:
    """Hold the configured vehicles and readings matched to the same observation cohort."""

    cars: dict
    readings: dict


@dataclass(frozen=True)
class SessionCandidates:
    """Distinguish the eligible set, positive signals and a sole configured vehicle."""

    compatible: list[str]
    positive: list[str]
    single_configured: bool


def current_status(row, field, now):
    """Use bounded original sample times, never revive an old status through a new capture."""
    status = row.get(field)
    if not isinstance(status, dict) or type(status.get("value")) is not bool:
        return None
    observed = instant(status["observed_at"])
    if not now - timedelta(seconds=STATUS_MAX_AGE_SECONDS) <= observed <= now:
        return None
    return status["value"]


def _candidate_signals(vehicle_ids, evidence, power_w, now):
    """Keep possible cars and the subset supported by current plug or charging evidence."""
    candidates, positive = [], []
    for vehicle_id in vehicle_ids:
        vehicle = evidence.cars[vehicle_id]
        reading = evidence.readings[vehicle_id]
        plugged = current_status(reading, "connected", now)
        charging = current_status(reading, "charging", now)
        home = current_status(reading, "home", now)
        maximum = vehicle["maximum_w"]
        excess = max(POWER_MARGIN_W, maximum * POWER_MARGIN_FRACTION)
        if plugged is False or home is False or power_w > maximum + excess:
            continue
        candidates.append(vehicle_id)
        if plugged is True or charging is True:
            positive.append(vehicle_id)
    return SessionCandidates(candidates, positive, single_configured=len(vehicle_ids) == 1)


def _retained_session_owner(previous, reading, candidates):
    """Only keep an allowed owner bound to the exact same connection nonce."""
    if previous.get("session_id") != reading["session_id"]:
        return None
    vehicle_id = previous.get("vehicle_id")
    return vehicle_id if vehicle_id in candidates else None


def _planned_session_candidates(state, candidates, now):
    """Retain planned candidates whose original departure has not passed."""
    return [
        vehicle_id
        for vehicle_id in candidates
        if (request := active_request(state, vehicle_id)) and instant(request["departure"]) > now
    ]


def _session_owner(state, reading, signals, now):
    """Prefer a positive signal, then compatible session continuity and planned intent."""
    candidates, positive = signals.compatible, signals.positive
    previous = state["assignments"].get(reading["id"], {})
    retained = _retained_session_owner(previous, reading, candidates)
    if len(positive) == 1:
        return positive[0], RecognitionReason.SIGNAL
    if retained and not positive:
        return retained, previous.get("origin", RecognitionReason.MANUAL)
    if len(candidates) == 1:
        reason = (
            RecognitionReason.SINGLE if signals.single_configured else RecognitionReason.ELIMINATION
        )
        return candidates[0], reason
    return _remaining_owner(state, candidates, positive, now)


def _remaining_owner(state, candidates, positive, now):
    """Use a planned departure only when no live evidence prefers another vehicle."""
    if not positive:
        planned = _planned_session_candidates(state, candidates, now)
        if len(planned) == 1:
            return planned[0], RecognitionReason.PLANNED
    return None, RecognitionReason.AMBIGUOUS if candidates else RecognitionReason.CONFLICT


def recognize(state, report, now):
    """Prefer positive evidence over planned expectation and reject duplicate concurrent ownership.

    Saved assignments remain bound to their exact physical connection nonce.
    Missing status does not contradict a retained assignment. A current negative
    status does. Power only excludes impossible candidates, never identifies a
    lower-power car merely because the charger happens to draw little power.
    """
    cars = {row["id"]: row for row in state["vehicles"]}
    readings = {row["id"]: row for row in report["vehicles"]}
    evidence = VehicleEvidence(cars, readings)
    points = {row["id"]: row for row in report["points"]}
    recognized = {}
    for point in state["points"]:
        actual = points[point["id"]]
        if actual["connected"] is not True:
            continue
        signals = _candidate_signals(point["vehicle_ids"], evidence, actual["power_w"] or 0, now)
        vehicle_id, reason = _session_owner(state, actual, signals, now)
        recognized[point["id"]] = {
            "session_id": actual["session_id"],
            "vehicle_id": vehicle_id,
            "origin": reason,
            "candidates": signals.compatible,
        }
    owners = Counter(row["vehicle_id"] for row in recognized.values() if row["vehicle_id"])
    for row in recognized.values():
        if row["vehicle_id"] and owners[row["vehicle_id"]] > 1:
            row.update(vehicle_id=None, origin=RecognitionReason.AMBIGUOUS)
    return recognized
