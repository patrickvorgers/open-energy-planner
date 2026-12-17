"""Settled price provenance and replay events remain independently observable."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.savings.storage.adapters.sqlalchemy import SettlementStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTUALS,
    PRICE_VERSIONS,
    PUBLISHED_EVENTS,
    SCHEMA,
)
from tests.database.contracts.test_jeroen_prices import make_selection
from tests.database.contracts.test_selection_store_backends import NOW, evidence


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
            select(PUBLISHED_EVENTS.c.sequence, PRICE_VERSIONS.c.identity.label("version"))
            .select_from(PUBLISHED_EVENTS.join(PRICE_VERSIONS))
            .where(PUBLISHED_EVENTS.c.area == area)
            .order_by(PUBLISHED_EVENTS.c.sequence)
        ).all()
    assert [event.version for event in events] == [original.version, corrected.version]
    assert events[1].sequence == events[0].sequence + 1
    assert documents.read(f"{original.version}.json")["points"][0]["end"] == point.end.isoformat()


def test_published_archive_supplies_matched_truth_for_the_current_pair(selection_store):
    """A restarted assessment uses final prices but discards a different pair's saved streak."""
    adapter, area = selection_store
    original = make_selection(adapter.engine, area)
    pair = original.comparisons[0]
    entries, actuals = evidence()
    issued = NOW - timedelta(days=8)
    pair.store.update(area, entries, (), issued, issued - timedelta(days=30), pair.decide)

    retained = PriceSeries(
        "nord_pool",
        area,
        "EUR",
        NOW,
        NOW,
        None,
        tuple(
            PricePoint(
                row.target, row.target + timedelta(hours=1), row.price, PriceKind.PUBLISHED, 60
            )
            for row in actuals
        ),
    )
    prices = PriceStore(original.documents)
    corrected = replace(
        retained,
        source_id="confirmed",
        received_at=NOW + timedelta(minutes=1),
        points=tuple(replace(point, value=0.005) for point in retained.points[::2]),
    )
    prices.save((retained, corrected))
    prices.save((retained, corrected))  # Exercise the batch check for already archived versions.
    original.documents.write(
        original.state_name,
        {
            "1": {
                "preferred_source": "first",
                "challenger": "second",
                "streak": 2,
                "assessed_on": (NOW - timedelta(days=1)).date().isoformat(),
                "primary_source": "first",
                "alternative_source": "third",
            }
        },
    )

    reopened = make_selection(adapter.engine, area)
    service = PriceService(area, None, None, PriceStore(reopened.documents), selection=reopened)
    assert service.series == (retained, corrected)
    asyncio.run(service.assess(corrected.received_at))

    state = reopened.state(1)
    assert service.document(NOW)["forecast_selection"][1]["recommended_source"] == "first"
    assert (state["primary_source"], state["alternative_source"]) == ("first", "second")
    assert (state["challenger"], state["streak"], state["matched_hours"]) == (
        "second",
        1,
        len(actuals),
    )
    assert (state["primary_mae"], state["alternative_mae"]) == pytest.approx((0.0175, 0.0125))
    with adapter.engine.connect() as connection:
        versions = connection.scalars(
            select(PRICE_VERSIONS.c.identity)
            .select_from(ACTUALS.join(PRICE_VERSIONS))
            .where(ACTUALS.c.area == area)
            .order_by(ACTUALS.c.target)
        ).all()
    assert versions == [corrected.version, retained.version] * (len(actuals) // 2)
