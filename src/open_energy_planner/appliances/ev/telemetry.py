"""Retain real SoC anchors and session-owned cumulative charging energy in the active database."""

from copy import deepcopy

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.ev.model import (
    charging_profile,
    delivered_power,
    delivery_points,
)
from open_energy_planner.core.electrical import THREE_PHASE_COUNT
from open_energy_planner.core.units import FULL_SOC_PERCENT, SECONDS_PER_HOUR, WATTS_PER_KW

TELEMETRY_KEY = "ev-telemetry.json"
ENERGY_TOLERANCE_KWH = 0.01
POWER_TOLERANCE_FRACTION = 0.1
MEASURED_SOC_MAX_AGE_SECONDS = 300


def empty_telemetry():
    """Return a bounded current pointer, separate from immutable user-intent history."""
    return {"vehicles": {}, "sessions": {}}


def configure_telemetry(previous, before, after):
    """Keep same-source physical-session facts when editing unrelated vehicle preferences."""
    updated = deepcopy(previous)
    cars = {car["id"]: car for car in after["vehicles"]}
    unchanged = {
        car["id"]: cars[car["id"]]
        for car in before["vehicles"]
        if car["id"] in cars and car["soc_entity"] == cars[car["id"]]["soc_entity"]
    }
    updated["vehicles"] = _retain_vehicle_evidence(updated["vehicles"], unchanged)
    old_points = {point["id"]: point for point in before["points"]}
    sessions = {}
    for point in after["points"]:
        old_point = old_points.get(point["id"])
        session = updated["sessions"].get(point["id"])
        if old_point is None or session is None:
            continue
        if point["connected_entity"] != old_point["connected_entity"]:
            continue
        session["request_ids"] = _supported_session_requests(session, cars)
        _reconcile_session_sources(session, point, old_point, unchanged)
        sessions[point["id"]] = session
    updated["sessions"] = sessions
    return updated


def _retain_vehicle_evidence(evidence_by_vehicle, cars):
    """Keep anchors whose configured vehicle and SoC entity still match."""
    return {
        vehicle_id: evidence
        for vehicle_id, evidence in evidence_by_vehicle.items()
        if vehicle_id in cars and evidence["source_entity"] == cars[vehicle_id]["soc_entity"]
    }


def _supported_session_requests(session, cars):
    """Keep request references only for vehicles still configured."""
    return {
        vehicle_id: request_id
        for vehicle_id, request_id in session["request_ids"].items()
        if vehicle_id in cars
    }


def _reconcile_session_sources(session, point, old_point, unchanged_cars):
    """Invalidate evidence that depends on a changed SoC, meter or power source."""
    if session["vehicle_id"] not in unchanged_cars:
        session.update(vehicle_id=None, attributed_at=None)
    if session["credited_vehicle_id"] not in unchanged_cars:
        session.update(credited_vehicle_id=None, credited_kwh=0.0)
    if any(
        point.get(field) != old_point.get(field)
        for field in ("energy_entity", "power_entity", "phase")
    ):
        session.update(
            energy_entity=point["energy_entity"],
            energy_kwh=None,
            vehicle_id=None,
            attributed_at=None,
        )


def _credit_starts_at(checkpoint, evidence):
    """Find when both the session attribution and measured SoC support meter credit."""
    return max(instant(checkpoint["attributed_at"]), instant(evidence["observed_at"]))


def _retain_unchanged_meter_time(checkpoint, previous_session, evidence, reading):
    """Keep an equal counter's time unless a real observation establishes usable attribution."""
    energy = reading.get("energy_kwh")
    if energy is None or energy != previous_session.get("energy_kwh"):
        return
    baseline_at = previous_session["energy_at"]
    observed_at = reading.get("energy_observed_at")
    if observed_at and evidence:
        credit_from = _credit_starts_at(checkpoint, evidence)
        if instant(baseline_at) < credit_from <= instant(observed_at):
            return
    checkpoint["energy_at"] = baseline_at


def _apply_meter_delta(checkpoint, previous_session, evidence, profile):
    """Advance a continuous meter checkpoint and credit only provable delivered energy.

    The checkpoint and vehicle evidence belong to the caller's detached copy.
    Missing, reset and implausible readings affect the checkpoint without adding energy.
    """
    baseline_at = previous_session["energy_at"]
    current_energy = checkpoint["energy_kwh"]
    previous_energy = previous_session.get("energy_kwh")
    if current_energy is None:
        checkpoint.update(
            energy_kwh=previous_energy,
            energy_at=baseline_at,
            energy_issue="meter_unavailable",
        )
        return
    if previous_energy is None or not evidence:
        return
    maximum, stages, _ = profile
    if not (interval := _validated_meter_interval(checkpoint, previous_session, maximum)):
        return
    baseline, hours, delta = interval
    if baseline < _credit_starts_at(checkpoint, evidence):
        return
    useful = _usable_meter_credit(delta, hours, maximum, stages)
    evidence["stored_kwh"] += useful
    evidence["estimate_updated_at"] = checkpoint["at"]
    checkpoint["credited_kwh"] += useful


