"""Automatic HA transport preserves published-price validation, retries and corrections."""

import asyncio
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from open_energy_planner.activities.events import Events, Health
from open_energy_planner.prices.adapters.home_assistant import AutomaticPublishedPrices
from open_energy_planner.prices.adapters.nord_pool import NordPoolPrices
from open_energy_planner.prices.model import PricesUnavailable
from open_energy_planner.prices.service import PriceService, PublicationSchedule
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.activities import ActivityStore
from tests.app.price.support.series import published
from tests.database.support.archive import make_store


class MemoryStore:
    """Retain accepted immutable series without involving financial database fixtures."""

    def __init__(self):
        """Start with no published evidence."""
        self.series = ()

    def load(self):
        """Return exactly the last successfully saved series."""
        return self.series

    def save(self, series):
        """Record the proposed immutable cache."""
        self.series = series


def report(source, now, *, available=True, reason="ready"):
    """Build a peer discovery response with no synthetic price observations."""
    return {
        **{key: value for key, value in source.request(now).items() if key != "days"},
        "available": available,
        "reason": reason,
        "responses": [],
    }


def response(source, day, now, *, value=-50):
    """Specify full market-day hourly intervals and negative EUR/MWh prices independently."""
    requested = next(row for row in source.request(now)["days"] if row["date"] == day.isoformat())
    left, right = PublicationSchedule().bounds(day)
    return {
        **requested,
        "data": {
            "NL": [
                {
                    "start": (left + timedelta(hours=index)).isoformat(),
                    "end": (left + timedelta(hours=index + 1)).isoformat(),
                    "price": value,
                }
                for index in range(int((right - left).total_seconds() / 3600))
            ]
        },
    }


