"""Expire only old, unreferenced forecast families through the current reference index."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from open_energy_planner.storage.adapters.forecast_blocks import (
    collect_unused_forecast_blocks,
    forecast_block_ids,
)

from .document_expiry import DocumentExpiryPage, expired_document_page
from .document_references import EXPIRING_KINDS, forget_documents, utc_stamp
from .schema import DOCUMENT_METADATA, DOCUMENTS

DOCUMENT_RETENTION_DAYS = 30
DOCUMENT_RETENTION_BATCH_ROWS = 128
PROGRESS_DOCUMENT = "archive-retention.json"


def _progress(documents):
    """Require complete reference evidence before reading the bounded expiry cursor."""
    if not documents.exists(PROGRESS_DOCUMENT):
        return {"stage": "complete", "after": None}
    progress = documents.read(PROGRESS_DOCUMENT)
    if (
        not isinstance(progress, dict)
        or set(progress) != {"stage", "after"}
        or progress["stage"] != "complete"
    ):
        raise ValueError("Invalid document retention progress")
    cursor = progress["after"]
    if cursor is not None and not _valid_cursor(cursor):
        raise ValueError("Invalid document retention cursor")
    return progress


def _valid_cursor(cursor):
    """Check exact expiry index continuation fields and the fixed UTC timestamp."""
    if not isinstance(cursor, list) or len(cursor) != 4:
        return False
    kind, created_at, namespace, name = cursor
    if kind not in EXPIRING_KINDS:
        return False
    if not all(isinstance(part, str) and part for part in (created_at, namespace, name)):
        return False
    try:
        return utc_stamp(datetime.fromisoformat(created_at)) == created_at
    except ValueError:
        return False


def _expiry_seek_ranges(kind, cursor):
    """Resume via scalar index ranges in lexical order within the cursor's kind."""
    if cursor is None or kind != cursor[0]:
        return ((),)
    age, namespace, name = cursor[1:]
    return (
        (
            DOCUMENT_METADATA.c.created_at == age,
            DOCUMENT_METADATA.c.namespace == namespace,
            DOCUMENT_METADATA.c.name > name,
        ),
        (DOCUMENT_METADATA.c.created_at == age, DOCUMENT_METADATA.c.namespace > namespace),
        (DOCUMENT_METADATA.c.created_at > age,),
    )


def _expiry_candidates(connection, page):
    """Seek at most one bounded page in indexed kind, age, namespace and name order."""
    cursor = page.after
    rows = []
    for kind in sorted(EXPIRING_KINDS):
        if cursor is not None and kind < cursor[0]:
            continue
        query = select(DOCUMENT_METADATA).where(
            DOCUMENT_METADATA.c.kind == kind, DOCUMENT_METADATA.c.created_at < page.cutoff
        )
        for bounds in _expiry_seek_ranges(kind, cursor):
            rows.extend(
                connection.execute(
                    query.where(*bounds)
                    .order_by(
                        DOCUMENT_METADATA.c.created_at,
                        DOCUMENT_METADATA.c.namespace,
                        DOCUMENT_METADATA.c.name,
                    )
                    .limit(page.limit - len(rows))
                )
                .mappings()
                .all()
            )
            if len(rows) == page.limit:
                break
        if len(rows) == page.limit:
            break
    return rows


def _delete_families(connection, members):
    """Remove admitted bodies, then reclaim orphaned blocks and index edges atomically."""
    expired = defaultdict(list)
    for namespace, name in sorted(members):
        expired[namespace].append(name)
    affected_blocks = set()
    for namespace, names in expired.items():
        affected_blocks.update(forecast_block_ids(connection, namespace, names))
        connection.execute(
            DOCUMENTS.delete().where(
                DOCUMENTS.c.namespace == namespace, DOCUMENTS.c.name.in_(names)
            )
        )
        forget_documents(connection, namespace, names)
    collect_unused_forecast_blocks(connection, affected_blocks)


def _expire(connection, progress, now):
    """Reclaim one complete page and publish only its verified continuation."""
    cutoff = utc_stamp(now.astimezone(UTC) - timedelta(days=DOCUMENT_RETENTION_DAYS))
    page = DocumentExpiryPage(cutoff, DOCUMENT_RETENTION_BATCH_ROWS, progress["after"])
    rows = _expiry_candidates(connection, page)
    members, cursor = expired_document_page(connection, rows, page)
    _delete_families(connection, members)
    return len(members), {"stage": "complete", "after": cursor}


def maintain_documents(documents, now):
    """Expire only unreferenced 30-day forecast details in shared writer order.

    The caller's document transaction serializes new reference publication,
    family deletion and cursor updates. Failed decoding or
    malformed state rolls the whole batch back. Retained originals, daily quality
    contexts and current model pointers remain live roots. No VACUUM runs here.
    """
    utc_stamp(now)
    with documents.transaction():
        progress = _progress(documents)
        connection = documents.pending.connection
        removed, progress = _expire(connection, progress, now)
        documents.write(PROGRESS_DOCUMENT, progress)
        return removed
