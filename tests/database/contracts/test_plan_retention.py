"""Age thinning preserves active plans, exact shared blocks and independently retained historical context."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from open_energy_planner.savings.daily import DailyCalculation, DailySavings
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    ACTIVATIONS,
    DOCUMENTS,
    PLAN_CONTEXTS,
    PLANS,
    SETTLEMENT_FRAMES,
)
from tests.app.savings.support.scenarios import END, START, contract
from tests.database.support.plan_identity import activation_key, plan_key


def test_quarter_thinning_keeps_first_plan_and_active_plan_without_changing_shared_inputs(
    settlement,
):
    """Twenty minute plans become four quarter anchors plus the active plan, with exact retained JSON."""
    _runtime, _store, docs, _engine, plans = settlement
    original = plans.get_plan("original-plan")
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    expected = {}
    for index in range(20):
        document = {
            **deepcopy(original),
            "plan_id": f"thinning-{index:02}",
            "generated_at": (now - timedelta(days=2) + timedelta(minutes=index * 3)).isoformat(),
            "synthetic_shared_array": [{"hour": hour, "kwh": hour / 7} for hour in range(200)],
        }
        expected[document["plan_id"]] = deepcopy(document)
        plans.state["plan"] = document
        plans.save()
    assert thin(docs, now, "Europe/Amsterdam") == 15
    kept = {f"thinning-{index:02}" for index in (0, 5, 10, 15, 19)}
    for identity, document in expected.items():
        assert plans.get_plan(identity) == (document if identity in kept else None)
        assert plans.get_context(identity)["input_snapshot"] == document["input_snapshot"]
    assert plans.state["plan"]["plan_id"] == "thinning-19"
    # Pagination still advances if its original cursor was thinned between polls.
    assert plans.list_plans(before="thinning-18")[0]["plan_id"] == "thinning-15"


def test_thinning_keeps_peak_warning_plan_until_seen(settlement):
    """The notification link keeps its original plan available across archive thinning."""
    _runtime, _store, docs, _engine, plans = settlement
    original = plans.get_plan("original-plan")
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    for index in range(3):
        generated = now - timedelta(days=2) + timedelta(minutes=index)
        plans.state["plan"] = {
            **deepcopy(original),
            "plan_id": f"peak-retention-{index}",
            "generated_at": generated.isoformat(),
        }
        plans.save()
    plans.state["monthly_peak_notice"] = {"plan_id": "peak-retention-1"}
    plans.save()
    thin(docs, now, "Europe/Amsterdam")
    assert plans.get_plan("peak-retention-1") is not None

    plans.state.pop("monthly_peak_notice")
    plans.save()
    thin(docs, now, "Europe/Amsterdam")
    assert plans.get_plan("peak-retention-1") is None


def test_last_day_retains_every_plan_and_old_days_keep_local_calendar_anchors(settlement):
    """Recent ad-hoc publications survive while old plans retain separate HA calendar-day anchors."""
    _runtime, _store, docs, _engine, plans = settlement
    original = plans.get_plan("original-plan")
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    instants = [
        now - timedelta(hours=1),
        now - timedelta(hours=1, minutes=2),
        datetime(2026, 10, 30, 22, 45, tzinfo=UTC),
        datetime(2026, 10, 30, 23, 15, tzinfo=UTC),
        datetime(2026, 10, 30, 23, 30, tzinfo=UTC),
    ]
    for index, instant in enumerate(instants):
        plans.state["plan"] = {
            **deepcopy(original),
            "plan_id": f"calendar-{index}",
            "generated_at": instant.isoformat(),
        }
        plans.save()
    # Make a recent plan active, so the extra old plan can actually expire.
    plans.state["plan"] = {
        **deepcopy(original),
        "plan_id": "active-new",
        "generated_at": now.isoformat(),
    }
    plans.save()
    thin(docs, now, "Europe/Amsterdam")
    for index in range(4):
        assert plans.get_plan(f"calendar-{index}") is not None
    assert plans.get_plan("calendar-4") is None


@pytest.mark.parametrize(
    ("days", "duplicate_minute"),
    [(3, 32), (14, 15)],
    ids=["quarter-to-hour", "hour-to-local-day"],
)
def test_overlapping_age_buckets_keep_first_surviving_original(settlement, days, duplicate_minute):
    """An earlier removal can change a later bucket's original at the three or fourteen day cutoff."""
    _runtime, _store, docs, _engine, plans = settlement
    original = plans.get_plan("original-plan")
    now = datetime(2026, 12, 2, 10, 37, tzinfo=UTC)
    cutoff = now - timedelta(days=days)
    anchor = cutoff.replace(hour=0, minute=0) if days == 14 else cutoff.replace(minute=0)
    publications = {
        "older-anchor": anchor,
        "older-duplicate": cutoff.replace(minute=duplicate_minute),
        "later-keeper": cutoff.replace(minute=40),
        "later-duplicate": cutoff.replace(minute=42),
        "active-current": now,
    }
    for identity, generated in publications.items():
        plans.state["plan"] = {
            **original,
            "plan_id": identity,
            "generated_at": generated.isoformat(),
        }
        plans.save()

    assert thin(docs, now, "Europe/Amsterdam") == 2
    for identity in ("older-anchor", "later-keeper", "active-current"):
        assert plans.get_plan(identity)["generated_at"] == publications[identity].isoformat()
    for identity in ("older-duplicate", "later-duplicate"):
        assert plans.get_plan(identity) is None
        assert plans.get_context(identity)["input_snapshot"] == original["input_snapshot"]
    assert plans.state["plan"]["plan_id"] == "active-current"
    assert thin(docs, now, "Europe/Amsterdam") == 0


