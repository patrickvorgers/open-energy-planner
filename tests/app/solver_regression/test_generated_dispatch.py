"""Seeded miniature cases with an exact integer oracle independent of HiGHS."""

from dataclasses import dataclass
from fractions import Fraction
from itertools import product
from math import ceil, floor
from random import Random

import pytest

from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.domain import Battery, Status
from tests.app.solver_regression.cases import installation, intervals


@dataclass(frozen=True)
class Trade:
    """One bounded purchase, storage and sale opportunity on a two-quarter grid."""

    capacity_kwh: Fraction
    import_w: int
    export_w: int
    charge_efficiency: Fraction
    discharge_efficiency: Fraction
    wear_per_kwh: Fraction
    buy: Fraction
    sell: Fraction

    @property
    def cost_bound(self):
        """Enumerate every whole-watt export and the minimum feasible integer purchase."""
        returned = self.charge_efficiency * self.discharge_efficiency
        import_limit = min(self.import_w, floor(4000 * self.capacity_kwh / self.charge_efficiency))
        export_limit = min(self.export_w, floor(import_limit * returned))
        return min(
            (
                ceil(exported / returned) * self.buy
                - exported * self.sell
                + exported / self.discharge_efficiency * self.wear_per_kwh
            )
            / 4000
            for exported in range(export_limit + 1)
        )

    @property
    def continuous_lower_bound(self):
        """Relax the command lattice only when independently bounding the native model."""
        returned = self.charge_efficiency * self.discharge_efficiency
        permitted_purchase = min(
            Fraction(self.import_w, 4000),
            self.capacity_kwh / self.charge_efficiency,
            Fraction(self.export_w, 4000) / returned,
        )
        margin = self.sell * returned - self.buy - self.wear_per_kwh * self.charge_efficiency
        return -permitted_purchase * max(margin, 0)

    def inputs(self):
        """Make the selected model obey the same explicit engineering inputs."""
        battery = Battery(
            float(self.capacity_kwh),
            0,
            charge_efficiency=float(self.charge_efficiency),
            discharge_efficiency=float(self.discharge_efficiency),
            wear_cost_per_kwh=float(self.wear_per_kwh),
        )
        return installation(
            intervals((float(self.buy), 2), (0, float(self.sell))),
            battery=battery,
            import_limit=self.import_w,
            export_limit=self.export_w,
        )


def _generate_trades():
    """Use a fixed seed and sweep each hard bound with and without a profitable sale."""
    generator = Random(741)
    limits = (
        (Fraction(3, 10), 4000, 4000),
        (Fraction(1), 1000, 4000),
        (Fraction(1), 4000, 1000),
    )
    for (capacity, incoming, outgoing), profitable, _variation in product(
        limits, (False, True), range(4)
    ):
        yield Trade(
            capacity,
            incoming,
            outgoing,
            generator.choice((Fraction(3, 4), Fraction(4, 5), Fraction(1))),
            generator.choice((Fraction(4, 5), Fraction(9, 10), Fraction(1))),
            generator.choice((Fraction(0), Fraction(1, 25), Fraction(1, 10))),
            generator.choice((Fraction(3, 25), Fraction(4, 25), Fraction(1, 5))),
            Fraction(3, 4) if profitable else Fraction(1, 20),
        )


@pytest.mark.planner_scenario
@pytest.mark.parametrize("trade", tuple(_generate_trades()))
def test_generated_two_quarter_trade_matches_an_independent_bound(solver, trade):
    """The first lower buy price and finite route bound determine every possible gain.

    Use the whole-watt oracle and separate relaxation in design/PLANNER-SCENARIOS.md X08.
    """
    problem = trade.inputs()
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL, result.stop_reason
    plan = result.plan
    assert validate(problem, plan).cash_cost == pytest.approx(float(trade.cost_bound), abs=1e-6)
    assert float(trade.continuous_lower_bound) - 1e-6 <= result.best_bound
    assert result.best_bound <= float(trade.cost_bound) + 1e-6
    assert plan.flows[0].grid_export == 0
    assert plan.flows[1].grid_import == 0
    assert 0 <= plan.flows[-1].batteries[0].end_kwh < float(trade.charge_efficiency / 4000) + 1e-6
