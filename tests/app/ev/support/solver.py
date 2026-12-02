"""Shared EV solver scenarios with explicit physical and financial expectations."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from open_energy_planner.appliances.ev.model import EVWork, refine
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Interval, SolveOptions, Status, Strategy

START = datetime(2026, 10, 26, 12, tzinfo=UTC)


def work(**changes):
    """Request 0.6 usable kWh in a 60-kWh car, at an explicitly fixed 11-kW wallbox."""
    return replace(
        EVWork(
            "session-a",
            "point-a",
            "car-a",
            START,
            START + timedelta(hours=2),
            60,
            50,
            51,
            1400,
            11000,
            "on_off",
        ),
        **changes,
    )


def problem(works, *, prices=(0.5, 0.1), hours=1, limit=11000):
    """Build an empty AC bus so every imported kWh and charging loss is independently attributable."""
    base = InstallationProblem(
        tuple(
            Interval(START + timedelta(hours=hours * index), hours, price, 0)
            for index, price in enumerate(prices)
        ),
        (),
        (),
        (),
        limit,
        11000,
    )
    return refine(base, works)


def solve(inputs, strategy=Strategy.COST):
    """Require a proved solver result and independently validate all physical/financial evidence."""
    result = HighsSolver().solve(inputs, SolveOptions(strategy=strategy))
    assert result.status == Status.OPTIMAL, result.stop_reason
    validate(inputs, result.plan)
    return result.plan
