"""Measured calibration evidence, deadline policy and independent physical dispatch checks."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

import highspy
import pytest
from sqlalchemy import create_engine

from open_energy_planner.appliances.ev.model import EVWork, refine
from open_energy_planner.installation.calibration import (
    BatteryCalibration,
    forecast_hold_end,
)
from open_energy_planner.installation.model import (
    BatteryState,
    Installation,
    InstallationProblem,
    InstalledBattery,
    PVUnit,
)
from open_energy_planner.installation.storage import parse
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.highs import calibration as calibration_adapter
from open_energy_planner.optimization.adapters.highs.calibration import prioritize_calibration
from open_energy_planner.optimization.adapters.highs.installation import InstallationModelFactory
from open_energy_planner.optimization.domain import Battery, Interval, Status
from open_energy_planner.solar.calculation.model import SolarConfiguration, SolarInverter
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA
from tests.app.forecast.support.basis import forecast_basis

NOW = datetime(2026, 11, 1, tzinfo=UTC)


def problem(*, mandatory=False, interval_count=2, grid_import_limit_w=4000):
    """Specify lossless quarters independently: 4 kW stores 1 kWh in each quarter."""
    return InstallationProblem(
        tuple(
            Interval(NOW + timedelta(minutes=15 * index), 0.25, 10 if index == 0 else 0, 0)
            for index in range(interval_count)
        ),
        (SolarInverter("inv", 4000, 1),),
        (
            BatteryState(
                "battery",
                "inv",
                Battery(2, 0, minimum_kwh=1, charge_limit_w=4000, recover_reserve=mandatory),
            ),
        ),
        (),
        grid_import_limit_w,
        4000,
    )


@pytest.fixture
def tracker():
    """Use real durable JSON documents without importing a Home Assistant framework."""
    engine = create_engine("sqlite://")
    SCHEMA.create_all(engine)
    ledger = BatteryCalibration(SqlDocuments(engine, "installation"))
    yield ledger
    engine.dispose()


def configured(tracker, **changes):
    """Enable one independent 2 kWh battery with an explicit synthetic clock."""
    battery = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        calibration_enabled=True,
        **changes,
    )
    definition = Installation("sensor.grid", 4000, 4000, problem().inverters, (battery,))
    rows = tracker.configured(definition, NOW)
    tracker.write(rows)
    tracker.install(rows)
    return definition, battery


def observation(at, soc=100, power=0, *, present=True):
    """Provide normalized terminal discharge-positive captures, never predicted plan energy."""
    readings = (
        tuple(
            SimpleNamespace(
                key=f"battery.battery.{key}",
                entity_id=entity,
                value=value,
                unit=unit,
                timestamp_kind="ha_state",
                observed_at=at,
            )
            for key, entity, value, unit in (
                ("soc", "sensor.soc", soc, "%"),
                ("power", "sensor.power", power, "W"),
            )
        )
        if present
        else ()
    )
    return SimpleNamespace(captured_at=at, readings=readings)


def wire_observation(settings, at, *, sampled_at, timestamp_kind="device_sample"):
    """Parse real wire/config contracts while varying explicit device sample times independently of fresh captures."""
    from open_energy_planner.home_assistant.observation_wire import (
        parse_configuration,
        parse_report,
    )
    from open_energy_planner.installation.storage import sources

    configuration = parse_configuration(
        {
            "bindings": [
                {
                    "key": binding.key,
                    "entity_id": binding.entity_id,
                    "quantity": binding.quantity,
                    **(
                        {"timestamp_attribute": "sampled_at"}
                        if binding.key.startswith("battery.") and timestamp_kind == "device_sample"
                        else {}
                    ),
                }
                for binding in sources(settings).bindings
            ]
        },
        revision=settings.version,
    )
    return parse_report(
        {
            "config_revision": settings.version,
            "captured_at": at.isoformat(),
            "issues": [],
            "readings": [
                {
                    "key": binding.key,
                    "entity_id": binding.entity_id,
                    "value": 100 if binding.quantity == "soc" else 0,
                    "unit": "%" if binding.quantity == "soc" else "W",
                    "timestamp_kind": timestamp_kind
                    if binding.key.startswith("battery.")
                    else "ha_state",
                    "observed_at": sampled_at.get(binding.key, at).isoformat(),
                    "reported_at": at.isoformat(),
                }
                for binding in configuration.bindings
            ],
        },
        configuration,
        at,
    )


def continuous_hold(tracker, settings, start, *, duration_minutes=180, soc=98):
    """Bridge the whole hold with five-minute captures, retaining all continuity checks."""
    tracker.observe(settings, observation(start))
    for minute in range(5, duration_minutes + 1, 5):
        tracker.observe(settings, observation(start + timedelta(minutes=minute), soc=soc))


def test_defaults_and_disabled_record_preserve_existing_settings():
    """Calibration is opt-in, defaults to 14 days/3 hours and does not change old disabled hashes."""
    battery = InstalledBattery("battery", "inv", "sensor.soc", "sensor.power", 2, 4000, 4000)
    settings = Installation("sensor.grid", 4000, 4000, problem().inverters, (battery,))
    assert not battery.calibration_enabled
    assert battery.calibration_interval_days == 14
    assert battery.calibration_hold_hours == 3
    assert not any(key.startswith("calibration") for key in settings.record()["batteries"][0])
    assert parse(json.loads(json.dumps(settings.record()))) == settings


@pytest.mark.parametrize(
    "changes",
    [
        {"calibration_enabled": 1},
        {"calibration_interval_days": 0},
        {"calibration_interval_days": 14.5},
        {"calibration_interval_days": True},
        {"calibration_interval_days": 181},
        {"calibration_hold_hours": 0},
        {"calibration_hold_hours": float("nan")},
        {"calibration_hold_hours": 25},
        {"charge_limit_w": 0, "calibration_enabled": True},
    ],
)
def test_invalid_calibration_settings_are_rejected(changes):
    """Only bounded explicit policies with charging capability can enter the installation."""
    fields = {
        "device_id": "battery",
        "inverter_id": "inv",
        "soc_entity": "sensor.soc",
        "power_entity": "sensor.power",
        "capacity_kwh": 2,
        "charge_limit_w": 4000,
        "discharge_limit_w": 4000,
    }
    with pytest.raises((TypeError, ValueError)):
        InstalledBattery(**{**fields, **changes})


@pytest.mark.parametrize(
    ("changes", "error_type", "message"),
    [
        (
            {"energy_entity": "sensor.battery", "charge_energy_entity": "sensor.battery"},
            ValueError,
            "Battery charge and discharge meters must differ",
        ),
        ({"power_entity": "switch.inverter"}, ValueError, "Battery measurements require sensors"),
        ({"recover_reserve": 1}, TypeError, "Reserve recovery must be boolean"),
        ({}, TypeError, "Calibration permission must be boolean"),
    ],
)
def test_battery_source_and_permission_errors_precede_invalid_calibration(
    changes, error_type, message
):
    """A more immediate source or permission error remains the first diagnostic."""
    original = InstalledBattery("battery", "inv", "sensor.soc", "sensor.power", 2, 4000, 4000)
    with pytest.raises(error_type) as error:
        replace(original, calibration_enabled=1, calibration_interval_days=0, **changes)
    assert str(error.value) == message


@pytest.mark.parametrize("interval_days", [1, 14, 180])
def test_selected_interval_sets_the_target_and_planning_opening(tracker, interval_days):
    """The chosen interval survives serialization and opens planning one day before the target."""
    settings, battery = configured(tracker, calibration_interval_days=interval_days)
    assert parse(json.loads(json.dumps(settings.record()))) == settings
    assert tracker.due_at(battery) == NOW + timedelta(days=interval_days)
    restored = BatteryCalibration(tracker.documents)
    assert restored.issue is None
    assert restored.due_at(battery) == NOW + timedelta(days=interval_days)
    opening = restored.due_at(battery) - timedelta(hours=24)
    assert restored.directive(battery, opening - timedelta(seconds=1)) == (False, None)
    assert restored.directive(battery, opening) == (True, None)


@pytest.mark.parametrize("timestamp_key", ["enabled_at", "completed_at", "hold_started_at"])
def test_unrepresentable_ledger_deadline_is_unreadable(tracker, timestamp_key):
    """Restoration rejects overflowing schedule and hold deadlines before any UI or planner read."""
    _settings, battery = configured(tracker)
    rows = tracker.configured(_settings, NOW)
    rows["battery"][timestamp_key] = "9999-12-31T23:59:59+00:00"
    if timestamp_key != "enabled_at":
        rows["battery"]["observed_at"] = rows["battery"][timestamp_key]
    tracker.write(rows)
    restored = BatteryCalibration(tracker.documents)
    assert restored.issue == "battery_calibration_unreadable"
    assert restored.document(battery, NOW) == {"status": "unavailable"}


@pytest.mark.parametrize(
    "body",
    [
        {"schema": 1, "batteries": {}, "extra": True},
        {"schema": True, "batteries": {}},
        {"schema": 1, "batteries": []},
        {"schema": 1, "batteries": {"battery": {"definition": []}}},
    ],
    ids=["extra-envelope-field", "boolean-schema", "non-mapping-batteries", "incomplete-row"],
)
def test_restore_rejects_incompatible_calibration_ledger_shapes(tracker, body):
    """An incompatible stored envelope or row cannot install partial progress."""
    tracker.documents.write("battery-calibration.json", body)
    restored = BatteryCalibration(tracker.documents)
    assert restored.issue == "battery_calibration_unreadable"
    assert restored.state == restored.persisted == {}


@pytest.mark.parametrize(
    ("position", "value"),
    [
        (0, None),
        (1, False),
        (2, 1),
        (3, 0),
        (3, True),
        (3, -1),
        (4, 181),
        (4, True),
        (5, True),
        (5, 0.125),
    ],
    ids=[
        "soc-binding",
        "power-binding",
        "direction-type",
        "zero-capacity",
        "boolean-capacity",
        "negative-capacity",
        "long-interval",
        "boolean-interval",
        "boolean-hold",
        "short-hold",
    ],
)
def test_restore_rejects_invalid_calibration_policy_fields(tracker, position, value):
    """Saved policy fields must still denote a valid battery definition on restart."""
    settings, _battery = configured(tracker)
    rows = tracker.configured(settings, NOW)
    rows["battery"]["definition"][position] = value
    tracker.write(rows)

    restored = BatteryCalibration(tracker.documents)
    assert restored.issue == "battery_calibration_unreadable"
    assert restored.state == restored.persisted == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"definition": ["sensor.soc", "sensor.power", False, 2, 14, 25]},
        {"completed_at": "2026-10-31T23:59:59+00:00", "observed_at": "2026-11-01T00:00:00+00:00"},
        {
            "hold_started_at": "2026-11-01T00:00:01+00:00",
            "observed_at": "2026-11-01T00:00:00+00:00",
        },
        {"completed_at": "2026-11-01T00:00:00+00:00"},
    ],
    ids=["invalid-policy", "before-enabling", "after-observation", "no-observation"],
)
def test_restore_rejects_invalid_policy_or_unproven_progress(tracker, changes):
    """Invalid policy and impossible evidence both block restored progress."""
    settings, battery = configured(tracker)
    rows = tracker.configured(settings, NOW)
    rows["battery"].update(changes)
    tracker.write(rows)

    restored = BatteryCalibration(tracker.documents)
    assert restored.document(battery, NOW) == {"status": "unavailable"}
    assert restored.issue == "battery_calibration_unreadable"
    assert restored.state == restored.persisted == {}


def test_unreadable_ledger_blocks_observations_only_when_calibration_is_enabled(tracker):
    """Report unavailable progress without blocking observations for disabled calibration."""
    settings, battery = configured(tracker)
    tracker.documents.write("battery-calibration.json", {"schema": 2, "batteries": {}})
    restored = BatteryCalibration(tracker.documents)
    disabled = replace(settings, batteries=(replace(battery, calibration_enabled=False),))
    restored.observe(disabled, observation(NOW))
    with pytest.raises(OSError, match="^Battery calibration progress unavailable$"):
        restored.observe(settings, observation(NOW))
    assert restored.state == restored.persisted == {}


@pytest.mark.planner_scenario
def test_natural_full_charge_enforces_hold_before_charging_window(tracker):
    """A natural full capture prevents costly discharge immediately, thirteen days before scheduled charging."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    settings, battery = configured(tracker)
    tracker.observe(settings, observation(NOW))
    charge, hold_until = tracker.directive(battery, NOW)
    original = problem(interval_count=2)
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=2),
        can_follow_grid=True,
        calibration_charge=charge,
        calibration_hold_until=hold_until,
    )
    inputs = replace(
        original,
        batteries=(unit,),
        intervals=tuple(replace(step, load_kwh=0.5, buy_price=10) for step in original.intervals),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert all(flow.batteries[0].discharge_kwh == 0 for flow in result.plan.flows)
    published = plan_document(
        replace(capture(now=NOW), problem=inputs), result, result.plan.costs, NOW
    )
    assert all(
        step["devices"]["battery"]
        == {
            "kind": "battery",
            "mode": "fixed_power",
            "power_w": 0,
            "dispatch": {
                "mode": "fixed_power",
                "objective": None,
                "charge_source": "disabled",
                "discharge_destination": "disabled",
                "charge_limit_w": 0,
                "discharge_limit_w": 0,
            },
        }
        for step in published["steps"]
    )


@pytest.mark.planner_scenario
@pytest.mark.parametrize("enabled", [False, True])
def test_calibration_is_only_planned_when_enabled(tracker, enabled):
    """Past the selected 180-day deadline, only opt-in charges through the expensive first quarter."""
    _settings, battery = configured(tracker, calibration_interval_days=180)
    selected = replace(battery, calibration_enabled=enabled)
    charge, hold_until = tracker.directive(selected, NOW + timedelta(days=181))
    original = problem(interval_count=4)
    inputs = replace(
        original,
        batteries=(
            replace(
                original.batteries[0], calibration_charge=charge, calibration_hold_until=hold_until
            ),
        ),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert result.plan.flows[0].batteries[0].charge_kwh == pytest.approx(1 if enabled else 0)
    assert hold_until is None


def test_measured_hold_accepts_absorption_and_advances_deadline(tracker):
    """100% followed by 3h at 98% and zero discharge completes, with the next deadline exactly 14 days later."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW)
    finished = NOW + timedelta(hours=3)
    assert tracker.state["battery"]["completed_at"] == finished.isoformat()
    assert tracker.due_at(battery) == finished + timedelta(days=14)
    assert tracker.state["battery"]["hold_started_at"] is None
    restored = BatteryCalibration(tracker.documents)
    assert restored.state == tracker.state


def test_new_natural_hold_uses_its_measured_end_after_seven_hours(tracker):
    """Continue passive observation beyond three hours and persist its actual end."""
    from open_energy_planner.installation.calibration_ledger import restore_ledger

    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW, soc=100)
    first_completion = NOW + timedelta(hours=3)
    active_revision = tracker.command_revision
    still_full = NOW + timedelta(days=1)
    continuous_hold(tracker, settings, still_full, duration_minutes=420, soc=100)
    assert tracker.document(battery, still_full)["completed_at"] == first_completion.isoformat()
    start = NOW + timedelta(days=2)
    tracker.observe(settings, observation(start - timedelta(minutes=5), soc=90, power=300))
    continuous_hold(tracker, settings, start, duration_minutes=415, soc=99)
    restarted = BatteryCalibration(tracker.documents)
    end = start + timedelta(hours=7)
    assert restarted.directive(battery, end) == (False, None)
    assert restarted.command_revision == active_revision
    assert restarted.document(battery, end)["completed_at"] == first_completion.isoformat()

    restarted.observe(settings, observation(end, soc=99, power=300))

    assert restarted.document(battery, end)["completed_at"] == end.isoformat()
    assert restarted.command_revision != active_revision
    assert restarted.due_at(battery) == end + timedelta(days=14)
    assert restarted.directive(battery, end) == (False, None)
    assert BatteryCalibration(tracker.documents).due_at(battery) == end + timedelta(days=14)
    legacy = restore_ledger(tracker.documents.read("battery-calibration.json"))
    assert legacy["battery"]["completed_at"] == end.isoformat()


@pytest.mark.parametrize(
    ("confirmed_minutes", "missing", "credited"),
    [(175, False, False), (175, True, False), (185, True, True)],
)
def test_natural_hold_requires_measured_minimum_and_never_credits_a_gap(
    tracker, confirmed_minutes, missing, credited
):
    """A short hold cannot reset the cycle and a gap only retains proven duration."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW)
    start = NOW + timedelta(days=1)
    tracker.observe(settings, observation(start - timedelta(minutes=5), soc=97))
    continuous_hold(tracker, settings, start, duration_minutes=confirmed_minutes)
    last_proven = start + timedelta(minutes=confirmed_minutes)
    end_report = last_proven + timedelta(minutes=30 if missing else 5)

    tracker.observe(settings, observation(end_report, power=300, present=not missing))

    completion = last_proven if credited else NOW + timedelta(hours=3)
    assert tracker.document(battery, end_report)["completed_at"] == completion.isoformat()
    assert tracker.due_at(battery) == completion + timedelta(days=14)
    if credited:
        continuous_hold(tracker, settings, end_report + timedelta(minutes=5))
        assert tracker.due_at(battery) == completion + timedelta(days=14)


def test_opening_the_charge_window_does_not_protect_an_existing_natural_hold(tracker):
    """Continue passive observation and let the existing window resume after a short hold."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW)
    opening = NOW + timedelta(hours=3, days=13)
    assert tracker.directive(battery, opening) == (True, None)
    start = opening - timedelta(minutes=5)
    tracker.observe(settings, observation(start - timedelta(minutes=5), power=300))
    tracker.observe(settings, observation(start))
    tracker.observe(settings, observation(opening))

    restarted = BatteryCalibration(tracker.documents)
    assert restarted.directive(battery, opening) == (False, None)
    passive = _calendar_battery_state(restarted, settings, opening)
    assert not passive.calibration_charge
    assert passive.calibration_due_at is None
    assert passive.calibration_hold_until is None
    ended = opening + timedelta(minutes=5)
    restarted.observe(settings, observation(ended, power=300))

    assert restarted.directive(battery, ended) == (True, None)
    assert restarted.due_at(battery) == NOW + timedelta(hours=3, days=14)
    for planning_at in (ended, ended + timedelta(minutes=15)):
        resumed = _calendar_battery_state(restarted, settings, planning_at)
        assert resumed.calibration_charge
        assert resumed.calibration_due_at == planning_at + timedelta(hours=24)


def test_gap_into_charging_window_restarts_a_full_capture_as_a_protected_hold(tracker):
    """An interrupted passive hold cannot mask an open window on the new full capture."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW)
    opening = NOW + timedelta(hours=3, days=13)
    start = opening - timedelta(minutes=5)
    tracker.observe(settings, observation(start - timedelta(minutes=5), power=300))
    tracker.observe(settings, observation(start))
    assert tracker.directive(battery, start) == (False, None)

    resumed = opening + timedelta(minutes=1)
    tracker.observe(settings, observation(resumed))

    hold_until = resumed + timedelta(hours=3)
    assert tracker.directive(battery, resumed) == (False, hold_until)
    assert tracker.due_at(battery) == NOW + timedelta(hours=3, days=14)
    compiled = _calendar_battery_state(tracker, settings, resumed)
    assert compiled.calibration_hold_until == hold_until


def _calendar_battery_state(tracker, settings, now):
    """Compile the real battery basis from a fresh synthetic report and demand forecast."""
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(now, solar, settings=settings)
    source.store.calibration = tracker
    return source.current(configuration, now, report=report).problem.batteries[0]


def test_natural_hold_snapshot_is_discarded_after_legacy_writer_advances_progress(tracker):
    """A downgrade can read completion and a later upgrade cannot bridge its unchecked captures."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW)
    start = NOW + timedelta(days=1)
    tracker.observe(settings, observation(start - timedelta(minutes=5), power=300))
    continuous_hold(tracker, settings, start, duration_minutes=180)
    legacy = tracker.documents.read("battery-calibration.json")
    observed_at = start + timedelta(minutes=181)
    legacy["batteries"]["battery"]["observed_at"] = observed_at.isoformat()
    tracker.documents.write("battery-calibration.json", legacy)

    restarted = BatteryCalibration(tracker.documents)
    end = observed_at + timedelta(minutes=1)
    restarted.observe(settings, observation(end, power=300))

    assert (
        restarted.document(battery, end)["completed_at"] == (NOW + timedelta(hours=3)).isoformat()
    )


@pytest.mark.planner_scenario
def test_completed_hold_does_not_restart_until_next_calibration_cycle(tracker):
    """Remaining at 100% after a measured hold releases dispatch until the next charging window, which can start another hold."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW, soc=100)
    completed = NOW + timedelta(hours=3)
    for seconds in (15, 30, 60):
        tracker.observe(settings, observation(completed + timedelta(seconds=seconds)))
        assert tracker.state["battery"]["hold_started_at"] is None
        assert tracker.state["battery"]["completed_at"] == completed.isoformat()
    tracker = BatteryCalibration(tracker.documents)
    charge, hold_until = tracker.directive(battery, completed + timedelta(minutes=1))
    original = problem(interval_count=2)
    inputs = replace(
        original,
        batteries=(
            replace(
                original.batteries[0],
                battery=replace(original.batteries[0].battery, initial_kwh=2),
                calibration_charge=charge,
                calibration_hold_until=hold_until,
            ),
        ),
        intervals=tuple(replace(step, load_kwh=0.5, buy_price=10) for step in original.intervals),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert sum(flow.batteries[0].discharge_kwh for flow in result.plan.flows) == pytest.approx(1)
    next_due = completed + timedelta(days=14)
    tracker.observe(settings, observation(next_due - timedelta(hours=4)))
    assert (
        tracker.state["battery"]["hold_started_at"] == (next_due - timedelta(hours=4)).isoformat()
    )
    assert tracker.directive(battery, next_due - timedelta(hours=4)) == (
        False,
        next_due - timedelta(hours=1),
    )


@pytest.mark.parametrize(
    "soc,power,present,gap",
    [(97.9, 0, True, 5), (99, 1, True, 5), (99, 0, False, 5), (99, 0, True, 6)],
)
def test_interrupted_hold_never_counts_as_completion(tracker, soc, power, present, gap):
    """Too much sag, any active discharge, absent inputs and a capture gap each invalidate elapsed hold time."""
    settings, _battery = configured(tracker)
    tracker.observe(settings, observation(NOW))
    tracker.observe(
        settings, observation(NOW + timedelta(minutes=gap), soc, power, present=present)
    )
    assert tracker.state["battery"]["hold_started_at"] is None
    assert tracker.state["battery"]["completed_at"] is None


def test_restart_gap_does_not_invent_unobserved_completion(tracker):
    """A persisted full reading followed by a three-hour outage must reacquire 100% and the full hold."""
    settings, _battery = configured(tracker)
    tracker.observe(settings, observation(NOW))
    restored = BatteryCalibration(tracker.documents)
    restored.observe(settings, observation(NOW + timedelta(hours=3), soc=99))
    assert restored.state["battery"]["completed_at"] is None
    assert restored.state["battery"]["hold_started_at"] is None


@pytest.mark.parametrize("seconds", [300, 301], ids=["continuous", "interrupted"])
def test_a_full_capture_after_a_gap_starts_a_new_hold_only_when_required(tracker, seconds):
    """At 300 seconds a hold continues. A full capture at 301 seconds starts it anew."""
    settings, battery = configured(tracker, calibration_hold_hours=0.25)
    tracker.observe(settings, observation(NOW))
    captured = NOW + timedelta(seconds=seconds)
    tracker.observe(settings, observation(captured))

    restored = BatteryCalibration(tracker.documents)
    start = NOW if seconds == 300 else captured
    assert restored.directive(battery, captured) == (False, start + timedelta(minutes=15))
    assert restored.state["battery"]["completed_at"] is None


@pytest.mark.parametrize(
    ("reading_index", "field", "value"),
    [(0, "entity_id", "sensor.other_soc"), (1, "unit", "kW")],
    ids=["unbound-meter", "unexpected-unit"],
)
def test_a_mismatched_capture_interrupts_and_persists_the_active_hold(
    tracker, reading_index, field, value
):
    """A meter mismatch clears an active hold ahead of the normal minute checkpoint."""
    settings, _battery = configured(tracker)
    tracker.observe(settings, observation(NOW))
    report = observation(NOW + timedelta(seconds=15))
    setattr(report.readings[reading_index], field, value)
    tracker.observe(settings, report)

    restored = BatteryCalibration(tracker.documents)
    assert restored.state["battery"]["observed_at"] == report.captured_at.isoformat()
    assert restored.state["battery"]["hold_started_at"] is None
    assert restored.state["battery"]["completed_at"] is None


def test_reordered_capture_cannot_erase_progress(tracker):
    """A capture before enabling or before newer evidence cannot change progress."""
    settings, _battery = configured(tracker)
    tracker.observe(settings, observation(NOW - timedelta(seconds=1)))
    assert tracker.state["battery"]["observed_at"] is None
    tracker.observe(settings, observation(NOW + timedelta(minutes=5)))
    original = tracker.state.copy()
    tracker.observe(settings, observation(NOW, soc=10, power=4000))
    assert tracker.state == original


def test_policy_opens_the_full_price_window_and_does_not_complete_from_a_plan(tracker):
    """Planning opens one day before the target and remains available until measured completion."""
    from open_energy_planner.installation.basis import InstallationBasisSource, _basis_version

    settings, battery = configured(tracker)
    assert tracker.due_at(battery) == NOW + timedelta(days=14)
    target = tracker.due_at(battery)
    opening = target - timedelta(hours=24)
    assert tracker.directive(battery, opening - timedelta(seconds=1)) == (False, None)
    assert tracker.directive(battery, opening) == (True, None)
    assert tracker.directive(battery, target + timedelta(days=3)) == (True, None)
    assert tracker.document(battery, target)["status"] == "overdue"
    assert tracker.document(battery, target)["due_at"] == target.isoformat()
    source = InstallationBasisSource(SimpleNamespace(calibration=tracker), None, None)
    observations = SimpleNamespace(state=lambda _battery: problem().batteries[0].battery)
    forecast = SimpleNamespace(version="forecast")
    before = source._battery_states(settings, observations, opening, timezone=None)
    later = target + timedelta(days=3, hours=4)
    after = source._battery_states(settings, observations, later, timezone=None)
    assert before[0].calibration_due_at == target
    assert after[0].calibration_due_at == later + timedelta(hours=24)
    assert _basis_version(settings, forecast, "solar", before) == _basis_version(
        settings, forecast, "solar", after
    )
    assert tracker.state["battery"]["completed_at"] is None


@pytest.mark.parametrize("shared_converter", [True, False])
@pytest.mark.planner_scenario
def test_calibration_shares_converter_capacity_between_connected_batteries(
    tracker, shared_converter
):
    """Converter sharing limits physical charging while both batteries enter planning together."""
    settings, original_battery = configured(
        tracker, charge_efficiency=1, calibration_interval_days=1
    )
    battery = replace(original_battery, capacity_kwh=10)
    other = replace(
        battery,
        device_id="other",
        inverter_id="inv" if shared_converter else "other_inv",
        soc_entity="sensor.other_soc",
        power_entity="sensor.other_power",
    )
    converters = (SolarInverter("inv", 4000, 1),)
    if not shared_converter:
        converters += (SolarInverter("other_inv", 4000, 1),)
    settings = replace(
        settings, import_limit_w=10000, inverters=converters, batteries=(battery, other)
    )
    rows = tracker.configured(settings, NOW)
    tracker.write(rows)
    tracker.install(rows)
    for selected in settings.batteries:
        assert tracker.directive(selected, NOW - timedelta(seconds=1)) == (False, None)
        assert tracker.directive(selected, NOW) == (True, None)
    if shared_converter:
        inputs = InstallationProblem(
            tuple(Interval(NOW + timedelta(hours=index), 1, 1, 0) for index in range(5)),
            converters,
            tuple(
                BatteryState(
                    unit.device_id,
                    unit.inverter_id,
                    Battery(10, 0, charge_limit_w=4000),
                    calibration_charge=True,
                )
                for unit in settings.batteries
            ),
            (),
            10000,
            10000,
        )
        result = HighsSolver().solve(inputs)
        assert result.status == Status.OPTIMAL, result
        validate(inputs, result.plan)
        assert sum(unit.end_kwh for unit in result.plan.flows[3].batteries) == pytest.approx(16)
        assert [unit.end_kwh for unit in result.plan.flows[4].batteries] == pytest.approx([10, 10])


def test_extreme_charge_duration_uses_the_same_rolling_policy(tracker):
    """A very slow battery enters planning at the same target-relative time as any other."""
    settings, original_battery = configured(tracker, charge_efficiency=1)
    battery = replace(original_battery, capacity_kwh=20000, charge_limit_w=1)
    settings = replace(settings, batteries=(battery,))
    rows = tracker.configured(settings, NOW)
    tracker.write(rows)
    tracker.install(rows)
    assert tracker.directive(battery, NOW) == (False, None)
    assert tracker.directive(battery, NOW + timedelta(days=15)) == (True, None)
    tracker.observe(settings, observation(NOW))
    assert tracker.directive(battery, NOW) == (False, NOW + timedelta(hours=3))


@pytest.mark.parametrize("stale_key", ["soc", "power"])
def test_stale_device_samples_interrupt_hold_and_fresh_wire_evidence_recovers(tracker, stale_key):
    """Fresh captures cannot complete a 15-minute hold using repeated old device samples from either required source."""
    settings, _battery = configured(tracker, calibration_hold_hours=0.25)

    def wire_capture(at, *, stale=False):
        """Hold one selected device sample fixed while all other evidence advances."""
        samples = {f"battery.battery.{stale_key}": NOW} if stale else {}
        return wire_observation(settings, at, sampled_at=samples)

    for minute in (0, 5, 10, 15):
        tracker.observe(settings, wire_capture(NOW + timedelta(minutes=minute), stale=True))
    assert tracker.state["battery"]["completed_at"] is None
    assert tracker.state["battery"]["hold_started_at"] is None
    for minute in (20, 25, 30, 35):
        tracker.observe(settings, wire_capture(NOW + timedelta(minutes=minute)))
    completed = NOW + timedelta(minutes=35)
    assert tracker.state["battery"]["completed_at"] == completed.isoformat()
    tracker.observe(settings, wire_capture(NOW + timedelta(minutes=40), stale=True))
    assert tracker.state["battery"]["completed_at"] == completed.isoformat()


@pytest.mark.parametrize(
    "timestamp_kind,sample_age_seconds,can_complete",
    [
        ("device_sample", 300, True),
        ("device_sample", 301, False),
        ("ha_state", 28800, True),
        ("ha_report", 28800, True),
    ],
)
def test_sample_age_boundary_preserves_constant_ha_state_captures(
    tracker, timestamp_kind, sample_age_seconds, can_complete
):
    """Device evidence allows at most 300 seconds, while unchanged HA state/report times still complete a real three-hour capture hold."""
    settings, _battery = configured(tracker)
    for minute in range(0, 181, 5):
        at = NOW + timedelta(minutes=minute)
        sample_time = (at if timestamp_kind == "device_sample" else NOW) - timedelta(
            seconds=sample_age_seconds
        )
        report = wire_observation(
            settings,
            at,
            timestamp_kind=timestamp_kind,
            sampled_at={f"battery.battery.{role}": sample_time for role in ("soc", "power")},
        )
        tracker.observe(settings, report)
    assert tracker.state["battery"]["completed_at"] == (
        (NOW + timedelta(hours=3)).isoformat() if can_complete else None
    )
    assert tracker.state["battery"]["hold_started_at"] is None


def test_unrelated_setting_preserves_progress_and_disable_clears_it(tracker):
    """Changing grid ratings preserves evidence, while disabling removes the old deadline before re-enabling."""
    settings, battery = configured(tracker)
    continuous_hold(tracker, settings, NOW)
    assert tracker.configured(replace(settings, import_limit_w=3000), NOW) == tracker.state
    disabled = replace(settings, batteries=(replace(battery, calibration_enabled=False),))
    assert tracker.configured(disabled, NOW) == {}


@pytest.fixture
def calibration_priority_model():
    """Build a model with a feasible hold and a distinct monetary objective."""
    original = problem(interval_count=4)
    battery = replace(
        original.batteries[0],
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(hours=1),
    )
    return InstallationModelFactory().build(replace(original, batteries=(battery,)))


@pytest.mark.parametrize(
    ("native_method", "native_outcome", "stop_reason"),
    [
        ("run", highspy.HighsStatus.kError, "battery_calibration_native_error"),
        ("getModelStatus", highspy.HighsModelStatus.kTimeLimit, "battery_calibration_time_limit"),
        ("getModelStatus", highspy.HighsModelStatus.kInfeasible, "battery_calibration_infeasible"),
        ("getObjectiveValue", float("nan"), "battery_calibration_native_error"),
        ("getObjectiveValue", float("inf"), "battery_calibration_native_error"),
    ],
    ids=("run-error", "time-limit", "infeasible", "nan-penalty", "infinite-penalty"),
)
def test_unproved_calibration_restores_money_without_lock_or_seed(
    calibration_priority_model, native_method, native_outcome, stop_reason, monkeypatch
):
    """Report the native failure and restore money without committing an unproved priority."""
    native = calibration_priority_model.context.native
    objective, sense = native.getObjective()
    original_rows = native.getNumRow()
    monkeypatch.setattr(calibration_adapter, "_provisional_hold_choices", lambda _context: ())
    monkeypatch.setattr(native, native_method, lambda: native_outcome)

    def unexpected_seed(_solution):
        pytest.fail("An unproved calibration priority tried to seed the monetary solve")

    monkeypatch.setattr(native, "setSolution", unexpected_seed)
    assert prioritize_calibration(calibration_priority_model, perf_counter() + 10) == stop_reason
    restored, restored_sense = native.getObjective()
    assert str(restored) == str(objective)
    assert restored_sense == sense
    assert native.getNumRow() == original_rows


def test_rejected_calibration_seed_fails_after_restoring_money(
    calibration_priority_model, monkeypatch
):
    """A proved priority is locked before handing its seed to the restored monetary model."""
    native = calibration_priority_model.context.native
    objective, sense = native.getObjective()
    original_rows = native.getNumRow()
    seed_attempts = []
    monkeypatch.setattr(calibration_adapter, "_provisional_hold_choices", lambda _context: ())

    def reject_seed(solution):
        restored, restored_sense = native.getObjective()
        assert str(restored) == str(objective)
        assert restored_sense == sense
        assert native.getNumRow() == original_rows + 1
        assert solution.value_valid
        assert len(solution.col_value) == native.getNumCol()
        seed_attempts.append(solution)
        return highspy.HighsStatus.kError

    monkeypatch.setattr(native, "setSolution", reject_seed)
    with pytest.raises(ValueError, match="Rejected feasible calibration seed"):
        prioritize_calibration(calibration_priority_model, perf_counter() + 10)
    assert len(seed_attempts) == 1


@pytest.mark.planner_scenario
def test_joint_calibration_probe_falls_back_when_only_one_hold_is_possible():
    """Two empty 2-kWh batteries share 4 kW and at most 3 kWh before their holds."""
    original = problem(interval_count=8)
    first = replace(
        original.batteries[0],
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(hours=1),
    )
    inputs = replace(
        original,
        inverters=(replace(original.inverters[0], hybrid=True),),
        batteries=(first, replace(first, device_id="other")),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(inputs, result.plan)
    ((device_id, start_index),) = result.plan.calibration_starts
    assert device_id in ("battery", "other")
    assert start_index in (2, 3)


@pytest.mark.planner_scenario
def test_calibration_charge_precedes_prices_and_never_discharges():
    """Even with expensive first-quarter import, calibration fills 2 kWh at 4 kW before money, without discharging."""
    original = problem(mandatory=False, interval_count=4)
    inputs = replace(original, batteries=(replace(original.batteries[0], calibration_charge=True),))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert result.plan.flows[0].batteries[0].charge_kwh == pytest.approx(1)
    assert result.plan.flows[1].batteries[0].end_kwh >= 1.999
    assert all(flow.batteries[0].discharge_kwh == 0 for flow in result.plan.flows)


@pytest.mark.planner_scenario
def test_hold_waits_for_measured_completion_before_releasing():
    """An elapsed predicted deadline cannot release discharge. A new cleared measured state can."""
    original = problem(mandatory=False, interval_count=4)
    start = original.intervals[0].start
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=2),
        calibration_hold_until=start + timedelta(minutes=30),
    )
    inputs = replace(
        original,
        batteries=(unit,),
        intervals=tuple(replace(step, load_kwh=0.5, buy_price=10) for step in original.intervals),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert all(flow.batteries[0].discharge_kwh == 0 for flow in result.plan.flows)
    released = replace(inputs, batteries=(replace(unit, calibration_hold_until=None),))
    normal = HighsSolver().solve(released)
    assert normal.status == Status.OPTIMAL, normal
    validate(released, normal.plan)
    assert sum(
        flow.batteries[0].discharge_kwh - flow.batteries[0].charge_kwh for flow in normal.plan.flows
    ) == pytest.approx(1)
    with pytest.raises(ValueError, match="calibration"):
        validate(inputs, normal.plan)


@pytest.mark.planner_scenario
@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize(("hold_quarters", "initial_kwh"), [(1, 0), (12, 0), (12, 2)])
def test_scheduled_calibration_uses_cheap_quarters_then_forecasts_discharge(
    hold_quarters, initial_kwh, hybrid
):
    """Use cheap quarters for the hold and use an initially full battery before and after it."""
    original = problem(interval_count=hold_quarters + 5)
    release_index = 3 + hold_quarters
    deadline = NOW + timedelta(minutes=15 * release_index)
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=initial_kwh),
        calibration_charge=True,
        calibration_hold_hours=hold_quarters / 4,
        calibration_due_at=deadline,
    )
    inputs = replace(
        original,
        inverters=(replace(original.inverters[0], ac_limit_w=6000, hybrid=hybrid),),
        batteries=(unit,),
        intervals=tuple(
            replace(
                step,
                buy_price={1: 0.2, 2: 0.1}.get(index, 10),
                load_kwh=1 if index in (0, release_index) else 0,
            )
            for index, step in enumerate(original.intervals)
        ),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    battery = [flow.batteries[0] for flow in result.plan.flows]
    assert [row.charge_kwh for row in battery[:3]] == pytest.approx(
        [0, 0, 1] if initial_kwh else [0, 1, 1]
    )
    assert battery[0].discharge_kwh == pytest.approx(1 if initial_kwh else 0)
    assert [row.discharge_kwh for row in battery[1:release_index]] == pytest.approx(
        [0] * (release_index - 1)
    )
    assert [row.end_kwh for row in battery[2:release_index]] == pytest.approx(
        [2] * (release_index - 2)
    )
    assert battery[release_index].discharge_kwh == pytest.approx(1)


@pytest.mark.parametrize(
    ("initial_kwh", "charge_limits", "first_charge_kwh", "cash_cost"),
    [(0, (), 1, 2.1), (0.1, ({"soc_percent": 90, "power_w": 3600},), 0.9, 2.09)],
)
def test_scheduled_calibration_may_exceed_maximum_soc_then_respects_it_after_release(
    initial_kwh, charge_limits, first_charge_kwh, cash_cost
):
    """The 80% ceiling yields to calibration, which can reach the lower-power band at full.

    Interval 0 buys the remaining energy to reach full at 0.10. Interval 2 costs 20, so the released battery
    discharges 0.2 kWh instead of importing there. Interval 3 costs 0.01, but
    the battery is already at its 0.8 kWh ceiling, so post-release cheap charging
    cannot replace the 0.2 kWh that interval 4 imports at 10. The battery also
    discharges 0.8 kWh for interval 4, leaving no excess after the release.
    The case with a 90% threshold must still be able to reach 100%.
    """
    steps = tuple(
        Interval(
            NOW + timedelta(minutes=15 * index),
            0.25,
            {0: 0.1, 2: 20, 3: 0.01}.get(index, 10),
            0,
            load_kwh={2: 0.2, 4: 1}.get(index, 0),
        )
        for index in range(5)
    )
    unit = BatteryState(
        "battery",
        "inv",
        Battery(1, initial_kwh, charge_limit_w=4000, maximum_kwh=0.8),
        calibration_charge=True,
        charge_soc_limits=charge_limits,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(minutes=30),
    )
    inputs = InstallationProblem(steps, (SolarInverter("inv", 4000, 1),), (unit,), (), 4000, 4000)
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    costs = validate(inputs, result.plan)
    assert costs.cash_cost == pytest.approx(cash_cost, abs=1e-6)
    cells = [flow.batteries[0] for flow in result.plan.flows]
    assert [cell.charge_kwh for cell in cells] == pytest.approx(
        [first_charge_kwh, 0, 0, 0, 0], abs=1e-6
    )
    assert [cell.end_kwh for cell in cells] == pytest.approx([1, 1, 0.8, 0.8, 0], abs=1e-6)
    assert result.plan.calibration_starts == (("battery", 1),)


def test_clipping_after_calibration_release_uses_the_configured_maximum_soc():
    """A released calibration allows PV clipping with the battery saturated at 80%."""
    steps = tuple(
        Interval(
            NOW + timedelta(minutes=15 * index),
            0.25,
            {0: 0.1, 2: 10, 3: 0.01}.get(index, 0),
            0,
            load_kwh=0.2 if index == 2 else 0,
            pv_kwh=2 if index == 4 else 0,
            pv_sources=(("pv", 2 if index == 4 else 0),),
        )
        for index in range(5)
    )
    unit = BatteryState(
        "battery",
        "inv",
        Battery(1, 0, charge_limit_w=4000, discharge_limit_w=1000, maximum_kwh=0.8),
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(minutes=30),
    )
    inputs = InstallationProblem(
        steps,
        (SolarInverter("inv", 4000, 1, True),),
        (unit,),
        (PVUnit("pv", "inv", False),),
        4000,
        4000,
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    flows = result.plan.flows
    assert [flow.batteries[0].end_kwh for flow in flows] == pytest.approx(
        [1, 1, 0.8, 0.8, 0.8], abs=1e-6
    )
    assert flows[4].inverters[0].clipping is True
    assert flows[4].grid_export == pytest.approx(1, abs=1e-6)


def test_calibration_release_allows_gradual_discharge_above_the_maximum_soc():
    """A full 10 kWh battery with an 8 kWh ceiling discharges gradually at 1 kW.

    Four cheap quarters buy 2.5 kWh each at 0.10, costing 10*0.10 = 1.00.
    After the hold, the battery serves eight 0.25 kWh loads from 10 down to
    its 8 kWh ceiling within the 1 kW limit. Later quarters cost 10 per kWh,
    but post-release charging cannot replace the calibration imports: the
    battery is above its ceiling and only discharges, so no cost is added.
    """
    steps = tuple(
        Interval(
            NOW + timedelta(minutes=15 * index),
            0.25,
            0.1 if index < 4 else 10,
            0,
            load_kwh=0.25 if index >= 5 else 0,
        )
        for index in range(13)
    )
    unit = BatteryState(
        "battery",
        "inv",
        Battery(
            10,
            0,
            charge_limit_w=10000,
            discharge_limit_w=1000,
            maximum_kwh=8,
        ),
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(hours=1, minutes=15),
    )
    inputs = InstallationProblem(steps, (SolarInverter("inv", 10000, 1),), (unit,), (), 10000, 4000)
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    costs = validate(inputs, result.plan)
    assert costs.cash_cost == pytest.approx(1.0, abs=1e-6)
    assert result.plan.calibration_starts == (("battery", 4),)
    cells = [flow.batteries[0] for flow in result.plan.flows]
    assert [cell.charge_kwh for cell in cells[:4]] == pytest.approx([2.5] * 4, abs=1e-6)
    assert [cell.end_kwh for cell in cells[5:]] == pytest.approx(
        [9.75, 9.5, 9.25, 9, 8.75, 8.5, 8.25, 8], abs=1e-6
    )
    assert all(cell.charge_kwh == pytest.approx(0, abs=1e-6) for cell in cells[4:])


@pytest.mark.parametrize(
    ("initial_kwh", "charge_limit_w", "expected_starts"),
    [
        (1.2, 4000, (2, 3)),
        (1.19999999, 4000, (2, 3)),
        (0, 4000, ()),
        (2, 0, (0, 2, 3)),
    ],
)
def test_hold_options_require_reachable_full_charge(initial_kwh, charge_limit_w, expected_starts):
    """Two billing segments share a control quarter that can store exactly 0.8 kWh."""
    baseline = problem(interval_count=5)
    first, *following = baseline.intervals
    intervals = (
        replace(first, duration_h=0.125, control_group="first"),
        replace(
            first,
            start=first.start + timedelta(minutes=7, seconds=30),
            duration_h=0.125,
            control_group="first",
        ),
        *following,
    )
    unit = baseline.batteries[0]
    unit = replace(
        unit,
        battery=replace(
            unit.battery,
            initial_kwh=initial_kwh,
            charge_limit_w=charge_limit_w,
            charge_efficiency=0.8,
        ),
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(minutes=45),
    )
    inputs = replace(baseline, intervals=intervals, batteries=(unit,))
    model = HighsSolver().factory.build(inputs)
    starts = model.context.binding("bat:battery").ports["calibration_starts"]
    assert tuple(start for start, _ in starts) == expected_starts


def test_relaxed_calibration_preserves_reachable_charge_for_both_hold_choices():
    """Two fractional hold choices retain the combined energy needed before and during the hold."""
    baseline = problem(interval_count=10)
    unit = baseline.batteries[0]
    battery = replace(
        unit.battery,
        initial_kwh=0.25,
        minimum_kwh=0.25,
        charge_efficiency=0.95,
        discharge_limit_w=4000,
        discharge_efficiency=0.8,
    )
    unit = replace(
        unit,
        battery=battery,
        calibration_charge=True,
        calibration_hold_hours=0.75,
        calibration_due_at=NOW + timedelta(hours=2),
    )
    inputs = replace(baseline, batteries=(unit,))
    model = HighsSolver().factory.build(inputs)
    native = model.context.native
    binding = model.context.binding("bat:battery")
    assert native.setOptionValue("solve_relaxation", True) == highspy.HighsStatus.kOk
    for start, choice in binding.ports["calibration_starts"]:
        fraction = 0.5 if start in (2, 4) else 0
        assert native.changeColBounds(int(choice), fraction, fraction) == highspy.HighsStatus.kOk

    # At 00:30 one choice needs 2 kWh and the other can still start from the 0.25 kWh floor.
    native.setObjective(binding.variables["energy"][1])
    assert native.run() == highspy.HighsStatus.kOk
    assert native.getModelStatus() == highspy.HighsModelStatus.kOptimal
    assert native.getObjectiveValue() == pytest.approx(1.125)

    # Both holds cover the 01:00 boundary, so their combined floor is full capacity.
    native.setObjective(binding.variables["energy"][3])
    assert native.run() == highspy.HighsStatus.kOk
    assert native.getObjectiveValue() == pytest.approx(2)

    # At 01:30 the earlier hold can have spent 1.25 kWh and the later one is still full.
    native.setObjective(binding.variables["energy"][5])
    assert native.run() == highspy.HighsStatus.kOk
    assert native.getObjectiveValue() == pytest.approx(1.375)


def _reserve_ev_calibration_case(deadline_minutes=60):
    """Build the same installation with enough reserve, EV and flexible hold work."""
    original = problem(mandatory=True, interval_count=12)
    unit = replace(
        original.batteries[0],
        calibration_charge=True,
        calibration_hold_hours=0.75,
        calibration_due_at=NOW + timedelta(hours=24),
    )
    deadline = NOW + timedelta(minutes=deadline_minutes)
    request = EVWork(
        "session",
        "point",
        "vehicle",
        NOW,
        deadline,
        10,
        0,
        20,
        0,
        4000,
        "on_off",
    )
    return refine(replace(original, batteries=(unit,)), (request,)), unit, deadline


@pytest.mark.planner_scenario
@pytest.mark.parametrize("scenario", ["usual_search", "ordinary_proofs", "unreachable_ev_target"])
def test_ev_departure_precedes_overdue_calibration_after_reserve_recovery(monkeypatch, scenario):
    """Reserve hysteresis blocks an on/off EV window before later EV service and calibration.

    A 4 kW on/off control window stores 0.8484027778 kWh. Reserve recovery
    fills the first window with 1.0 kWh and needs 0.04 kWh in the second,
    preventing full-power EV service there. Deadlines of 60 and 30 minutes
    leave two and zero usable windows, giving 1.6968055556 and 0 kWh.
    """
    from open_energy_planner.optimization.adapters.highs import ev as native_ev
    from open_energy_planner.optimization.adapters.highs import recovery

    if scenario == "ordinary_proofs":
        monkeypatch.setattr(recovery, "reserve_checkpoint_seed", lambda *args: None)
        monkeypatch.setattr(native_ev, "offer_ev_start", lambda *args: None)
    if scenario == "unreachable_ev_target":
        inputs, unit, deadline = _reserve_ev_calibration_case(deadline_minutes=30)
    else:
        inputs, unit, deadline = _reserve_ev_calibration_case()
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(inputs, result.plan)
    first_quarter_end = NOW + timedelta(minutes=15)
    reserve_at_boundary = next(
        flow.batteries[0].end_kwh
        for step, flow in zip(inputs.intervals, result.plan.flows, strict=True)
        if step.start + timedelta(hours=step.duration_h) == first_quarter_end
    )
    assert reserve_at_boundary == pytest.approx(1)
    stored_kwh = sum(flow.stored_kwh for row in result.plan.flows for flow in row.ev)
    if scenario == "unreachable_ev_target":
        assert stored_kwh == pytest.approx(0)
    else:
        assert stored_kwh == pytest.approx(1.6968055556)
    assert forecast_hold_end(unit, inputs.intervals, result.plan.flows) > deadline


@pytest.mark.parametrize("candidate_available", [True, False])
def test_priority_searches_forward_their_optional_candidates(monkeypatch, candidate_available):
    """Prove the handoff contract independently of wall-clock search results."""
    from open_energy_planner.optimization.adapters.highs import ev as native_ev
    from open_energy_planner.optimization.adapters.highs import recovery

    expected = [0.0] if candidate_available else None
    reserve_seeds = []
    ev_seeds = []
    prove_reserve = recovery._prove_reserve_checkpoint
    prove_ev = native_ev._lock_ev_priority

    def track_reserve(native, shortfall, deadline, **options):
        """Keep the real reserve proof while intercepting the synthetic first seed."""
        if not reserve_seeds:
            reserve_seeds.append(options.pop("candidate", None))
        return prove_reserve(native, shortfall, deadline, **options)

    def track_ev(native, expression, target, deadline, **options):
        """Keep the real EV proof while intercepting the synthetic EV seed."""
        ev_seeds.append(options.pop("candidate", None))
        return prove_ev(native, expression, target, deadline, **options)

    monkeypatch.setattr(recovery, "reserve_checkpoint_seed", lambda *args: expected)
    monkeypatch.setattr(native_ev, "offer_ev_start", lambda *args: expected)
    monkeypatch.setattr(recovery, "_prove_reserve_checkpoint", track_reserve)
    monkeypatch.setattr(native_ev, "_lock_ev_priority", track_ev)
    inputs, _, _ = _reserve_ev_calibration_case()

    outcome = HighsSolver().solve(inputs)
    assert outcome.status == Status.OPTIMAL, outcome.stop_reason
    validate(inputs, outcome.plan)
    assert len(reserve_seeds) == len(ev_seeds) == 1
    assert reserve_seeds[0] is ev_seeds[0] is expected


@pytest.mark.parametrize("auxiliary_available", [True, False])
def test_reserve_search_checks_first_two_boundaries_without_an_ev(monkeypatch, auxiliary_available):
    """Keep earlier reserve locks and calibration when seeking a better reserve start."""
    from open_energy_planner.optimization.adapters.highs import recovery

    base = problem(mandatory=True, interval_count=12)
    unit = replace(
        base.batteries[0],
        battery=replace(base.batteries[0].battery, charge_limit_w=1600),
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=NOW + timedelta(hours=3),
    )
    inputs = replace(base, batteries=(unit,))
    calls = []
    handoffs = []
    original_seed = recovery.reserve_checkpoint_seed
    original_proof = recovery._prove_reserve_checkpoint

    def track_seed(context, shortfall, deadline):
        candidate = original_seed(context, shortfall, deadline) if auxiliary_available else None
        calls.append(candidate)
        return candidate

    def track_proof(native, shortfall, deadline, **options):
        handoffs.append(options.get("candidate"))
        return original_proof(native, shortfall, deadline, **options)

    monkeypatch.setattr(recovery, "reserve_checkpoint_seed", track_seed)
    monkeypatch.setattr(recovery, "_prove_reserve_checkpoint", track_proof)
    result = HighsSolver().solve(inputs)

    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(inputs, result.plan)
    assert [row.batteries[0].end_kwh for row in result.plan.flows[:2]] == pytest.approx([0.4, 0.8])
    assert result.plan.flows[2].batteries[0].end_kwh >= 1.0
    assert len(result.plan.calibration_starts) == 1
    assert len(calls) == 2
    assert handoffs[0] is calls[0]
    assert handoffs[1] is not None
    if calls[1] is not None:
        assert handoffs[1] is calls[1]


@pytest.mark.planner_scenario
def test_scheduled_calibration_can_use_cheaper_hours_after_the_nominal_date():
    """The cheaper charge starts after the nominal date and the hold ends within the allowed window."""
    original = problem(interval_count=8)
    nominal = NOW + timedelta(minutes=45)
    latest = NOW + timedelta(minutes=90)
    unit = replace(
        original.batteries[0],
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_earliest_at=NOW + timedelta(minutes=15),
        calibration_due_at=latest,
    )
    inputs = replace(
        original,
        batteries=(unit,),
        intervals=tuple(
            replace(step, buy_price=0.1 if index in (3, 4) else 10)
            for index, step in enumerate(original.intervals)
        ),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert inputs.intervals[3].start == nominal
    charge = [flow.batteries[0].charge_kwh for flow in result.plan.flows]
    assert charge == pytest.approx([0, 0, 0, 1, 1, 0, 0, 0])
    assert forecast_hold_end(unit, inputs.intervals, result.plan.flows) == latest


@pytest.mark.planner_scenario
@pytest.mark.parametrize("probe", ["default", "early", "expired"])
def test_rolling_calibration_selects_the_cheap_night_inside_the_window(probe, monkeypatch):
    """Choose cheaper charging after the target, but reject a still cheaper hold outside the window."""
    if probe == "early":

        def choose_early(context):
            """Choose the first feasible time, before the cheap charging quarter."""
            ((index, choice), *_) = context.binding("bat:battery").ports["calibration_starts"]
            assert index < 4
            return (int(choice),)

        monkeypatch.setattr(calibration_adapter, "_provisional_hold_choices", choose_early)
    if probe == "expired":
        solve_fixed_holds = calibration_adapter._solve_fixed_holds

        def exhaust_probe(native, choices, _budget):
            """Let the real native time limit expire with the provisional hold installed."""
            result = solve_fixed_holds(native, choices, 0)
            assert result is None
            return result

        monkeypatch.setattr(calibration_adapter, "_solve_fixed_holds", exhaust_probe)
    original = problem()
    unit = replace(
        original.batteries[0],
        calibration_charge=True,
        calibration_hold_hours=3,
        calibration_due_at=NOW + timedelta(hours=24),
    )
    inputs = replace(
        original,
        batteries=(unit,),
        intervals=tuple(
            Interval(
                NOW + timedelta(hours=3 * index),
                3,
                {4: 0.1, 8: 0.01}.get(index, 1),
                0,
            )
            for index in range(10)
        ),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(inputs, result.plan)
    ((device_id, start_index),) = result.plan.calibration_starts
    assert device_id == "battery"
    assert 5 <= start_index <= 7
    assert inputs.intervals[start_index].start + timedelta(hours=3) <= unit.calibration_due_at
    assert result.plan.flows[4].batteries[0].charge_kwh == pytest.approx(2)
    # Light presolve can return floating-point noise around an idle interval.
    assert [flow.batteries[0].charge_kwh for flow in result.plan.flows[:4]] == pytest.approx(
        [0.0] * 4, abs=1e-12, rel=0
    )
    with pytest.raises(ValueError, match="after the planning window"):
        validate(inputs, replace(result.plan, calibration_starts=(("battery", 9),)))


@pytest.mark.planner_scenario
@pytest.mark.parametrize("hold_minutes", [20, 30])
def test_scheduled_hold_can_finish_in_the_final_interval(hold_minutes):
    """Complete a provable hold even when no further command interval follows."""
    original = problem(interval_count=4)
    horizon_end = NOW + timedelta(hours=1)
    unit = replace(
        original.batteries[0],
        calibration_charge=True,
        calibration_hold_hours=hold_minutes / 60,
        calibration_due_at=horizon_end,
    )
    inputs = replace(
        original,
        batteries=(unit,),
        intervals=tuple(
            replace(step, buy_price=10 if index < 2 else 1)
            for index, step in enumerate(original.intervals)
        ),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    battery = [flow.batteries[0] for flow in result.plan.flows]
    assert [row.charge_kwh for row in battery] == pytest.approx([1, 1, 0, 0])
    assert [row.discharge_kwh for row in battery] == pytest.approx([0, 0, 0, 0])
    completion = NOW + timedelta(minutes=30 + hold_minutes)
    assert forecast_hold_end(unit, inputs.intervals, result.plan.flows) == completion


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"calibration_due_at": NOW.replace(tzinfo=None)}, "aware times"),
        ({"calibration_hold_hours": None}, "charging window and duration"),
        ({"calibration_charge": False}, "charging window and duration"),
        ({"calibration_earliest_at": NOW + timedelta(hours=5)}, "ordered completion window"),
    ],
)
def test_frozen_calibration_window_requires_valid_bounds(changes, message):
    """Reject ambiguous, inactive or reversed windows before solving them."""
    valid = {
        "calibration_charge": True,
        "calibration_hold_hours": 3,
        "calibration_earliest_at": NOW,
        "calibration_due_at": NOW + timedelta(hours=4),
    }
    with pytest.raises(ValueError, match=message):
        replace(problem().batteries[0], **(valid | changes))


@pytest.mark.planner_scenario
@pytest.mark.parametrize("release_source", ["measured", "scheduled", "legacy"])
@pytest.mark.parametrize("follow_grid", [False, True])
def test_predicted_hold_release_expires_the_live_command_plan(release_source, follow_grid):
    """Expire before discharge or grid following for measured and both predicted hold formats."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    original = problem(interval_count=4)
    original_unit = original.batteries[0]
    deadline = NOW + timedelta(minutes=15)
    scheduled = release_source != "measured"
    calibration = (
        {
            "calibration_charge": True,
            "calibration_hold_hours": 0.25,
            "calibration_due_at": deadline,
        }
        if scheduled
        else {"calibration_hold_hours": 3, "calibration_hold_until": deadline}
    )
    unit = replace(
        original_unit,
        battery=replace(original_unit.battery, initial_kwh=2, wear_cost_per_kwh=0.01),
        can_follow_grid=follow_grid,
        **calibration,
    )
    snapshot = capture(NOW)
    inputs = replace(
        original,
        batteries=(unit,),
        intervals=tuple(
            replace(step, load_kwh=1 if index == 1 and not follow_grid else 0, buy_price=1)
            for index, step in enumerate(original.intervals)
        ),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    if release_source == "legacy":
        result = replace(result, plan=replace(result.plan, calibration_starts=None))
    costs = validate(inputs, result.plan)
    document = plan_document(replace(snapshot, problem=inputs), result, costs, NOW)
    assert document["steps"][0]["devices"]["battery"]["power_w"] == 0
    assert document["steps"][0]["grid_control_mode"] == "inactive"
    _assert_released_battery_commands(document["steps"][1], follow_grid)
    assert document["valid_until"] == deadline.isoformat()
    assert document["battery_calibration"]["battery"] == {
        "hold_hours": 0.25 if scheduled else 3,
        "hold_until": deadline.isoformat(),
        "estimated": scheduled,
    }


def _assert_released_battery_commands(step, follow_grid):
    """Check that the released battery returns to its configured command mode."""
    assert step["grid_control_mode"] == ("zero_grid" if follow_grid else "inactive")
    target = step["devices"]["battery"]
    assert target["kind"] == "battery"
    assert target["mode"] == ("follow_grid_target" if follow_grid else "fixed_power")
    assert target["power_w"] == (None if follow_grid else 4000)
    assert target["dispatch"] == {
        "mode": "dynamic_power" if follow_grid else "fixed_power",
        "objective": "follow_grid_target" if follow_grid else None,
        "charge_source": "surplus_only" if follow_grid else "disabled",
        "discharge_destination": "self_consumption_only",
        "charge_limit_w": 4000 if follow_grid else 0,
        "discharge_limit_w": 4000,
    }


@pytest.mark.planner_scenario
def test_release_waits_for_the_next_complete_control_group():
    """An observed hold ending at a billing split cannot change the active command."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    original = problem(interval_count=3)
    first, following, last = original.intervals
    hold_end = NOW + timedelta(minutes=7, seconds=30)
    intervals = (
        replace(first, duration_h=0.125, control_group="split"),
        replace(first, start=hold_end, duration_h=0.125, control_group="split"),
        following,
        last,
    )
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=2, wear_cost_per_kwh=0.01),
        can_follow_grid=True,
        calibration_hold_hours=3,
        calibration_hold_until=hold_end,
    )
    inputs = replace(original, intervals=intervals, batteries=(unit,))
    context = InstallationModelFactory().build(inputs).context
    variables = context.binding("bat:battery").variables
    directions = variables["direction"]
    lp = context.native.getLp()
    assert [lp.col_lower_[int(direction)] for direction in directions] == [1, 1, 0, 0]
    assert [lp.col_upper_[int(direction)] for direction in directions] == [1, 1, 1, 1]
    assert all(lp.col_upper_[int(discharge)] == 0 for discharge in variables["discharge"][:2])
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    snapshot = replace(capture(NOW), problem=inputs)
    document = plan_document(snapshot, result, validate(inputs, result.plan), NOW)
    first_step, next_step, *_ = document["steps"]
    assert first_step["end"] == following.start.isoformat()
    assert first_step["grid_control_mode"] == "inactive"
    assert next_step["start"] == following.start.isoformat()
    assert next_step["grid_control_mode"] == "zero_grid"
    assert document["valid_until"] == following.start.isoformat()


