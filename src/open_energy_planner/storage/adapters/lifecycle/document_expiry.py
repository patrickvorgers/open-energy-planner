"""Read and resolve one bounded page of retained document families."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select

from .document_references import (
    DOCUMENT_OWNER,
    EXPIRING_KINDS,
    REFERENCE_PATTERN,
    VALUE_OWNER,
    archive_family,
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


@dataclass(frozen=True)
class DocumentExpiryPage:
    """Share the seek boundary and deletion budget across one retention transaction."""

    cutoff: str
    limit: int
    after: list[str] | None


def _family_keys(namespace, identity, candidates):
    """Match independently indexed identities in each namespace."""
    return or_(
        *(
            and_(namespace == family_namespace, identity.in_(hashes))
            for family_namespace, hashes in candidates.items()
        )
    )


def _families(connection, candidates):
    """Read extant companion metadata and cap even a malformed family's result."""
    metadata = DOCUMENT_METADATA.c
    position = (
        select(
            DOCUMENT_METADATA,
            select(DOCUMENTS.c.name)
            .where(DOCUMENTS.c.namespace == metadata.namespace, DOCUMENTS.c.name == metadata.name)
            .exists()
            .label("body_exists"),
        )
        .where(_family_keys(metadata.namespace, metadata.identity, candidates))
        .subquery()
    )
    members = (
        select(
            position,
            # One excess row suffices to reject invalid evidence before reading links.
            func.row_number()
            .over(partition_by=(position.c.namespace, position.c.identity))
            .label("member_position"),
        )
        .where(position.c.body_exists)
        .subquery()
    )
    families = defaultdict(list)
    for row in connection.execute(
        select(members).where(members.c.member_position <= len(EXPIRING_KINDS) + 1)
    ).mappings():
        if row["member_position"] > len(EXPIRING_KINDS):
            raise ValueError("Invalid document retention family size")
        families[row["namespace"], row["identity"]].append(row)
    return families


def _old_names(namespace, identity, family, cutoff):
    """Verify every companion first-storage age before admitting the full family."""
    for row in family:
        if row["kind"] not in EXPIRING_KINDS or archive_family(namespace, row["name"]) != (
            row["kind"],
            identity,
        ):
            raise ValueError("Invalid document retention family")
        if utc_stamp(datetime.fromisoformat(row["created_at"])) != row["created_at"]:
            raise ValueError("Invalid document retention age")
    return (
        [row["name"] for row in family] if all(row["created_at"] < cutoff for row in family) else []
    )


def _incoming_links(candidates):
    """Classify extant document owners by whether their family is in the current page."""
    owners = DOCUMENT_LINK_OWNERS.c
    targets = DOCUMENT_LINK_TARGETS.c
    document_owner = DOCUMENTS.alias("reference_owner_documents")
    owner_metadata = DOCUMENT_METADATA.alias("reference_owner_metadata")
    in_page = (
        select(owner_metadata.c.name)
        .where(
            owner_metadata.c.namespace == owners.owner_namespace,
            owner_metadata.c.name == owners.owner_name,
            _family_keys(owner_metadata.c.namespace, owner_metadata.c.identity, candidates),
        )
        .exists()
    )
    extant_document = and_(
        owners.owner_kind == DOCUMENT_OWNER,
        select(document_owner.c.name)
        .where(
            document_owner.c.namespace == owners.owner_namespace,
            document_owner.c.name == owners.owner_name,
        )
        .exists(),
    )
    extant_value = and_(
        owners.owner_kind == VALUE_OWNER,
        select(VALUES.c.digest).where(VALUES.c.digest == owners.owner_name).exists(),
    )
    return (
        DOCUMENT_LINK_TARGETS.join(DOCUMENT_LINKS).join(DOCUMENT_LINK_OWNERS),
        targets.target_hash,
        extant_document,
        extant_value,
        in_page,
    )


def _protection(connection, candidates):
    """Read bounded internal edges and one existence result per externally protected hash."""
    source, target_hash, document_owner, value_owner, in_page = _incoming_links(candidates)
    hashes = set().union(*candidates.values())
    targets = DOCUMENT_LINK_TARGETS.alias("candidate_targets")
    external_owner = (
        select(target_hash)
        .select_from(source)
        .where(
            target_hash == targets.c.target_hash,
            or_(value_owner, and_(document_owner, ~in_page)),
        )
        .exists()
    )
    protected = set(
        connection.scalars(
            select(targets.c.target_hash).where(targets.c.target_hash.in_(hashes), external_owner)
        )
    )
    owners = DOCUMENT_LINK_OWNERS.c
    internal = defaultdict(set)
    for identity, namespace, name in connection.execute(
        select(target_hash, owners.owner_namespace, owners.owner_name)
        .select_from(source)
        .where(target_hash.in_(hashes - protected), document_owner, in_page)
    ):
        internal[identity].add((namespace, name))
    return protected, internal


def _selected_families(rows, families, protection, page):
    """Preserve seek order and let an expired owner release a later family in this page."""
    protected, incoming = protection
    cursor = page.after
    removed = set()
    for row in rows:
        namespace, identity = row["namespace"], row["identity"]
        family = families.get((namespace, identity), ())
        names = _old_names(namespace, identity, family, page.cutoff)
        if len(removed) + len(names) > page.limit:
            break
        cursor = [row["kind"], row["created_at"], namespace, row["name"]]
        members = {(namespace, name) for name in names}
        if (
            not members
            or identity in protected
            or incoming.get(identity, set()).difference(removed, members)
        ):
            continue
        removed.update(members)
        families.pop((namespace, identity))
    else:
        if len(rows) < page.limit:
            cursor = None
    return removed, cursor


def expired_document_page(connection, rows, page):
    """Resolve the bounded candidate page against the pre-delete reference state."""
    candidates = defaultdict(set)
    for row in rows:
        identity = row["identity"]
        if not isinstance(identity, str) or not REFERENCE_PATTERN.fullmatch(identity):
            raise ValueError("Invalid document retention family identity")
        candidates[row["namespace"]].add(identity)
    if not candidates:
        return set(), None
    return _selected_families(
        rows,
        _families(connection, candidates),
        _protection(connection, candidates),
        page,
    )
