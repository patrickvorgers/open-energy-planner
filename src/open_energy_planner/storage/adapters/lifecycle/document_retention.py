"""Expire only old, unreferenced forecast families after bounded reference-index backfill."""

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select

from open_energy_planner.storage.adapters.forecast_blocks import (
    FORECAST_PAYLOAD_PREFIX,
    collect_unused_forecast_blocks,
    forecast_block_ids,
    unpack_document,
    unpack_documents,
)
from open_energy_planner.storage.adapters.payloads import decode_payload

from .document_references import (
    DOCUMENT_OWNER,
    EXPIRING_KINDS,
    REFERENCE_PATTERN,
    VALUE_OWNER,
    archive_family,
    forget_documents,
    index_document,
    index_value,
    utc_stamp,
)
from .schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    VALUES,
)

DOCUMENT_RETENTION_DAYS = 30
REFERENCE_BACKFILL_BATCH_ROWS = 128
DOCUMENT_RETENTION_BATCH_ROWS = 128
PROGRESS_DOCUMENT = "archive-retention.json"


def _after_pair(first, second, cursor):
    """Continue a portable two-column lexical cursor without tuple-comparison assumptions."""
    return or_(first > cursor[0], and_(first == cursor[0], second > cursor[1]))


def _progress(documents):
    """Reject corrupt maintenance state instead of treating an incomplete index as complete."""
    if not documents.exists(PROGRESS_DOCUMENT):
        return {"stage": "documents", "after": None}
    progress = documents.read(PROGRESS_DOCUMENT)
    if (
        not isinstance(progress, dict)
        or set(progress) != {"stage", "after"}
        or progress["stage"] not in {"documents", "values", "complete"}
    ):
        raise ValueError("Invalid document retention progress")
    cursor = progress["after"]
    if cursor is not None and not _valid_cursor(progress["stage"], cursor):
        raise ValueError("Invalid document retention cursor")
    return progress


def _cursor_parts(cursor, count):
    """Recognize a persisted lexical tuple without accepting empty key fields."""
    return (
        isinstance(cursor, list)
        and len(cursor) == count
        and all(isinstance(part, str) and part for part in cursor)
    )


def _valid_cursor(stage, cursor):
    """Check each phase's continuation key, including the expiry index's fixed UTC format."""
    if stage == "documents":
        return _cursor_parts(cursor, 2)
    if stage == "values":
        return isinstance(cursor, str) and bool(REFERENCE_PATTERN.fullmatch(cursor))
    if not _cursor_parts(cursor, 4) or cursor[0] not in EXPIRING_KINDS:
        return False
    try:
        return utc_stamp(datetime.fromisoformat(cursor[1])) == cursor[1]
    except ValueError:
        return False


def _index_document_page(connection, cursor, now):
    """Index the next page, sharing block lookups and decoding ordinary documents one at a time."""
    query = select(DOCUMENTS).order_by(DOCUMENTS.c.namespace, DOCUMENTS.c.name)
    if cursor is not None:
        query = query.where(_after_pair(DOCUMENTS.c.namespace, DOCUMENTS.c.name, cursor))
    rows = connection.execute(query.limit(REFERENCE_BACKFILL_BATCH_ROWS)).mappings().all()
    forecasts = unpack_documents(
        connection,
        (
            (position, row["payload"])
            for position, row in enumerate(rows)
            if row["payload"].startswith(FORECAST_PAYLOAD_PREFIX)
        ),
    )
    for position, row in enumerate(rows):
        value = (
            forecasts[position]
            if position in forecasts
            else unpack_document(connection, row["payload"])
        )
        index_document(connection, row["namespace"], row["name"], value, now)
    return rows


def _backfill(connection, progress, now):
    """Index one bounded legacy batch, requiring both owner classes before enabling expiry."""
    cursor = progress["after"]
    if progress["stage"] == "documents":
        rows = _index_document_page(connection, cursor, now)
        return (
            {"stage": "documents", "after": [rows[-1]["namespace"], rows[-1]["name"]]}
            if len(rows) == REFERENCE_BACKFILL_BATCH_ROWS
            else {"stage": "values", "after": None}
        )
    query = select(VALUES).order_by(VALUES.c.digest)
    if cursor is not None:
        query = query.where(VALUES.c.digest > cursor)
    rows = connection.execute(query.limit(REFERENCE_BACKFILL_BATCH_ROWS)).mappings().all()
    for row in rows:
        index_value(connection, row["digest"], json.loads(decode_payload(row["payload"])))
    return (
        {"stage": "values", "after": rows[-1]["digest"]}
        if len(rows) == REFERENCE_BACKFILL_BATCH_ROWS
        else {"stage": "complete", "after": None}
    )


