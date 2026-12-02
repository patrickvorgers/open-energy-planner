"""Read compact reference rows through their logical document keys."""

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
)

OWNERS = DOCUMENT_LINK_OWNERS
TARGETS = DOCUMENT_LINK_TARGETS
LINK_ROWS = (
    select(
        OWNERS.c.owner_kind,
        OWNERS.c.owner_namespace,
        OWNERS.c.owner_name,
        TARGETS.c.target_hash,
        DOCUMENT_LINKS.c.owner_id,
        DOCUMENT_LINKS.c.target_id,
    )
    .select_from(OWNERS.join(DOCUMENT_LINKS).join(TARGETS))
    .subquery()
)