@pytest.mark.planner_scenario
def test_protected_calibration_does_not_fix_another_batterys_scheduled_hold():
    """Only the protected battery loses direction choices on a shared hybrid inverter."""
    baseline = problem(interval_count=16)
    battery = baseline.batteries[0]
    held = replace(
        battery,
        battery=replace(
            battery.battery, initial_kwh=2, charge_limit_w=1500, discharge_limit_w=1000
        ),
        calibration_hold_until=NOW + timedelta(minutes=52.5),
        calibration_hold_hours=3,
    )
    scheduled = replace(
        battery,
        device_id="scheduled",
        battery=replace(
            battery.battery, initial_kwh=1.5, charge_limit_w=1800, discharge_limit_w=1200
        ),
        calibration_charge=True,
        calibration_hold_hours=0.5,
        calibration_due_at=NOW + timedelta(hours=4),
    )
    inputs = replace(
        baseline,
        batteries=(held, scheduled),
        inverters=(replace(baseline.inverters[0], hybrid=True),),
    )
    context = InstallationModelFactory().build(inputs).context
    lp = context.native.getLp()
    protected = context.binding("bat:battery").variables["direction"]
    assert [lp.col_lower_[int(direction)] for direction in protected] == [1] * 4 + [0] * 12
    other = context.binding("bat:scheduled")
    assert all(lp.col_lower_[int(direction)] == 0 for direction in other.variables["direction"])
    assert all(lp.col_upper_[int(direction)] == 1 for direction in other.variables["direction"])
    starts = other.ports["calibration_starts"]
    assert len(starts) == 13
    assert all(
        lp.col_lower_[int(choice)] == 0 and lp.col_upper_[int(choice)] == 1 for _, choice in starts
    )

    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(inputs, result.plan)
    assert all(flow.batteries[0].discharge_kwh == 0 for flow in result.plan.flows[:4])
    assert forecast_hold_end(scheduled, inputs.intervals, result.plan.flows) is not None


