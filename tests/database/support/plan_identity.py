"""Look up physical plan keys in fixtures that deliberately inspect or corrupt storage."""

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.schema import PLAN_IDENTITIES


def plan_key(identity):
    """Resolve one logical plan name into a private key inside the fixture statement."""
    return (
        select(PLAN_IDENTITIES.c.id).where(PLAN_IDENTITIES.c.plan_id == identity).scalar_subquery()
    )
