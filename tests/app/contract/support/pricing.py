"""Deterministic contract, market and forecast evidence for planning tests."""

from datetime import UTC, datetime, timedelta

from open_energy_planner.contracts.planning_basis import ContractBasisSource
from open_energy_planner.contracts.wire import parse_contract
from open_energy_planner.home_assistant.observations import PlanningBasis
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from tests.app.contract.support.settings import settings
from tests.app.installation.support.problems import installation_problem
from tests.database.support.archive import make_store

NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


def contract(**kwargs):
    """Create a revision already recorded before the deterministic planning clock."""
    return parse_contract(settings(**kwargs), NOW - timedelta(hours=1))


def price_series(values=(0.1, 0.4), *, minutes=15, kind=PriceKind.PUBLISHED):
    """Supply explicit wholesale intervals with stable identity and native duration."""
    return PriceSeries(
        "price-fixture",
        "NL",
        "EUR",
        NOW,
        NOW,
        None,
        tuple(
            PricePoint(
                NOW + timedelta(minutes=minutes * index_item),
                NOW + timedelta(minutes=minutes * (index_item + 1)),
                value,
                kind,
                minutes,
            )
            for index_item, value in enumerate(values)
        ),
    )


class Future:
    """Supply declared future energy/limits while tariff placeholders must be overwritten."""

    def __init__(self, intervals=None, *, battery=None):
        """Freeze deterministic forecasts with conspicuously incorrect placeholder prices."""
        self.problem = installation_problem(
            intervals
            or (
                Interval(NOW, 0.25, 999, 999),
                Interval(NOW + timedelta(minutes=15), 0.25, 999, 999),
            ),
            battery=battery,
        )

    def current(self, config, now, *, report=None):
        """Return an independently named forecast revision and bounded freshness."""
        return PlanningBasis(
            config.revision,
            "forecast-fixture",
            "unused-placeholder",
            NOW + timedelta(hours=1),
            self.problem,
        )


def input_source(tmp_path, *, rules=None, series=None, future=None):
    """Compose real price-cache orchestration and the contract adapter without network or HA."""
    store = make_store(tmp_path, PriceStore)
    store.save((series or price_series(),))
    prices = PriceService("NL", None, None, store)
    return ContractBasisSource(future or Future(), lambda: prices, lambda: rules or contract())
