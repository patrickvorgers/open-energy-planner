"""Authenticated whole-day reads remain independent of contracts and plans."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from open_energy_planner.app import create_app
from open_energy_planner.contracts.planning_basis import ContractBasisSource
from open_energy_planner.contracts.wire import parse_contract
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery
from open_energy_planner.prices.adapters.home_assistant import AutomaticPublishedPrices
from open_energy_planner.prices.adapters.nord_pool import NordPoolPrices
from open_energy_planner.prices.daily import DailyPrices
from open_energy_planner.prices.model import PriceKind, PricesUnavailable
from open_energy_planner.prices.runtime import ConfiguredPrices
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import PUBLISHED_EVENTS, PUBLISHED_PRICES
from tests.app.contract.support.settings import settings
from tests.app.contract.test_contract_app import CachedFuture
from tests.app.installation.support.problems import installation_problem
from tests.app.price.test_prices import published
from tests.ha_contract.support.metadata import setup_metadata
from tests.ha_contract.test_observation_inputs import configuration

TOKEN = "local-daily-price-test-0123456789abcdef"


async def _read_final_delivery_day(session, url, evidence, headers):
    """Check authenticated admission and keep the original final-day reference."""
    async with session.get(url + "/v1/prices/daily") as response:
        assert response.status == 401
    async with session.post(
        url + "/v1/ha/catalogue",
        json={**setup_metadata(), "timezone": "Europe/Amsterdam"},
        headers=headers,
    ) as response:
        assert response.status == 200
    params = {
        "start": evidence.points[0].start.isoformat(),
        "end": evidence.points[-1].end.isoformat(),
    }
    async with session.get(url + "/v1/prices/daily", params=params, headers=headers) as response:
        assert response.status == 200
        document = await response.json()
    assert document["days"][0]["status"] == "final"
    assert document["days"][0]["cheapest"] == [
        point.start.isoformat() for point in evidence.points[:12]
    ]
    for invalid in (
        {"start": "2026-11-17T00:00:00", "end": "2026-11-18T00:00:00Z"},
        {"start": "private-query-sentinel"},
        {"start": "2026-11-17T00:00:00Z", "end": "2026-11-22T00:00:00Z"},
        {"start": params["end"], "end": params["start"]},
    ):
        async with session.get(
            url + "/v1/prices/daily", params=invalid, headers=headers
        ) as response:
            assert response.status == 400
            assert "private-query-sentinel" not in await response.text()
    return params, document


def test_daily_price_api_requires_authentication_and_bounded_aware_periods(tmp_path, monkeypatch):
    """Real HTTP rejects invalid inputs/configuration and withdraws uncovered future rankings while retaining final days."""
    monkeypatch.setattr("open_energy_planner.app.PRICE_SCHEDULE_POLL_SECONDS", 0.01)

    async def scenario():
        """Exercise production routing and persistence with one independently generated final day."""
        now = datetime.now(UTC)
        day = now.astimezone(ZoneInfo("Europe/Amsterdam")).date()
        evidence = published(day, now)
        future_published = published(day + timedelta(days=1), now)
        forecast = replace(
            future_published,
            source_id="forecast_test",
            expires_at=now + timedelta(hours=6),
            points=tuple(
                replace(point, kind=PriceKind.FORECAST) for point in future_published.points
            ),
        )
        configuration_issue = None
        configured_prices = None

        @asynccontextmanager
        async def factory(engine):
            """Provide offline source evidence without requesting any market provider."""
            nonlocal configured_prices

            async def read_area():
                """Expose a controllable admission issue while retaining the last service."""
                return "NL", configuration_issue

            @asynccontextmanager
            async def opened(_area):
                """Provide a real price service and retained final-day evidence without HTTP sources."""
                documents = SqlDocuments(engine, "prices")
                service = PriceService("NL", None, None, PriceStore(documents))
                service.series = (evidence, forecast)
                DailyPrices(documents).update(
                    service.daily_timeline(now), "NL", "Europe/Amsterdam", now
                )
                yield service

            configured_prices = ConfiguredPrices(read_area, opened)
            try:
                await configured_prices.configure()
                yield configured_prices
            finally:
                await configured_prices.close()

        app = create_app(tmp_path, TOKEN, source="home_assistant", price_factory=factory)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with ClientSession() as session:
                headers = {"Authorization": "Bearer " + TOKEN}
                params, document = await _read_final_delivery_day(session, url, evidence, headers)
                future_params = {
                    "start": forecast.points[0].start.isoformat(),
                    "end": forecast.points[-1].end.isoformat(),
                }
                async with session.get(
                    url + "/v1/prices/daily", params=future_params, headers=headers
                ) as response:
                    assert (await response.json())["days"][0]["status"] == "provisional"
                configured_prices.service.series = ()
                async with asyncio.timeout(5):
                    while True:
                        async with session.get(
                            url + "/v1/prices/daily", params=future_params, headers=headers
                        ) as response:
                            future = (await response.json())["days"][0]
                        if future["status"] == "incomplete":
                            break
                        await asyncio.sleep(0.01)
                assert future["quarters"] == future["cheapest"] == future["most_expensive"] == []
                async with session.get(
                    url + "/v1/prices/daily", params=params, headers=headers
                ) as response:
                    assert response.status == 200
                    assert (await response.json())["days"] == document["days"]
                configuration_issue = "contract_cache_unreadable"
                await configured_prices.configure()
                assert (
                    configured_prices.market_area == "NL" and configured_prices.service is not None
                )
                async with session.get(
                    url + "/v1/prices/daily", params=params, headers=headers
                ) as response:
                    assert response.status == 200
                    assert await response.json() == {
                        "days": [],
                        "issue": "daily_prices_unavailable",
                    }
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_daily_refresh_withdraws_forecast_that_expires_during_provider_wait(tmp_path, monkeypatch):
    """A provider wait crossing expiry cannot preserve future provisional rankings with an old clock."""
    current = datetime(2026, 11, 17, 12, tzinfo=UTC)

    class Clock(datetime):
        """Advance app wall time deterministically without changing source delivery times."""

        @classmethod
        def now(cls, zone=None):
            """Return the scenario clock in the requested timezone."""
            return current.astimezone(zone)

    monkeypatch.setattr("open_energy_planner.app.datetime", Clock)
    monkeypatch.setattr("open_energy_planner.app.PRICE_SCHEDULE_POLL_SECONDS", 3600)

    async def scenario():
        """Run the actual refresh lifecycle once across expiry and inspect its durable result."""
        nonlocal current
        started, release = asyncio.Event(), asyncio.Event()
        daily = None
        published_day = published(current.date() + timedelta(days=1), current)
        forecast = replace(
            published_day,
            expires_at=current + timedelta(minutes=5),
            points=tuple(
                replace(
                    point,
                    start=point.start + timedelta(hours=1),
                    end=point.end + timedelta(hours=1),
                    kind=PriceKind.FORECAST,
                )
                for point in published_day.points
            ),
        )
        start, end = forecast.points[0].start, forecast.points[-1].end

        @asynccontextmanager
        async def factory(engine):
            """Retain tomorrow's provisional day before an offline provider wait crosses expiry."""
            nonlocal daily
            documents = SqlDocuments(engine, "prices")
            service = PriceService("NL", None, None, PriceStore(documents))
            service.series = (forecast,)
            daily = DailyPrices(documents)
            daily.update(service.daily_timeline(current), "NL", "UTC", current)

            async def refresh(_now):
                """Hold the original refresh clock while the provider is awaiting a response."""
                started.set()
                await release.wait()

            monkeypatch.setattr(service, "refresh", refresh)
            yield service

        runner = web.AppRunner(create_app(tmp_path, TOKEN, price_factory=factory))
        await runner.setup()
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            assert daily.read("NL", "UTC", start, end)[0]["status"] == "provisional"
            current = forecast.expires_at + timedelta(minutes=1)
            release.set()
            async with asyncio.timeout(3):
                while daily.read("NL", "UTC", start, end)[0]["status"] != "incomplete":
                    await asyncio.sleep(0.01)
            result = daily.read("NL", "UTC", start, end)[0]
            assert result["quarters"] == result["cheapest"] == result["most_expensive"] == []
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def _official_portal_client(day, now, hour_rows):
    """Supply official wire fixtures through the real direct-source adapter."""

    async def portal_day(_endpoint, query):
        """Supply the requested official provider envelope without an external network request."""
        if query["date"] != day.isoformat():
            raise PricesUnavailable("fixture_not_published")
        assert query["currency"] == "EUR" and query["deliveryArea"] == "NL"
        return {
            "currency": "EUR",
            "market": "DayAhead",
            "deliveryDateCET": day.isoformat(),
            "updatedAt": now.isoformat(),
            "areaStates": [{"state": "Final", "areas": ["NL"]}],
            "multiAreaEntries": [
                {
                    "deliveryStart": row["start"],
                    "deliveryEnd": row["end"],
                    "entryPerArea": {"NL": row["price"]},
                }
                for row in hour_rows
            ],
        }

    client = AsyncMock()
    client.get.side_effect = portal_day
    return client


