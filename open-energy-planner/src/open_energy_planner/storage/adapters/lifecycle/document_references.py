"""Index conservative immutable-document references beside their owning database writes."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched

from sqlalchemy import select

from .archive_ids import intern_archive_ids, next_archive_id
from .schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
    DOCUMENTS,
)

REFERENCE_PATTERN = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")
VALUE_REFERENCE_BATCH_ROWS = 128
EXPIRING_KINDS = (
    "forecast",
    "consumer-forecast",
    "quality-components",
    "quality-candidates",
    "quality-source-models",
    "source-choice",
    "ml-training",
    "historical-fit",
    "historical-assessment-current",
    "historical-assessment",
    "model-parameters",
    "daily-models",
)
EXPIRING_NAMESPACES = frozenset({"solar", "demand"})


def utc_stamp(instant):
    """Require an aware clock and use the archive's fixed-width UTC comparison keys."""
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValueError("Document retention requires an aware clock")
    return instant.astimezone(UTC).isoformat(timespec="microseconds")


def reference_hashes(value):
    """Conservatively protect SHA-256 references in JSON strings, including mapping keys.

    The index intentionally admits unrelated hash-shaped strings. False positives
    retain extra evidence instead of permitting an unsafe deletion. Following
    every live owner's links also protects transitive dependencies without
    repeatedly reconstructing large retained forecast documents.
    """
    references, pending = set(), [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            references.update(REFERENCE_PATTERN.findall(item))
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return references


def archive_family(namespace, name):
    """Recognize only explicitly admitted hash-addressed forecast and diagnostic families."""
    if namespace not in EXPIRING_NAMESPACES or not name.endswith(".json"):
        return None, None
    kind, _separator, identity = name.removesuffix(".json").rpartition("-")
    if kind not in EXPIRING_KINDS or not REFERENCE_PATTERN.fullmatch(identity):
        return None, None
    return kind, identity


def inline_native_weights(value):
    """Keep legacy demand originals with embedded native weights outside automatic expiry."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if "model_json" in item:
                return True
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def _owner_index(connection, reference, ids):
    """Read the present outgoing links for a bounded set of numeric owner keys."""
    owners = DOCUMENT_LINK_OWNERS.c
    targets = DOCUMENT_LINK_TARGETS.c
    source = DOCUMENT_LINK_OWNERS.outerjoin(DOCUMENT_LINKS).outerjoin(DOCUMENT_LINK_TARGETS)
    rows = connection.execute(
        select(reference, owners.id, targets.id, targets.target_hash)
        .select_from(source)
        .where(reference.in_(ids))
    )
    existing = {}
    for reference_id, owner_id, target_id, target_hash in rows:
        _, hashes = existing.setdefault(reference_id, (owner_id, {}))
        if target_id is not None:
            hashes[target_hash] = target_id
    return existing


def _forget_unused_targets(connection, target_ids):
    """Remove only affected dictionary entries without any remaining incoming edge."""
    targets = DOCUMENT_LINK_TARGETS.c
    for batch in batched(sorted(target_ids), VALUE_REFERENCE_BATCH_ROWS):
        connection.execute(
            DOCUMENT_LINK_TARGETS.delete().where(
                targets.id.in_(batch),
                ~select(DOCUMENT_LINKS.c.target_id)
                .where(DOCUMENT_LINKS.c.target_id == targets.id)
                .exists(),
            )
        )


def _replace_links(connection, reference, references):
    """Replace a bounded set of owners and retain only dictionaries used by live edges."""
    existing = _owner_index(connection, reference, tuple(references))
    changed = {}
    owners = {}
    old_targets = set()
    for name, hashes in references.items():
        current = existing.get(name)
        if current is None:
            if hashes:
                changed[name] = hashes
            continue
        owner_id, indexed = current
        if not hashes or hashes != indexed.keys():
            changed[name] = hashes
            owners[name] = owner_id
            old_targets.update(indexed.values())
    if not changed:
        return
    if owners:
        connection.execute(
            DOCUMENT_LINKS.delete().where(DOCUMENT_LINKS.c.owner_id.in_(owners.values()))
        )
    used_targets = _write_links(connection, reference, changed, owners)
    _forget_unused_targets(connection, old_targets.difference(used_targets))


def _write_links(connection, reference, references, owners):
    """Persist changed links and return the target IDs they still reference."""
    missing = [name for name, hashes in references.items() if hashes and name not in owners]
    if missing:
        first = next_archive_id(connection, DOCUMENT_LINK_OWNERS)
        additions = dict(zip(missing, range(first, first + len(missing)), strict=True))
        connection.execute(
            DOCUMENT_LINK_OWNERS.insert(),
            [
                {
                    "id": owner_id,
                    reference.name: name,
                }
                for name, owner_id in additions.items()
            ],
        )
        owners.update(additions)
    empty = [owners[name] for name, hashes in references.items() if not hashes and name in owners]
    if empty:
        connection.execute(
            DOCUMENT_LINK_OWNERS.delete().where(DOCUMENT_LINK_OWNERS.c.id.in_(empty))
        )
    targets, _ = intern_archive_ids(
        connection,
        DOCUMENT_LINK_TARGETS,
        DOCUMENT_LINK_TARGETS.c.target_hash,
        sorted(set().union(*references.values())),
    )
    rows = (
        {"owner_id": owners[name], "target_id": targets[target]}
        for name, hashes in references.items()
        for target in sorted(hashes)
    )
    for batch in batched(rows, VALUE_REFERENCE_BATCH_ROWS):
        connection.execute(DOCUMENT_LINKS.insert(), list(batch))
    return targets.values()


@dataclass(frozen=True)
class DocumentIndexRequest:
    """Logical document content and optional existing identity state for indexing."""

    namespace: str
    name: str
    value: object
    now: object = None
    document_id: int | None = None
    metadata_exists: bool | None = None


def _document_metadata(document_id, request):
    """Describe the age and family assigned to a document on its first index write."""
    kind, identity = archive_family(request.namespace, request.name)
    if request.namespace == "demand" and inline_native_weights(request.value):
        kind, identity = None, None
    return {
        "document_id": document_id,
        "created_at": utc_stamp(datetime.now(UTC) if request.now is None else request.now),
        "identity": identity,
        "kind": kind,
    }


def document_ids(connection, namespace, names):
    """Resolve validated logical names once for numeric joins, writes and deletes."""
    return dict(
        connection.execute(
            select(DOCUMENTS.c.name, DOCUMENTS.c.id).where(
                DOCUMENTS.c.namespace == namespace, DOCUMENTS.c.name.in_(names)
            )
        ).all()
    )


def index_document(connection, request):
    """Keep first-storage age and current outgoing links atomic with a document write."""
    document_id = request.document_id
    if document_id is None:
        document_id = document_ids(connection, request.namespace, (request.name,))[request.name]
    metadata_exists = request.metadata_exists
    if metadata_exists is None:
        key = DOCUMENT_METADATA.c.document_id == document_id
        metadata_exists = (
            connection.scalar(select(DOCUMENT_METADATA.c.document_id).where(key)) is not None
        )
    if not metadata_exists:
        connection.execute(
            DOCUMENT_METADATA.insert(),
            _document_metadata(document_id, request),
        )
    _replace_links(
        connection,
        DOCUMENT_LINK_OWNERS.c.document_id,
        {document_id: reference_hashes(request.value)},
    )


def index_plan_values(connection, values):
    """Replace links in bounded owner batches inside the plan publication transaction."""
    for owners in batched(values, VALUE_REFERENCE_BATCH_ROWS):
        _replace_links(
            connection,
            DOCUMENT_LINK_OWNERS.c.value_id,
            {value_id: reference_hashes(json.loads(payload)) for value_id, payload in owners},
        )


def forget_documents(connection, ids):
    """Release outgoing links and unused target IDs before deleting their documents."""
    for batch in batched(ids, VALUE_REFERENCE_BATCH_ROWS):
        _replace_links(
            connection, DOCUMENT_LINK_OWNERS.c.document_id, dict.fromkeys(batch, frozenset())
        )


def forget_plan_value_page(connection, ids):
    """Release the references of one bounded page of unreachable plan leaves."""
    _replace_links(connection, DOCUMENT_LINK_OWNERS.c.value_id, dict.fromkeys(ids, frozenset()))
