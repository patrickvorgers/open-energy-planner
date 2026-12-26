"""Bounded, restartable plan thinning after independent historical evidence is durable."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from open_energy_planner.core.calendar import day_window
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES
from open_energy_planner.storage.adapters.payloads import unpack_binary_payload

from .document_references import VALUE_REFERENCE_BATCH_ROWS, forget_plan_value_page
from .evidence import activation_history
from .schema import (
    ACTIVATION_CONTEXTS,
    ACTIVATIONS,
    PARTS,
    PLAN_CONTEXTS,
    PLAN_IDENTITIES,
    PLANS,
    RECORDS,
    SAVINGS_DAYS,
    SETTLEMENT_EVALUATIONS,
    SETTLEMENT_FRAMES,
    STATE,
    VALUES,
)
from .sqlalchemy import MAX_RECORD_DEPTH, STATE_KEY, digest

ALL_PLANS_HOURS = 24
QUARTER_PLANS_DAYS = 3
HOURLY_PLANS_DAYS = 14
RETENTION_BATCH_PLANS = 32
RETENTION_CONTEXT_FETCH_ROWS = 4
GC_BATCH_ROWS = 128


def bucket(instant, now, timezone):
    """Choose a UTC quarter/hour or HA local calendar day. DST repeated hours remain distinct."""
    age = now - instant
    if age < timedelta(days=QUARTER_PLANS_DAYS):
        start = instant.replace(
            minute=instant.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES,
            second=0,
            microsecond=0,
        )
        return start, start + timedelta(minutes=FINE_INTERVAL_MINUTES)
    if age < timedelta(days=HOURLY_PLANS_DAYS):
        start = instant.replace(minute=0, second=0, microsecond=0)
        return start, start + timedelta(hours=1)
    return day_window(instant.astimezone(ZoneInfo(timezone)).date().isoformat(), timezone)


def stamp(instant):
    """Use the archive's fixed-width UTC comparison keys."""
    return instant.astimezone(UTC).isoformat(timespec="microseconds")


def collect_blocks(connection):
    """Delete only unreachable shared records and leaves, in bounded parent-before-child batches."""
    removed = 0
    for _level in range(MAX_RECORD_DEPTH):
        identities = connection.scalars(
            select(RECORDS.c.id)
            .where(
                ~select(PLANS.c.plan_id).where(PLANS.c.record_ref == RECORDS.c.id).exists(),
                ~select(PARTS.c.owner).where(PARTS.c.record_ref == RECORDS.c.id).exists(),
            )
            .order_by(RECORDS.c.id)
            .limit(GC_BATCH_ROWS)
        ).all()
        if not identities:
            break
        connection.execute(PARTS.delete().where(PARTS.c.owner.in_(identities)))
        connection.execute(RECORDS.delete().where(RECORDS.c.id.in_(identities)))
        removed += len(identities)
    leaves = connection.scalars(
        select(VALUES.c.id)
        .where(~select(PARTS.c.owner).where(PARTS.c.value_ref == VALUES.c.id).exists())
        .order_by(VALUES.c.id)
        .limit(VALUE_REFERENCE_BATCH_ROWS)
    ).all()
    if leaves:
        forget_plan_value_page(connection, leaves)
        connection.execute(VALUES.delete().where(VALUES.c.id.in_(leaves)))
    return removed + len(leaves)


def thin(documents, now, timezone):
    """Retain the first plan in each age bucket and the active plan, with a durable bounded cursor.

    The caller serializes maintenance with financial work. A context and every
    logical activation must survive before their full original plan can expire.
    No raw financial evidence expires before its day has been finalized.
    """
    progress = documents.read("retention.json") if documents.exists("retention.json") else {}
    with documents.transaction():
        connection = documents.pending.connection
        rows = _thin_candidates(connection, now, progress.get("after"))
        deleted = _plans_ready_to_retire(connection, rows, now, timezone)
        if deleted:
            connection.execute(
                ACTIVATIONS.update().where(ACTIVATIONS.c.plan_id.in_(deleted)).values(plan_id=None)
            )
            connection.execute(PLANS.delete().where(PLANS.c.plan_id.in_(deleted)))
        garbage_pending = bool(deleted or progress.get("garbage_pending"))
        if garbage_pending:
            garbage_pending = collect_blocks(connection) > 0
        documents.write(
            "retention.json",
            {
                "after": [rows[-1]["generated_at"], rows[-1]["external_id"]]
                if len(rows) == RETENTION_BATCH_PLANS
                else None,
                "garbage_pending": garbage_pending,
            },
        )
        _expire_verified_day(connection)
    return len(deleted)


