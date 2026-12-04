"""Verify original plan identity across database movement, conversion, then retirement."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.evidence import activation_history
from open_energy_planner.storage.adapters.lifecycle.migration import migrate_archive
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from script.app import convert_grid_control_mode
from script.app.convert_grid_control_mode import convert_archive
from tests.database.migrations.test_archive_migration import route
from tests.ha_contract.support.commands import command_plan

__all__ = ["route"]


def _activations(engine):
    """Read the chronological identity view across live and detached history links."""
    history = activation_history()
    with engine.connect() as connection:
        return connection.execute(
            select(history.c.activated_at, history.c.plan_id).order_by(history.c.activated_at)
        ).all()


def test_migrated_archive_converts_and_retires_without_changing_activation_identity(
    route, monkeypatch
):
    """Every migration route retains the source and originally published active and historical IDs."""
    (source, target), root = route
    start = datetime(2026, 11, 24, tzinfo=UTC)
    source_plans = SqlPlanRepository(root / "source", engine=source)
    legacy = {}
    expected = {}
    for minute, identity in enumerate(("original-keeper", "historical", "active")):
        document = command_plan(start + timedelta(minutes=minute), powers=(0, None))
        document.update(
            plan_id=identity,
            input_snapshot={"problem": {"intervals": [{"duration_h": 0.25, "price": -0.123}]}},
        )
        expected[identity] = deepcopy(document)
        document["schema"] = 2
        for step in document["steps"]:
            step["grid_active"] = step.pop("grid_control_mode") == "zero_grid"
        legacy[identity] = document
        source_plans.state["plan"] = document
        source_plans.save()
    source_plans.preserve_history()
    expected_activations = _activations(source)
    expected_history = source_plans.get_context("historical")

    migrate_archive(source, target, overwrite_target=True)
    source.dispose()
    monkeypatch.setattr(convert_grid_control_mode, "BATCH_SIZE", 2)
    assert convert_archive(target, apply=True) == (3, 3)
    restored = SqlPlanRepository(root / "target", engine=target)
    assert restored.state["instance_id"] == source_plans.state["instance_id"]
    assert restored.state["plan"] == expected["active"]

    assert thin(restored, SqlDocuments(target, "savings"), start + timedelta(days=2), "UTC") == 1
    assert restored.get_plan("active") == expected["active"]
    assert restored.get_plan("original-keeper") == expected["original-keeper"]
    assert restored.get_plan("historical") is None
    assert restored.get_context("historical") == {
        **expected_history,
        "steps": expected["historical"]["steps"],
    }
    assert _activations(target) == expected_activations
    assert _activations(source) == expected_activations
    assert {identity: source_plans.get_plan(identity) for identity in legacy} == legacy
