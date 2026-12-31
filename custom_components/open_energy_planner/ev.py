"""HA-only EV readings, session identity and native virtual-device reconciliation."""

from datetime import UTC, datetime, time, timedelta
from math import isfinite
from uuid import uuid4

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import DOMAIN, projection_id
from .measurement_sources import FULL_SOC_PERCENT, HomeAssistantMeasurementSource
from .measurements import Quantity, SourceBinding
from .protocol import identifier, timestamp
from .subentries import add_grouped_entities, retire_empty_groups
from .wire_limits import MAX_API_RESPONSE_BYTES, validate_projection_size

MAX_EV_POWER_W = 100000
MAX_EV_CAPACITY_KWH = 1000
EV_CONTINUATION_TOLERANCE_W = 500
MIN_VARIABLE_CONTINUATION_POWER_W = 500
EV_STARTUP_GRACE_SECONDS = 60
SAMPLE_TIME_ATTRIBUTES = ("Last updated", "sampled_at", "sample_time", "last_updated")


def sample_attribute(state, explicit=None, *, location=False):
    """Prefer an explicit or available original sample key over HA republication time."""
    if explicit:
        return explicit
    keys = ("position_updated_at", *SAMPLE_TIME_ATTRIBUTES) if location else SAMPLE_TIME_ATTRIBUTES
    return next((key for key in keys if state and key in state.attributes), None)


def vehicle_status(hass, entity_id, now, *, location=False):
    """Return only a timestamped boolean, never GPS coordinates, zone names or provider payloads."""
    state = hass.states.get(entity_id) if entity_id else None
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    value = state.state == "home" if location else {"on": True, "off": False}.get(state.state)
    if value is None:
        return None
    attribute = sample_attribute(state, location=location)
    timestamps = _vehicle_status_timestamps(state, attribute, now)
    if timestamps is None:
        return None
    observed, reported = timestamps
    return {
        "value": value,
        "observed_at": observed.isoformat(),
        "reported_at": reported.isoformat(),
        "timestamp_kind": "device_sample" if attribute else "ha_report",
    }


def _vehicle_status_timestamps(state, attribute, now):
    """Retain an original sample and HA report time only when both are valid."""
    reported = getattr(state, "last_reported", state.last_updated)
    try:
        observed = datetime.fromisoformat(state.attributes[attribute]) if attribute else reported
        if observed.utcoffset() is None or reported.utcoffset() is None:
            return None
        observed = observed.astimezone(UTC)
        if observed > now or reported > now:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    return observed, reported


def energy_reading(hass, point, now):
    """Read the selected cumulative AC meter, preserving missing or reset values for app admission."""
    binding = SourceBinding("ev.energy." + point["id"], point["energy_entity"], Quantity.ENERGY)
    result = HomeAssistantMeasurementSource(hass.states).read((binding,), now)
    return result.readings[0] if result.ready and result.readings else None


DAYS_PER_WEEK = 7


def power_reading(hass, point, now):
    """Normalize measured AC charging power through the existing adapter, without inventing missing values."""
    binding = SourceBinding("ev.power." + point["id"], point["power_entity"], Quantity.POWER)
    result = HomeAssistantMeasurementSource(hass.states).read((binding,), now)
    return (
        result.readings[0]
        if result.ready and result.readings and result.readings[0].value >= 0
        else None
    )


def soc_reading(hass, vehicle, now):
    """Reuse timestamp-aware measurement normalization, preserving original sample/report provenance."""
    binding = SourceBinding(
        "ev.soc." + vehicle["id"],
        vehicle["soc_entity"],
        Quantity.SOC,
        timestamp_attribute=sample_attribute(
            hass.states.get(vehicle["soc_entity"]), vehicle.get("soc_timestamp_attribute")
        ),
    )
    result = HomeAssistantMeasurementSource(hass.states).read((binding,), now)
    return result.readings[0] if result.ready and result.readings else None


def _connection_session(coordinator, point_id, connected):
    """Reuse the nonce only when the last physical connection state still matches."""
    previous = coordinator.ev_sessions.get(point_id)
    if previous is not None and previous["connected"] == connected:
        return previous, False
    session = {"session_id": str(uuid4()), "connected": connected}
    coordinator.ev_sessions[point_id] = session
    return session, True


