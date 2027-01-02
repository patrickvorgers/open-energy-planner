"""Verify durable refresh phase and price fallback before publication."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

from open_energy_planner.activities.events import Events
from open_energy_planner.contracts.planning_basis import ContractBasisSource
from open_energy_planner.contracts.wire import parse_contract
from open_energy_planner.home_assistant.observation_wire import parse_report
from open_energy_planner.home_assistant.observations import InputsUnavailable, SnapshotAssembler
from open_energy_planner.live_inputs import LiveInputs
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.planning import PlanningCoordinator, PlanningService
from open_energy_planner.prices import bootstrap
from open_energy_planner.prices.model import PricesUnavailable
from open_energy_planner.prices.policy import ForecastRefreshSchedule
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.activities import ActivityStore
from tests.app.contract.support.http import CachedFuture
from tests.app.contract.support.settings import settings
from tests.app.price.support.series import forecast, published
from tests.database.support.archive import make_store
from tests.ha_contract.support.observations import configuration, report_body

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
        """Fail once and confirm the next regular poll stays on its initial phase."""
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
        """Keep the original EPEX receipt after a failed refresh, then solve with fallback."""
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
        assert len(details) == 1 and "without prices that were close to expiry" in details[0]
    finally:
        await coordinator.events.close()

    prices.series = tuple(row for row in prices.series if row.source_id == "epex_predictor")
    with pytest.raises(InputsUnavailable, match="tariff_coverage_gap") as unavailable:
        policy.current(config, START, report=report)
    assert unavailable.value.retains_commands


@pytest.mark.parametrize("preferred_remaining", (18, 40))
def test_publication_capture_reuses_original_cutoff(tmp_path, preferred_remaining):
    """Publish with the original tariff selection until its actual expiry."""
    config = configuration()
    report = parse_report(report_body(config, now=START), config, START)
    contract = parse_contract(settings(), START - timedelta(hours=1))
    preferred = epex(START - timedelta(hours=2) + timedelta(seconds=preferred_remaining), hours=2)
    alternate = replace(
        forecast(START),
        received_at=START - timedelta(hours=4),
        issued_at=START - timedelta(hours=4),
        expires_at=START + timedelta(seconds=40),
    )
    store = make_store(tmp_path, PriceStore)
    store.save((preferred, alternate))
    prices = PriceService("NL", None, None, store)
    basis = ContractBasisSource(
        CachedFuture(START),
        lambda: prices,
        lambda: contract,
        price_publication_deadline=lambda now: now + timedelta(seconds=30),
    )
    clock = [START]
    live = LiveInputs(None, None, basis, clock=lambda: clock[0])
    live.configuration, live.report = config, report
    _, original, initial = live._capture()
    assert initial.price_cutoff == START + timedelta(seconds=30)
    assert "price_cutoff" not in initial.record()
    assert original.tariff_evidence[0].source_id == (
        "forecast_test" if preferred_remaining == 18 else "epex_predictor"
    )
    clock[0] += timedelta(seconds=12)
    assert isinstance(live._capture(), InputsUnavailable)
    _, _, current = live._capture(price_cutoff=initial.price_cutoff)
    assert current.price_version == initial.price_version
    assert current.current_at(clock[0])
    clock[0] = START + timedelta(seconds=41)
    _, _, refreshed = live._capture(price_cutoff=initial.price_cutoff)
    coordinator = PlanningCoordinator(PlanningService(HighsSolver()), AsyncMock())
    coordinator.active = initial
    document = {"input_snapshot_id": initial.snapshot_id}
    assert coordinator.publication_rejection(document, clock[0], refreshed) == (
        "publication_inputs_expired"
    )


def test_report_during_solve_preserves_candidate_until_price_expiry(tmp_path):
    """Keep the running solve when a later HA report fails only the next solve's margin."""
    config = configuration()
    clock = [START]
    prices = PriceService("NL", None, None, make_store(tmp_path, PriceStore))
    prices.series = (epex(START - timedelta(minutes=59, seconds=20), hours=1),)
    contract = parse_contract(settings(), START - timedelta(hours=1))
    publish = AsyncMock()

    class HeldSolver:
        """Hold an actual HiGHS solution while the normal report handler runs."""

        async def solve(self, problem):
            """Deliver a newer observation before returning the candidate to planning."""
            result = await asyncio.to_thread(HighsSolver().solve, problem)
            clock[0] += timedelta(seconds=12)
            body = report_body(config, now=clock[0])
            await live.receive_async(parse_report(body, config, clock[0]))
            return result

    coordinator = PlanningCoordinator(
        PlanningService(HeldSolver(), clock=lambda: clock[0]), publish
    )
    basis = ContractBasisSource(CachedFuture(START), lambda: prices, lambda: contract)
    live = LiveInputs(coordinator, Mock(), basis, clock=lambda: clock[0])
    basis.price_publication_deadline = live.price_publication_deadline
    live.configuration = config

    async def scenario():
        """Submit the initial report and let the held solve receive its newer measurement."""
        await live.receive_async(parse_report(report_body(config, now=START), config, START))
        await coordinator.wait()
        publish.assert_awaited_once()
        assert coordinator.reason == "validated"
        assert live.replan_requested

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ("_source_selection", "PriceService"))
def test_price_factory_drains_cancelled_startup(tmp_path, monkeypatch, operation):
    """Cancellation retains the price archive until its startup worker exits."""
    engine = make_store(tmp_path, PriceStore).documents.engine
    entered, release = Event(), Event()

    def blocked_worker(*_args, **_kwargs):
        """Hold the startup call while the coroutine is cancelled."""
        entered.set()
        assert release.wait(5)

    async def open_prices():
        """Enter the same production price factory used for a market contract."""
        async with bootstrap.price_factory("NL")(engine):
            pytest.fail("A cancelled factory must not yield a price service")

    async def scenario():
        """Observe cancellation before and after the database worker is released."""
        worker = asyncio.create_task(open_prices())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            worker.cancel()
            await asyncio.sleep(0)
            assert not worker.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker

    monkeypatch.setattr(bootstrap, operation, blocked_worker)
    asyncio.run(scenario())


