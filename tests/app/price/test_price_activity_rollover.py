"""Close expired market-day work without changing today's pending price identity."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

from open_energy_planner.activities.events import Events, Health, Outcome
from open_energy_planner.prices.adapters.home_assistant import AutomaticPublishedPrices
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.activities import ActivityStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.price.test_ha_prices import report, response


def test_ha_price_rollover_closes_only_the_expired_delivery_request(tmp_path, monkeypatch):
    """Match live, replayed and durable outcomes across a market-local midnight."""

    async def scenario(repository):
        """Use the genuine HA adapter and app-owned persistence for both delivery days."""
        before = datetime(2026, 10, 25, 22, 59, tzinfo=UTC)
        after = before + timedelta(minutes=2)
        expired, current = before.date(), before.date() + timedelta(days=1)
        clock = [before]
        direct = AsyncMock()
        source = AutomaticPublishedPrices("NL", direct)
        activity_store = ActivityStore(repository.engine)
        events = Events(activity_store, lambda: clock[0])
        prices = PriceStore(SqlDocuments(repository.engine, "prices"))
        service = PriceService("NL", source, None, prices)
        service.events = events
        timeline = Mock(wraps=service.timeline)
        monkeypatch.setattr(service, "timeline", timeline)
        owner = service.activity_owner(source)
        try:
            source.receive(report(source, before), before)
            await service.refresh(before)
            pending_timeline_reads = timeline.call_count
            expired_id = service.activity_requests[owner, expired]
            current_id = service.activity_requests[owner, current]
            assert set(events.running) == {expired_id, current_id}
            await service.refresh(before + timedelta(seconds=5))
            assert service.activity_requests[owner, current] == current_id

            old_response = response(source, expired, before)
            current_response = response(source, current, before)
            cursor = events.cursor
            clock[0] = after
            assert source.request(after)["days"] == [
                {"date": current.isoformat(), "request_id": current_response["request_id"]}
            ]
            await service.refresh(after)
            assert set(events.running) == {current_id}
            assert service.activity_requests == {(owner, current): current_id}
            # Baseline and final projection, plus one evidence read for each pending day.
            assert pending_timeline_reads == 4

            clock[0] += timedelta(minutes=31)
            received_at = clock[0]
            accepted = report(source, received_at)
            accepted["responses"] = [old_response, current_response]
            _, candidates = source.receive(accepted, received_at)
            assert [day for day, _ in candidates] == [current]
            await service.refresh(received_at)
            assert not events.running
            direct.fetch_day.assert_not_awaited()
            assert len(prices.load()) == 1
            assert prices.load()[0].received_at == received_at
            assert service.complete(current)
            assert events.health[owner]["state"] == Health.AVAILABLE

            expected = [(expired_id, Outcome.CANCELLED), (current_id, Outcome.COMPLETED)]
            changes = events.changes(cursor)["events"]
            assert [
                (row["value"]["id"], row["value"]["state"])
                for row in changes
                if row["topic"] == "activity"
            ] == expected
            await events.flush()
            assert {
                row["id"]: row["state"]
                for row in activity_store.read(before, received_at + timedelta(seconds=1))
            } == dict(expected)
        finally:
            await events.close()

    with closing(SqlPlanRepository(tmp_path)) as repository:
        asyncio.run(scenario(repository))


async def _accept_initial_market_prices(source, service, clock, days):
    """Seed complete tariffs through the original HA request identities before correction."""
    opening = clock[0]
    source.receive(report(source, opening), opening)
    await service.refresh(opening)
    original_responses = [response(source, day, opening) for day in days]
    clock[0] += timedelta(minutes=31)
    received_at = clock[0]
    source.receive({**report(source, received_at), "responses": original_responses}, received_at)
    await service.refresh(received_at)


def test_ha_price_rollover_closes_an_unfinished_optional_correction(tmp_path):
    """Stop waiting once the correction window ends and keep the already accepted current tariffs."""

    async def scenario(repository):
        """Publish both days before the correction, then let its HA request cross market midnight."""
        before = datetime(2026, 10, 25, 22, 59, tzinfo=UTC)
        after = before + timedelta(minutes=2)
        yesterday, today = before.date(), before.date() + timedelta(days=1)
        opening = before - timedelta(hours=10)
        clock = [opening]
        direct = AsyncMock()
        source = AutomaticPublishedPrices("NL", direct)
        activity_store = ActivityStore(repository.engine)
        events = Events(activity_store, lambda: clock[0])
        prices = PriceStore(SqlDocuments(repository.engine, "prices"))
        service = PriceService("NL", source, None, prices)
        service.events = events
        owner = service.activity_owner(source)
        try:
            await _accept_initial_market_prices(source, service, clock, (yesterday, today))
            assert service.complete(yesterday) and service.complete(today)
            accepted = prices.load()
            assert not events.running

            correction_opened = before - timedelta(minutes=31)
            clock[0] = correction_opened
            source.receive(report(source, correction_opened), correction_opened)
            await service.refresh(correction_opened)
            correction_id = service.activity_requests[owner, today]
            original_request = source.request(correction_opened)["days"]
            assert set(events.running) == {correction_id}

            clock[0] = before
            source.receive(report(source, before), before)
            await service.refresh(before)
            assert service.activity_requests == {(owner, today): correction_id}
            assert source.request(before)["days"] == original_request
            late_correction = response(source, today, before, value=-200)
            cursor = events.cursor

            clock[0] = after
            await service.refresh(after)
            assert not events.running
            assert not service.activity_requests
            assert prices.load() == accepted
            assert service.complete(today)
            assert not any(
                row["topic"] == "health" and row["value"].get("state") == Health.DEGRADED
                for row in events.changes(cursor)["events"]
            )
            source.receive({**report(source, after), "responses": [late_correction]}, after)
            await service.refresh(after)
            assert prices.load() == accepted
            assert not events.running
            direct.fetch_day.assert_not_awaited()

            await events.flush()
            ended = activity_store.read(correction_opened, after + timedelta(seconds=1))
            assert [(row["id"], row["state"]) for row in ended] == [
                (correction_id, Outcome.CANCELLED)
            ]
        finally:
            await events.close()

    with closing(SqlPlanRepository(tmp_path)) as repository:
        asyncio.run(scenario(repository))
