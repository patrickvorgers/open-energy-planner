"""Read and resolve one bounded page of retained document families."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select

from open_energy_planner.storage.document_reference import DocumentReference

from .document_references import (
    EXPIRING_KINDS,
    REFERENCE_PATTERN,
    archive_family,
    utc_stamp,
)
from .schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
    DOCUMENTS,
)


@dataclass(frozen=True)
class DocumentExpiryPage:
    """Share the seek boundary and deletion budget across one retention transaction."""

    cutoff: str
    limit: int
    after: list[str | int] | None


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
    namespace = (
        select(DOCUMENTS.c.namespace)
        .where(DOCUMENTS.c.id == metadata.document_id)
        .scalar_subquery()
    )
    name = select(DOCUMENTS.c.name).where(DOCUMENTS.c.id == metadata.document_id).scalar_subquery()
    members = (
        select(
            DOCUMENT_METADATA,
            namespace.label("namespace"),
            name.label("name"),
            # One excess row suffices to reject invalid evidence before reading links.
            func.row_number()
            .over(partition_by=(namespace, metadata.identity))
            .label("member_position"),
        )
        .where(
            metadata.identity.in_(set().union(*candidates.values())),
            _family_keys(namespace, metadata.identity, candidates),
        )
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


def _old_ids(namespace, identity, family, cutoff):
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
        [row["document_id"] for row in family]
        if all(row["created_at"] < cutoff for row in family)
        else []
    )


def _incoming_links(candidates):
    """Classify extant document owners by whether their family is in the current page."""
    owners = DOCUMENT_LINK_OWNERS.c
    document_owner = DOCUMENTS.alias("reference_owner_documents")
    owner_metadata = DOCUMENT_METADATA.alias("reference_owner_metadata")
    in_page = (
        select(owner_metadata.c.document_id)
        .select_from(owner_metadata.join(document_owner))
        .where(
            owner_metadata.c.document_id == owners.document_id,
            _family_keys(document_owner.c.namespace, owner_metadata.c.identity, candidates),
        )
        .exists()
    )
    return DOCUMENT_LINK_TARGETS.join(DOCUMENT_LINKS).join(DOCUMENT_LINK_OWNERS), in_page


def _protection(connection, candidates, families):
    """Resolve each explicitly linked document to its existing retention family."""
    source, in_page = _incoming_links(candidates)
    owners = DOCUMENT_LINK_OWNERS.c
    target_hash = DOCUMENT_LINK_TARGETS.c.target_hash
    family_by_target = {
        DocumentReference(key[0], row["name"]).index_key(): key
        for key, members in families.items()
        for row in members
    }
    targets = DOCUMENT_LINK_TARGETS.alias("candidate_targets")
    external_owner = (
        select(target_hash)
        .select_from(source)
        .where(
            target_hash == targets.c.target_hash,
            or_(owners.value_id.is_not(None), ~in_page),
        )
        .exists()
    )
    protected = set(
        connection.scalars(
            select(targets.c.target_hash).where(
                targets.c.target_hash.in_(family_by_target), external_owner
            )
        )
    )
    internal = defaultdict(set)
    for identity, document_id in connection.execute(
        select(target_hash, owners.document_id)
        .select_from(source)
        .where(target_hash.in_(family_by_target.keys() - protected), in_page)
    ):
        internal[family_by_target[identity]].add(document_id)
    return {family_by_target[identity] for identity in protected}, internal


def _selected_families(rows, families, protection, page):
    """Preserve seek order and let an expired owner release a later family in this page."""
    protected, incoming = protection
    cursor = page.after
    removed = set()
    for row in rows:
        namespace, identity = row["namespace"], row["identity"]
        key = (namespace, identity)
        family = families.get(key, ())
        members = set(_old_ids(namespace, identity, family, page.cutoff))
        if len(removed) + len(members) > page.limit:
            break
        cursor = [row["kind"], row["created_at"], row["document_id"]]
        if not members or key in protected or incoming.get(key, set()).difference(removed, members):
            continue
        removed.update(members)
        families.pop(key)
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
    families = _families(connection, candidates)
    return _selected_families(
        rows,
        families,
        _protection(connection, candidates, families),
        page,
    )
