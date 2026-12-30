"""Synthetic archive ages shared by database contracts."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.archive_ids import intern_archive_ids
from open_energy_planner.storage.adapters.lifecycle.document_references import index_plan_values
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_METADATA,
    DOCUMENTS,
    VALUES,
)

NOW = datetime(2026, 5, 1, 12, tzinfo=UTC)


def archived(documents, kind, identity, value, *, age_days=31, references=()):
    """Write real indexed evidence, then assign its independently specified synthetic storage age."""
    name = f"{kind}-{identity}.json"
    documents.write(name, value, references=references)
    with documents.engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(
                metadata_key(name, documents.namespace),
            )
            .values(created_at=(NOW - timedelta(days=age_days)).isoformat(timespec="microseconds"))
        )
    return name


def seed_orphan_plan_values(engine, count, references):
    """Populate unreachable leaves and their real outgoing reference index in one transaction."""
    identities = [f"{index:064x}" for index in range(count)]
    payload = json.dumps([reference.name for reference in references])
    with engine.begin() as connection:
        ids, _ = intern_archive_ids(
            connection,
            VALUES,
            VALUES.c.digest,
            identities,
            new_fields=lambda _: {"payload": payload.encode("utf-8")},
        )
        index_plan_values(connection, [(value_id, references) for value_id in ids.values()])
    return identities


def metadata_key(name=None, namespace=None):
    """Resolve fixture document names as production does, through the catalogue."""
    ids = select(DOCUMENTS.c.id)
    if namespace is not None:
        ids = ids.where(DOCUMENTS.c.namespace == namespace)
    if name is not None:
        ids = ids.where(DOCUMENTS.c.name == name)
    return DOCUMENT_METADATA.c.document_id.in_(ids)
