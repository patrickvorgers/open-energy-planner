"""Allocate transaction-local database references independently of external identities."""

from itertools import batched

from sqlalchemy import func, select

ARCHIVE_ID_BATCH = 128


def archive_id_seed(table):
    """Provide an indexed next-key expression for writers sharing a lookup statement."""
    return select(func.coalesce(func.max(table.c.id), 0) + 1).scalar_subquery()


def next_archive_id(connection, table):
    """Allocate above the greatest live ID under the shared writer guard.

    IDs are private and can be copied to any backend without resetting a sequence.
    """
    return (connection.scalar(select(func.max(table.c.id))) or 0) + 1


def intern_archive_ids(connection, table, key, values, *, new_fields=None):
    """Return all IDs and the newly inserted keys for one dictionary's unique values.

    The owning archive transaction controls uniqueness and allocation for all
    writers. Expensive additional values are prepared only for missing identities.
    """
    ids = {}
    fields = new_fields or _no_fields
    for batch in batched(tuple(values), ARCHIVE_ID_BATCH):
        ids.update(connection.execute(select(key, table.c.id).where(key.in_(batch))).all())
    missing = [identity for identity in values if identity not in ids]
    if missing:
        first_id = next_archive_id(connection, table)
        additions = dict(zip(missing, range(first_id, first_id + len(missing)), strict=True))
        for batch in batched(additions.items(), ARCHIVE_ID_BATCH):
            connection.execute(
                table.insert(),
                [
                    {"id": archive_id, key.name: identity, **fields(identity)}
                    for identity, archive_id in batch
                ],
            )
        ids.update(additions)
    return ids, missing


def _no_fields(_identity):
    """Provide an empty set of fields for dictionaries storing only their unique key."""
    return {}
