"""Exercise exact block sharing and retention through every archive backend."""

import gzip
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import event, func, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.retention import recompress
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_METADATA,
    DOCUMENTS,
    FORECAST_BLOCKS,
    SCHEMA,
)
from open_energy_planner.storage.adapters.payloads import encode_payload
from tests.database.contracts.test_document_backends import archive  # noqa: F401
from tests.database.support.document_retention import finish_index
from tests.database.support.forecast_blocks import CHANGED, EDGE, FULL, forecast


def _block_count(engine):
    """Count retained physical block rows independently of the document reader."""
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(FORECAST_BLOCKS))


def test_forecast_slices_reuse_exact_blocks(archive):  # noqa: F811
    """A rolling issue reuses both edges only when the relevant interval values match."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    full, edge, changed = forecast(0, 48), forecast(12, 36), forecast(12, 36, changed=True)
    documents.write(FULL, full)
    documents.write(EDGE, edge)
    assert _block_count(engine) == 2
    documents.write(CHANGED, changed)
    assert _block_count(engine) == 3
    assert documents.read_many([FULL, EDGE, CHANGED]) == {FULL: full, EDGE: edge, CHANGED: changed}
    assert json.dumps(documents.read(CHANGED), sort_keys=True) == json.dumps(
        changed, sort_keys=True
    )
    documents.delete(FULL)
    assert documents.read(EDGE) == edge
    assert _block_count(engine) == 3
    documents.delete(CHANGED)
    assert _block_count(engine) == 2
    documents.delete(EDGE)
    assert _block_count(engine) == 0


@pytest.mark.parametrize("compressed", [False, True])
def test_forecast_read_rejects_changed_values_under_original_identity(archive, compressed):  # noqa: F811
    """Valid JSON with changed values is not valid evidence for its original block digest."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    document = forecast(0, 24 if compressed else 1)
    documents.write(FULL, document)
    assert documents.read(FULL) == document
    with engine.begin() as connection:
        payload = connection.scalar(select(FORECAST_BLOCKS.c.payload))
        assert payload.startswith(b"\x1f\x8b") is compressed
        rows = json.loads(gzip.decompress(payload) if compressed else payload)
        rows[0]["kwh"] += 1
        changed = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
        connection.execute(
            FORECAST_BLOCKS.update().values(
                payload=gzip.compress(changed) if compressed else changed
            )
        )
    with pytest.raises(ValueError, match="Stored forecast blocks are invalid or missing"):
        documents.read(FULL)
    with pytest.raises(ValueError, match="Stored forecast blocks are invalid or missing"):
        documents.read_many([FULL])


def test_forecast_writer_rejects_changed_slice_candidate(archive):  # noqa: F811
    """A changed existing block cannot provide rows for a new immutable forecast."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    document = forecast(0, 24)
    documents.write(FULL, document)
    with engine.begin() as connection:
        payload = connection.scalar(select(FORECAST_BLOCKS.c.payload))
        rows = json.loads(gzip.decompress(payload))
        rows[0]["kwh"] += 1
        changed = gzip.compress(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode())
        connection.execute(FORECAST_BLOCKS.update().values(payload=changed))
    with pytest.raises(ValueError, match="Invalid stored forecast block"):
        documents.write(EDGE, forecast(12, 24))
    assert not documents.exists(EDGE)
    assert _block_count(engine) == 1


def test_forecast_writes_roll_back_and_do_not_repack_unchanged(archive):  # noqa: F811
    """The document and its ownership commit together and a failed replacement leaves no blocks."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    original = forecast(0, 24)
    documents.write(FULL, original)
    with pytest.raises(RuntimeError, match="abort"), documents.transaction():
        documents.write(FULL, forecast(12, 36, changed=True))
        raise RuntimeError("abort")
    assert _block_count(engine) == 1
    assert SqlDocuments(engine, "demand").read(FULL) == original
    documents.ensure_unchanged({FULL: original})
    assert _block_count(engine) == 1
    edge = forecast(12, 24)
    documents.write(EDGE, edge)
    assert list(documents.iter_prefix("forecast-")) == [original, edge]
    assert documents.first_before("forecast-", "forecast-z") == (FULL, original)