def test_corrupt_context_aborts_thinning_transaction(settlement):
    """A corrupt later context rolls back retirement of every earlier eligible original."""
    _runtime, _store, docs, engine, plans = settlement
    original = plans.get_plan("original-plan")
    for index in range(3):
        plans.state["plan"] = {
            **deepcopy(original),
            "plan_id": f"corrupt-{index}",
            "generated_at": (START + timedelta(minutes=index)).isoformat(),
        }
        plans.save()
    plans.state["plan"] = {
        **original,
        "plan_id": "active-after-corruption-fixture",
        "generated_at": (START + timedelta(hours=1)).isoformat(),
    }
    plans.save()
    with engine.begin() as connection:
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id == plan_key("corrupt-2"))
            .values(payload=b"{}", encoding=0)
        )
    with pytest.raises(ValueError, match="Historical calculation context hash mismatch"):
        thin(docs, START + timedelta(days=2), "UTC")
    assert plans.get_plan("corrupt-1") is not None
    assert plans.get_plan("corrupt-2") is not None
    assert not docs.exists("retention.json")


def test_thinning_requires_matching_logical_activation_even_for_expired_contexts(settlement):
    """Accept an expired context only once its physical activation retains the same logical plan."""
    _runtime, _store, docs, engine, plans = settlement
    original = plans.get_plan("original-plan")
    start = START - timedelta(days=2)
    for index, identity in enumerate(("earliest", "wrong-link", "expired-context", "recent")):
        plans.state["plan"] = {
            **original,
            "plan_id": identity,
            "generated_at": (
                START if identity == "recent" else start + timedelta(seconds=index)
            ).isoformat(),
        }
        plans.save()
    physical_activation = (start + timedelta(seconds=40)).isoformat(timespec="microseconds")
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=physical_activation,
                plan_id=plan_key("wrong-link"),
            )
        )
        connection.execute(
            ACTIVATION_CONTEXTS.insert().values(
                activation_id=activation_key(physical_activation), plan_id=plan_key("earliest")
            )
        )
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id == plan_key("expired-context"))
            .values(payload=None, payload_hash=None)
        )

    assert thin(docs, START + timedelta(hours=1), "UTC") == 1
    assert plans.get_plan("earliest") is not None
    assert plans.get_plan("wrong-link") is not None
    assert plans.get_plan("expired-context") is None
    assert plans.get_context("expired-context") is None
    with engine.connect() as connection:
        assert connection.scalar(
            select(ACTIVATIONS.c.plan_id).where(ACTIVATIONS.c.activated_at == physical_activation)
        ) == connection.scalar(select(plan_key("wrong-link")))


def test_raw_evidence_never_expires_without_an_immutable_day(settlement):
    """Plan thinning alone cannot delete unsettled measurements or historical installation context."""
    _runtime, store, docs, engine, _plans = settlement
    thin(docs, START + timedelta(days=20), "UTC")
    assert len(store.frames()) == 2
    with engine.connect() as connection:
        assert connection.scalar(select(SETTLEMENT_FRAMES.c.start)) is not None
        assert connection.scalar(select(PLANS.c.plan_id)) is not None


def test_final_daily_totals_survive_expiring_temporary_quarters(settlement):
    """A sealed partial day's .60 measured cost remains exact after both raw frames have expired."""
    runtime, store, docs, _engine, _plans = settlement
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=4), START)
    )
    report["finalized_at"] = (END + timedelta(days=4)).isoformat()
    store.put_day(report, docs, "2026-10-23")
    thin(docs, END + timedelta(days=5), "UTC")
    assert store.frames() == []
    assert store.day(finalized=True) == report
    assert DailySavings(runtime).overview(
        START.replace(hour=0), START.replace(hour=0) + timedelta(days=1)
    )["cash"]["actual_cost"] == pytest.approx(0.6)


def test_regular_retention_leaves_existing_plain_json_untouched(settlement):
    """Regular retention leaves the stored bytes intact and the historical data readable."""
    _runtime, _store, docs, engine, _plans = settlement
    payload = '{"history":[' + ",".join('"synthetic-unchanged"' for _index in range(1500)) + "]}"
    with engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert().values(
                id=next_archive_id(connection, DOCUMENTS),
                namespace="savings",
                name="old-large.json",
                payload=payload.encode("utf-8"),
            )
        )
    thin(docs, END + timedelta(days=5), "UTC")
    with engine.connect() as connection:
        stored = connection.scalar(
            select(DOCUMENTS.c.payload).where(DOCUMENTS.c.name == "old-large.json")
        )
    assert stored == payload.encode("utf-8")
    assert docs.read("old-large.json")["history"] == ["synthetic-unchanged"] * 1500


def test_cached_final_day_end_cannot_authorize_expiring_later_unfinalized_frames(settlement):
    """A damaged lookup end must not delete next-day metering beyond the verified finalized report."""
    from open_energy_planner.storage.adapters.lifecycle.schema import SAVINGS_DAYS
    from tests.app.savings.support.scenarios import bindings, frame

    runtime, store, docs, engine, _plans = settlement
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=4), START)
    )
    report["finalized_at"] = (END + timedelta(days=4)).isoformat()
    store.put_day(report, docs, "2026-10-23")
    later = frame(start=START + timedelta(days=1))
    store.put_frames((later,), {"bindings": bindings(), "seeds": [], "location": None})
    with engine.begin() as connection:
        connection.execute(SAVINGS_DAYS.update().values(end="2026-10-25T00:00:00.000000+00:00"))
    thin(docs, END + timedelta(days=5), "UTC")
    assert [row["frame"] for row in store.frames()] == [later.record()]
    with pytest.raises(OSError, match="Daily savings archive failed integrity checks"):
        store.day(finalized=True)
