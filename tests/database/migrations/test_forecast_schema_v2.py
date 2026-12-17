"""Verify legacy binary and text upgrades on supported archive backends."""

import gzip
from hashlib import sha256

import pytest
from sqlalchemy import Column, Integer, LargeBinary, MetaData, String, Table, Text, select

from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, FORECAST_BLOCKS
from open_energy_planner.storage.adapters.lifecycle.schema_v2 import (
    _convert_documents,
    _convert_forecast_blocks,
)
from open_energy_planner.storage.adapters.payloads import (
    PayloadEncoding,
    encode_payload,
    unpack_binary_payload,
)
from tests.database.contracts.test_plan_archive_backends import archive_location

__all__ = ["archive_location"]


@pytest.mark.parametrize("repeat", [False, True])
def test_forecast_schema_upgrade_adds_encoding_and_retains_block_bytes(archive_location, repeat):
    """Both raw and gzip rows retain their IDs and exact JSON through v2 and a restarted attempt."""
    _, engine, _ = archive_location
    originals = [(18, b"[0]"), (27, b'["' + b"x" * 2048 + b'"]')]
    document = '{"name":"' + "café " * 2048 + '"}'
    legacy = MetaData()
    documents = Table(
        DOCUMENTS.name,
        legacy,
        Column("id", Integer, primary_key=True),
        Column("namespace", String(128), nullable=False),
        Column("name", String(128), nullable=False),
        Column("payload", Text, nullable=False),
    )
    blocks = Table(
        FORECAST_BLOCKS.name,
        legacy,
        Column("id", Integer, primary_key=True),
        Column("digest", String(64), nullable=False),
        Column("full_bucket", Integer),
        Column("payload", LargeBinary, nullable=False),
    )
    with engine.begin() as connection:
        legacy.create_all(connection)
        connection.execute(
            documents.insert().values(
                id=1, namespace="demand", name="document.json", payload=encode_payload(document)
            )
        )
        for identifier, original in originals:
            payload = original if identifier == 18 else gzip.compress(original)
            connection.execute(
                blocks.insert().values(
                    id=identifier, digest=sha256(original).hexdigest(), payload=payload
                )
            )
    with engine.begin() as connection:
        _convert_forecast_blocks(connection)
        _convert_documents(connection)
    if repeat:
        with engine.begin() as connection:
            _convert_forecast_blocks(connection)
            _convert_documents(connection)
    with engine.connect() as connection:
        rows = connection.execute(select(FORECAST_BLOCKS).order_by(FORECAST_BLOCKS.c.id)).all()
        assert [
            (row.id, unpack_binary_payload(row.encoding, row.payload)) for row in rows
        ] == originals
        assert [row.encoding for row in rows] == [PayloadEncoding.RAW, PayloadEncoding.ZLIB]
        payload, encoding = connection.execute(
            select(DOCUMENTS.c.payload, DOCUMENTS.c.encoding)
        ).one()
        assert encoding == PayloadEncoding.ZLIB
        assert unpack_binary_payload(encoding, payload).decode("utf-8") == document
