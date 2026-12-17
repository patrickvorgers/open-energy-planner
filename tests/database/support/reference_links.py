"""Read compact reference rows through their logical document keys."""

from sqlalchemy import case, func, select

from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENTS,
    VALUES,
)

OWNERS = DOCUMENT_LINK_OWNERS
TARGETS = DOCUMENT_LINK_TARGETS
LINK_ROWS = (
    select(
        case((OWNERS.c.document_id.is_not(None), "document"), else_="value").label("owner_kind"),
        func.coalesce(DOCUMENTS.c.namespace, "").label("owner_namespace"),
        DOCUMENTS.c.name.label("owner_name"),
        VALUES.c.digest.label("owner_digest"),
        TARGETS.c.target_hash,
        DOCUMENT_LINKS.c.owner_id,
        DOCUMENT_LINKS.c.target_id,
    )
    .select_from(OWNERS.join(DOCUMENT_LINKS).join(TARGETS).outerjoin(DOCUMENTS).outerjoin(VALUES))
    .subquery()
)