@pytest.mark.planner_scenario
@pytest.mark.parametrize("choose_later_hold", [False, True])
def test_charge_after_calibration_release_requires_a_whole_watt(choose_later_hold):
    """Apply the whole-watt rule after the chosen hold, even if an earlier hold was possible."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    original = problem(interval_count=3)
    start, discharge, recharge = original.intervals
    intervals = (
        replace(start, buy_price=1),
        replace(discharge, duration_h=0.125, load_kwh=0.000125, buy_price=10),
        replace(recharge, start=NOW + timedelta(minutes=22.5), buy_price=-1),
    )
    hold_start = NOW + timedelta(minutes=37.5)
    hold_end = hold_start + timedelta(minutes=15)
    if choose_later_hold:
        intervals += (replace(start, start=hold_start, buy_price=1),)
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=2, charge_limit_w=1),
        calibration_charge=True,
        calibration_hold_hours=0.25,
        calibration_due_at=hold_end if choose_later_hold else discharge.start,
    )
    inputs = replace(original, intervals=intervals, batteries=(unit,), grid_export_limit_w=0)
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    assert result.plan.flows[1].batteries[0].discharge_kwh == pytest.approx(0.000125)
    recharge = result.plan.flows[2].batteries[0].charge_kwh
    assert recharge == pytest.approx(0.000125 if choose_later_hold else 0)
    validate(inputs, result.plan)
    snapshot = replace(capture(now=NOW), problem=inputs)
    document = plan_document(snapshot, result, result.plan.costs, NOW)
    expected_end = hold_end if choose_later_hold else discharge.start
    assert document["battery_calibration"]["battery"]["hold_until"] == expected_end.isoformat()
    error = "continuous full-charge hold" if choose_later_hold else "after the planning window"
    with pytest.raises(ValueError, match=error):
        validate(inputs, replace(result.plan, calibration_starts=(("battery", 1),)))


@pytest.mark.planner_scenario
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("initial_kwh", [1.9999, 1.9998])
@pytest.mark.parametrize(("hybrid", "staged"), [(False, False), (True, False), (True, True)])
def test_fractional_last_charge_reaches_capacity_with_bounded_whole_watt_request(
    split, initial_kwh, hybrid, staged
):
    """At a 1 W limit, a 0.0001 kWh deficit fills in the first half and 0.0002 kWh in the second, without changing requests."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    original = problem(interval_count=1)
    stages = ({"power_w": 2000, "efficiency": 0.8}, {"power_w": 6000, "efficiency": 0.9})
    original = replace(
        original,
        inverters=(
            replace(
                original.inverters[0],
                ac_limit_w=6000,
                hybrid=hybrid,
                charge_stages=stages if staged else (),
                discharge_stages=stages if staged else (),
            ),
        ),
    )
    if split:
        original = replace(
            original,
            intervals=tuple(
                replace(
                    original.intervals[0],
                    start=NOW + timedelta(minutes=7.5 * index),
                    duration_h=0.125,
                    control_group="quarter",
                )
                for index in range(2)
            ),
        )
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=initial_kwh, charge_limit_w=1),
        calibration_charge=True,
    )
    inputs = replace(original, batteries=(unit,))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    actual = result.plan.flows[0].batteries[0]
    deficit_kwh = 2 - initial_kwh
    assert actual.charge_kwh == pytest.approx(min(deficit_kwh, 0.000125) if split else deficit_kwh)
    assert result.plan.flows[-1].batteries[0].end_kwh == pytest.approx(2)
    assert sum(flow.batteries[0].charge_kwh for flow in result.plan.flows) == pytest.approx(
        deficit_kwh
    )
    snapshot = replace(capture(now=NOW), problem=inputs)
    steps = plan_document(snapshot, result, result.plan.costs, NOW)["steps"]
    assert len(steps) == 1
    assert steps[0]["end"] == (NOW + timedelta(minutes=15)).isoformat()
    command = steps[0]["devices"]["battery"]
    assert command == {
        "kind": "battery",
        "mode": "fixed_power",
        "power_w": -1,
        "dispatch": {
            "mode": "fixed_power",
            "objective": None,
            "charge_source": "grid_allowed",
            "discharge_destination": "disabled",
            "charge_limit_w": 1,
            "discharge_limit_w": 0,
        },
    }


