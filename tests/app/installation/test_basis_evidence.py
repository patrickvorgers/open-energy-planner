"""Verify measured battery evidence and calibration deadlines in the Planning basis."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from open_energy_planner.home_assistant.observation_wire import (
    configuration_document,
    parse_configuration,
    parse_report,
)
from open_energy_planner.home_assistant.observations import InputsUnavailable
from open_energy_planner.installation.calibration import BatteryCalibration
from open_energy_planner.installation.commands import plan_document
from open_energy_planner.installation.model import Installation, InstalledBattery
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Status
from open_energy_planner.savings.context import physical_context
from open_energy_planner.solar.calculation.model import SolarConfiguration, SolarInverter
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA
from open_energy_planner.synthetic import capture
from tests.app.forecast.support.basis import forecast_basis


def test_measured_state_and_current_calibration_both_bind_the_basis():
    """Current HA power and SoC gate a hold whose deadline contributes to the basis version."""
    now = datetime(2026, 11, 24, 10, 7, tzinfo=UTC)
    battery = InstalledBattery(
        "battery",
        "inverter",
        "sensor.soc",
        "sensor.battery",
        5,
        3500,
        3500,
        dc_efficiency=0.8,
        calibration_enabled=True,
    )
    settings = Installation(
        "sensor.grid", 3000, 4000, (SolarInverter("inverter", 4000, 0.95),), (battery,)
    )
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(now, solar, settings=settings)
    hold = now + timedelta(hours=1)

    def planning_directive(device, at):
        """Return the observed hold separately from the solver's power constraints."""
        assert device == battery
        assert at == now
        return False, hold

    source.store.calibration = SimpleNamespace(issue=None, planning_directive=planning_directive)
    basis = source.current(configuration, now, report=report)
    assert basis.problem.grid_import_limit_w == 3000
    (planned,) = basis.problem.batteries
    assert planned.battery.initial_kwh == 2.5
    assert planned.calibration_hold_until == hold
    assert basis.problem.intervals[0].start == now
    hold += timedelta(minutes=15)
    updated = source.current(configuration, now, report=report)
    assert updated.problem.batteries[0].calibration_hold_until == hold
    assert updated.forecast_version != basis.forecast_version

    source.store.calibration.issue = "unreadable"
    with pytest.raises(InputsUnavailable, match="battery_calibration_unreadable"):
        source.current(configuration, now, report=report)
    missing_power = replace(
        report,
        readings=tuple(row for row in report.readings if row.key != "battery.battery.power"),
    )
    with pytest.raises(InputsUnavailable, match="battery_sources_required"):
        source.current(configuration, now, report=missing_power)


def test_measured_hold_and_completion_change_the_real_planning_directive():
    """Only a measured continuous hold changes the calibration deadline in the planning basis."""
    start = datetime(2026, 11, 24, 10, 7, tzinfo=UTC)
    battery = InstalledBattery(
        "battery",
        "inverter",
        "sensor.soc",
        "sensor.battery",
        5,
        3500,
        3500,
        can_follow_grid=True,
        calibration_enabled=True,
        calibration_hold_hours=0.25,
    )
    settings = Installation(
        "sensor.grid", 3000, 4000, (SolarInverter("inverter", 4000, 0.95),), (battery,)
    )
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(start, solar, settings=settings)
    configuration = parse_configuration(
        configuration_document(configuration), revision=configuration.revision
    )
    engine = create_engine("sqlite://")
    try:
        SCHEMA.create_all(engine)
        calibration = BatteryCalibration(SqlDocuments(engine, "installation"))
        calibration.install(calibration.configured(settings, start))
        source.store.calibration = calibration
        uncalibrated = source.current(configuration, start, report=report)
        assert uncalibrated.problem.batteries[0].calibration_hold_until is None

        full = _measured_soc_capture(configuration, report, start, 100)
        calibration.observe(settings, full)
        holding = source.current(configuration, start, report=full)
        hold_until = start + timedelta(minutes=15)
        assert holding.problem.batteries[0].calibration_hold_until == hold_until
        assert holding.forecast_version != uncalibrated.forecast_version
        _assert_published_hold(holding, start, hold_until)

        for minute in (5, 10, 15):
            measured = _measured_soc_capture(
                configuration, report, start + timedelta(minutes=minute), 98
            )
            calibration.observe(settings, measured)

        released = source.current(configuration, hold_until, report=measured)
        assert released.problem.batteries[0].calibration_hold_until is None
        assert released.forecast_version == uncalibrated.forecast_version
        assert calibration.document(battery, hold_until)["completed_at"] == hold_until.isoformat()
    finally:
        engine.dispose()


def test_rolling_calibration_deadline_does_not_invalidate_forecast_version():
    """Ordinary captures move the search deadline without asking for an extra solve."""
    start = datetime(2026, 11, 24, 10, 7, tzinfo=UTC)
    battery = InstalledBattery(
        "battery",
        "inverter",
        "sensor.soc",
        "sensor.battery",
        5,
        3500,
        3500,
        calibration_enabled=True,
    )
    settings = Installation(
        "sensor.grid", 3000, 4000, (SolarInverter("inverter", 4000, 0.95),), (battery,)
    )
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(start, solar, settings=settings)
    engine = create_engine("sqlite://")
    try:
        SCHEMA.create_all(engine)
        calibration = BatteryCalibration(SqlDocuments(engine, "installation"))
        calibration.install(calibration.configured(settings, start - timedelta(days=15)))
        source.store.calibration = calibration
        first = source.current(configuration, start, report=report)
        refreshed_at = start + timedelta(seconds=20)
        refreshed = source.current(configuration, refreshed_at, report=report)
        assert first.problem.batteries[0].calibration_due_at == start + timedelta(hours=48)
        assert refreshed.problem.batteries[0].calibration_due_at == refreshed_at + timedelta(
            hours=48
        )
        assert refreshed.forecast_version == first.forecast_version
    finally:
        engine.dispose()


def _assert_published_hold(basis, start, hold_until):
    """Solve the first quarter, validate executable watts and restore the archived deadline."""
    problem = replace(basis.problem, intervals=basis.problem.intervals[:1])
    result = HighsSolver().solve(problem)
    assert result.status == Status.OPTIMAL, result
    validate(problem, result.plan)
    snapshot = replace(capture(now=start), problem=problem)
    document = plan_document(snapshot, result, result.plan.costs, start)
    (step,) = document["steps"]
    assert step["devices"]["battery"] == {"kind": "battery", "mode": "fixed_power", "power_w": 0}
    assert physical_context(document).batteries[0].calibration_hold_until == hold_until


def _measured_soc_capture(configuration, report, captured_at, soc):
    """Admit normalized live readings through the actual HA source and capture contracts."""
    timestamp = captured_at.isoformat()
    return parse_report(
        {
            "config_revision": configuration.revision,
            "captured_at": timestamp,
            "location": asdict(report.location),
            "issues": [],
            "readings": [
                {
                    **asdict(reading),
                    "value": soc if reading.unit == "%" else reading.value,
                    "observed_at": timestamp,
                    "reported_at": timestamp,
                    "timestamp_kind": "ha_state",
                }
                for reading in report.readings
            ],
        },
        configuration,
        captured_at,
    )
