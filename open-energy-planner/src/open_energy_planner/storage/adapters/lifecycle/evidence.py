"""Project historical calculation evidence independently of complete plan and forecast archives."""

from copy import deepcopy

from sqlalchemy import func, select

from .schema import ACTIVATION_CONTEXTS, ACTIVATIONS, PLAN_IDENTITIES

CONTEXT_FIELDS = (
    "plan_id",
    "generated_at",
    "valid_until",
    "strategy",
    "currency",
    "market_area",
    "comparison_bindings",
    "comparison_names",
    "comparison_generated_names",
    "display_sources",
    "steps",
    "expected_flows",
    "appliance_schedule",
)
SNAPSHOT_FIELDS = ("problem", "contract_version", "tariff_evidence")


def activation_history():
    """Read detached and original activation IDs through the same chronological view."""
    reference = func.coalesce(ACTIVATIONS.c.plan_id, ACTIVATION_CONTEXTS.c.plan_id)
    return (
        select(
            ACTIVATIONS.c.activated_at,
            PLAN_IDENTITIES.c.plan_id,
            reference.label("plan_key"),
            ACTIVATIONS.c.enabled,
            ACTIVATIONS.c.context_hash,
        )
        .select_from(
            ACTIVATIONS.outerjoin(
                ACTIVATION_CONTEXTS,
                ACTIVATION_CONTEXTS.c.activation_id == ACTIVATIONS.c.id,
            ).outerjoin(PLAN_IDENTITIES, PLAN_IDENTITIES.c.id == reference)
        )
        .subquery()
    )


def historical_context(plan):
    """Detach only physics, original tariffs and active advice needed by historical settlement.

    The result is explicitly not a complete original plan. Forecast reports,
    future reference replays, measurement snapshots and forecast-model archives
    are omitted. Control ownership has its separate permanent compact projection.
    """
    snapshot = plan.get("input_snapshot", {})
    return deepcopy(
        {
            **{key: plan[key] for key in CONTEXT_FIELDS if key in plan},
            "input_snapshot": {key: snapshot[key] for key in SNAPSHOT_FIELDS if key in snapshot},
        }
    )