async def _wait_requested_delivery(source, now, day):
    """Wait for the real Home Assistant bridge to request this delivery day."""
    while not (requests := source.request(now)["days"]):
        await asyncio.sleep(0.01)
    requested = next(row for row in requests if row["date"] == day.isoformat())
    return requested


async def _wait_final_ranking(session, headers, start, end):
    """Read the real endpoint until it publishes a final daily ranking."""
    while True:
        response = await session.get(
            "/v1/prices/daily",
            headers=headers,
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        assert response.status == 200
        days = (await response.json())["days"]
        if days and days[0]["status"] == "final":
            return days
        await asyncio.sleep(0.01)


def _assert_ranked_delivery(day, start, end, hours, days):
    """Require the original day, bounds, negative price and exact ranked quarters."""
    assert len(days) == 1
    result = days[0]
    assert (result["day"], result["status"], result["currency"]) == (
        day.isoformat(),
        "final",
        "EUR",
    )
    quarters = result["quarters"]
    assert len(quarters) == hours * 4
    assert quarters[0]["start"] == start.isoformat() and quarters[-1]["end"] == end.isoformat()
    assert quarters[0]["market_price"] == -0.05
    assert all(row["price_kind"] == "published" for row in quarters)
    assert result["cheapest"] == [
        (start + timedelta(minutes=15 * index)).isoformat() for index in range(12)
    ]
    assert result["most_expensive"] == [
        (start + timedelta(hours=hour, minutes=15 * quarter)).isoformat()
        for hour in range(hours - 1, hours - 4, -1)
        for quarter in range(4)
    ]


@pytest.mark.parametrize("day,hours", [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
@pytest.mark.parametrize("transport", ["direct", "home_assistant"])
def test_official_delivery_day_reaches_retained_ranking_api(
    tmp_path, monkeypatch, day, hours, transport
):
    """The admitted EUR delivery day keeps its DST bounds, negative rate and exact ranks on HTTP."""

    async def scenario():
        """Accept provider wire data in the real price service, then read its durable day projection."""
        timezone = "Europe/Amsterdam"
        zone = ZoneInfo(timezone)
        start = datetime.combine(day, datetime.min.time(), zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone).astimezone(UTC)
        assert end - start == timedelta(hours=hours)
        now = start + timedelta(hours=2)

        class DeliveryClock(datetime):
            """Use one delivery clock across the actual worker and HA report endpoint."""

            @classmethod
            def now(cls, timezone=None):
                """Return the fixed instant in the clock consumer’s requested timezone."""
                return now.astimezone(timezone)

        monkeypatch.setattr("open_energy_planner.app.datetime", DeliveryClock)
        monkeypatch.setattr(
            "open_energy_planner.home_assistant.market_prices.datetime", DeliveryClock
        )
        monkeypatch.setattr("open_energy_planner.app.PRICE_SCHEDULE_POLL_SECONDS", 0.01)
        hour_rows = [
            {
                "start": (start + timedelta(hours=index)).isoformat(),
                "end": (start + timedelta(hours=index + 1)).isoformat(),
                "price": -50 if index < 3 else index * 2,
            }
            for index in range(hours)
        ]

        client = _official_portal_client(day, now, hour_rows)
        source = AutomaticPublishedPrices("NL", NordPoolPrices(client, "NL"))
        available = transport == "home_assistant"
        discovery = {
            "market_area": "NL",
            "currency": "EUR",
            "available": available,
            "reason": "ready" if available else "not_loaded",
            "responses": [],
        }
        source.receive(discovery, now)
        service = None

        @asynccontextmanager
        async def factory(engine):
            """Install an empty price service and leave delivery and ranking to the worker."""
            nonlocal service
            documents = SqlDocuments(engine, "prices")
            service = PriceService("NL", source, None, PriceStore(documents))
            yield service

        app = create_app(tmp_path, TOKEN, source="home_assistant", price_factory=factory)
        headers = {"Authorization": "Bearer " + TOKEN}
        async with TestClient(TestServer(app)) as session:
            catalog = await session.post(
                "/v1/ha/catalogue", json={**setup_metadata(), "timezone": timezone}, headers=headers
            )
            assert catalog.status == 200
            async with asyncio.timeout(5):
                if available:
                    requested = await _wait_requested_delivery(source, now, day)
                    response = await session.post(
                        "/v1/ha/market-prices",
                        headers=headers,
                        json={**discovery, "responses": [{**requested, "data": {"NL": hour_rows}}]},
                    )
                    assert response.status == 200
                    assert await response.json() == {"accepted": True}
                days = await _wait_final_ranking(session, headers, start, end)
            if available:
                client.get.assert_not_awaited()
            else:
                client.get.assert_awaited_once()
            assert service.complete(day)
            [accepted] = service.series
            assert len(accepted.points) == hours and accepted.points[0].value == -0.05
            assert_committed_publication(service.store.documents.engine, accepted)
            assert service.store.load() == (accepted,)
            assert_published_prices_reach_planning(service.store, accepted, now)
        _assert_ranked_delivery(day, start, end, hours, days)

    asyncio.run(scenario())


def assert_published_prices_reach_planning(store, accepted, now):
    """Solve with the same durable market revision that supplies the day ranking."""
    restored = PriceService("NL", None, None, store)
    future = CachedFuture(now)
    future.problem = installation_problem(future.problem.intervals, battery=Battery(1, 0.5))
    rules = parse_contract(settings(), now - timedelta(hours=1))
    basis = ContractBasisSource(future, lambda: restored, lambda: rules).current(
        configuration(), now
    )

    assert [step.buy_price for step in basis.problem.intervals] == pytest.approx([0.0605, 0.0605])
    assert {entry.source_version for entry in basis.tariff_evidence} == {accepted.version}
    (valuation,) = basis.problem.terminal_valuations
    assert valuation.price_basis == "post_horizon_prices"
    assert valuation.rate > 0
    assert {entry.source_version for entry in valuation.tariff_evidence} == {accepted.version}
    assert len(HighsSolver().solve(basis.problem).plan.flows) == 2


def assert_committed_publication(engine, source):
    """Verify native settled prices and their ordered replay events before any cache replay."""
    with engine.connect() as connection:
        prices = connection.execute(
            select(PUBLISHED_PRICES)
            .where(
                PUBLISHED_PRICES.c.area == source.market_area,
                PUBLISHED_PRICES.c.currency == source.currency,
            )
            .order_by(PUBLISHED_PRICES.c.start)
        ).all()
        events = connection.execute(
            select(PUBLISHED_EVENTS)
            .where(
                PUBLISHED_EVENTS.c.area == source.market_area,
                PUBLISHED_EVENTS.c.currency == source.currency,
            )
            .order_by(PUBLISHED_EVENTS.c.sequence)
        ).all()
    assert [(row.start, row.end, row.price, row.version) for row in prices] == [
        (
            point.start.isoformat(timespec="microseconds"),
            point.end.isoformat(timespec="microseconds"),
            point.value,
            source.version,
        )
        for point in source.points
    ]
    assert [(event.start, event.version) for event in events] == [
        (row.start, source.version) for row in prices
    ]
    assert [event.sequence for event in events] == list(
        range(events[0].sequence, events[0].sequence + len(source.points))
    )
