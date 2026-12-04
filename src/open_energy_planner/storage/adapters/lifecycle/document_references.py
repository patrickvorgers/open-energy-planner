"""Index conservative immutable-document references beside their owning database writes."""

import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from itertools import batched, filterfalse

from sqlalchemy import func, select

from .schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
)

REFERENCE_PATTERN = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")
DOCUMENT_OWNER = "document"
VALUE_OWNER = "value"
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


def next_archive_id(connection, table):
    """Allocate above the greatest live ID under the shared writer guard.

    IDs are private and can be copied to any backend without resetting a sequence.
    """
    return (connection.scalar(select(func.max(table.c.id))) or 0) + 1


def _owner_index(connection, kind, namespace, names):
    """Resolve bounded owner keys and their current edges in one indexed lookup."""
    owners = DOCUMENT_LINK_OWNERS.c
    targets = DOCUMENT_LINK_TARGETS.c
    source = DOCUMENT_LINK_OWNERS.outerjoin(DOCUMENT_LINKS).outerjoin(DOCUMENT_LINK_TARGETS)
    rows = connection.execute(
        select(owners.owner_name, owners.id, targets.id, targets.target_hash)
        .select_from(source)
        .where(
            owners.owner_kind == kind,
            owners.owner_namespace == namespace,
            owners.owner_name.in_(names),
        )
    )
    existing = {}
    for name, owner_id, target_id, target_hash in rows:
        _, hashes = existing.setdefault(name, (owner_id, {}))
        if target_id is not None:
            hashes[target_hash] = target_id
    return existing


def _target_ids(connection, hashes):
    """Intern distinct target hashes in bounded statements."""
    targets = DOCUMENT_LINK_TARGETS.c
    ids = {}
    ordered_hashes = sorted(hashes)
    for batch in batched(ordered_hashes, VALUE_REFERENCE_BATCH_ROWS):
        ids.update(
            connection.execute(
                select(targets.target_hash, targets.id).where(targets.target_hash.in_(batch))
            ).all()
        )
    missing = list(filterfalse(ids.__contains__, ordered_hashes))
    if not missing:
        return ids
    first = next_archive_id(connection, DOCUMENT_LINK_TARGETS)
    additions = zip(missing, range(first, first + len(missing)), strict=True)
    for batch in batched(additions, VALUE_REFERENCE_BATCH_ROWS):
        connection.execute(
            DOCUMENT_LINK_TARGETS.insert(),
            [{"id": target_id, "target_hash": target} for target, target_id in batch],
        )
        ids.update(batch)
    return ids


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


def _replace_links(connection, kind, namespace, references):
    """Replace a bounded set of owners and retain only dictionaries used by live edges."""
    existing = _owner_index(connection, kind, namespace, tuple(references))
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
    _write_links(connection, kind, namespace, changed, owners, old_targets)


def _write_links(connection, kind, namespace, references, owners, old_targets):
    """Persist changed links and reclaim dictionary entries no longer in use."""
    missing = [name for name, hashes in references.items() if hashes and name not in owners]
    if missing:
        first = next_archive_id(connection, DOCUMENT_LINK_OWNERS)
        additions = dict(zip(missing, range(first, first + len(missing)), strict=True))
        connection.execute(
            DOCUMENT_LINK_OWNERS.insert(),
            [
                {
                    "id": owner_id,
                    "owner_kind": kind,
                    "owner_namespace": namespace,
                    "owner_name": name,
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
    targets = _target_ids(connection, set().union(*references.values()))
    rows = (
        {"owner_id": owners[name], "target_id": targets[target]}
        for name, hashes in references.items()
        for target in sorted(hashes)
    )
    for batch in batched(rows, VALUE_REFERENCE_BATCH_ROWS):
        connection.execute(DOCUMENT_LINKS.insert(), list(batch))
    _forget_unused_targets(connection, old_targets.difference(targets.values()))


def _document_metadata(namespace, name, value, now):
    """Describe the age and family assigned to a document on its first index write."""
    kind, identity = archive_family(namespace, name)
    if namespace == "demand" and inline_native_weights(value):
        kind, identity = None, None
    return {
        "namespace": namespace,
        "name": name,
        "created_at": utc_stamp(datetime.now(UTC) if now is None else now),
        "identity": identity,
        "kind": kind,
    }


def index_document_page(connection, documents, now):
    """Index one already bounded page, retaining existing first-storage metadata."""
    new_metadata, references = [], defaultdict(dict)
    for namespace, name, value, metadata_exists in documents:
        if not metadata_exists:
            new_metadata.append(_document_metadata(namespace, name, value, now))
        references[namespace][name] = reference_hashes(value)
    if new_metadata:
        connection.execute(DOCUMENT_METADATA.insert(), new_metadata)
    for namespace, owners in references.items():
        _replace_links(connection, DOCUMENT_OWNER, namespace, owners)


def index_document(connection, namespace, name, value, now=None, *, metadata_exists=None):
    """Keep first-storage age and current outgoing links atomic with a document write.

    Old databases acquire their age when first indexed. Embedded model or
    provider timestamps cannot establish when that particular archive was saved.
    Mutable pointers retain their first-storage age but are never expiry candidates.
    A caller may supply a presence check from the same serialized writer transaction.
    """
    if metadata_exists is None:
        key = (DOCUMENT_METADATA.c.namespace == namespace) & (DOCUMENT_METADATA.c.name == name)
        metadata_exists = connection.scalar(select(DOCUMENT_METADATA.c.name).where(key)) is not None
    if not metadata_exists:
        connection.execute(
            DOCUMENT_METADATA.insert(), _document_metadata(namespace, name, value, now)
        )
    _replace_links(connection, DOCUMENT_OWNER, namespace, {name: reference_hashes(value)})


def index_value(connection, digest, value):
    """Protect document references held by one shared original-plan JSON leaf."""
    _replace_links(connection, VALUE_OWNER, "", {digest: reference_hashes(value)})


def index_plan_values(connection, values):
    """Replace links in bounded owner batches inside the plan publication transaction."""
    for owners in batched(values, VALUE_REFERENCE_BATCH_ROWS):
        _replace_links(
            connection,
            VALUE_OWNER,
            "",
            {digest: reference_hashes(json.loads(payload)) for digest, payload in owners},
        )


def forget_documents(connection, namespace, names):
    """Remove a bounded set of deleted document owners and their first-storage metadata."""
    for batch in batched(names, VALUE_REFERENCE_BATCH_ROWS):
        _replace_links(connection, DOCUMENT_OWNER, namespace, {name: set() for name in batch})
        connection.execute(
            DOCUMENT_METADATA.delete().where(
                DOCUMENT_METADATA.c.namespace == namespace, DOCUMENT_METADATA.c.name.in_(batch)
            )
        )


def forget_plan_value_page(connection, identities):
    """Release the references of one bounded page of unreachable plan leaves."""
    _replace_links(connection, VALUE_OWNER, "", {identity: set() for identity in identities})
