"""Synthetic archive ages shared by database contracts."""

from datetime import UTC, datetime, timedelta

from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENT_METADATA

NOW = datetime(2026, 5, 1, 12, tzinfo=UTC)


def archived(documents, kind, identity, value, *, age_days=31):
    """Write real indexed evidence, then assign its independently specified synthetic storage age."""
    name = f"{kind}-{identity}.json"
    documents.write(name, value)
    with documents.engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(
                DOCUMENT_METADATA.c.namespace == documents.namespace,
                DOCUMENT_METADATA.c.name == name,
            )
            .values(created_at=(NOW - timedelta(days=age_days)).isoformat(timespec="microseconds"))
        )
    return name
