"""Measure real SQL for bounded price archive admission without weakening immutability."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from open_energy_planner.prices.model import MAX_PRICE_SERIES, PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, SCHEMA

START = datetime(2026, 11, 17, tzinfo=UTC)
HOUR = timedelta(hours=1)


def forecast(source_id, area):
    """Describe one independently received bounded forecast without a provider client."""
    return PriceSeries(
        source_id,
        area,
        "EUR",
        START,
        START,
        START + HOUR,
        (PricePoint(START, START + HOUR, 0.25, PriceKind.FORECAST, 60),),
    )


def test_existing_price_archives_are_validated_in_one_query(selection_store):
    """A full retained set uses one payload query and the normal current-pointer existence read."""
    adapter, area = selection_store
    engine = adapter.engine
    SCHEMA.create_all(engine)
    store = PriceStore(SqlDocuments(engine, "prices"))
    series = tuple(forecast(f"provider_{index}", area) for index in range(MAX_PRICE_SERIES))
    store.save(series)
    document_reads = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Keep only real document SELECTs, excluding unrelated settlement projection I/O."""
        if statement.lstrip().upper().startswith("SELECT") and DOCUMENTS.name in statement:
            document_reads.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        store.save(series)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(document_reads) == 2, document_reads
    assert store.load() == series


def test_existing_bad_archive_blocks_siblings_and_preserves_first_receipt(selection_store):
    """Retain the first same-version receipt and leave the entire current cache on corruption."""
    adapter, area = selection_store
    SCHEMA.create_all(adapter.engine)
    documents = SqlDocuments(adapter.engine, "prices")
    store = PriceStore(documents)
    earlier = forecast("first", area)
    later = replace(earlier, received_at=START + timedelta(minutes=1))
    sibling = forecast("sibling", area)
    assert earlier.version == later.version
    store.save((earlier, later))
    assert store.load() == (earlier, earlier)

    archived = f"{earlier.version}.json"
    documents.write(archived, None)
    with pytest.raises(OSError, match="Existing price archive is unusable"):
        store.save((sibling, later))
    assert documents.read(store.current_name) == [earlier.version, earlier.version]
    assert documents.read(archived) is None
    assert not documents.exists(f"{sibling.version}.json")