def _thin_candidates(connection, now, cursor):
    """Read one bounded page of plans beyond the durable timestamp and identity cursor."""
    query = (
        select(
            PLANS.c.plan_id,
            PLANS.c.generated_at,
            PLAN_IDENTITIES.c.plan_id.label("external_id"),
        )
        .select_from(PLANS.join(PLAN_IDENTITIES))
        .where(PLANS.c.generated_at < stamp(now - timedelta(hours=ALL_PLANS_HOURS)))
    )
    if cursor:
        generated, identity = cursor
        query = query.where(
            (PLANS.c.generated_at > generated)
            | ((PLANS.c.generated_at == generated) & (PLAN_IDENTITIES.c.plan_id > identity))
        )
    return (
        connection.execute(
            query.order_by(PLANS.c.generated_at, PLAN_IDENTITIES.c.plan_id).limit(
                RETENTION_BATCH_PLANS
            )
        )
        .mappings()
        .all()
    )


def _plans_ready_to_retire(connection, rows, now, timezone):
    """Evaluate one chronological page against the plans that survive each decision."""
    if not rows:
        return []
    active, warning = _protected_plan_references(connection)
    candidates = [
        (_bucket_stamps(row["generated_at"], now, timezone), row)
        for row in rows
        if row["plan_id"] != active and row["external_id"] != warning
    ]
    identities = [row["plan_id"] for _, row in candidates]
    unmapped_by_plan = _unmapped_historical_activations(connection, identities)
    occupied = _buckets_with_earlier_plans(connection, candidates, identities)
    survivors, deleted, examined = [], [], []
    for bounds, row in candidates:
        identity, generated = row["plan_id"], row["generated_at"]
        if bounds not in occupied:
            occupied.add(bounds)
            left, right = bounds
            # A coarser earlier bucket can retire a plan inside this narrower bucket.
            # Only surviving plans in this page count toward choosing its first keeper.
            if not any(left <= earlier < right for earlier in survivors):
                survivors.append(generated)
                continue
        examined.append(identity)
        if unmapped_by_plan.get(identity) is False:
            deleted.append(identity)
        else:
            survivors.append(generated)
    _verify_historical_contexts(connection, examined)
    return deleted


def _protected_plan_references(connection):
    """Keep the original plan of an unacknowledged peak warning available."""
    row = connection.execute(
        select(STATE.c.plan_id, STATE.c.encoding, STATE.c.payload).where(STATE.c.id == STATE_KEY)
    ).first()
    if row is None:
        return None, None
    state = json.loads(unpack_binary_payload(row.encoding, row.payload))
    warning = state.get("monthly_peak_notice") or {}
    return row.plan_id, warning.get("plan_id")


def _bucket_stamps(generated_at, now, timezone):
    """Use the same fixed-width comparison keys for candidates and indexed lookups."""
    left, right = bucket(datetime.fromisoformat(generated_at), now, timezone)
    return stamp(left), stamp(right)


def _buckets_with_earlier_plans(connection, candidates, identities):
    """Batch each bucket's indexed check for an earlier plan outside the candidate page."""
    first_candidate = {}
    for bounds, row in candidates:
        first_candidate.setdefault(bounds, row)
    if not first_candidate:
        return set()
    page = select(PLANS.c.plan_id).where(PLANS.c.plan_id.in_(identities)).cte("retention_page")
    outside_page = (
        select(PLANS.c.plan_id)
        .select_from(PLANS.join(PLAN_IDENTITIES))
        .where(PLANS.c.plan_id.not_in(select(page.c.plan_id)))
    )
    checks = []
    for (left, _right), row in first_candidate.items():
        generated = row["generated_at"]
        earlier = (PLANS.c.generated_at < generated) | (
            (PLANS.c.generated_at == generated) & (PLAN_IDENTITIES.c.plan_id < row["external_id"])
        )
        checks.append(outside_page.where(PLANS.c.generated_at >= left, earlier).exists())
    results = connection.execute(select(*checks)).one()
    return {bounds for bounds, found in zip(first_candidate, results, strict=True) if found}