def _soc_withdrawals(coordinator, vehicle_ids):
    """Recheck a positive command only for charge points assigned to the updated SoC source."""
    projection = coordinator.projection
    for point in coordinator.ev.get("points", []):
        if point.get("vehicle_id") not in vehicle_ids:
            continue
        target = _connected_target(coordinator, point, projection)
        if target and target.power_w > 0 and command(coordinator, point) is None:
            yield point["id"]


def _continuation_withdrawals(coordinator, point_ids):
    """Withdraw early charging permission once the observed session stops qualifying."""
    for point in coordinator.ev.get("points", []):
        if point["id"] not in point_ids:
            continue
        target = _connected_target(coordinator, point, coordinator.projection)
        if (
            target
            and target.power_w > 0
            and not _continuation_allowed(coordinator, point, target, dt_util.utcnow())
        ):
            yield point["id"]


def _connection_changed(coordinator, point_id, state):
    """Rotate the session on every physical transition, even between app polls."""
    connected = {"on": True, "off": False}.get(state.state) if state else None
    _session, rotated = _connection_session(coordinator, point_id, connected)
    return rotated


def _ids_by_entity(sources):
    """Group shared physical HA entities without losing their configured owners."""
    result = {}
    for entity_id, device_id in sources:
        result.setdefault(entity_id, set()).add(device_id)
    return result


def watch_inputs(coordinator):
    """Watch local EV authority for every configured charge point and vehicle."""
    connections = tuple(
        sorted(
            (point["connected_entity"], point["id"]) for point in coordinator.ev.get("points", [])
        )
    )
    soc_sources = tuple(
        sorted((car["soc_entity"], car["id"]) for car in coordinator.ev.get("vehicles", []))
    )
    power_sources = tuple(
        sorted(
            (point["power_entity"], point["id"])
            for point in coordinator.ev.get("points", [])
            if point.get("control") in ("on_off", "variable") and point.get("power_entity")
        )
    )
    charging_sources = tuple(
        sorted(
            (vehicle["charging_entity"], vehicle["id"])
            for vehicle in coordinator.ev.get("vehicles", [])
            if vehicle.get("charging_entity")
        )
    )
    sources = (connections, soc_sources, power_sources, charging_sources)
    if sources == coordinator.ev_watch:
        return
    if coordinator.ev_cancel:
        coordinator.ev_cancel()
        coordinator.ev_cancel = None
    coordinator.ev_watch = sources
    active_points = {point_id for _, point_id in connections}
    coordinator.ev_continuation_blocks = {
        point_id: identity
        for point_id, identity in coordinator.ev_continuation_blocks.items()
        if point_id in active_points
    }
    by_connection = dict(connections)
    by_soc = _ids_by_entity(soc_sources)
    by_power = _ids_by_entity(power_sources)
    by_charging = _ids_by_entity(charging_sources)
    entities = sorted(by_connection.keys() | by_soc.keys() | by_power.keys() | by_charging.keys())
    if not entities:
        return

    @callback
    def changed(event):
        """Withdraw permission locally when a connection transitions or its car reaches target."""
        if coordinator.closed:
            return
        entity_id = event.data["entity_id"]
        point_id = by_connection.get(entity_id)
        withdrawals = set(_soc_withdrawals(coordinator, by_soc.get(entity_id, ())))
        changed_vehicles = by_charging.get(entity_id, ())
        affected_points = by_power.get(entity_id, set()) | {
            point["id"]
            for point in coordinator.ev.get("points", [])
            if point.get("vehicle_id") in changed_vehicles
        }
        withdrawals.update(_continuation_withdrawals(coordinator, affected_points))
        if withdrawals:
            coordinator.withdraw_ev_commands(withdrawals)
        if point_id and _connection_changed(coordinator, point_id, event.data.get("new_state")):
            coordinator.refresh()

    coordinator.ev_cancel = async_track_state_change_event(coordinator.hass, entities, changed)