@pytest.mark.planner_scenario
def test_capacity_clipping_cannot_mask_a_request_above_terminal_limit():
    """A 0.4 W accepted mean at full still requires 1 W, which independent validation rejects against a 0.5 W limit."""
    original = problem(interval_count=1)
    unit = replace(
        original.batteries[0],
        calibration_charge=True,
        battery=replace(original.batteries[0].battery, initial_kwh=1.9999, charge_limit_w=1),
    )
    inputs = replace(original, batteries=(unit,))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert result.plan.flows[0].batteries[0].charge_kwh == pytest.approx(0.0001)
    limited = replace(
        inputs, batteries=(replace(unit, battery=replace(unit.battery, charge_limit_w=0.5)),)
    )
    with pytest.raises(ValueError, match="Whole-watt calibration charge limit"):
        validate(limited, result.plan)


@pytest.mark.planner_scenario
def test_holding_never_emits_grid_following_and_archived_context_restores_deadline():
    """A zero-flow hold must publish fixed zero power, while archived ISO progress reconstructs as typed state."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.savings.context import physical_context
    from open_energy_planner.synthetic import capture

    original = problem(interval_count=2)
    deadline = NOW + timedelta(hours=3)
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=2),
        can_follow_grid=True,
        calibration_hold_until=deadline,
    )
    inputs = replace(original, batteries=(unit,))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    snapshot = replace(capture(now=NOW), problem=inputs)
    document = plan_document(snapshot, result, result.plan.costs, NOW)
    assert all(
        step["devices"]["battery"]
        == {
            "kind": "battery",
            "mode": "fixed_power",
            "power_w": 0,
            "dispatch": {
                "mode": "fixed_power",
                "objective": None,
                "charge_source": "disabled",
                "discharge_destination": "disabled",
                "charge_limit_w": 0,
                "discharge_limit_w": 0,
            },
        }
        for step in document["steps"]
    )
    assert physical_context(document).batteries[0].calibration_hold_until == deadline


@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
def test_one_battery_completion_does_not_complete_another(tracker, enabled):
    """Each battery needs its own real full/hold evidence, even when both share an inverter."""
    settings, battery = configured(tracker, calibration_hold_hours=0.25)
    other = replace(
        battery,
        device_id="other",
        soc_entity="sensor.other_soc",
        power_entity="sensor.other_power",
        calibration_enabled=enabled,
    )
    settings = replace(settings, batteries=(battery, other))
    rows = tracker.configured(settings, NOW)
    tracker.write(rows)
    tracker.install(rows)
    continuous_hold(tracker, settings, NOW, duration_minutes=15)
    assert tracker.state["battery"]["completed_at"] == (NOW + timedelta(minutes=15)).isoformat()
    if enabled:
        assert tracker.state["other"]["completed_at"] is None
    else:
        assert "other" not in tracker.state


def test_unreadable_calibration_has_actionable_recovery_advice():
    """Missing durable evidence must name the affected policy and an explicit reset route."""
    from open_energy_planner.runtime.diagnostics.planning_notifications import (
        explain_planning_problem,
    )

    message = explain_planning_problem("battery_calibration_unreadable")
    assert message.action_path == "/setup"
    assert "Installation > Batteries" in message.message
    assert "new calibration schedule" in message.message


def test_normal_captures_checkpoint_once_per_minute(tracker, monkeypatch):
    """Five regular quarter-minute captures update one bounded document only at the first capture and minute boundary."""
    settings, _battery = configured(tracker)
    writes = []
    original = tracker.documents.write

    def record_write(name, body):
        """Count real SQL writes without replacing their durable behavior."""
        writes.append(name)
        original(name, body)

    monkeypatch.setattr(tracker.documents, "write", record_write)
    for second in (0, 15, 30, 45, 60):
        tracker.observe(settings, observation(NOW + timedelta(seconds=second), soc=50))
    assert writes == ["battery-calibration.json", "battery-calibration.json"]


@pytest.mark.parametrize("fail_write", [False, True])
def test_unrelated_save_persists_between_checkpoint_observation(tracker, monkeypatch, fail_write):
    """An installation transaction must commit pending hold evidence or leave both durable settings and progress unchanged."""
    from open_energy_planner.installation.storage import InstallationStore

    settings, _battery = configured(tracker)
    store = InstallationStore(tracker.documents)
    store.save(settings)
    start = datetime.now(UTC)
    store.observe(observation(start))
    persisted = store.calibration.persisted.copy()
    store.observe(observation(start + timedelta(seconds=15), soc=98))
    pending = store.calibration.state.copy()
    assert pending != persisted
    changed = replace(settings, import_limit_w=3000)
    if fail_write:
        original_write = tracker.documents.write

        def refuse_progress(name, body):
            """Fail only the ledger write inside the existing settings transaction."""
            if name == "battery-calibration.json":
                raise OSError("Synthetic checkpoint failure")
            original_write(name, body)

        monkeypatch.setattr(tracker.documents, "write", refuse_progress)
        with pytest.raises(OSError):
            store.save(changed)
    else:
        store.save(changed)
    restored = InstallationStore(tracker.documents)
    assert restored.current == (settings if fail_write else changed)
    assert restored.calibration.state == (persisted if fail_write else pending)
    assert store.calibration.persisted == (persisted if fail_write else pending)


def test_failed_completion_write_cannot_advance_memory_or_restart_state(tracker, monkeypatch):
    """A failed ledger write leaves both in-memory and reopened completion absent, and the same capture can be retried."""
    settings, _battery = configured(tracker, calibration_hold_hours=0.25)
    continuous_hold(tracker, settings, NOW, duration_minutes=10)
    original = tracker.documents.write

    def refuse_write(_name, _body):
        """Inject a storage failure before any success is installed."""
        raise OSError("Synthetic calibration write failure")

    monkeypatch.setattr(tracker.documents, "write", refuse_write)
    final = observation(NOW + timedelta(minutes=15), soc=98)
    with pytest.raises(OSError):
        tracker.observe(settings, final)
    assert tracker.state["battery"]["completed_at"] is None
    assert BatteryCalibration(tracker.documents).state["battery"]["completed_at"] is None
    monkeypatch.setattr(tracker.documents, "write", original)
    tracker.observe(settings, final)
    assert tracker.state["battery"]["completed_at"] == final.captured_at.isoformat()


@pytest.mark.planner_scenario
def test_no_grid_capacity_keeps_real_bounds_and_unfinished_calibration():
    """A disconnected grid cannot provide energy. Calibration must never invent charge or relax limits."""
    original = problem(mandatory=False, interval_count=2, grid_import_limit_w=0)
    inputs = replace(original, batteries=(replace(original.batteries[0], calibration_charge=True),))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    assert all(flow.batteries[0].end_kwh == 0 for flow in result.plan.flows)


@pytest.mark.planner_scenario
def test_calibration_checks_the_group_request_against_the_later_soc_limit():
    """A later near-full segment accepts under 1 W, but the cached 1 kW request exceeds its cap."""
    original = problem(interval_count=1)
    intervals = tuple(
        replace(
            original.intervals[0],
            start=NOW + timedelta(minutes=7.5 * index),
            duration_h=0.125,
            control_group="quarter",
        )
        for index in range(2)
    )
    unit = replace(
        original.batteries[0],
        battery=replace(original.batteries[0].battery, initial_kwh=1.8749, charge_limit_w=1000),
        calibration_charge=True,
    )
    inputs = replace(original, intervals=intervals, batteries=(unit,))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    assert [flow.batteries[0].charge_kwh for flow in result.plan.flows] == pytest.approx(
        [0.125, 0.0001]
    )
    validate(inputs, result.plan)
    capped = replace(
        inputs,
        batteries=(replace(unit, charge_soc_limits=({"soc_percent": 99.999, "power_w": 200},)),),
    )
    with pytest.raises(ValueError, match="Calibration command exceeds the SoC power limit"):
        validate(capped, result.plan)