def test_partial_replacement_keeps_original_valid_forecast(tmp_path):
    """Reject an incomplete replacement and keep its last complete durable receipt."""

    async def scenario():
        """Preserve the full receipt when the newer source response has a gap."""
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


@pytest.mark.parametrize(
    ("header", "cooldown"),
    ((timedelta(seconds=2400), 40), (timedelta(days=500_000_000), 30)),
)
def test_published_recovery_respects_retry_after_from_receipt(tmp_path, header, cooldown):
    """Use a valid provider delay or ordinary backoff without blocking the other source."""

    async def scenario():
        """Check published-price retries around the response-relative backoff boundary."""
        start = START.replace(hour=13, minute=5)
        store = make_store(tmp_path, PriceStore)
        store.save((published(start.date(), start),))
        received = [start]

        class Exchange:
            """Return HTTP backoff before the next delivery calendar becomes available."""

            def __init__(self):
                """Record only actual calls through the service's published route."""
                self.calls = []

            async def fetch_day(self, day, now):
                """Report a rate limit on the first attempt and final data on the second."""
                self.calls.append(now)
                if len(self.calls) == 1:
                    received[0] = now + timedelta(seconds=8)
                    raise PricesUnavailable("price_http_429", retry_after=header)
                return published(day, now)

        exchange, predictor = Exchange(), Predictor()
        service = PriceService("NL", exchange, predictor, store, clock=lambda: received[0])
        await service.refresh(start)
        assert predictor.calls == [start]
        resume = start + timedelta(minutes=cooldown, seconds=8)
        await service.refresh(resume - timedelta(seconds=1))
        await service.refresh(resume)
        assert exchange.calls == [start, resume]
        assert service.complete(start.date() + timedelta(days=1))

    asyncio.run(scenario())
