"""Check local EV projection admission and precedence of newer actual measurements."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.open_energy_planner import ev
from custom_components.open_energy_planner.measurements import Measurement
from tests.app.ev.support.devices import settings

NOW = datetime(2026, 10, 26, 12, tzinfo=UTC)


def vehicle_projection():
    """Build a complete synthetic vehicle and wallbox projection."""
    projection = {**settings(), "configuration_version": "configuration", "revision": "revision"}
    departure = (NOW + timedelta(hours=1)).isoformat()
    for vehicle in projection["vehicles"]:
        vehicle.update(name="Synthetic car", next_departure=departure)
    for point in projection["points"]:
        point.update(name="Synthetic wallbox", actual={})
    return projection


@pytest.mark.parametrize(
    "value, kind, observed, expected",
    [
        (None, None, None, 65),
        (50, "ha_report", NOW, 65),
        (80, "ha_report", NOW, 80),
        (50, "device_sample", NOW, 50),
        (80, "device_sample", NOW - timedelta(days=2), 65),
    ],
)
def test_effective_soc_uses_estimate_unless_real_local_sample_supersedes_it(
    monkeypatch, value, kind, observed, expected
):
    """An unavailable or republished anchor retains 65%. A newer actual 80% stops below-target permission."""
    vehicle = {
        "actual": {
            "soc": 65,
            "measured_soc": 50,
            "observed_at": (NOW - timedelta(days=1)).isoformat(),
        }
    }
    reading = (
        SimpleNamespace(value=value, timestamp_kind=kind, observed_at=observed)
        if value is not None
        else None
    )
    monkeypatch.setattr(ev, "soc_reading", lambda *_args: reading)
    assert ev.soc_evidence(None, vehicle, NOW)["soc"] == expected


def test_vehicle_status_keeps_original_time_without_private_location():
    """Only Home/Away and original provider sample timestamps cross the app boundary."""
    old = NOW - timedelta(days=1)
    state = SimpleNamespace(
        state="home",
        attributes={"position_updated_at": old.isoformat(), "latitude": 12, "longitude": 34},
        last_updated=NOW,
        last_reported=NOW,
    )
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: state))
    result = ev.vehicle_status(hass, "device_tracker.synthetic_car", NOW, location=True)
    assert result == {
        "value": True,
        "observed_at": old.isoformat(),
        "reported_at": NOW.isoformat(),
        "timestamp_kind": "device_sample",
    }


@pytest.mark.parametrize(
    "position_updated_at,reported",
    [
        ("2026-10-26T11:00:00", NOW),
        ("2026-10-26T12:00:01+00:00", NOW),
        ("2026-10-26T11:00:00+00:00", NOW + timedelta(seconds=1)),
    ],
)
def test_vehicle_status_rejects_bad_original_or_report_timestamps(position_updated_at, reported):
    """Do not replace an invalid location sample or HA report with capture time."""
    state = SimpleNamespace(
        state="home",
        attributes={"position_updated_at": position_updated_at},
        last_updated=NOW,
        last_reported=reported,
    )
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: state))

    assert ev.vehicle_status(hass, "device_tracker.synthetic_car", NOW, location=True) is None


@pytest.mark.parametrize("seconds_since_power_report", [30, 60, None])
def test_capture_preserves_meter_observation_time(monkeypatch, seconds_since_power_report):
    """Retain the original meter clocks and reject power that cannot belong to this session."""
    observed = NOW - timedelta(minutes=1)
    last_connected = NOW - timedelta(seconds=45)
    reported = (
        NOW - timedelta(seconds=seconds_since_power_report)
        if seconds_since_power_report is not None
        else None
    )
    energy = Measurement("ev.energy.point", "sensor.synthetic_energy", 100, "kWh", observed)
    power = Measurement("ev.power.point", "sensor.synthetic_power", 7200, "W", observed, reported)
    monkeypatch.setattr(ev, "energy_reading", lambda *_args: energy)
    monkeypatch.setattr(ev, "power_reading", lambda *_args: power)
    connection = SimpleNamespace(state="on", last_changed=last_connected)
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _entity: connection)),
        ev_sessions={},
    )
    point = {"id": "point", "connected_entity": "binary_sensor.synthetic_plug"}
    captured = ev.capture(coordinator, {"configuration_version": "version", "points": [point]}, NOW)
    (reading,) = captured["points"]
    assert reading["energy_kwh"] == 100
    assert reading["energy_observed_at"] == observed.isoformat()
    assert captured["at"] == NOW.isoformat()
    if seconds_since_power_report == 30:
        assert reading["power_w"] == 7200
        assert reading["power_reported_at"] == reported.isoformat()
    else:
        assert reading["power_w"] is None
        assert "power_reported_at" not in reading


@pytest.mark.parametrize(
    "field, value",
    [
        ("soc", True),
        ("soc", float("nan")),
        ("soc", 101),
        ("source_entity", "sensor.other_car"),
        ("basis", "unproven"),
        ("observed_at", "invalid"),
    ],
)
def test_projection_rejects_invalid_soc_before_command_admission(field, value):
    """Nonfinite, misbound and malformed app estimates cannot enter native command state."""
    projection = vehicle_projection()
    actual = {
        "source_entity": "sensor.car_soc",
        "basis": "last_known",
        "soc": 50,
        "measured_soc": 50,
        "observed_at": NOW.isoformat(),
        "estimate_updated_at": NOW.isoformat(),
    }
    actual[field] = value
    projection["vehicles"][0]["actual"] = actual
    with pytest.raises((ValueError, TypeError)):
        ev.receive(projection)


@pytest.mark.parametrize(
    ("field", "value", "issue"),
    [
        ("connected_entity", "sensor.synthetic_plug", "Invalid EV recognition source"),
        ("location_entity", "device_tracker." + "x" * 113, "Invalid EV recognition source"),
        ("departure_time", "07:00:01", "Invalid daily EV departure clock"),
        ("departure_time", "07:00+02:00", "Invalid daily EV departure clock"),
        ("capacity_kwh", 0, "Invalid usable EV capacity"),
        ("capacity_kwh", 1001, "Invalid usable EV capacity"),
        ("soc_timestamp_attribute", "", "Invalid EV sample timestamp attribute"),
        ("soc_timestamp_attribute", "x" * 65, "Invalid EV sample timestamp attribute"),
        ("target_soc", True, "Invalid EV target SoC"),
    ],
)
def test_projection_rejects_invalid_vehicle_metadata(field, value, issue):
    """Reject invalid bindings or settings before a configuration can publish EV commands."""
    projection = vehicle_projection()
    projection["vehicles"][0][field] = value
    original = deepcopy(projection)
    with pytest.raises(ValueError, match=f"^{issue}$"):
        ev.receive(projection)
    assert projection == original


@pytest.mark.parametrize(
    ("field", "value", "issue"),
    [
        (None, None, None),
        ("status", "waiting", "Invalid EV charging request"),
        ("vehicle_id", "different_car", "Invalid EV charging request"),
        ("version", "", "Invalid identifier"),
        ("ready_at", (NOW + timedelta(hours=1)).isoformat(), "Invalid EV request window"),
        ("target_soc", 101, "Invalid EV request target"),
        ("repeat_weekdays", None, "Invalid EV repeat weekdays"),
        ("repeat_weekdays", [False], "Invalid EV repeat weekdays"),
        ("repeat_weekdays", [0, 0], "Invalid EV repeat weekdays"),
        ("repeat_weekdays", [7], "Invalid EV repeat weekdays"),
        ("repeat_weekdays", [[]], "Invalid EV repeat weekdays"),
    ],
)
def test_projection_checks_planned_request_before_vehicle_settings(field, value, issue):
    """Keep a valid request unchanged and report a malformed request before invalid vehicle settings."""
    projection = vehicle_projection()
    vehicle = projection["vehicles"][0]
    request = {
        "id": "request",
        "version": "request-version",
        "status": "planned",
        "vehicle_id": vehicle["id"],
        "ready_at": NOW.isoformat(),
        "departure": vehicle["next_departure"],
        "target_soc": 100,
        "repeat_weekdays": [0, 6],
    }
    vehicle["charging_request"] = request
    vehicle["actual"] = {
        "source_entity": vehicle["soc_entity"],
        "basis": "estimated_from_meter",
        "soc": 100,
        "measured_soc": 0,
        "observed_at": (NOW - timedelta(hours=1)).isoformat(),
        "estimate_updated_at": NOW.isoformat(),
    }
    if field is not None:
        request[field] = value
        vehicle["capacity_kwh"] = 0
    original = deepcopy(projection)
    if issue is None:
        assert ev.receive(projection) is projection
    else:
        with pytest.raises(ValueError, match=f"^{issue}$"):
            ev.receive(projection)
    assert projection == original


def test_projection_checks_point_capability_before_power_and_membership():
    """Report the first invalid point field in the established validation order."""
    projection = vehicle_projection()
    point = projection["points"][0]
    point.update(name="Synthetic wallbox", control="unsupported", maximum_w=0, vehicle_ids=[])
    with pytest.raises(ValueError, match="Invalid EV capability"):
        ev.receive(projection)
    point["control"] = "variable"
    with pytest.raises(ValueError, match="Invalid EV maximum power"):
        ev.receive(projection)
    point["maximum_w"] = 10000
    with pytest.raises(ValueError, match="Invalid EV vehicle membership"):
        ev.receive(projection)


@pytest.mark.parametrize("binding", ["energy_entity", "power_entity", "connected_entity"])
def test_projection_rejects_reuse_of_a_physical_source(binding):
    """Two otherwise valid charge points cannot publish the same physical measurement source."""
    projection = vehicle_projection()
    first = projection["points"][0]
    second = {
        **first,
        "id": "second-point",
        "energy_entity": "sensor.second_energy",
        "power_entity": "sensor.second_power",
        "connected_entity": "binary_sensor.second_plug",
    }
    second[binding] = first[binding]
    projection["points"].append(second)
    original = deepcopy(projection)

    with pytest.raises(ValueError, match="Ambiguous EV source or virtual device identities"):
        ev.receive(projection)

    assert projection == original