@pytest.mark.parametrize("day, hours", [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_ha_day_uses_existing_admission_and_keeps_dst_negative_prices(day, hours, tmp_path):
    """HA values convert once to EUR/kWh and preserve the full 23/25-hour delivery day."""

    async def scenario():
        """Refresh through the real price service before and after a peer response."""
        now = datetime.combine(day, datetime.min.time(), UTC)
        direct = AsyncMock()
        source = AutomaticPublishedPrices("NL", direct)
        store = make_store(tmp_path, PriceStore)
        service = PriceService("NL", source, None, store)
        service.events = Events(ActivityStore(store.documents.engine), lambda: now)
        owner = service.activity_owner(source)
        try:
            await service.refresh(now)
            (pending,) = service.activity_requests.values()
            assert service.events.health[owner]["state"] == Health.UNKNOWN
            assert (
                "Waiting for the requested Home Assistant price delivery"
                in (service.events.running[pending]["detail"])
            )
            body = report(source, now)
            body["responses"] = [response(source, day, now)]
            source.receive(body, now)
            service.attempts.clear()
            await service.refresh(now)
        finally:
            await service.events.close()
        assert service.complete(day)
        (accepted,) = store.load()
        assert len(accepted.points) == hours
        assert {point.value for point in accepted.points} == {-0.05}
        assert service.events.health[owner]["state"] == Health.AVAILABLE
        assert not service.activity_requests and not service.events.running
        (completed,) = (
            frame["value"]
            for frame in service.events.replay
            if frame["topic"] == "activity" and frame["value"]["state"] == "completed"
        )
        assert completed["id"] == pending
        direct.fetch_day.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("day, hours", [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_both_transports_preserve_same_final_delivery_day(day, hours):
    """A discovery change may switch transport without changing the admitted official price points."""

    async def scenario():
        """Use the real direct decoder and HA admission with separate, synthetic provider responses."""
        now = datetime.combine(day, datetime.min.time(), UTC)
        client = AsyncMock()
        direct = NordPoolPrices(client, "NL")
        source = AutomaticPublishedPrices("NL", direct)
        with pytest.raises(PricesUnavailable, match="home_assistant_prices_pending"):
            await source.fetch_day(day, now)
        acknowledged = response(source, day, now)
        source.receive({**report(source, now), "responses": [acknowledged]}, now)
        peer = await source.fetch_day(day, now)
        client.get.assert_not_awaited()

        client.get.return_value = {
            "currency": "EUR",
            "market": "DayAhead",
            "deliveryDateCET": day.isoformat(),
            "areaStates": [{"state": "Final", "areas": ["NL"]}],
            "updatedAt": now.isoformat(),
            "multiAreaEntries": [
                {
                    "deliveryStart": row["start"],
                    "deliveryEnd": row["end"],
                    "entryPerArea": {"NL": row["price"]},
                }
                for row in acknowledged["data"]["NL"]
            ],
        }
        source.receive(report(source, now, available=False, reason="not_loaded"), now)
        portal = await source.fetch_day(day, now)
        assert portal.source_id == peer.source_id == "nord_pool"
        assert portal.points == peer.points
        assert len(portal.points) == hours
        assert {point.value for point in portal.points} == {-0.05}
        assert {point.native_resolution_minutes for point in portal.points} == {60}
        assert portal.issued_at == now
        assert peer.issued_at is None
        assert source.last_transport == "Direct"
        client.get.assert_awaited_once_with(
            direct.ENDPOINT,
            {
                "date": day.isoformat(),
                "market": "DayAhead",
                "deliveryArea": "NL",
                "currency": "EUR",
            },
        )

    asyncio.run(scenario())


def test_discovery_outage_does_not_duplicate_provider_calls_and_stale_falls_back():
    """Selected HA failures wait while absent, stale or never-connected HA permits direct access."""

    async def scenario():
        """Exercise eligibility transitions without accepting a fabricated market day."""
        now = datetime(2026, 11, 1, 8, tzinfo=UTC)
        direct = AsyncMock()
        source = AutomaticPublishedPrices("NL", direct)
        for reason in ("ready", "waiting_for_publication", "request_failed"):
            source.receive(report(source, now, reason=reason), now)
            with pytest.raises(PricesUnavailable):
                await source.fetch_day(now.date(), now)
        direct.fetch_day.assert_not_awaited()
        await source.fetch_day(now.date(), now + timedelta(minutes=3))
        assert direct.fetch_day.await_count == 1
        source.receive(report(source, now, available=False, reason="not_configured"), now)
        await source.fetch_day(now.date(), now)
        assert direct.fetch_day.await_count == 2
        unconnected = AutomaticPublishedPrices("NL", direct)
        with pytest.raises(PricesUnavailable):
            await unconnected.fetch_day(now.date(), now)
        await unconnected.fetch_day(now.date(), now + timedelta(minutes=3))
        assert direct.fetch_day.await_count == 3
        assert unconnected.request(now)["days"] == []
        assert unconnected.document(now + timedelta(minutes=3))["selected"] == "nord_pool_direct"

    asyncio.run(scenario())


def test_invalid_report_is_atomic_and_old_ack_cannot_satisfy_correction():
    """Incomplete or mismatched reports leave discovery intact and old replies cannot mask corrections."""

    async def scenario():
        """Replay an acknowledgement against a newly requested correction for the same day."""
        now = datetime(2026, 11, 1, 8, tzinfo=UTC)
        source = AutomaticPublishedPrices("NL", AsyncMock())
        with pytest.raises(PricesUnavailable):
            await source.fetch_day(now.date(), now)
        body = report(source, now)
        body["responses"] = [response(source, now.date(), now)]
        incomplete = deepcopy(body)
        incomplete["responses"][0]["data"]["NL"].pop()
        for invalid in (incomplete, {**body, "currency": "SEK"}, {**body, "market_area": "BE"}):
            with pytest.raises(ValueError):
                source.receive(invalid, now)
            assert source.reported_at is None
            assert source.responses == {}
        source.receive(body, now)
        assert (await source.fetch_day(now.date(), now)).points[0].value == -0.05
        source.receive(body, now)
        assert source.responses == {}
        with pytest.raises(PricesUnavailable):
            await source.fetch_day(now.date(), now)
        source.receive(body, now)
        assert source.responses == {}
        assert source.request(now)["days"][0]["request_id"] != body["responses"][0]["request_id"]

    asyncio.run(scenario())


def test_valid_first_day_is_not_queued_when_second_day_has_an_internal_gap():
    """A paired response commits neither day until both have continuous market coverage."""

    async def scenario():
        """Keep both request IDs until the whole report passes validation."""
        now = datetime(2026, 11, 1, 8, tzinfo=UTC)
        today, tomorrow = now.date(), now.date() + timedelta(days=1)
        direct = AsyncMock()
        source = AutomaticPublishedPrices("NL", direct)
        for day in (today, tomorrow):
            with pytest.raises(PricesUnavailable, match="home_assistant_prices_pending"):
                await source.fetch_day(day, now)
        pending = source.request(now)
        body = report(source, now)
        body["responses"] = [response(source, today, now), response(source, tomorrow, now)]
        invalid = deepcopy(body)
        del invalid["responses"][1]["data"]["NL"][3]

        with pytest.raises(ValueError, match="Incomplete HA price day"):
            source.receive(invalid, now)
        assert source.reported_at is None
        assert source.responses == {}
        assert source.request(now) == pending

        changed, admitted = source.receive(body, now)
        assert changed and [day for day, _ in admitted] == [today, tomorrow]
        assert source.request(now)["days"] == []
        for day in (today, tomorrow):
            assert (await source.fetch_day(day, now)).points[0].value == -0.05
        direct.fetch_day.assert_not_awaited()

    asyncio.run(scenario())


def test_late_ha_response_during_direct_fetch_cannot_satisfy_later_correction():
    """A successful direct fallback retires both pending work and an HA reply received mid-fetch."""

    async def scenario():
        """Pause direct retrieval, deliver the old HA request, then request a fresh correction."""
        now = datetime(2026, 11, 1, 8, tzinfo=UTC)
        started, release = asyncio.Event(), asyncio.Event()
        direct_prices = published(now.date(), now, value=0.2)

        async def fetch_day(_day, _now):
            """Hold direct prices while the authenticated HA bridge catches up."""
            started.set()
            await release.wait()
            return direct_prices

        source = AutomaticPublishedPrices("NL", AsyncMock(fetch_day=fetch_day))
        with pytest.raises(PricesUnavailable):
            await source.fetch_day(now.date(), now)
        body = report(source, now)
        body["responses"] = [response(source, now.date(), now)]
        later = now + timedelta(minutes=3)
        retrieval = asyncio.create_task(source.fetch_day(now.date(), later))
        await started.wait()
        source.receive(body, later)
        release.set()
        assert await retrieval is direct_prices
        with pytest.raises(PricesUnavailable):
            await source.fetch_day(now.date(), later)
        assert source.request(later)["days"][0]["request_id"] != body["responses"][0]["request_id"]

    asyncio.run(scenario())
