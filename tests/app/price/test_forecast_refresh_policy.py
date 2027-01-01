"""Verify durable refresh phase and price fallback before publication."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from open_energy_planner.activities.events import Events
from open_energy_planner.contracts.planning_basis import ContractBasisSource
from open_energy_planner.contracts.wire import parse_contract
from open_energy_planner.home_assistant.observation_wire import parse_report
from open_energy_planner.home_assistant.observations import InputsUnavailable, SnapshotAssembler
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.planning import PlanningCoordinator, PlanningService
from open_energy_planner.prices.model import PricesUnavailable
from open_energy_planner.prices.policy import ForecastRefreshSchedule
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.activities import ActivityStore
from tests.app.contract.support.http import CachedFuture
from tests.app.contract.support.settings import settings
from tests.app.price.test_prices import forecast, published
from tests.database.support.archive import make_store
from tests.ha_contract.test_observation_inputs import configuration, report_body

START = datetime(2027, 1, 1, 21, 35, tzinfo=UTC)


class Predictor:
    """Supply controlled EPEX receipts or a temporary provider failure."""

    SOURCE_ID = "epex_predictor"
    REFRESH_SCHEDULE = ForecastRefreshSchedule(timedelta(hours=8))

    def __init__(self):
        """Start with no attempts, a complete forecast and an available provider."""
        self.calls = []
        self.failure = False
        self.incomplete = False

    async def fetch(self, now):
        """Keep delivery coverage independent of the simulated receipt clock."""
        self.calls.append(now)
        if self.failure:
            raise PricesUnavailable("price_response_unavailable")
        return epex(now, hours=12, full=not self.incomplete)


def epex(receipt, *, hours, full=True):
    """Provide an explicitly timed response for the same delivery horizon."""
    original = forecast(START)
    return replace(
        original,
        source_id="epex_predictor",
        received_at=receipt,
        issued_at=None,
        expires_at=receipt + timedelta(hours=hours),
        points=original.points if full else original.points[:1],
    )


def test_epex_retry_keeps_regular_phase_after_restarting(tmp_path):
    """A late successful retry renews expiry while the original eight-hour phase survives."""

    async def scenario():
        start = START - timedelta(hours=6, minutes=35)
        adapter = Predictor()
        store = make_store(tmp_path, PriceStore)
        service = PriceService("NL", None, adapter, store)
        await service.refresh(start)
        assert service.series[0].expires_at == start + timedelta(hours=12)
        adapter.failure = True
        due = start + timedelta(hours=8)
        await service.refresh(due - timedelta(seconds=1))
        await service.refresh(due)
        await service.refresh(due + timedelta(minutes=9))
        adapter.failure = False
        retry = due + timedelta(minutes=10)
        await service.refresh(retry)
        restored = PriceService("NL", None, adapter, make_store(tmp_path, PriceStore))
        assert restored.series[0].expires_at == retry + timedelta(hours=12)
        await restored.refresh(retry + timedelta(minutes=1))
        await restored.refresh(due + timedelta(hours=8) - timedelta(seconds=1))
        await restored.refresh(due + timedelta(hours=8))
        assert adapter.calls == [start, due, retry, due + timedelta(hours=8)]
        expired = PriceService("NL", None, adapter, make_store(tmp_path, PriceStore))
        restart = start + timedelta(hours=29)
        await expired.refresh(restart)
        assert adapter.calls[-1] == restart

    asyncio.run(scenario())


class SlowSolver:
    """Run the actual optimizer and advance the publication clock by 21 seconds."""

    def __init__(self, clock):
        """Share the simulated clock with planning validation."""
        self.clock = clock

    async def solve(self, problem):
        """Return a real solver result after the legacy EPEX deadline passes."""
        result = await asyncio.to_thread(HighsSolver().solve, problem)
        self.clock[0] += timedelta(seconds=21)
        return result


def test_prepublication_margin_chooses_fallback_after_failed_early_refresh(tmp_path):
    """Recreate the 22:35 failure and publish a validated plan using the alternate feed."""

    async def scenario():
        incumbent = epex(START - timedelta(hours=2) + timedelta(seconds=18), hours=2)
        alternative = replace(
            forecast(START),
            received_at=START - timedelta(hours=4),
            issued_at=START - timedelta(hours=4),
            expires_at=START + timedelta(hours=2),
        )
        store = make_store(tmp_path, PriceStore)
        store.save((incumbent, alternative))
        predictor = Predictor()
        predictor.failure = True
        prices = PriceService("NL", None, predictor, store)
        early = START - timedelta(minutes=59, seconds=42)
        await prices.refresh(early)
        assert predictor.calls == [early]
        assert prices.series == (incumbent, alternative)
        await assert_published_fallback(prices)

    asyncio.run(scenario())


async def assert_published_fallback(prices):
    """Exercise exact tariff selection, independent validation and normal publication."""
    config = configuration()
    report = parse_report(report_body(config, now=START), config, START)
    future = CachedFuture(START)
    contract = parse_contract(settings(), START - timedelta(hours=1))
    policy = ContractBasisSource(future, lambda: prices, lambda: contract)
    assembler = SnapshotAssembler()
    old = policy.current(config, START, report=report)
    assert old.valid_until == START + timedelta(seconds=18)
    assert {row.source_id for row in old.tariff_evidence} == {"epex_predictor"}
    clock = [START]
    planning = PlanningService(SlowSolver(clock), clock=lambda: clock[0])
    old_result = await planning.calculate(assembler.build(config, report, old, START))
    assert old_result.reason == "input_expired_during_solve"
    clock[0] = START
    policy.price_publication_deadline = lambda now: now + timedelta(seconds=30)
    updated = policy.current(config, START, report=report)
    assert updated.avoided_expiring_prices == ("epex_predictor",)
    assert {row.source_id for row in updated.tariff_evidence} == {"forecast_test"}
    publish = AsyncMock()
    coordinator = PlanningCoordinator(planning, publish)
    coordinator.events = Events(ActivityStore(prices.store.documents.engine), lambda: clock[0])
    try:
        coordinator.submit(assembler.build(config, report, updated, START))
        await coordinator.wait()
        publish.assert_awaited_once()
        assert coordinator.reason == "validated"
        details = [
            frame["value"]["detail"]
            for frame in coordinator.events.replay
            if frame["topic"] == "activity" and frame["value"]["state"] == "completed"
        ]
        assert len(details) == 1 and "using alternative prices" in details[0]
    finally:
        await coordinator.events.close()

    prices.series = tuple(row for row in prices.series if row.source_id == "epex_predictor")
    with pytest.raises(InputsUnavailable, match="tariff_coverage_gap") as unavailable:
        policy.current(config, START, report=report)
    assert unavailable.value.retains_commands


def test_partial_replacement_keeps_original_valid_forecast(tmp_path):
    """Reject an incomplete replacement and keep its last complete durable receipt."""

    async def scenario():
        adapter = Predictor()
        store = make_store(tmp_path, PriceStore)
        service = PriceService("NL", None, adapter, store)
        await service.refresh(START - timedelta(hours=8))
        original = service.series
        adapter.incomplete = True
        await service.refresh(START)
        assert adapter.calls[-1] == START
        assert service.series == store.load() == original
        assert service.issues["forecast"] == "forecast_replacement_incomplete"

    asyncio.run(scenario())


def test_published_recovery_respects_longer_retry_after(tmp_path):
    """Defer published day retries when the provider gives a longer cooldown."""

    async def scenario():
        start = START.replace(hour=13, minute=5)
        store = make_store(tmp_path, PriceStore)
        store.save((published(start.date(), start),))

        class Exchange:
            """Return HTTP backoff before the next delivery calendar becomes available."""

            def __init__(self):
                """Record only actual calls through the service's published route."""
                self.calls = []

            async def fetch_day(self, day, now):
                """Report a rate limit on the first attempt and final data on the second."""
                self.calls.append(now)
                if len(self.calls) == 1:
                    raise PricesUnavailable("price_http_429", retry_after=timedelta(minutes=45))
                return published(day, now)

        exchange = Exchange()
        service = PriceService("NL", exchange, None, store)
        for minute in (0, 10, 30, 44, 45, 50):
            await service.refresh(start + timedelta(minutes=minute))
        assert exchange.calls == [start, start + timedelta(minutes=45)]
        assert service.complete(start.date() + timedelta(days=1))

    asyncio.run(scenario())