def _vehicle_observation(hass, vehicle, now):
    """Keep real SoC timing and privacy-filtered vehicle recognition together."""
    measured = soc_reading(hass, vehicle, now)
    return {
        "id": vehicle["id"],
        "soc": measured.value if measured else None,
        "observed_at": measured.observed_at.isoformat() if measured else None,
        "reported_at": measured.reported_at.isoformat() if measured else None,
        "timestamp_kind": measured.timestamp_kind if measured else None,
        "source_timestamp_attribute": sample_attribute(
            hass.states.get(vehicle["soc_entity"]),
            vehicle.get("soc_timestamp_attribute"),
        )
        if measured
        else None,
        "connected": vehicle_status(hass, vehicle.get("connected_entity"), now),
        "charging": vehicle_status(hass, vehicle.get("charging_entity"), now),
        "home": vehicle_status(hass, vehicle.get("location_entity"), now, location=True),
    }


def _point_observation(coordinator, point, now):
    """Bind power and energy measurements to the presently observed connection."""
    state = coordinator.hass.states.get(point["connected_entity"])
    connected = {"on": True, "off": False}.get(state.state) if state else None
    session, _rotated = _connection_session(coordinator, point["id"], connected)
    measured = power_reading(coordinator.hass, point, now)
    if not _power_from_connection(state, measured):
        measured = None
    startup = _startup_report(coordinator, point["id"], session, now)
    energy = energy_reading(coordinator.hass, point, now)
    return {
        "id": point["id"],
        **session,
        **startup,
        "power_w": measured.value if measured else None,
        **({"power_reported_at": measured.reported_at.isoformat()} if measured else {}),
        "energy_kwh": energy.value if energy else None,
        "energy_observed_at": energy.observed_at.isoformat() if energy else None,
    }


def _startup_report(coordinator, point_id, session, now):
    """Report the original positive request while startup is still in progress."""
    started = getattr(coordinator, "ev_startup", {}).get(point_id)
    if (
        started
        and started[1] == session["session_id"]
        and started[2] is not None
        and started[2] <= now < started[2] + timedelta(seconds=EV_STARTUP_GRACE_SECONDS)
    ):
        return {"startup": {"vehicle_id": started[0], "started_at": started[2].isoformat()}}
    return {}


def record_requested_charging(coordinator, now):
    """Start the clock on a published off-to-on transition, retaining it across plan versions."""
    command = coordinator.projection.command
    coordinator.ev_startup = (
        {
            target.device_id: _request_start(coordinator, target, now)
            for target in command.devices
            if target.kind == "ev" and (target.power_w or 0) > 0
        }
        if command
        else {}
    )


def _request_start(coordinator, target, now):
    """Reuse the original clock or open an allowance only when charging is unconfirmed."""
    identity = target.vehicle_id, target.session_id
    existing = coordinator.ev_startup.get(target.device_id)
    if existing and existing[:2] == identity:
        return existing
    point = next(row for row in coordinator.ev["points"] if row["id"] == target.device_id)
    work = _scheduled_work(coordinator.schedule.document or {}, point)
    started = None if work and _continuation_power_matches(coordinator, point, work, now) else now
    return *identity, started


def capture(coordinator, projection, now):
    """Create a fresh nonce per physical connection and per integration boot, never guessing a car."""
    vehicles = [
        _vehicle_observation(coordinator.hass, vehicle, now)
        for vehicle in projection.get("vehicles", [])
    ]
    points = [_point_observation(coordinator, point, now) for point in projection.get("points", [])]
    return {
        "configuration_version": projection["configuration_version"],
        "at": now.isoformat(),
        "vehicles": vehicles,
        "points": points,
    }


def _finite_ev_number(value):
    """Require a finite JSON number, without accepting booleans as measurements."""
    return type(value) in (int, float) and isfinite(value)


def _valid_soc(value):
    """Accept measured or requested percentages throughout the full SoC range."""
    return _finite_ev_number(value) and 0 <= value <= FULL_SOC_PERCENT


def _validate_vehicle_estimate(row):
    """Require the original SoC source, known estimate basis and both observation clocks."""
    actual = row.get("actual")
    if actual is None:
        return
    if not isinstance(actual, dict) or actual.get("source_entity") != row["soc_entity"]:
        raise ValueError("Invalid EV SoC estimate")
    if actual.get("basis") not in ("measured", "last_known", "estimated_from_meter"):
        raise ValueError("Invalid EV SoC estimate")
    if not all(_valid_soc(actual.get(field)) for field in ("soc", "measured_soc")):
        raise ValueError("Invalid EV SoC estimate")
    timestamp(actual.get("observed_at"))
    timestamp(actual.get("estimate_updated_at"))


