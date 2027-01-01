"""Adapter for running production HiGHS through the async app-test port."""

from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import SolveOptions, Strategy


class Solver:
    """Adapt real whole-watt HiGHS arithmetic to the asynchronous app-test port."""

    async def solve(self, problem, *, strategy=Strategy.COST, financial_tolerance=None):
        """Solve the supplied immutable problem with production whole-watt constraints."""
        return HighsSolver().solve(
            problem, SolveOptions(strategy=strategy, financial_tolerance=financial_tolerance)
        )
