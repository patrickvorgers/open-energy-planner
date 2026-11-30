"""Published price corrections use bounded SQL without altering replay or rollback."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import (
    PUBLISHED_EVENTS,
    PUBLISHED_PRICES,
    SCHEMA,
)


def snapshot(engine, area):
    """Read committed settled rows and the original ordered replay events for one market."""
    with engine.connect() as connection:
        prices = connection.execute(
            select(PUBLISHED_PRICES)
            .where(PUBLISHED_PRICES.c.area == area)
            .order_by(PUBLISHED_PRICES.c.start)
        ).all()
        events = connection.execute(
            select(PUBLISHED_EVENTS)
            .where(PUBLISHED_EVENTS.c.area == area)
            .order_by(PUBLISHED_EVENTS.c.sequence)
        ).all()
    return prices, events


def test_mixed_publication_batches_keep_event_order_and_roll_back_late_failure(selection_store):
    """130 intervals split writes across batches while a second event insert failure stays atomic."""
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
    fail_event = False

    def capture(_connection, _cursor, statement, _parameters, _context, many):
        """Measure actual single-statement groups and stop the second replay INSERT on demand."""
        verb = statement.split()[0].upper()
        if verb not in {"INSERT", "UPDATE"}:
            return
        for table in (PUBLISHED_PRICES.name, PUBLISHED_EVENTS.name):
            if table in statement:
                assert not many
                writes[verb, table] += 1
        if fail_event and writes["INSERT", PUBLISHED_EVENTS.name] == 2:
            raise SQLAlchemyError("Synthetic failure after the first published event batch")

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
        fail_event = True
        with pytest.raises(OSError, match="Document archive transaction failed"):
            store.save((failing,))
        assert writes == {
            ("UPDATE", PUBLISHED_PRICES.name): 2,
            ("INSERT", PUBLISHED_EVENTS.name): 2,
        }
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert snapshot(engine, area) == (projected, replay)
    assert documents.read("current.json") == [mixed.version]
    assert not documents.exists(f"{failing.version}.json")