def test_expiring_forecast_keeps_shared_blocks_until_last_owner_expires(archive):  # noqa: F811
    """Automatic archive expiry may reclaim the full issue while its edge slices remain readable."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    maintenance = SqlDocuments(engine, "savings")
    documents.write(FULL, forecast(0, 48))
    edge = forecast(12, 36)
    documents.write(EDGE, edge)
    now = datetime.now(UTC) + timedelta(days=1)
    old = (now - timedelta(days=31)).isoformat(timespec="microseconds")
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(DOCUMENT_METADATA.c.name == FULL)
            .values(created_at=old)
        )
    finish_index(maintenance)
    assert maintain_documents(maintenance, now) == 1
    assert documents.read(EDGE) == edge
    assert _block_count(engine) == 2
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(DOCUMENT_METADATA.c.name == EDGE)
            .values(created_at=old)
        )
    assert maintain_documents(maintenance, now) == 1
    assert _block_count(engine) == 0


def test_block_queries_are_batched_and_restored_documents_are_detached(archive):  # noqa: F811
    """A full forecast batches writes, and overlapping reads share one block lookup."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Track the real SQL statements aimed at the block table."""
        if "oep_forecast_blocks" in statement:
            statements.append(statement.strip().split()[0].upper())

    with _sql_capture(engine, capture):
        full, edge = forecast(0, 192), forecast(12, 180)
        documents.write(FULL, full)
        assert sorted(statements) == ["INSERT", "SELECT", "SELECT"]
        documents.write(EDGE, edge)
        statements.clear()
        restored = documents.read_many([FULL, EDGE])
        assert statements == ["SELECT"]
        assert restored == {FULL: full, EDGE: edge}
        restored[FULL]["forecast"]["steps"][12]["kwh"] = 42
        assert restored[EDGE] == edge
        statements.clear()
        maintenance = SqlDocuments(engine, "savings")
        assert maintain_documents(maintenance, datetime.now(UTC)) == 0
        assert statements == ["SELECT"]


@contextmanager
def _sql_capture(engine, callback):
    """Observe SQL only for the lifetime of the test scope."""
    event.listen(engine, "before_cursor_execute", callback)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", callback)


def test_background_recompression_preserves_block_forecasts(archive):  # noqa: F811
    """Recompress old JSON while retaining the binary blocks and their readable manifest."""
    engine, _ = archive
    forecasts = SqlDocuments(engine, "demand")
    maintenance = SqlDocuments(engine, "savings")
    document = forecast(0, 24)
    evidence = "".join(sha256(str(index).encode()).hexdigest() for index in range(160))
    for step in document["forecast"]["steps"]:
        step["evidence"] = evidence
    forecasts.write(FULL, document)
    manifest = select(DOCUMENTS.c.payload).where(DOCUMENTS.c.name == FULL)
    with engine.connect() as connection:
        initial_size = len(connection.scalar(manifest))
    # Put the raw envelope just above the text compression floor, with its body below it.
    document["evidence"] = "x" * (4097 - initial_size - len(',"evidence":""'))
    forecasts.write(FULL, document)
    old_payload = '{"evidence":"' + "repeated original value " * 400 + '"}'
    with engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert().values(namespace="savings", name="legacy.json", payload=old_payload)
        )
        before = connection.scalar(manifest)
        blocks_before = connection.scalars(select(FORECAST_BLOCKS.c.payload)).all()
    assert len(before) == 4097
    assert encode_payload(before) != before
    assert len(blocks_before[0]) > 4096

    assert sum(recompress(maintenance) for _ in range(len(SCHEMA.tables) + 1)) == 1
    assert maintenance.read("legacy.json") == json.loads(old_payload)
    assert forecasts.read(FULL) == document
    assert FORECAST_BLOCKS.name not in maintenance.read("compression.json")["completed"]
    with engine.connect() as connection:
        assert connection.scalar(manifest) == before
        assert connection.scalars(select(FORECAST_BLOCKS.c.payload)).all() == blocks_before