def _valid_recognition_source(source, domain):
    """Limit optional recognition bindings to one of the accepted HA entity domains."""
    return isinstance(source, str) and source.startswith(domain) and len(source) <= 127


def _validate_vehicle_recognition(row):
    """Validate configured recognition bindings without looking up Home Assistant state."""
    for field, domain in (
        ("connected_entity", "binary_sensor."),
        ("charging_entity", "binary_sensor."),
        ("location_entity", "device_tracker."),
    ):
        source = row.get(field)
        if source is not None and not _valid_recognition_source(source, domain):
            raise ValueError("Invalid EV recognition source")


def _valid_repeat_weekdays(weekdays):
    """Require a list of distinct integer weekday indices without coercing elements."""
    if not isinstance(weekdays, list):
        return False
    if any(type(day) is not int or not 0 <= day < DAYS_PER_WEEK for day in weekdays):
        return False
    return len(set(weekdays)) == len(weekdays)


def _validate_charging_request(request, identity):
    """Validate an optional planned request before allowing it to authorize charging."""
    if request is None:
        return
    if not isinstance(request, dict) or request.get("status") != "planned":
        raise ValueError("Invalid EV charging request")
    if request.get("vehicle_id") != identity:
        raise ValueError("Invalid EV charging request")
    identifier(request.get("id"))
    identifier(request.get("version"))
    if timestamp(request.get("ready_at")) >= timestamp(request.get("departure")):
        raise ValueError("Invalid EV request window")
    if not _valid_soc(request.get("target_soc")):
        raise ValueError("Invalid EV request target")
    if not _valid_repeat_weekdays(request.get("repeat_weekdays")):
        raise ValueError("Invalid EV repeat weekdays")


def _valid_sample_attribute(attribute):
    """Accept an omitted attribute or a bounded name for the original sample time."""
    return attribute is None or (isinstance(attribute, str) and 0 < len(attribute) <= 64)


def _validate_vehicle_settings(row):
    """Bound usable battery capacity, the optional timestamp attribute and the target SoC."""
    capacity = row.get("capacity_kwh")
    if not _finite_ev_number(capacity) or not 0 < capacity <= MAX_EV_CAPACITY_KWH:
        raise ValueError("Invalid usable EV capacity")
    if not _valid_sample_attribute(row.get("soc_timestamp_attribute")):
        raise ValueError("Invalid EV sample timestamp attribute")
    if not _valid_soc(row.get("target_soc")):
        raise ValueError("Invalid EV target SoC")


def _validate_vehicle(row, identity):
    """Check estimate, recognition sources, request and schedule in that order.

    The first invalid field raises an exception. The row is left intact.
    """
    _validate_vehicle_estimate(row)
    _validate_vehicle_recognition(row)
    _validate_charging_request(row.get("charging_request"), identity)
    timestamp(row["next_departure"])
    clock = time.fromisoformat(row["departure_time"])
    if clock.tzinfo or clock.second or clock.microsecond:
        raise ValueError("Invalid daily EV departure clock")
    _validate_vehicle_settings(row)


def _validate_point(row, maximum, vehicle_ids):
    """Check minimum watts, vehicle membership and connection state in order.

    The caller has already validated maximum watts. An invalid field raises an
    exception without modifying the row.
    """
    minimum = row.get("minimum_w")
    if type(minimum) not in (int, float) or not isfinite(minimum) or not 0 <= minimum <= maximum:
        raise ValueError("Invalid EV minimum power")
    _validate_point_membership(row, vehicle_ids)
    _validate_point_connection(row)


