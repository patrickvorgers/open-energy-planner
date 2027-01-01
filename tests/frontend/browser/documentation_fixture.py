"""Provide synthetic teaching data with real validated plans and visible daily variation."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from math import pi, sin

from open_energy_planner.contracts.calculation.formula import Formula
from open_energy_planner.contracts.model import ContractPeriod, ContractSchedule, TariffEvidence
from open_energy_planner.contracts.storage import ContractStore
from open_energy_planner.installation.commands import plan_document
from open_energy_planner.installation.model import BatteryState, InstallationProblem, PVUnit
from open_energy_planner.installation.power_schedule import BatteryPowerSchedule
from open_energy_planner.installation.validation import validate
from open_energy_planner.installation.valuation import TerminalValuation
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval, SolveOptions
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.planning_policy import planning_grid
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

START = datetime(2026, 11, 4, tzinfo=UTC)


def _teaching_interval(start, hours, evening_load_kw, mixed_solar):
    """Use the original independent physical curve and market price for one interval."""
    hour = start.hour + start.minute / 60
    solar_kw = 4 * max(0, sin(pi * (hour - 7) / 10)) if 7 < hour < 17 else 0
    load_kw = 2.2 if 7 <= hour < 9 else evening_load_kw if 17 <= hour < 21 else 0.45
    market = 0.32 if 17 <= hour < 21 else 0.02 if hour < 6 else 0.08
    sources = (("roof", solar_kw * hours),)
    if mixed_solar:
        sources = (("roof", solar_kw * hours * 0.6), ("shed", solar_kw * hours * 0.4))
    return Interval(
        start,
        hours,
        market + 0.10,
        market,
        load_kw * hours,
        solar_kw * hours,
        pv_sources=sources,
    ), market


def _teaching_household_timeline(schedule, two_batteries, mixed_solar):
    """Keep every synthetic physical interval paired with its frozen original tariff."""
    intervals, tariffs = [], []
    evening_load_kw = 1.35 if two_batteries else 2.7
    for start, hours in planning_grid(START, align=False):
        interval, market = _teaching_interval(start, hours, evening_load_kw, mixed_solar)
        intervals.append(interval)
        tariffs.append(
            TariffEvidence(
                start,
                start + timedelta(hours=hours),
                market,
                market + 0.10,
                market,
                "published" if start < START + timedelta(hours=24) else "forecast",
                15,
                "synthetic-teaching-prices",
                "documentation-prices",
                schedule.version,
                0,
            )
        )
    return tuple(intervals), tuple(tariffs)


def _teaching_installation_problem(intervals, two_batteries, grid_follow, mixed_solar):
    """Build the same installation topology, reserve and terminal value for the example."""
    batteries = (
        BatteryState(
            "battery",
            "hybrid",
            Battery(10, 4, 1, 3000, 3000, 0.95, 0.95),
            can_follow_grid=grid_follow,
        ),
    )
    inverters = (SolarInverter("hybrid", 5000, 0.96, True),)
    pv_units = (PVUnit("roof", "hybrid", False),)
    if two_batteries:
        batteries = (
            BatteryState("battery", "hybrid", Battery(10, 4, 1, 1500, 1500, 0.95, 0.95)),
            BatteryState("battery-2", "hybrid", Battery(8, 5, 1, 1500, 1500, 0.95, 0.95)),
        )
    if mixed_solar:
        inverters += (SolarInverter("solar", 2000, 0.96, False),)
        pv_units += (PVUnit("shed", "solar", False),)
    problem = InstallationProblem(
        intervals,
        inverters,
        batteries,
        pv_units,
        6000,
        6000,
        terminal_valuations=tuple(
            TerminalValuation(
                unit.device_id,
                1,
                unit.battery.capacity_kwh - 1,
                0.20,
                START + timedelta(hours=48),
                START + timedelta(hours=72),
                "post_horizon_prices",
            )
            for unit in batteries
        ),
    )
    return problem


def _with_battery_power_windows(problem, overrides):
    """Solve the illustrative overnight caps, including a zero discharge cap."""
    batteries = tuple(
        replace(
            unit,
            schedule_timezone="UTC",
            power_schedule_overridden=overridden,
            power_schedule=BatteryPowerSchedule(
                22 * 60,
                7 * 60,
                500 + 250 * index,
                750 * index,
                override_entity=f"input_boolean.skip_battery_limit_{index}",
            ),
        )
        for index, (unit, overridden) in enumerate(zip(problem.batteries, overrides, strict=True))
    )
    return replace(problem, batteries=batteries)


@lru_cache(maxsize=7)
def _validated_example(
    two_batteries=False,
    *,
    grid_follow=True,
    calibration=False,
    connected_vehicle=False,
    mixed_solar=False,
    battery_power_windows=(),
    reserve_recovery=False,
):
    """Solve and independently validate the fixed teaching example once per process.

    A 4-kW midday solar curve, morning/evening household peaks and higher evening
    rates create visible import, export, charge and discharge. The 10-kWh battery
    starts at 4 kWh with a 1-kWh reserve. Validation uses the normal independent
    evaluator before any plan is written. These are illustrative inputs, not
    independently measured generation or a forecast-accuracy claim.
    """
    schedule = ContractSchedule(
        "documentation-example",
        "NL",
        "EUR",
        START - timedelta(days=1),
        (
            ContractPeriod(
                START - timedelta(days=1), None, Formula("market + 0.10"), Formula("market")
            ),
        ),
    )
    mixed_solar = mixed_solar or two_batteries
    intervals, tariffs = _teaching_household_timeline(schedule, two_batteries, mixed_solar)
    problem = _teaching_installation_problem(intervals, two_batteries, grid_follow, mixed_solar)
    if reserve_recovery:
        unit, *remaining = problem.batteries
        recovering = replace(unit.battery, initial_kwh=0.4, recover_reserve=True)
        problem = replace(problem, batteries=(replace(unit, battery=recovering), *remaining))
    if battery_power_windows:
        problem = _with_battery_power_windows(problem, battery_power_windows)
    if calibration:
        battery, *other_batteries = problem.batteries
        calibrated = replace(
            battery,
            calibration_charge=True,
            calibration_hold_hours=2.375,
            calibration_earliest_at=START + timedelta(hours=8),
            calibration_due_at=START + timedelta(hours=12),
        )
        problem = replace(problem, batteries=(calibrated, *other_batteries))
    snapshot = InputSnapshot(
        "documentation-example",
        "documentation-installation",
        START,
        "documentation-measurements",
        "documentation-forecasts",
        "documentation-prices",
        problem,
        contract_version=schedule.version,
        tariff_evidence=tariffs,
        ev_connections=(
            {"point_id": "driveway", "vehicle_id": "example-ev", "soc": 100},
            {"point_id": "garage", "vehicle_id": None, "soc": None},
        )
        if connected_vehicle
        else (),
    )
    result = HighsSolver().solve(problem, SolveOptions(30))
    assert result.plan is not None, result.status
    costs = validate(problem, result.plan)
    document = plan_document(snapshot, result, costs, START)
    names = {"battery": "Example home battery", "roof": "Example south roof"}
    if connected_vehicle:
        names.update({"example-ev": "Example EV", "garage": "Garage charger"})
    if two_batteries:
        names["battery-2"] = "Example garage battery"
        names["shed"] = "Example shed roof"
    document.update(
        currency="EUR",
        market_area="NL",
        comparison_names=names,
    )
    return document, schedule


def seed(
    directory,
    *,
    two_batteries=False,
    include_inactive_plan=False,
    calibration=False,
    connected_vehicle=False,
    mixed_solar=False,
    battery_power_windows=(),
    reserve_recovery=False,
):
    """Copy the validated example into a fresh store, optionally with an inactive historical plan."""
    document, schedule = _validated_example(
        two_batteries,
        calibration=calibration,
        connected_vehicle=connected_vehicle,
        mixed_solar=mixed_solar,
        battery_power_windows=battery_power_windows,
        reserve_recovery=reserve_recovery,
    )
    repository = SqlPlanRepository(directory)
    try:
        if include_inactive_plan:
            original, _ = _validated_example(grid_follow=False)
            inactive = deepcopy(original)
            inactive.update(
                plan_id="documentation-inactive",
                generated_at=(START - timedelta(minutes=5)).isoformat(),
            )
            repository.state["plan"] = inactive
            repository.save()
        repository.state["plan"] = deepcopy(document)
        repository.save()
        ContractStore(SqlDocuments(repository.engine, "contracts")).save(schedule)
    finally:
        repository.close()


def quality_document():
    """Describe a fixed illustrative day with a shifted evening peak and complete coverage."""
    beginning = START - timedelta(hours=1)
    predicted = [0.3] * 6 + [0.8] * 3 + [0.4] * 8 + [1.4] * 4 + [0.5] * 3
    measured = [0.3] * 6 + [0.6, 0.9, 0.8] + [0.4] * 8 + [0.8, 1.7, 1.6, 1.2] + [0.5] * 3
    rows = [
        {
            "start": (beginning + timedelta(hours=hour)).isoformat(),
            "end": (beginning + timedelta(hours=hour + 1)).isoformat(),
            "predicted_kwh": prediction,
            "measured_kwh": observation,
            "error_kwh": prediction - observation,
            "evaluation_issue": None,
        }
        for hour, (prediction, observation) in enumerate(zip(predicted, measured, strict=True))
    ]
    errors = [
        prediction - observation
        for prediction, observation in zip(predicted, measured, strict=True)
    ]
    return {
        "day": "2026-11-04",
        "start": beginning.isoformat(),
        "end": (beginning + timedelta(days=1)).isoformat(),
        "captured_at": beginning.isoformat(),
        "as_of": (START + timedelta(days=2)).isoformat(),
        "timezone": "Europe/Amsterdam",
        "issues": [],
        "current_models": {},
        "series": [
            {
                "id": "household",
                "title": "Household consumption",
                "model_label": "Example weekday model",
                "forecast_version": "synthetic-midnight-example",
                "issued_at": beginning.isoformat(),
                "last_received_at": (START + timedelta(days=1)).isoformat(),
                "rows": rows,
                "metrics": {
                    "mae_kwh": sum(abs(error) for error in errors) / 24,
                    "bias_kwh": sum(errors) / 24,
                    "rmse_kwh": (sum(error * error for error in errors) / 24) ** 0.5,
                    "wape_percent": 100 * sum(abs(error) for error in errors) / sum(measured),
                },
                "daily": {
                    "predicted_kwh": sum(predicted),
                    "measured_kwh": sum(measured),
                    "error_kwh": sum(errors),
                    "relative_error_percent": 100 * abs(sum(errors)) / sum(measured),
                    "evaluation_issue": None,
                },
                "coverage": {"hours": 24, "measured_hours": 24, "paired_hours": 24},
            }
        ],
    }
