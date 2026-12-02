"""Convert development SQLite forecast payloads while the OEP app is stopped."""

import argparse
import json
from pathlib import Path

from sqlalchemy import create_engine, or_, select
from sqlalchemy.engine import URL

from open_energy_planner.storage.adapters.forecast_blocks import (
    ARCHIVE_KINDS,
    FORECAST_PAYLOAD_PREFIX,
    archive_has_blocks,
    pack_forecast,
    replace_forecast_links,
    unpack_document,
)
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_METADATA,
    DOCUMENTS,
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCKS,
    FORECAST_MANIFESTS,
    SCHEMA,
)
from open_energy_planner.storage.adapters.payloads import encode_payload

FORECAST_TABLES = [FORECAST_BLOCKS, FORECAST_MANIFESTS, FORECAST_BLOCK_LINKS]


def _canonical(document):
    """Compare JSON contents exactly, including order and represented numbers."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _convert_one(connection, namespace, name, restore_inline):
    """Change one representation and verify the actual round trip before returning."""
    key = (DOCUMENTS.c.namespace == namespace) & (DOCUMENTS.c.name == name)
    original = connection.scalar(select(DOCUMENTS.c.payload).where(key))
    if original is None:
        raise ValueError("Forecast metadata has no document")
    value = unpack_document(connection, original)
    compact = original.startswith(FORECAST_PAYLOAD_PREFIX)
    if restore_inline:
        if not compact:
            return False
        payload, links = encode_payload(_canonical(value)), set()
    else:
        if compact:
            return False
        payload, links = pack_forecast(connection, value)
        if not links:
            return False
    connection.execute(DOCUMENTS.update().where(key).values(payload=payload))
    replace_forecast_links(connection, namespace, name, links)
    persisted = connection.scalar(select(DOCUMENTS.c.payload).where(key))
    if _canonical(unpack_document(connection, persisted)) != _canonical(value):
        raise ValueError("Converted forecast content did not round-trip")
    return True


def _convert(connection, restore_inline):
    """Rewrite only forecast payloads in first-storage order, keeping history metadata intact."""
    documents = DOCUMENTS.c
    metadata = DOCUMENT_METADATA.c
    keys = connection.execute(
        select(documents.namespace, documents.name)
        .select_from(
            DOCUMENTS.outerjoin(
                DOCUMENT_METADATA,
                (documents.namespace == metadata.namespace) & (documents.name == metadata.name),
            )
        )
        .where(
            or_(
                *(
                    (documents.namespace == namespace)
                    & documents.name.startswith(kind + "-", autoescape=True)
                    for namespace, kind in sorted(ARCHIVE_KINDS)
                )
            )
        )
        .order_by(metadata.created_at, documents.namespace, documents.name)
    )
    forecasts = [
        (namespace, name) for namespace, name in keys if archive_has_blocks(namespace, name)
    ]
    changed = sum(
        _convert_one(connection, namespace, name, restore_inline) for namespace, name in forecasts
    )
    if connection.exec_driver_sql("PRAGMA integrity_check").scalars().all() != ["ok"]:
        raise ValueError("SQLite integrity check failed")
    if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
        raise ValueError("SQLite foreign key check failed")
    return len(forecasts), changed


def convert_database(path, *, restore_inline=False, vacuum=False):
    """Convert an offline archive in place. Roll back every change on verification failure.

    VACUUM is optional and runs after the verified data transaction commits.
    Running the command again is safe if a separate VACUUM fails or is interrupted.
    """
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("Expected an existing SQLite archive file")
    engine = create_engine(URL.create("sqlite", database=str(path)), hide_parameters=True)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            SCHEMA.create_all(connection, tables=FORECAST_TABLES)
            result = _convert(connection, restore_inline)
            connection.commit()
            if vacuum:
                connection.exec_driver_sql("VACUUM")
                connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()
        return result
    finally:
        engine.dispose()


def main():
    """Run the operator-requested conversion and report checked and changed counts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="Path to the stopped OEP app's SQLite archive")
    parser.add_argument("--restore-inline", action="store_true", help="Restore old inline payloads")
    parser.add_argument(
        "--vacuum", action="store_true", help="Reclaim free SQLite pages after commit"
    )
    options = parser.parse_args()
    checked, changed = convert_database(
        options.database, restore_inline=options.restore_inline, vacuum=options.vacuum
    )
    print(f"Forecast documents checked: {checked}. Documents rewritten: {changed}.")


if __name__ == "__main__":
    main()