def _validated_meter_interval(checkpoint, previous_session, maximum):
    """Return a creditable interval and maintain the meter baseline.

    Older samples restore the previous baseline. Same-time and newer samples
    keep the current baseline, including resets and implausible jumps without
    energy credit.
    """
    delta = checkpoint["energy_kwh"] - previous_session["energy_kwh"]
    baseline_at = previous_session["energy_at"]
    baseline = instant(baseline_at)
    hours = (instant(checkpoint["energy_at"]) - baseline).total_seconds() / SECONDS_PER_HOUR
    if hours < 0:
        checkpoint.update(
            energy_kwh=previous_session["energy_kwh"],
            energy_at=baseline_at,
            energy_issue="meter_discontinuity",
        )
        return None
    limit = maximum * hours / WATTS_PER_KW
    issue = _forward_meter_issue(delta, limit)
    if issue is not None:
        checkpoint["energy_issue"] = issue
        return None
    if delta > 0 and hours > 0:
        return baseline, hours, delta
    return None


def _forward_meter_issue(delta, limit):
    """Identify a reset or implausible forward reading without allocating a credit."""
    if delta < 0:
        return "meter_reset"
    if delta > limit * (1 + POWER_TOLERANCE_FRACTION) + ENERGY_TOLERANCE_KWH:
        return "meter_discontinuity"
    return None


def _usable_meter_credit(delta, hours, maximum, stages):
    """Apply the configured vehicle curve to actual AC energy at the measured average power."""
    average_w = min(maximum, delta * WATTS_PER_KW / hours)
    points = delivery_points(stages)
    return delta * delivered_power(average_w, points) / average_w


def _advance_meter(checkpoint, previous, evidence, reading, car, charger, connection):
    """Credit a whole interval against its retained wiring and advance the baseline."""
    baseline_connection = previous.get("meter_connection_phases", connection)
    profile = charging_profile(car, charger, baseline_connection) if evidence else None
    _apply_meter_delta(checkpoint, previous, evidence, profile)
    _retain_unchanged_meter_time(checkpoint, previous, evidence, reading)
    if charger.get("phase") and checkpoint["energy_at"] == previous["energy_at"]:
        checkpoint["meter_connection_phases"] = baseline_connection


def update_telemetry(previous, state, report, *, connection_phases=THREE_PHASE_COUNT):
    """Apply each real sample or meter delta once, never a plan's predicted energy.

    New real SoC replaces the estimate. Only whole meter intervals after that sample count.
    An unchanged value with only a newer HA publication time is not a new sample.
    Counter resets, source changes and new connection nonces establish baselines
    instead of attributing an unproved delta to a vehicle. The original sample
    remains available even when a later capture has no usable SoC.
    """
    updated = deepcopy(previous)
    cars = {row["id"]: row for row in state["vehicles"]}
    vehicles = _retain_vehicle_evidence(updated["vehicles"], cars)
    updated["vehicles"] = vehicles
    new_samples = _observe_vehicle_samples(vehicles, cars, report)
    chargers = {row["id"]: row for row in state["points"]}
    sessions = {}
    for reading in report["points"]:
        point_id = reading["id"]
        previous_session = updated["sessions"].get(point_id, {})
        assignment = state["assignments"].get(point_id, {})
        charger = chargers[point_id]
        checkpoint, continuous = _session_checkpoint(
            reading, previous_session, assignment, charger, report["at"]
        )
        _reconcile_session_credit(checkpoint, vehicles, new_samples)
        if charger.get("phase"):
            checkpoint["meter_connection_phases"] = connection_phases
        if continuous:
            vehicle_id = checkpoint["vehicle_id"]
            _advance_meter(
                checkpoint,
                previous_session,
                vehicles.get(vehicle_id),
                reading,
                cars.get(vehicle_id),
                charger,
                connection_phases,
            )
        sessions[point_id] = checkpoint
    updated["sessions"] = sessions
    return updated


