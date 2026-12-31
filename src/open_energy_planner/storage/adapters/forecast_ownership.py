"""Share complete forecast ownership sets and reclaim their unreferenced blocks."""

import json
from hashlib import sha256
from itertools import batched

from sqlalchemy import select

from .lifecycle.archive_ids import ARCHIVE_ID_BATCH, intern_archive_ids
from .lifecycle.schema import DOCUMENT_FORECAST_BLOCK_SETS as OWNERS
from .lifecycle.schema import FORECAST_BLOCK_SET_MEMBERS as MEMBERS
from .lifecycle.schema import FORECAST_BLOCK_SETS as SETS
from .lifecycle.schema import FORECAST_BLOCKS


def block_ownership():
    """Expand set ownership into the document and block pairs used before schema 6."""
    return select(OWNERS.c.document_id, MEMBERS.c.block_id).select_from(
        OWNERS.join(MEMBERS, OWNERS.c.set_id == MEMBERS.c.set_id)
    )


def _block_set_digest(members):
    """Hash the canonical member IDs, independent of order in any manifest."""
    return sha256(json.dumps(members, separators=(",", ":")).encode("ascii")).hexdigest()


def intern_block_sets(connection, block_sets):
    """Intern immutable memberships in batches under the archive writer transaction."""
    identities = {members: _block_set_digest(members) for members in block_sets}
    by_digest = {digest: members for members, digest in identities.items()}
    ids, inserted = intern_archive_ids(connection, SETS, SETS.c.digest, by_digest)
    rows = (
        {"set_id": ids[digest], "block_id": block_id}
        for digest in inserted
        for block_id in by_digest[digest]
    )
    for batch in batched(rows, ARCHIVE_ID_BATCH):
        connection.execute(MEMBERS.insert(), list(batch))
    return {members: ids[digest] for members, digest in identities.items()}


def forecast_set_ids(connection, document_ids):
    """Capture affected sets before a bounded batch of owners is deleted."""
    return set(
        connection.scalars(select(OWNERS.c.set_id).where(OWNERS.c.document_id.in_(document_ids)))
    )


def collect_unused_forecast_sets(connection, set_ids):
    """Remove unowned sets first, then blocks that no surviving set needs."""
    for batch in batched(sorted(set_ids), ARCHIVE_ID_BATCH):
        unused = connection.scalars(
            select(SETS.c.id).where(
                SETS.c.id.in_(batch),
                ~select(OWNERS.c.set_id).where(OWNERS.c.set_id == SETS.c.id).exists(),
            )
        ).all()
        if unused:
            blocks = connection.scalars(
                select(MEMBERS.c.block_id).where(MEMBERS.c.set_id.in_(unused)).distinct()
            ).all()
            connection.execute(SETS.delete().where(SETS.c.id.in_(unused)))
            _collect_unused_blocks(connection, blocks)


def _collect_unused_blocks(connection, block_ids):
    """Reclaim only blocks whose last membership was removed."""
    for batch in batched(block_ids, ARCHIVE_ID_BATCH):
        connection.execute(
            FORECAST_BLOCKS.delete().where(
                FORECAST_BLOCKS.c.id.in_(batch),
                ~select(MEMBERS.c.block_id)
                .where(MEMBERS.c.block_id == FORECAST_BLOCKS.c.id)
                .exists(),
            )
        )


def _previous_set(connection, key, new_document):
    """Read the current set identity and avoid a lookup for a newly allocated owner."""
    if new_document:
        return None, None
    row = connection.execute(
        select(OWNERS.c.set_id, SETS.c.digest).select_from(OWNERS.join(SETS)).where(key)
    ).first()
    return tuple(row) if row is not None else (None, None)


def replace_forecast_links(connection, document_id, block_ids, *, new_document=False):
    """Update an owner's set and collect blocks released by the replacement."""
    key = OWNERS.c.document_id == document_id
    previous, digest = _previous_set(connection, key, new_document)
    members = tuple(sorted(block_ids))
    requested_digest = _block_set_digest(members) if members else None
    if digest == requested_digest:
        return
    current = intern_block_sets(connection, (members,))[members] if members else None
    if previous is None:
        connection.execute(OWNERS.insert().values(document_id=document_id, set_id=current))
        return
    if current is None:
        connection.execute(OWNERS.delete().where(key))
    else:
        connection.execute(OWNERS.update().where(key).values(set_id=current))
    collect_unused_forecast_sets(connection, (previous,))
