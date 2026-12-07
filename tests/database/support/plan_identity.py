"""Look up physical plan keys in fixtures that deliberately inspect or corrupt storage."""

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATIONS, PLAN_IDENTITIES


def plan_key(identity):
    """Resolve one logical plan name into a private key inside the fixture statement."""
    return (
        select(PLAN_IDENTITIES.c.id).where(PLAN_IDENTITIES.c.plan_id == identity).scalar_subquery()
    )


def activation_key(timestamp):
    """Resolve a fixture activation through its original timestamp."""
    return select(ACTIVATIONS.c.id).where(ACTIVATIONS.c.activated_at == timestamp).scalar_subquery()
