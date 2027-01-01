"""Save a real island plan with normal overnight demand and a morning deficit."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from open_energy_planner.installation.model import BatteryState, InstallationProblem, island_problem
from open_energy_planner.installation.valuation import TerminalValuation
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval, SolveOptions
from open_energy_planner.planning import InputSnapshot, PlanningService
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

START = datetime(2026, 11, 4, 18, tzinfo=UTC)
CUTOFF = datetime(2026, 11, 5, 8, 15, tzinfo=UTC)


class _FixtureSolver:
    async def solve(self, problem, **options):
        """Use the native solver while keeping the browser fixture process local."""
        return HighsSolver().solve(
            problem, SolveOptions(time_limit_s=options.get("solver_budget_s", 120))
        )


def _overnight_problem():
    """Size the reserve and usable charge to stop before the next forecast quarter."""
    intervals = tuple(
        Interval(
            START + timedelta(minutes=15 * index),
            0.25,
            0.27 if index < 17 else 0.16,
            0.03,
            (0.50 + 0.11 * (index % 5) if index < 17 or index >= 50 else 0.28 + 0.04 * (index % 3))
            / 4,
        )
        for index in range(96)
    )
    converter_efficiency = 0.97
    battery_efficiency = 0.95
    reserve = 1.4
    energy = sum(step.load_kwh for step in intervals if step.start < CUTOFF)
    battery = Battery(
        12,
        reserve + 0.015 + energy / (converter_efficiency * battery_efficiency),
        reserve,
        3500,
        3500,
        battery_efficiency,
        battery_efficiency,
    )
    return island_problem(
        InstallationProblem(
            intervals,
            (SolarInverter("hybrid", 4500, converter_efficiency, True),),
            (BatteryState("battery", "hybrid", battery),),
            (),
            5000,
            5000,
            terminal_valuations=(
                TerminalValuation(
                    "battery",
                    reserve,
                    12 - reserve,
                    0.13,
                    START + timedelta(days=1),
                    START + timedelta(days=2),
                    "post_horizon_prices",
                ),
            ),
        )
    )


def seed(directory):
    """Populate the production plan repository using the same abbreviated-plan admission."""
    snapshot = InputSnapshot(
        "island-teaching-example",
        "island-installation",
        START,
        "island-measurements",
        "island-forecasts",
        "island-prices",
        _overnight_problem(),
        island_mode=True,
        grid_mode_boundary=START.isoformat(),
    )
    service = PlanningService(_FixtureSolver(), clock=lambda: START)
    with ThreadPoolExecutor(max_workers=1) as pool:
        document = pool.submit(lambda: asyncio.run(service.calculate(snapshot))).result().document
    assert document["steps"][-1]["end"] == CUTOFF.isoformat()
    document.update(currency="EUR", market_area="NL", comparison_names={"battery": "Home battery"})
    repository = SqlPlanRepository(directory)
    try:
        repository.state["plan"] = document
        repository.save()
    finally:
        repository.close()
