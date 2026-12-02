"""Join a real published delivery correction to the paid window that a tariff reader uses."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest

from open_energy_planner.contracts.compilation import BonusCompiler
from open_energy_planner.contracts.model import TariffCalculator
from open_energy_planner.contracts.wire import parse_contract
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from tests.app.contract.support.settings import settings
from tests.database.support.archive import make_store

DELIVERY_DAY = date(2026, 10, 25)
DAY_START = datetime(2026, 10, 24, 22, tzinfo=UTC)
SECOND_FOLD = datetime(2026, 10, 25, 1, tzinfo=UTC)
PREVIEW_START = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)


class PublishedFeed:
    """Supply a complete independently chosen DST delivery day over the normal adapter boundary."""

    def __init__(self, second_fold_price):
        """Use a stable market value except in the independently identified second fold."""
        self.second_fold_price = second_fold_price

    async def fetch_day(self, day, now):
        """Accept only the requested 25-hour delivery day and provide native hourly prices."""
        assert day == DELIVERY_DAY
        starts = [DAY_START + timedelta(hours=hour) for hour in range(25)]
        points = tuple(
            PricePoint(
                start,
                start + timedelta(hours=1),
                self.second_fold_price if start == SECOND_FOLD else 0.10,
                PriceKind.PUBLISHED,
                60,
            )
            for start in starts
        )
        return PriceSeries("fixture-market", "NL", "EUR", now, now, None, points)


def _tariff_preview(service, contract):
    """Project the accepted market version through the saved supplier and its configured window."""
    timeline = service.timeline(PREVIEW_START, hours=1.5)
    return BonusCompiler().preview(contract, TariffCalculator().calculate(timeline, contract))


def _autumn_contract():
    """Use a market-based bonus payable from 02:30 through local 03:00."""
    document = settings()
    document["bonuses"] = [
        {
            "rule_id": "autumn-window",
            "effective_from": "2026-01-01T00:00:00+00:00",
            "rate_formula": "0.25 * max(0, market)",
            "cap_kwh": 50,
            "timezone": "Europe/Amsterdam",
            "window": "clock",
            "start_time": "02:30",
            "end_time": "03:00",
        }
    ]
    return parse_contract(document, DAY_START)


def test_published_correction_keeps_first_fold_bonus_and_updates_second_fold(tmp_path):
    """The repeated payment window retains exact UTC bounds while a correction affects only its own hour."""

    async def scenario():
        """Admit both delivery versions through the service and check actual tariff projections."""
        store = make_store(tmp_path, PriceStore)
        service = PriceService("NL", None, None, store)
        contract = _autumn_contract()
        original = await service.fetch_activity(PublishedFeed(0.10), DAY_START, DELIVERY_DAY)
        assert service.complete(DELIVERY_DAY)
        previous_version = service.version
        before = _tariff_preview(service, contract)
        correction = await service.fetch_activity(
            PublishedFeed(0.20), DAY_START + timedelta(minutes=5), DELIVERY_DAY
        )
        after = _tariff_preview(service, contract)
        quarter = timedelta(minutes=15)
        edges = [
            (PREVIEW_START + index * quarter, PREVIEW_START + (index + 1) * quarter)
            for index in range(6)
        ]
        assert [(row.tariff.start, row.tariff.end) for row in before] == edges
        assert [(row.tariff.start, row.tariff.end) for row in after] == edges
        assert [row.bonus_rate for row in before] == pytest.approx(
            [0.025, 0.025, 0, 0, 0.025, 0.025]
        )
        assert [row.bonus_rate for row in after] == pytest.approx(
            [0.025, 0.025, 0, 0, 0.050, 0.050]
        )
        assert [row.tariff.sell_price for row in after] == pytest.approx(
            [0.08, 0.08, 0.18, 0.18, 0.18, 0.18]
        )
        assert next(point.value for point in original.points if point.start == SECOND_FOLD) == 0.10
        assert store.load() == (correction,)
        assert service.version != previous_version

    asyncio.run(scenario())
