"""Exercise exact block sharing and retention through every archive backend."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.forecast_blocks import pack_forecast
from open_energy_planner.storage.adapters.forecast_ownership import replace_forecast_links
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_FORECAST_BLOCK_SETS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    FORECAST_BLOCKS,
)
from tests.database.contracts.test_document_backends import archive  # noqa: F401
from tests.database.support.document_retention import metadata_key as document_metadata_key
from tests.database.support.forecast_blocks import (
    CHANGED,
    EDGE,
    FULL,
    change_stored_value,
    forecast,
)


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


def test_composite_forecasts_share_exact_model_selection(archive):  # noqa: F811
    """Keep old inline evidence readable and preserve each owner of shared records."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    original_name = "consumer-forecast-" + "a" * 64 + ".json"
    first_name = "consumer-forecast-" + "b" * 64 + ".json"
    second_name = "consumer-forecast-" + "c" * 64 + ".json"
    changed_name = "consumer-forecast-" + "d" * 64 + ".json"
    selection = {"selected": "ridge", "windows": [{"date": "2026-01-01", "mae": 0.125}]}
    components = {"devices": [{"model_selection": selection}], "residual_selection": selection}
    original = {**forecast(0, 24), "components": components}
    documents.write(original_name, original)
    with engine.begin() as connection:
        payload, blocks = pack_forecast(connection, original)
        connection.execute(
            DOCUMENTS.update()
            .where(DOCUMENTS.c.namespace == "demand", DOCUMENTS.c.name == original_name)
            .values(payload=payload.encode("utf-8"), encoding=0)
        )
        document_id = connection.scalar(
            select(DOCUMENTS.c.id).where(
                DOCUMENTS.c.namespace == "demand", DOCUMENTS.c.name == original_name
            )
        )
        replace_forecast_links(connection, document_id, blocks)
    assert _block_count(engine) == 1

    documents.write(first_name, original)
    second = {**original, "issue": "another publication"}
    documents.write(second_name, second)
    assert _block_count(engine) == 2
    changed = {
        **original,
        "components": {**components, "residual_selection": {**selection, "selected": "profile"}},
    }
    documents.write(changed_name, changed)
    assert _block_count(engine) == 3
    restored = documents.read_many([original_name, first_name, second_name, changed_name])
    assert restored == {
        original_name: original,
        first_name: original,
        second_name: second,
        changed_name: changed,
    }
    restored[first_name]["components"]["residual_selection"]["windows"][0]["mae"] = 9
    assert restored[second_name] == second
    assert restored[first_name]["components"]["devices"][0]["model_selection"] == selection

    documents.delete(first_name)
    documents.delete(changed_name)
    assert _block_count(engine) == 2
    assert documents.read(second_name) == second
    documents.delete(second_name)
    assert _block_count(engine) == 1
    assert documents.read(original_name) == original


def test_solar_replay_fits_share_exact_ordered_weather_cohorts(archive):  # noqa: F811
    """Read inline and shared fits together and retain each cohort through its last owner."""
    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    old, first, second, reordered, empty = (
        f"historical-fit-{letter * 64}.json" for letter in "abcde"
    )
    run_one, run_two = "f" * 64, "0" * 64
    original = {"run_references": [run_one, run_two, run_one], "summary": {"days": 21}}
    documents.write(old, original)
    with engine.begin() as connection:
        old_id = connection.scalar(
            select(DOCUMENTS.c.id).where(DOCUMENTS.c.namespace == "solar", DOCUMENTS.c.name == old)
        )
        connection.execute(
            DOCUMENTS.update()
            .where(DOCUMENTS.c.id == old_id)
            .values(payload=json.dumps(original).encode("utf-8"), encoding=0)
        )
        replace_forecast_links(connection, old_id, set())
    assert _block_count(engine) == 0

    updated = {**original, "summary": {"days": 24}}
    different = {**original, "run_references": [run_one, run_one, run_two]}
    without_runs = {**original, "run_references": []}
    documents.write(first, original)
    documents.write(second, updated)
    documents.write(reordered, different)
    documents.write(empty, without_runs)
    assert _block_count(engine) == 2
    restored = documents.read_many([old, first, second, reordered, empty])
    assert restored == {
        old: original,
        first: original,
        second: updated,
        reordered: different,
        empty: without_runs,
    }
    restored[first]["run_references"].clear()
    assert restored[second] == updated

    documents.delete(first)
    assert _block_count(engine) == 2
    assert documents.read(second) == updated
    documents.delete(second)
    assert _block_count(engine) == 1
    assert documents.read(old) == original
    documents.delete(reordered)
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
        block_id = connection.scalar(select(FORECAST_BLOCKS.c.id))
        assert change_stored_value(connection, block_id, "kwh") is compressed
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
        block_id = connection.scalar(select(FORECAST_BLOCKS.c.id))
        assert change_stored_value(connection, block_id, "kwh")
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
            DOCUMENT_METADATA.update().where(document_metadata_key(FULL)).values(created_at=old)
        )
    assert maintain_documents(maintenance, now) == 1
    assert documents.read(EDGE) == edge
    assert _block_count(engine) == 2
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update().where(document_metadata_key(EDGE)).values(created_at=old)
        )
    assert maintain_documents(maintenance, now) == 1
    assert _block_count(engine) == 0


def test_replacing_manifest_with_plain_document_releases_links(archive):  # noqa: F811
    """Retiring one large manifest leaves its shared blocks and plain replacement readable."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    edge = forecast(257 * 24 - 12, 257 * 24)
    plain = {"forecast": {"steps": []}}
    full = forecast(0, 257 * 24)
    documents.write(FULL, full)
    documents.write(EDGE, edge)
    assert _block_count(engine) == 257

    with pytest.raises(RuntimeError, match="abort"), documents.transaction():
        documents.write(FULL, plain)
        raise RuntimeError("abort")
    assert documents.read_many([FULL, EDGE]) == {FULL: full, EDGE: edge}
    assert _block_count(engine) == 257

    deletes = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Count explicit manifest and link deletes, excluding the database cascade."""
        parts = statement.casefold().split()
        if parts[:2] == ["delete", "from"] and parts[2] in (
            "oep_forecast_manifests",
            "oep_document_forecast_block_sets",
        ):
            deletes.append(parts[2])

    with _sql_capture(engine, capture):
        documents.write(FULL, plain)

    assert deletes == ["oep_document_forecast_block_sets"]
    assert documents.read_many([FULL, EDGE]) == {FULL: plain, EDGE: edge}
    assert _block_count(engine) == 1
    with engine.connect() as connection:
        assert (
            connection.scalar(select(func.count()).select_from(DOCUMENT_FORECAST_BLOCK_SETS)) == 1
        )
        assert list(
            connection.scalars(
                select(DOCUMENTS.c.name)
                .select_from(DOCUMENT_FORECAST_BLOCK_SETS.join(DOCUMENTS))
                .distinct()
            )
        ) == [EDGE]
    documents.delete(EDGE)
    assert _block_count(engine) == 0
    assert documents.read(FULL) == plain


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
        assert statements == []


@contextmanager
def _sql_capture(engine, callback):
    """Observe SQL only for the lifetime of the test scope."""
    event.listen(engine, "before_cursor_execute", callback)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", callback)