def _unmapped_historical_activations(connection, identities):
    """Read which contexts exist and whether their physical activations have logical links."""
    if not identities:
        return {}
    unmapped = (
        select(ACTIVATIONS.c.activated_at)
        .where(
            ACTIVATIONS.c.plan_id == PLAN_CONTEXTS.c.plan_id,
            ~select(ACTIVATION_CONTEXTS.c.activation_id)
            .where(
                ACTIVATION_CONTEXTS.c.activation_id == ACTIVATIONS.c.id,
                ACTIVATION_CONTEXTS.c.plan_id == ACTIVATIONS.c.plan_id,
            )
            .correlate(ACTIVATIONS)
            .exists(),
        )
        .correlate(PLAN_CONTEXTS)
        .exists()
    )
    return dict(
        connection.execute(
            select(PLAN_CONTEXTS.c.plan_id, unmapped).where(PLAN_CONTEXTS.c.plan_id.in_(identities))
        ).all()
    )


def _verify_historical_contexts(connection, identities):
    """Stream small payload batches and verify them before deleting any original."""
    if not identities:
        return
    query = (
        select(PLAN_CONTEXTS.c.payload, PLAN_CONTEXTS.c.payload_hash, PLAN_CONTEXTS.c.encoding)
        .where(PLAN_CONTEXTS.c.plan_id.in_(identities), PLAN_CONTEXTS.c.payload.is_not(None))
        .execution_options(yield_per=RETENTION_CONTEXT_FETCH_ROWS)
    )
    with connection.execute(query) as contexts:
        for payload, payload_hash, encoding in contexts:
            if digest(json.loads(unpack_binary_payload(encoding, payload))) != payload_hash:
                raise ValueError("Historical calculation context hash mismatch")


def _expire_verified_day(connection):
    """Discard temporary financial evidence only behind a verified sealed day."""
    sealed = (
        connection.execute(
            select(SAVINGS_DAYS)
            .where(SAVINGS_DAYS.c.finalized_at.is_not(None))
            .order_by(SAVINGS_DAYS.c.start.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    if sealed:
        report = json.loads(unpack_binary_payload(sealed["encoding"], sealed["payload"]))
        if digest(report) != sealed["payload_hash"] or report.get("finalized_at") is None:
            raise ValueError("Daily savings archive hash mismatch")
        # The verified report, not a mutable lookup column, authorizes detail expiry.
        expire_evidence(connection, report["end"])


def expire_evidence(connection, before):
    """Remove bounded temporary quarters and projections only behind an immutable daily checkpoint."""
    boundary = stamp(datetime.fromisoformat(before))
    frames = connection.scalars(
        select(SETTLEMENT_FRAMES.c.id)
        .where(SETTLEMENT_FRAMES.c.end <= boundary)
        .order_by(SETTLEMENT_FRAMES.c.start)
        .limit(GC_BATCH_ROWS)
    ).all()
    if frames:
        connection.execute(
            SETTLEMENT_EVALUATIONS.delete().where(SETTLEMENT_EVALUATIONS.c.frame_id.in_(frames))
        )
        connection.execute(SETTLEMENT_FRAMES.delete().where(SETTLEMENT_FRAMES.c.id.in_(frames)))
    # The installation/advice already active at the boundary can cover a later day.
    history = activation_history()
    preceding = connection.scalar(
        select(history.c.plan_key)
        .where(history.c.activated_at <= boundary, history.c.plan_key.is_not(None))
        .order_by(history.c.activated_at.desc())
        .limit(1)
    )
    protected = select(history.c.plan_key).where(
        history.c.activated_at >= boundary, history.c.plan_key.is_not(None)
    )
    identities = connection.scalars(
        select(PLAN_CONTEXTS.c.plan_id)
        .where(
            PLAN_CONTEXTS.c.generated_at < boundary,
            PLAN_CONTEXTS.c.payload.is_not(None),
            ~PLAN_CONTEXTS.c.plan_id.in_(protected),
            ~PLAN_CONTEXTS.c.plan_id.in_(
                select(STATE.c.plan_id).where(STATE.c.plan_id.is_not(None))
            ),
            PLAN_CONTEXTS.c.plan_id != preceding if preceding else True,
        )
        .order_by(PLAN_CONTEXTS.c.generated_at)
        .limit(GC_BATCH_ROWS)
    ).all()
    if identities:
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id.in_(identities))
            .values(payload=None)
        )
