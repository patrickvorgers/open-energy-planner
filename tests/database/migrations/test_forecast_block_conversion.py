"""Prove the offline SQLite-only converter is reversible and atomic."""

import json
from contextlib import closing

import pytest
from sqlalchemy import select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.document_references import index_document
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENT_METADATA, DOCUMENTS
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from open_energy_planner.storage.adapters.payloads import decode_payload
from script.app import convert_forecast_blocks
from tests.database.contracts.test_forecast_blocks import EDGE, FULL, forecast


def _seed(repository, entries):
    """Insert prior-format forecasts with their original document metadata."""
    with repository.engine.begin() as connection:
        for name, value in entries.items():
            connection.execute(
                DOCUMENTS.insert().values(namespace="demand", name=name, payload=json.dumps(value))
            )
            index_document(connection, "demand", name, value)


def _records(repository, table):
    """Read the actual persisted table rows through a short independent connection."""
    with repository.engine.connect() as connection:
        return connection.execute(select(table).order_by(table.c.name)).all()


def test_offline_converter_round_trip_preserves_metadata(tmp_path):
    """The offline rewrite compacts originals, can be rerun and can restore inline readers."""
    entries = {FULL: forecast(0, 48), EDGE: forecast(12, 36)}
    with closing(SqlPlanRepository(tmp_path)) as repository:
        _seed(repository, entries)
        metadata = _records(repository, DOCUMENT_METADATA)
    path = tmp_path / "archive.sqlite3"
    assert convert_forecast_blocks.convert_database(path, vacuum=True) == (2, 2)
    assert convert_forecast_blocks.convert_database(path) == (2, 0)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        assert _records(repository, DOCUMENT_METADATA) == metadata
        assert SqlDocuments(repository.engine, "demand").read_many(entries) == entries
    assert convert_forecast_blocks.convert_database(path, restore_inline=True) == (2, 2)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        assert {
            name: json.loads(decode_payload(payload))
            for _, name, payload in _records(repository, DOCUMENTS)
        } == entries
        assert _records(repository, DOCUMENT_METADATA) == metadata


def test_offline_converter_rolls_back_on_invalid_forecast(tmp_path):
    """Verification failure after one rewrite keeps every original SQLite payload unchanged."""
    with closing(SqlPlanRepository(tmp_path)) as repository:
        _seed(repository, {FULL: forecast(0, 48), EDGE: forecast(12, 36)})
        with repository.engine.begin() as connection:
            connection.execute(
                DOCUMENTS.update().where(DOCUMENTS.c.name == EDGE).values(payload="{")
            )
        before = _records(repository, DOCUMENTS)
    with pytest.raises(ValueError):
        convert_forecast_blocks.convert_database(tmp_path / "archive.sqlite3")
    with closing(SqlPlanRepository(tmp_path)) as repository:
        assert _records(repository, DOCUMENTS) == before
