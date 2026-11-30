"""Settled price provenance and replay events remain independently observable."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.savings.storage.adapters.sqlalchemy import SettlementStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import PUBLISHED_EVENTS, SCHEMA


def test_provenance_refresh_and_replay_are_distinct_from_a_published_end_correction(
    selection_store,
):
    """An equal price with new provenance stays quiet, while extending its coverage requests replay."""
    adapter, area = selection_store
    engine = adapter.engine
    SCHEMA.create_all(engine)
    documents = SqlDocuments(engine, "prices")
    prices, settlement = PriceStore(documents), SettlementStore(engine)
    start = datetime(2026, 11, 17, 10, tzinfo=UTC)
    point = PricePoint(start, start + timedelta(minutes=15), -0.05, PriceKind.PUBLISHED, 15)
    original = PriceSeries("first", area, "EUR", start, start, None, (point,))
    refreshed = replace(original, source_id="confirmed", received_at=start + timedelta(minutes=1))
    end = start + timedelta(minutes=30)
    corrected = replace(
        refreshed, received_at=start + timedelta(minutes=2), points=(replace(point, end=end),)
    )
    forecast = replace(
        corrected, source_id="preview", points=(replace(point, kind=PriceKind.FORECAST),)
    )

    prices.save((original,))
    prices.save((refreshed, forecast))
    assert PriceStore(documents).load() == (refreshed, forecast)
    [settled] = settlement.published(start, end, area)
    assert (settled["version"], settled["price"]) == (refreshed.version, -0.05)
    assert settlement.published(point.end, end, area) == []

    prices.save((corrected,))
    assert PriceStore(documents).load() == (corrected,)
    [extended] = settlement.published(point.end, end, area)
    assert (extended["version"], extended["price"], extended["end"]) == (
        corrected.version,
        -0.05,
        end.isoformat(timespec="microseconds"),
    )
    with engine.connect() as connection:
        events = connection.execute(
            select(PUBLISHED_EVENTS.c.sequence, PUBLISHED_EVENTS.c.version)
            .where(PUBLISHED_EVENTS.c.area == area)
            .order_by(PUBLISHED_EVENTS.c.sequence)
        ).all()
    assert [event.version for event in events] == [original.version, corrected.version]
    assert events[1].sequence == events[0].sequence + 1
    assert documents.read(f"{original.version}.json")["points"][0]["end"] == point.end.isoformat()