def _validate_point_membership(row, vehicle_ids):
    """Require an explicit allowed vehicle set and any selected vehicle to belong to it."""
    allowed = row.get("vehicle_ids")
    if not isinstance(allowed, list) or not allowed:
        raise ValueError("Invalid EV vehicle membership")
    permitted = set(allowed)
    if len(permitted) != len(allowed) or not permitted <= vehicle_ids:
        raise ValueError("Invalid EV vehicle membership")
    if row.get("vehicle_id") is not None and row["vehicle_id"] not in allowed:
        raise ValueError("Invalid EV vehicle membership")


def _validate_point_connection(row):
    """Keep 'unknown' distinct from a boolean state of a valid connection session."""
    actual = row.get("actual")
    if not isinstance(actual, dict):
        raise TypeError("Invalid EV connection projection")
    if actual:
        identifier(actual.get("session_id"))
        if actual.get("connected") is not None and type(actual["connected"]) is not bool:
            raise ValueError("Invalid EV connection state")


def _validate_device_sources(row, identities, entity_fields):
    """Admit a unique device identity and its required HA entity bindings."""
    if not isinstance(row, dict):
        raise TypeError("Invalid EV device")
    identity = identifier(row.get("id"))
    if identity in identities or not isinstance(row.get("name"), str) or len(row["name"]) > 160:
        raise ValueError("Invalid EV identity or name")
    identities.add(identity)
    for field in entity_fields:
        _validate_device_source(row.get(field), field)
    return identity


def _validate_device_source(source, field):
    """Match the exact allowed HA entity domain for the projected binding."""
    domain = "binary_sensor." if field == "connected_entity" else "sensor."
    if not isinstance(source, str) or not source.startswith(domain) or len(source) > 127:
        raise ValueError("Invalid EV source entity")


def _validate_maximum_power(row):
    """Apply the same maximum AC power bound to vehicles and charge points."""
    maximum = row.get("maximum_w")
    if not _finite_ev_number(maximum) or not 0 < maximum <= MAX_EV_POWER_W:
        raise ValueError("Invalid EV maximum power")
    return maximum


def receive(value):
    """Validate bounded app projections before dynamic entities or source reads can use them."""
    validate_projection_size(value, MAX_API_RESPONSE_BYTES)

    if (
        not isinstance(value, dict)
        or not isinstance(value.get("vehicles"), list)
        or not isinstance(value.get("points"), list)
    ):
        raise TypeError("Invalid EV projection")
    identifier(value.get("configuration_version"))
    identifier(value.get("revision"))
    vehicle_ids = _validate_projected_vehicles(value["vehicles"])
    _validate_projected_points(value["points"], vehicle_ids)
    return value


def _validate_projected_vehicles(vehicles):
    """Admit identity, EV evidence and vehicle limits before inspecting charge points."""
    vehicle_ids = {identifier(row.get("id")) for row in vehicles if isinstance(row, dict)}
    vehicle_identities = set()
    for vehicle in vehicles:
        identity = _validate_device_sources(vehicle, vehicle_identities, ("soc_entity",))
        _validate_vehicle(vehicle, identity)
        _validate_maximum_power(vehicle)
    return vehicle_ids


def _validate_projected_points(points, vehicle_ids):
    """Admit all point rows before rejecting cross-device identity or source collisions."""
    point_identities = set()
    for point in points:
        _validate_device_sources(
            point, point_identities, ("energy_entity", "power_entity", "connected_entity")
        )
        if point.get("control") not in ("read_only", "on_off", "variable"):
            raise ValueError("Invalid EV capability")
        _validate_point(point, _validate_maximum_power(point), vehicle_ids)

    if vehicle_ids & point_identities or _reuses_point_source(points):
        raise ValueError("Ambiguous EV source or virtual device identities")


def _reuses_point_source(points):
    """Reject multiple charge points claiming one meter, power or connection source."""
    return any(
        len({point[field] for point in points}) != len(points)
        for field in ("power_entity", "connected_entity", "energy_entity")
    )


def _sample_supersedes_estimate(measured, actual):
    """Accept a changed value at the anchor or a strictly newer genuine device sample."""
    if not measured:
        return False
    if not actual:
        return True
    anchor = timestamp(actual["observed_at"])
    if measured.observed_at < anchor:
        return False
    return measured.value != actual["measured_soc"] or (
        measured.timestamp_kind == "device_sample" and measured.observed_at > anchor
    )


