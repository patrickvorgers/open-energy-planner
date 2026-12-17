"""Published price corrections use bounded SQL without altering replay or rollback."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import (
    PUBLISHED_EVENTS,
    PUBLISHED_PRICES,
    SCHEMA,
)
from tests.database.support.history_datasets import price_version_rows


def snapshot(engine, area):
    """Read committed settled rows and the original ordered replay events for one market."""
    with engine.connect() as connection:
        prices = connection.execute(
            price_version_rows(PUBLISHED_PRICES)
            .where(PUBLISHED_PRICES.c.area == area)
            .order_by(PUBLISHED_PRICES.c.start)
        ).all()
        events = connection.execute(
            price_version_rows(PUBLISHED_EVENTS)
            .where(PUBLISHED_EVENTS.c.area == area)
            .order_by(PUBLISHED_EVENTS.c.sequence)
        ).all()
    return prices, events


@pytest.mark.parametrize("failure_stage", ["projection", "replay"])
def test_mixed_publication_batches_keep_event_order_and_roll_back_late_failure(
    selection_store, failure_stage
):
    """A failure after the first projection or replay batch rolls back the entire save."""
    adapter, area = selection_store
    engine = adapter.engine
    SCHEMA.create_all(engine)
    documents = SqlDocuments(engine, "prices")
    store = PriceStore(documents)
    start = datetime(2026, 11, 17, tzinfo=UTC)
    quarter = timedelta(minutes=15)
    points = tuple(
        PricePoint(
            start + index * quarter, start + (index + 1) * quarter, 0.2, PriceKind.PUBLISHED, 15
        )
        for index in range(130)
    )
    original = PriceSeries(
        "first",
        area,
        "EUR",
        start,
        start,
        None,
        tuple(replace(point, value=-0.05) for point in points[::2]),
    )
    mixed = replace(original, points=points, received_at=start + quarter)
    failing = replace(
        mixed,
        received_at=start + 2 * quarter,
        points=tuple(replace(point, value=0.31) for point in points),
    )
    store.save((original,))
    writes = Counter()
    fail_write = False

    def capture(_connection, _cursor, statement, _parameters, _context, many):
        """Measure single statements and fail the second batch at the selected stage."""
        verb = statement.split()[0].upper()
        if verb not in {"INSERT", "UPDATE"}:
            return
        for table in (PUBLISHED_PRICES.name, PUBLISHED_EVENTS.name):
            if table in statement:
                assert not many
                writes[verb, table] += 1
        failed_write = {
            "projection": ("UPDATE", PUBLISHED_PRICES.name),
            "replay": ("INSERT", PUBLISHED_EVENTS.name),
        }[failure_stage]
        if fail_write and writes[failed_write] == 2:
            raise SQLAlchemyError("Synthetic failure after the first published batch")

    event.listen(engine, "before_cursor_execute", capture)
    try:
        store.save((mixed,))
        assert writes == {
            ("INSERT", PUBLISHED_PRICES.name): 1,
            ("UPDATE", PUBLISHED_PRICES.name): 1,
            ("INSERT", PUBLISHED_EVENTS.name): 2,
        }
        projected, replay = snapshot(engine, area)
        assert [row.price for row in projected] == [0.2] * len(points)
        assert [row.start for row in replay] == [
            point.start.isoformat(timespec="microseconds") for point in (*original.points, *points)
        ]
        assert [row.sequence for row in replay] == list(
            range(replay[0].sequence, replay[0].sequence + len(replay))
        )
        writes.clear()
        fail_write = True
        with pytest.raises(OSError, match="Document archive transaction failed"):
            store.save((failing,))
        expected = {("UPDATE", PUBLISHED_PRICES.name): 2}
        if failure_stage == "replay":
            expected["INSERT", PUBLISHED_EVENTS.name] = 2
        assert writes == expected
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert snapshot(engine, area) == (projected, replay)
    assert documents.read("current.json") == [mixed.version]
    assert not documents.exists(f"{failing.version}.json")


def publication_batch_counts(engine, store, batches):
    """Measure projection and replay statements independently for each submitted batch."""
    observed = Counter()

    def capture(_connection, _cursor, statement, _parameters, _context, many):
        """Record executed SQL while requiring one call for each whole statement."""
        verb = statement.split()[0].upper()
        for table in (PUBLISHED_PRICES.name, PUBLISHED_EVENTS.name):
            if table in statement:
                assert not many
                observed[verb, table] += 1

    results = []
    event.listen(engine, "before_cursor_execute", capture)
    try:
        for batch in batches:
            store.save(batch)
            results.append(observed.copy())
            observed.clear()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return results


def assert_overlap_statement_counts(initial, combined, repeated):
    """Initial ingestion, ordered correction and replay each have a fixed query budget."""
    assert initial == {
        ("SELECT", PUBLISHED_EVENTS.name): 1,
        ("SELECT", PUBLISHED_PRICES.name): 1,
        ("INSERT", PUBLISHED_PRICES.name): 1,
        ("INSERT", PUBLISHED_EVENTS.name): 1,
    }
    assert combined == {
        ("SELECT", PUBLISHED_EVENTS.name): 1,
        ("SELECT", PUBLISHED_PRICES.name): 2,
        ("INSERT", PUBLISHED_PRICES.name): 1,
        ("UPDATE", PUBLISHED_PRICES.name): 1,
        ("INSERT", PUBLISHED_EVENTS.name): 1,
    }
    assert repeated == {("SELECT", PUBLISHED_PRICES.name): 2}


def test_overlapping_sources_batch_projection_without_collapsing_replay(selection_store):
    """Keep ordered price events while writing each market/currency projection only once."""
    adapter, area = selection_store
    engine = adapter.engine
    SCHEMA.create_all(engine)
    documents = SqlDocuments(engine, "prices")
    store = PriceStore(documents)
    start = datetime(2026, 11, 17, tzinfo=UTC)
    quarter = timedelta(minutes=15)
    point = PricePoint(start, start + quarter, -0.05, PriceKind.PUBLISHED, 15)
    next_point = replace(point, start=point.end, end=point.end + quarter)
    first = PriceSeries("first", area, "EUR", start, start, None, (point,))
    next_source = replace(first, source_id="next", points=(next_point,))
    equal_receipt = replace(
        first,
        source_id="second",
        points=(replace(point, value=-0.08), replace(next_point, value=0.2)),
    )
    older = replace(first, source_id="older", received_at=start - quarter, issued_at=None)
    other_currency = replace(first, currency="GBP", points=(point,))
    provenance = replace(
        equal_receipt,
        source_id="confirmed",
        received_at=start + quarter,
        points=equal_receipt.points[:1],
    )
    later_repeat = replace(provenance, received_at=start + 3 * quarter)
    delayed = replace(provenance, received_at=start + 2 * quarter, points=(point,))
    fresh = replace(delayed, received_at=start + 4 * quarter)
    initial, combined, repeated = publication_batch_counts(
        engine,
        store,
        (
            (first, next_source),
            (equal_receipt, older, provenance, later_repeat, delayed, other_currency),
            (later_repeat, delayed, other_currency),
        ),
    )

    prices, replay = snapshot(engine, area)
    start_key, next_key = (value.isoformat(timespec="microseconds") for value in (start, point.end))
    assert {
        (row.currency, row.start): (row.price, row.version, row.received_at) for row in prices
    } == {
        ("EUR", start_key): (
            -0.08,
            provenance.version,
            later_repeat.received_at.isoformat(timespec="microseconds"),
        ),
        ("EUR", next_key): (0.2, equal_receipt.version, start_key),
        ("GBP", start_key): (-0.05, other_currency.version, start_key),
    }
    assert [(row.currency, row.start, row.version) for row in replay] == [
        ("EUR", start_key, first.version),
        ("EUR", next_key, next_source.version),
        ("EUR", start_key, equal_receipt.version),
        ("EUR", next_key, equal_receipt.version),
        ("GBP", start_key, other_currency.version),
    ]
    assert [row.sequence for row in replay] == list(
        range(replay[0].sequence, replay[0].sequence + 5)
    )
    assert_overlap_statement_counts(initial, combined, repeated)

    assert later_repeat.version == provenance.version
    assert (
        documents.read(f"{provenance.version}.json")["received_at"]
        == provenance.received_at.isoformat()
    )
    assert PriceStore(documents).load() == (provenance, delayed, other_currency)
    assert snapshot(engine, area) == (prices, replay)

    assert_fresh_correction(store, fresh, delayed, replay)


def assert_fresh_correction(store, fresh, delayed, replay):
    """Apply the late correction and verify exactly one new replay event after reopen."""
    store.save((fresh,))
    engine, area = store.documents.engine, fresh.market_area
    corrected, recorded = snapshot(engine, area)
    start_key = fresh.points[0].start.isoformat(timespec="microseconds")
    fresh_row = next(row for row in corrected if row.currency == "EUR" and row.start == start_key)
    assert (fresh_row.price, fresh_row.version, fresh_row.received_at) == (
        -0.05,
        fresh.version,
        fresh.received_at.isoformat(timespec="microseconds"),
    )
    assert recorded[:-1] == replay
    assert (recorded[-1].version, recorded[-1].sequence) == (fresh.version, replay[-1].sequence + 1)
    assert PriceStore(store.documents).load() == (delayed,)
    assert snapshot(engine, area) == (corrected, recorded)