def _referenced(connection, namespace, identity, names):
    """Protect every extant outside owner, conservatively retaining cross-family cycles."""
    owners = DOCUMENT_LINK_OWNERS.c
    targets = DOCUMENT_LINK_TARGETS.c
    links = DOCUMENT_LINKS.c
    owner_documents = DOCUMENTS.alias("reference_owner_documents")
    owner_values = VALUES.alias("reference_owner_values")
    document_owner_exists = (
        select(owner_documents.c.name)
        .where(
            owner_documents.c.namespace == owners.owner_namespace,
            owner_documents.c.name == owners.owner_name,
        )
        .exists()
    )
    value_owner_exists = (
        select(owner_values.c.digest).where(owner_values.c.digest == owners.owner_name).exists()
    )
    outside_family = or_(
        owners.owner_namespace != namespace,
        owners.owner_name.not_in(names),
    )
    return (
        connection.scalar(
            select(links.owner_id)
            .select_from(DOCUMENT_LINK_TARGETS.join(DOCUMENT_LINKS).join(DOCUMENT_LINK_OWNERS))
            .where(
                targets.target_hash == identity,
                or_(
                    and_(
                        owners.owner_kind == DOCUMENT_OWNER,
                        outside_family,
                        document_owner_exists,
                    ),
                    and_(owners.owner_kind == VALUE_OWNER, value_owner_exists),
                ),
            )
            .limit(1)
        )
        is not None
    )


def _old_family(connection, namespace, identity, cutoff):
    """Verify complete companion metadata and first-storage ages before deleting any family member."""
    rows = (
        connection.execute(
            select(DOCUMENT_METADATA)
            .where(
                DOCUMENT_METADATA.c.namespace == namespace,
                DOCUMENT_METADATA.c.identity == identity,
                select(DOCUMENTS.c.name)
                .where(
                    DOCUMENTS.c.namespace == DOCUMENT_METADATA.c.namespace,
                    DOCUMENTS.c.name == DOCUMENT_METADATA.c.name,
                )
                .exists(),
            )
            .limit(len(EXPIRING_KINDS) + 1)
        )
        .mappings()
        .all()
    )
    if len(rows) > len(EXPIRING_KINDS):
        raise ValueError("Invalid document retention family size")
    for row in rows:
        if row["kind"] not in EXPIRING_KINDS or archive_family(namespace, row["name"]) != (
            row["kind"],
            identity,
        ):
            raise ValueError("Invalid document retention family")
        if utc_stamp(datetime.fromisoformat(row["created_at"])) != row["created_at"]:
            raise ValueError("Invalid document retention age")
    return rows if all(row["created_at"] < cutoff for row in rows) else []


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


def _expiry_candidates(connection, cursor, cutoff):
    """Seek at most one bounded page in indexed kind, age, namespace and name order."""
    rows = []
    for kind in sorted(EXPIRING_KINDS):
        if cursor is not None and kind < cursor[0]:
            continue
        query = select(DOCUMENT_METADATA).where(
            DOCUMENT_METADATA.c.kind == kind, DOCUMENT_METADATA.c.created_at < cutoff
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
                    .limit(DOCUMENT_RETENTION_BATCH_ROWS - len(rows))
                )
                .mappings()
                .all()
            )
            if len(rows) == DOCUMENT_RETENTION_BATCH_ROWS:
                break
        if len(rows) == DOCUMENT_RETENTION_BATCH_ROWS:
            break
    return rows


def _expire(connection, progress, now):
    """Delete whole, old, unreferenced families and publish only the completed cursor."""
    cutoff = utc_stamp(now.astimezone(UTC) - timedelta(days=DOCUMENT_RETENTION_DAYS))
    cursor = progress["after"]
    rows = _expiry_candidates(connection, cursor, cutoff)
    removed = 0
    expired = defaultdict(list)
    affected_blocks = set()
    for row in rows:
        namespace, identity = row["namespace"], row["identity"]
        family = _old_family(connection, namespace, identity, cutoff)
        if removed + len(family) > DOCUMENT_RETENTION_BATCH_ROWS:
            break
        cursor = [row["kind"], row["created_at"], namespace, row["name"]]
        names = [member["name"] for member in family]
        if not names or _referenced(connection, namespace, identity, names):
            continue
        # Later protection checks must already see these owners as absent.
        affected_blocks.update(forecast_block_ids(connection, namespace, names))
        connection.execute(
            DOCUMENTS.delete().where(
                DOCUMENTS.c.namespace == namespace, DOCUMENTS.c.name.in_(names)
            )
        )
        expired[namespace].extend(names)
        removed += len(names)
    else:
        if len(rows) < DOCUMENT_RETENTION_BATCH_ROWS:
            cursor = None
    collect_unused_forecast_blocks(connection, affected_blocks)
    for namespace, names in expired.items():
        forget_documents(connection, namespace, names)
    return removed, {"stage": "complete", "after": cursor}


def maintain_documents(documents, now):
    """Backfill once, then expire only unreferenced 30-day forecast details in shared writer order.

    The caller's document transaction serializes new reference publication,
    metadata backfill, family deletion and cursor updates. Failed decoding or
    malformed state rolls the whole batch back. Retained originals, daily quality
    contexts and current model pointers remain live roots. No VACUUM runs here.
    """
    utc_stamp(now)
    with documents.transaction():
        progress = _progress(documents)
        connection = documents.pending.connection
        if progress["stage"] != "complete":
            documents.write(PROGRESS_DOCUMENT, _backfill(connection, progress, now))
            return 0
        removed, progress = _expire(connection, progress, now)
        documents.write(PROGRESS_DOCUMENT, progress)
        return removed
