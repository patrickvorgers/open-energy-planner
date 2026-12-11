"""A real two-day plan whose ready EV can charge now or in the cheaper night."""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from open_energy_planner.appliances.ev.ere import BookingCredit, period_bounds
from open_energy_planner.appliances.ev.model import EVWork, refine
from open_energy_planner.appliances.thermal.model import ThermalWork
from open_energy_planner.appliances.thermal.service import refine as refine_heat
from open_energy_planner.contracts.bonus import BonusRule
from open_energy_planner.contracts.calculation.formula import Formula
from open_energy_planner.contracts.model import TariffEvidence
from open_energy_planner.demand.calculation.composition import LoadComponent, LoadStep
from open_energy_planner.installation.commands import plan_document
from open_energy_planner.installation.location import ReferencePlace
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import SolveOptions
from open_energy_planner.optimization.export_bonus import ExportBonus
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.savings.context import physical_context
from open_energy_planner.savings.forecast import comparison
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.documentation_fixture import seed as seed_household


def _device_problem(original, ere, *, daylight_charging=False):
    """Keep the original household and solar evidence while adding independent device work."""
    problem = refine_heat(physical_context(original), START)
    vehicle = EVWork(
        "example-session",
        "example-point",
        "example-car",
        START + timedelta(hours=10 if daylight_charging else 18),
        START + timedelta(hours=16 if daylight_charging else 32),
        60,
        40,
        90 if daylight_charging else 50,
        2300,
        7000,
        "variable",
    )
    problem = refine(problem, (vehicle,))
    if ere:
        first, last = period_bounds(START, "Europe/Amsterdam", "year")
        credit = BookingCredit(first, last, ("example-point",), 0.083, 2000, 10000, 50, 150)
        problem = replace(problem, ere_credits=(credit,))
    return replace(
        problem,
        thermal_work=(
            ThermalWork(
                "example-boiler",
                START,
                50,
                45,
                70,
                20,
                0.1,
                0,
                2000,
                1,
                tuple(
                    2 * step.duration_h if step.start.hour == 19 else 0
                    for step in problem.intervals
                ),
                50,
            ),
        ),
    )


def _load_components(problem):
    """Keep base household load distinct from the original EV and thermal channels."""
    return (
        LoadComponent(
            None,
            "example-household",
            tuple(
                LoadStep(step.start, step.duration_h, step.load_kwh) for step in problem.intervals
            ),
            tuple(
                LoadStep(step.start, step.duration_h, step.load_kwh) for step in problem.intervals
            ),
        ),
        *(
            LoadComponent(
                entity,
                "example-device",
                tuple(LoadStep(step.start, step.duration_h, 0) for step in problem.intervals),
                tuple(LoadStep(step.start, step.duration_h, 0) for step in problem.intervals),
            )
            for entity in ("sensor.example_car_energy", "sensor.example_boiler_energy")
        ),
    )


def _snapshot(original, problem, tariffs):
    """Describe the physical input and typed device evidence used by the reference."""
    return InputSnapshot(
        "flexible-reference-example",
        "example-installation",
        START,
        "example-meters",
        "example-forecasts",
        "example-prices",
        problem,
        contract_version=original["input_snapshot"]["contract_version"],
        load_components=_load_components(problem),
        tariff_evidence=tariffs,
        ev_evidence=(
            {
                "work": {
                    "point_id": "example-point",
                    "vehicle_id": "example-car",
                    "session_id": "example-session",
                },
                "energy_entity": "sensor.example_car_energy",
            },
        ),
        thermal_evidence=(
            {
                "configuration": {
                    "id": "example-boiler",
                    "energy_entity": "sensor.example_boiler_energy",
                }
            },
        ),
    )


def zonneplan_spot_prices():
    """Read the fixed two-day CC BY 4.0 Dutch day-ahead extract, converted to EUR/kWh."""
    fixture = Path(__file__).with_name("nl_spot_quarters_2026-11-04.json")
    return tuple(value / 1000 for value in json.loads(fixture.read_text())["quarter_prices"])


def _zonneplan_2026(original, problem):
    """Apply the November terms and historical quarter prices to a synthetic daylight EV plan."""
    rule = BonusRule(
        "zonneplan-2026-example",
        START.replace(month=1, day=1),
        Formula("max(0, 0.10 * (market + 0.0165 * 1.21))"),
        7500,
        window="daylight",
        daylight_location=ReferencePlace(52.11, 5.18056, "Europe/Amsterdam", "De Bilt", "NL"),
        prevent_battery_export=True,
    )
    version = original["input_snapshot"]["contract_version"]
    market_prices = zonneplan_spot_prices()
    quarter = timedelta(minutes=15)
    tariffs = tuple(
        _zonneplan_tariff(interval, market_prices[(interval.start - START) // quarter], version)
        for interval in problem.intervals
    )
    rates = tuple(
        rule.extra_rate(tariff.market_price, tariff.start + (tariff.end - tariff.start) / 2)
        for tariff in tariffs
    )
    bonus = ExportBonus(
        rule.rule_id,
        rates,
        (rule.cap_kwh,) * len(tariffs),
        tuple(rule.period_start(tariff.start).isoformat() for tariff in tariffs),
        0,
        tuple(rate > 0 for rate in rates),
    )
    intervals = tuple(
        replace(interval, buy_price=tariff.buy_price, sell_price=tariff.sell_price)
        for interval, tariff in zip(problem.intervals, tariffs, strict=True)
    )
    return replace(problem, intervals=intervals, export_bonuses=(bonus,)), tariffs


def _zonneplan_tariff(interval, market, version):
    """Keep the fee refund in base export and derive 2026 import from each spot quarter."""
    fee = 0.0165 * 1.21
    return TariffEvidence(
        interval.start,
        interval.start + timedelta(hours=interval.duration_h),
        market,
        market * 1.21 + fee + 0.1108,
        market + fee,
        "published" if interval.start < START + timedelta(days=1) else "forecast",
        15,
        "smard-nl-example",
        "zonneplan-2026-example",
        version,
        0,
    )


def seed(directory, *, ere=False, zonneplan=False, idle_charge_point=False):
    """Preserve full solar/household variation and independently validate the solved flexible plan."""
    seed_household(directory, mixed_solar=zonneplan)
    repository = SqlPlanRepository(directory)
    try:
        original = repository.state["plan"]
        problem = _device_problem(original, ere, daylight_charging=zonneplan)
        problem, tariffs = _zonneplan_2026(original, problem) if zonneplan else (problem, ())
        snapshot = _snapshot(original, problem, tariffs)
        if idle_charge_point:
            snapshot = replace(
                snapshot,
                ev_power_bounds=(
                    ("sensor.aaa_idle_point", 7000),
                    ("sensor.example_car_energy", 7000),
                ),
            )
        result = HighsSolver().solve(problem, SolveOptions(30))
        assert result.plan is not None, result.status
        costs = validate(problem, result.plan)
        document = plan_document(snapshot, result, costs, START + timedelta(seconds=1))
        document.update(
            reference_policy="unoptimized-loads-v1",
            currency="EUR",
            market_area="NL",
            comparison_names={
                **original["comparison_names"],
                "example-point": "Example car",
                "example-car": "Example car",
                "sensor.example_car_energy": "Example car",
                "example-boiler": "Example boiler",
                "sensor.example_boiler_energy": "Example boiler",
            },
        )
        document["reference_forecast"] = comparison(document)
        repository.state["plan"] = document
        repository.save()
    finally:
        repository.close()
