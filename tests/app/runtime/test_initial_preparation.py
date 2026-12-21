"""Exercise initial backlog projection, publication priority and durable notice resolution."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace

import pytest

from open_energy_planner.appliances.forecasting import ConsumerForecasts
from open_energy_planner.background_work import BackgroundWork, CheckpointStop
from open_energy_planner.runtime import initial_preparation
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository


@pytest.mark.parametrize("previous_plan", [False, True])
def test_initial_progress_stays_visible_after_first_plan_and_clears_after_restart(
    tmp_path, monkeypatch, previous_plan
):
    """Keep the initial notice with a valid plan and remember actual completion across app recreation."""
    monkeypatch.setattr(initial_preparation, "demand_usable", lambda *_arguments: True)
    progress = {"meters": (1, 2)}

    async def verify():
        """Use accepted domain progress with the real live notification owner and store."""
        work = BackgroundWork()
        live = SimpleNamespace(
            configuration=True,
            background_work=work,
            planner=SimpleNamespace(first_plan_published=False),
        )
        consumers = SimpleNamespace(initial_history_progress=lambda *_arguments: (0, 0))
        demand = SimpleNamespace(
            configuration=True,
            forecast=True,
            last_key="current",
            key=lambda _now: "current",
            consumers=consumers,
            initial_history_progress=lambda _now: progress["meters"],
        )
        solar = SimpleNamespace(
            configuration=SimpleNamespace(sources=()), initial_history_progress=lambda _now: (0, 0)
        )
        appliances = SimpleNamespace(initial_history_progress=lambda _excluded: (0, 0))
        with closing(SqlPlanRepository(tmp_path)) as repository:
            if previous_plan:
                monkeypatch.setattr(repository, "list_plans", lambda limit: [object()])
            lock = asyncio.Lock()
            lock.settings = SimpleNamespace(charging_meters=(), thermal_meters=())
            lifecycle = initial_preparation.InitialPreparation(
                repository, live, demand, solar, appliances, lock
            )
            await lifecycle.refresh()
            (notice,) = lifecycle.notices()
            assert notice.text.level == "info" and not notice.blocks
            assert "Household meter history: 1 of 2 complete." in notice.text.message
            assert "Original weather runs: determining workload." in notice.text.message
            assert (
                f"First published plan: {int(previous_plan)} of 1 complete." in notice.text.message
            )
            live.planner.first_plan_published = True
            await lifecycle.refresh()
            assert "First published plan: 1 of 1 complete." in lifecycle.notices()[0].text.message

            restarted = initial_preparation.InitialPreparation(
                repository, live, demand, solar, appliances, lock
            )
            await restarted.refresh()
            assert restarted.notices()
            progress["meters"] = 2, 2
            work.report("Historical temperatures", 1, 1)
            work.report("Original weather runs", 12, 12)
            work.report("Device model comparisons", 1, 1)
            await restarted.refresh()
            assert restarted.notices() == ()
            completed = initial_preparation.InitialPreparation(
                repository, live, demand, solar, appliances, lock
            )
            assert completed.complete and completed.notices() == ()

    asyncio.run(verify())


def test_running_optional_unit_yields_at_its_next_checkpoint():
    """Give required input and planning priority while preserving one resumable background unit."""
    work, shutdown = BackgroundWork(), Event()
    stop = CheckpointStop(shutdown, work.planning)
    with work.slot() as admitted:
        assert admitted and not stop.is_set()
        with work.slot() as concurrent:
            assert not concurrent
        work.planning.set()
        assert stop.is_set() and stop.interrupted
        with work.slot(required=True) as required:
            assert required
    with work.slot() as during_plan:
        assert not during_plan
    work.planning.clear()
    with work.slot() as resumed:
        assert resumed
        assert not CheckpointStop(shutdown, work.planning).is_set()


def test_device_history_discovery_does_not_report_empty_backlog():
    """The known installation does not yet know how many devices need historical imports."""
    consumers = SimpleNamespace(selected=(), catalogue_known=False)
    now = datetime.now(UTC)
    assert ConsumerForecasts.initial_history_progress(consumers, object(), now) == (0, None)