def _observe_vehicle_samples(vehicles, cars, report):
    """Replace SoC anchors only with new evidence and return the vehicles that were reset."""
    new_samples = set()
    for reading in report["vehicles"]:
        if reading["soc"] is None:
            continue
        vehicle_id = reading["id"]
        old = vehicles.get(vehicle_id)
        if old is not None:
            observed_at = instant(reading["observed_at"])
            previous_at = instant(old["observed_at"])
            if observed_at < previous_at:
                continue
            if reading["soc"] == old["measured_soc"] and (
                reading["timestamp_kind"] != "device_sample" or observed_at == previous_at
            ):
                continue
        vehicles[vehicle_id] = {
            **{
                field: reading.get(field)
                for field in (
                    "observed_at",
                    "reported_at",
                    "timestamp_kind",
                    "source_timestamp_attribute",
                )
            },
            "source_entity": cars[vehicle_id]["soc_entity"],
            "measured_soc": reading["soc"],
            "stored_kwh": 0.0,
            "estimate_updated_at": report["at"],
        }
        new_samples.add(vehicle_id)
    return new_samples


def linked_vehicle(reading, assignment):
    """Bind observation only to an explicitly connected and matching assigned session."""
    if reading.get("connected") is not True:
        return None
    if assignment.get("session_id") != reading["session_id"]:
        return None
    return assignment.get("vehicle_id")


def _same_meter_attribution(previous_session, vehicle_id, energy_entity):
    """An uninterrupted meter interval requires the same vehicle and physical meter."""
    if vehicle_id is None:
        return False
    return (previous_session.get("vehicle_id"), previous_session.get("energy_entity")) == (
        vehicle_id,
        energy_entity,
    )


def _retained_session_credit(previous_session, same_session):
    """Transfer old credits and requests only within the same connection lifecycle."""
    if not same_session:
        return {"credited_vehicle_id": None, "credited_kwh": 0.0, "request_ids": {}}
    return {
        "credited_vehicle_id": previous_session.get("credited_vehicle_id"),
        "credited_kwh": previous_session.get("credited_kwh", 0.0),
        "request_ids": deepcopy(previous_session["request_ids"]),
    }


def _session_checkpoint(reading, previous_session, assignment, charger, captured_at):
    """Build a detached checkpoint and identify intervals from the same meter and attribution."""
    session_id = reading["session_id"]
    vehicle_id = linked_vehicle(reading, assignment)
    same_session = previous_session.get("session_id") == session_id
    continuous = same_session and _same_meter_attribution(
        previous_session, vehicle_id, charger["energy_entity"]
    )
    attributed_at = captured_at if vehicle_id else None
    if continuous:
        attributed_at = previous_session["attributed_at"]
    return {
        "session_id": session_id,
        "vehicle_id": vehicle_id,
        "attributed_at": attributed_at,
        "energy_entity": charger["energy_entity"],
        "energy_kwh": reading.get("energy_kwh"),
        "energy_at": reading.get("energy_observed_at") or captured_at,
        "at": captured_at,
        **_retained_session_credit(previous_session, same_session),
        "energy_issue": None,
    }, continuous


def _reconcile_session_credit(checkpoint, vehicles, new_samples):
    """Keep proven credit through identity loss and undo it once on positive reassignment."""
    old_vehicle = checkpoint["credited_vehicle_id"]
    vehicle_id = checkpoint["vehicle_id"]
    credited = checkpoint["credited_kwh"]
    if old_vehicle in new_samples:
        credited = 0.0
    if old_vehicle and vehicle_id and old_vehicle != vehicle_id:
        old_evidence = vehicles.get(old_vehicle)
        if old_evidence:
            old_evidence["stored_kwh"] = max(0.0, old_evidence["stored_kwh"] - credited)
        credited = 0.0
    checkpoint["credited_vehicle_id"] = vehicle_id or old_vehicle
    checkpoint["credited_kwh"] = credited


def vehicle_estimates(telemetry, vehicles, now):
    """Expose estimates with original source age and explicit unobserved-driving limitations."""
    results = {}
    for vehicle in vehicles:
        evidence = telemetry["vehicles"].get(vehicle["id"])
        if not evidence or evidence["source_entity"] != vehicle["soc_entity"]:
            continue
        estimated = min(
            FULL_SOC_PERCENT,
            evidence["measured_soc"]
            + evidence["stored_kwh"] * FULL_SOC_PERCENT / vehicle["capacity_kwh"],
        )
        age = max(0, (now - instant(evidence["observed_at"])).total_seconds())
        basis = (
            "estimated_from_meter"
            if evidence["stored_kwh"] > 0
            else "last_known"
            if age > MEASURED_SOC_MAX_AGE_SECONDS
            else "measured"
        )
        results[vehicle["id"]] = {
            "id": vehicle["id"],
            "soc": estimated,
            **evidence,
            "basis": basis,
            "sample_age_seconds": age,
        }
    return results