def soc_evidence(hass, vehicle, now):
    """Use the app estimate unless a genuinely newer local sample supersedes its real anchor."""
    measured = soc_reading(hass, vehicle, now)
    actual = vehicle.get("actual")
    if _sample_supersedes_estimate(measured, actual):
        return {
            "soc": measured.value,
            "basis": "measured",
            "measured_soc": measured.value,
            "observed_at": measured.observed_at.isoformat(),
            "stored_kwh": 0,
            "estimate_updated_at": measured.observed_at.isoformat(),
        }
    return actual or {}


def _session_target(devices, point, session_id):
    """Match power permission to the same charge point, assigned vehicle and local nonce."""
    target = next(
        (row for row in devices if row.kind == "ev" and row.device_id == point["id"]),
        None,
    )
    if (
        not target
        or target.power_w is None
        or target.session_id != session_id
        or target.vehicle_id != point.get("vehicle_id")
    ):
        return None
    return target


def _request_is_current(coordinator, request, now):
    """Require the planned charging window and the schedule's matching EV revision."""
    document = getattr(getattr(coordinator, "schedule", None), "document", None)
    if not request or request.get("status") != "planned":
        return False
    if not timestamp(request["ready_at"]) <= now < timestamp(request["departure"]):
        return False
    return bool(
        document
        and document.get("ev_context", {}).get("revision") == coordinator.ev.get("revision")
    )


def _connected_target(coordinator, point, projection):
    """Match the published target to a currently connected local session without a pending write."""
    if not projection.command or getattr(coordinator, "ev_writes_pending", 0):
        return None
    local = coordinator.ev_sessions.get(point["id"], {})
    state = coordinator.hass.states.get(point["connected_entity"])
    if local.get("connected") is not True or state is None or state.state != "on":
        return None
    return _session_target(projection.command.devices, point, local.get("session_id"))


def command(coordinator, point):
    """Gate a current plan by the same car/session and current local SoC/connection, including outages."""
    target = _connected_target(coordinator, point, coordinator.projection)
    if target is None:
        return None
    vehicle = next(
        (row for row in coordinator.ev.get("vehicles", []) if row["id"] == target.vehicle_id), None
    )
    if not vehicle:
        return None
    if not _charge_allowed(coordinator, point, vehicle, target):
        return None
    return target


def _charge_allowed(coordinator, point, vehicle, target):
    """Check current charging intent, state of charge and equipment limits."""
    request = vehicle.get("charging_request")
    now = dt_util.utcnow()
    if not _request_is_current(coordinator, request, now):
        return False
    soc = soc_evidence(coordinator.hass, vehicle, now).get("soc")
    if soc is None or soc >= request["target_soc"]:
        return False
    maximum = min(point["maximum_w"], vehicle["maximum_w"])
    return (
        point["control"] != "read_only"
        and target.power_w <= maximum
        and _continuation_allowed(coordinator, point, target, now)
    )


def _continuation_allowed(coordinator, point, target, now):
    """Allow the opening grant only while its frozen session still demonstrably continues."""
    if not target.power_w:
        return True
    document = coordinator.schedule.document
    if not document:
        return False
    work = _scheduled_work(document, point)
    until = work.get("continuation_until")
    if until is None or now >= timestamp(until):
        return True
    identity = (document["plan_id"], target.session_id)
    blocks = coordinator.ev_continuation_blocks
    if blocks.get(point["id"]) == identity:
        return False
    if _startup_continues(coordinator, target, now) or _continuation_power_matches(
        coordinator, point, work, now
    ):
        return True
    blocks[point["id"]] = identity
    return False


def _scheduled_work(document, point):
    """Read the exact frozen limits and identity for the authorized charge point."""
    return next(
        (
            row
            for row in document.get("ev_context", {}).get("work", [])
            if row["point_id"] == point["id"]
        ),
        {},
    )


def _startup_continues(coordinator, target, now):
    """Continue only an already published start for the same car and physical connection."""
    original = coordinator.ev_startup.get(target.device_id)
    return bool(
        original
        and original[:2] == (target.vehicle_id, target.session_id)
        and original[2] is not None
        and original[2] <= now < original[2] + timedelta(seconds=EV_STARTUP_GRACE_SECONDS)
    )


