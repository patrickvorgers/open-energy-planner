"""Historical calculations remain independent of intentionally removed complete plans on every backend."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from open_energy_planner.savings.daily import DailyCalculation, DailySavings
from open_energy_planner.savings.runtime import SavingsRuntime
from open_energy_planner.savings.storage.adapters.sqlalchemy import SettlementStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    ACTIVATIONS,
    PLAN_CONTEXTS,
    PLAN_IDENTITIES,
    PLANS,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.savings.support.scenarios import END, START, contract
from tests.database.support.plan_identity import plan_key


def test_settlement_replay_survives_removal_of_complete_original_plan(settlement):
    """Measured cash remains .80 on both sides after the complete original plan is removed."""
    runtime, store, _documents, engine, plans = settlement
    DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )
    expected_context = plans.get_context("original-plan")
    plans.state["plan"] = None
    plans.save()
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.update()
            .where(ACTIVATIONS.c.plan_id == plan_key("original-plan"))
            .values(plan_id=None)
        )
        connection.execute(PLANS.delete().where(PLANS.c.plan_id == plan_key("original-plan")))
    reopened = SqlPlanRepository(".", engine=engine)
    assert reopened.get_plan("original-plan") is None
    assert reopened.get_context("original-plan") == expected_context
    assert store.context_plan(START) == "original-plan"
    restored = SavingsRuntime(SettlementStore(engine), SqlDocuments(engine, "savings"), reopened)
    result = DailySavings(restored).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(buy="0.4"), END + timedelta(days=1), START)
    )
    assert result["cash"]["actual_cost"] == pytest.approx(0.8)
    assert result["cash"]["without_battery_cost"] == pytest.approx(0.8)
    assert result["cash"]["savings"] == 0
    assert result["cash"]["coverage_seconds"] == 1800


def test_context_corruption_cannot_silently_change_historical_physics(settlement):
    """A stored projection is independently hash checked before use, even when its complete plan remains valid."""
    _runtime, _store, _documents, engine, plans = settlement
    with engine.begin() as connection:
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id == plan_key("original-plan"))
            .values(payload=b'{"plan_id":"original-plan","input_snapshot":{}}', encoding=0)
        )
    with pytest.raises(ValueError, match="Historical calculation context hash mismatch"):
        plans.get_context("original-plan")
    assert plans.get_plan("original-plan") is not None


def test_missing_context_read_verifies_archive_identity_without_writing(settlement):
    """An original with a mismatched pointer remains untouched and cannot provide a context."""
    _runtime, _store, documents, engine, plans = settlement
    original = plans.get_plan("original-plan")
    wrong_identity = "wrong-original-binding"
    plans.state["plan"] = {**original, "plan_id": wrong_identity}
    plans.save()
    plans.state["plan"] = None
    plans.save()
    with engine.begin() as connection:
        reference = connection.scalar(
            select(PLANS.c.record_ref).where(PLANS.c.plan_id == plan_key("original-plan"))
        )
        connection.execute(ACTIVATION_CONTEXTS.delete())
        connection.execute(PLAN_CONTEXTS.delete())
        connection.execute(
            PLANS.update()
            .where(PLANS.c.plan_id == plan_key(wrong_identity))
            .values(record_ref=reference)
        )
    with pytest.raises(ValueError, match="Archived plan identity mismatch"):
        plans.get_context(wrong_identity)
    assert thin(documents, END + timedelta(days=3), "UTC") == 0
    with engine.connect() as connection:
        assert connection.scalars(select(PLAN_CONTEXTS.c.plan_id)).all() == []
        assert connection.scalars(select(ACTIVATION_CONTEXTS.c.plan_id)).all() == []
        assert set(
            connection.scalars(
                select(PLAN_IDENTITIES.c.plan_id).select_from(PLANS.join(PLAN_IDENTITIES))
            )
        ) == {
            "original-plan",
            wrong_identity,
        }


def test_expired_context_is_not_reconstructed_from_an_old_day_plan(settlement):
    """An explicitly expired detailed context stays unavailable rather than reviving it from retained forecasts."""
    _runtime, _store, _documents, engine, plans = settlement
    with engine.begin() as connection:
        connection.execute(PLAN_CONTEXTS.update().values(payload=None))
        assert connection.scalar(select(PLAN_CONTEXTS.c.payload)) is None
    assert plans.get_context("original-plan") is None
    assert plans.get_plan("original-plan") is not None


def test_original_activation_keeps_its_boundary_context(settlement):
    """An original activation FK protects the boundary installation when its logical link is absent."""
    from open_energy_planner.savings.storage.adapters.sqlalchemy import stamp
    from open_energy_planner.storage.adapters.lifecycle.retention import expire_evidence

    _runtime, store, _documents, engine, plans = settlement
    expected = plans.get_context("original-plan")
    plans.state["plan"] = None
    plans.save()
    with engine.begin() as connection:
        connection.execute(ACTIVATION_CONTEXTS.delete())
        connection.execute(
            ACTIVATIONS.delete().where(
                ACTIVATIONS.c.plan_id.is_not(None), ACTIVATIONS.c.activated_at != stamp(START)
            )
        )
        expire_evidence(connection, (START.replace(hour=0) + timedelta(days=1)).isoformat())
    assert store.context_plan(START + timedelta(days=1)) == "original-plan"
    assert plans.get_context("original-plan") == expected