def next_continuation_boundary(coordinator, now):
    """Refresh early grants at the ordinary start boundary."""
    document = coordinator.schedule.document or {}
    boundaries = (
        timestamp(row["continuation_until"])
        for row in document.get("ev_context", {}).get("work", [])
        if "continuation_until" in row
    )
    startup_boundaries = (
        entry[2] + timedelta(seconds=EV_STARTUP_GRACE_SECONDS)
        for entry in coordinator.ev_startup.values()
        if entry[2] is not None
    )
    return min(
        (boundary for boundary in (*boundaries, *startup_boundaries) if boundary > now),
        default=None,
    )


def _power_from_connection(connection, measured):
    """Accept an unchanged report from the current physical connection."""
    return bool(
        connection
        and connection.state == "on"
        and measured
        and measured.reported_at is not None
        and measured.reported_at >= connection.last_changed
    )


def _continuation_power_matches(coordinator, point, work, now):
    """Check session power and an optional independent vehicle charging state."""
    if point.get("control") != work["control"] or not point.get("power_entity"):
        return False
    if not _vehicle_confirms_charging(coordinator, work["vehicle_id"]):
        return False
    connection = coordinator.hass.states.get(point["connected_entity"])
    measured = power_reading(coordinator.hass, point, now)
    if not _power_from_connection(connection, measured):
        return False
    if point["control"] == "variable":
        return (
            max(work["minimum_w"], MIN_VARIABLE_CONTINUATION_POWER_W)
            <= measured.value
            <= work["maximum_w"]
        )
    return (
        measured.value > 0 and abs(measured.value - work["maximum_w"]) < EV_CONTINUATION_TOLERANCE_W
    )


def _vehicle_confirms_charging(coordinator, vehicle_id):
    """Use a configured vehicle charging sensor as an independent local veto."""
    vehicle = next(
        (row for row in coordinator.ev.get("vehicles", []) if row["id"] == vehicle_id), {}
    )
    entity_id = vehicle.get("charging_entity")
    if not entity_id:
        return True
    state = coordinator.hass.states.get(entity_id)
    return state is not None and state.state == "on"


def _sync_device_name(hass, entry, row):
    """Keep the virtual device name aligned with the canonical app configuration."""
    registry = dr.async_get(hass)
    identifier = (DOMAIN, projection_id(entry) + "_ev_" + row["id"])
    device = registry.async_get_device_by_identifier(identifier, entry.entry_id)
    if device and device.name != row["name"]:
        registry.async_update_device(device.id, name=row["name"])


def register_entities(hass, entry, add, definitions):
    """Reconcile the native entities for this platform, preserving stable device/registry identities."""
    coordinator = entry.runtime_data
    entities, removing = {}, set()

    async def remove(key, entity):
        """Remove withdrawn entities before allowing a replacement with the same stable ID."""
        registry = er.async_get(hass)
        registered = registry.async_get(entity.entity_id)
        device_id = registered.device_id if registered else None
        await entity.async_remove()
        if registry.async_get(entity.entity_id):
            registry.async_remove(entity.entity_id)
        if device_id and not er.async_entries_for_device(registry, device_id):
            devices = dr.async_get(hass)
            if devices.async_get(device_id):
                devices.async_remove_device(device_id)
        entities.pop(key, None)
        removing.discard(key)
        update()
        retire_empty_groups(coordinator)

    @callback
    def update():
        """Reflect app configuration only. No physical HA devices are created or modified."""
        desired = {
            (kind, row["id"], key): (row, factory)
            for kind, key, factory in definitions
            for row in coordinator.ev.get(kind, [])
        }
        additions = []
        for key, (row, factory) in desired.items():
            _sync_device_name(hass, coordinator.entry, row)
            if key not in entities and key not in removing:
                entities[key] = factory(coordinator, key[0], row, key[2])
                additions.append(entities[key])
        if additions:
            add_grouped_entities(coordinator, add, additions)
        for key, entity in list(entities.items()):
            if key not in desired and key not in removing:
                removing.add(key)
                entry.async_create_task(hass, remove(key, entity), "Remove EV entity")

    entry.async_on_unload(coordinator.subscribe(update))
    update()
