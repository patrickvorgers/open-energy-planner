"""Exercise initial backlog projection, publication priority and durable notice resolution."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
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
            configuration=previous_plan,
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
            live.configuration = True
            await lifecycle.refresh()
            (notice,) = lifecycle.notices()
            assert notice.text.level == "info" and not notice.blocks
            assert "Household meter history: 1 of 2 complete." in notice.text.message
            if previous_plan:
                assert (
                    "Solar model weather data: checking stored weather data." in notice.text.message
                )
                assert notice.text.title == "Checking history and forecasts"
                assert "First usable forecasts" not in notice.text.message
                assert "First published plan" not in notice.text.message
            else:
                assert "Solar model weather data: determining workload." in notice.text.message
                assert notice.text.title == "Preparing your installation"
                assert "First usable forecasts: 1 of 1 complete." in notice.text.message
                assert "First published plan: 0 of 1 complete." in notice.text.message
            live.planner.first_plan_published = True
            monkeypatch.setattr(initial_preparation, "demand_usable", lambda *_arguments: False)
            await lifecycle.refresh()
            notice = lifecycle.notices()[0]
            assert "First usable forecasts" not in notice.text.message
            if not previous_plan:
                assert "First published plan: 1 of 1 complete." in notice.text.message

            restarted = initial_preparation.InitialPreparation(
                repository, live, demand, solar, appliances, lock
            )
            await restarted.refresh()
            assert restarted.notices()[0].text.title == "Checking history and forecasts"
            assert "First usable forecasts" not in restarted.notices()[0].text.message
            progress["meters"] = 2, 2
            work.report("Historical temperatures", 1, 1)
            work.report("Original weather runs", 12, 12)
            work.report("Original weather downloads", 0, 0)
            work.report("Original weather retries", 0, 0)
            work.report("Device model comparisons", 1, 1)
            await restarted.refresh()
            assert restarted.notices() == ()
            completed = initial_preparation.InitialPreparation(
                repository, live, demand, solar, appliances, lock
            )
            assert completed.complete and completed.notices() == ()
            await completed.refresh()
            assert completed.finished and completed.notices() == ()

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


def test_reopened_archive_without_marker_is_checking_even_without_plan(tmp_path):
    """The presence of an existing active archive and configuration is sufficient after an upgrade."""
    with closing(SqlPlanRepository(tmp_path)) as fresh:
        assert fresh.created_on_open

    async def verify():
        """Restore the real archived state before running one-time history discovery."""
        work = BackgroundWork()
        live = SimpleNamespace(
            configuration=True,
            background_work=work,
            planner=SimpleNamespace(first_plan_published=False),
        )
        consumers = SimpleNamespace(initial_history_progress=lambda *_arguments: (0, 0))
        progress = [0, 1]
        demand = SimpleNamespace(
            configuration=True,
            consumers=consumers,
            initial_history_progress=lambda _now: tuple(progress),
        )
        solar = SimpleNamespace(
            configuration=SimpleNamespace(sources=()), initial_history_progress=lambda _now: (0, 0)
        )
        appliances = SimpleNamespace(initial_history_progress=lambda _excluded: (0, 0))
        lock = asyncio.Lock()
        lock.settings = SimpleNamespace(charging_meters=(), thermal_meters=())
        with closing(SqlPlanRepository(tmp_path)) as existing:
            assert not existing.created_on_open
            assert not existing.list_plans(limit=1)
            owner = initial_preparation.InitialPreparation(
                existing, live, demand, solar, appliances, lock
            )
            await owner.refresh()
            assert owner.notices()[0].text.title == "Checking history and forecasts"
            assert "First usable forecasts" not in owner.notices()[0].text.message
            assert "Household meter history: 0 of 1 complete." in owner.notices()[0].text.message
            for label in (
                "Historical temperatures",
                "Original weather runs",
                "Original weather downloads",
                "Original weather retries",
                "Device model comparisons",
            ):
                work.report(label, 0, 0)
            progress[0] = 1
            await owner.refresh()
            assert owner.complete and owner.finished and not owner.notices()

        with closing(SqlPlanRepository(tmp_path)) as subsequent:
            checking = initial_preparation.InitialPreparation(
                subsequent, live, demand, solar, appliances, lock
            )
            assert checking.complete
            progress[0] = 0
            await checking.refresh()
            assert checking.complete and not checking.finished and checking.notices()
            progress[0] = 1
            await checking.refresh()
            assert checking.finished and not checking.notices()
            assert checking.documents.read(initial_preparation._INITIAL_DOCUMENT) == {
                "complete": True
            }

    asyncio.run(verify())


def test_first_forecast_progress_uses_planning_admission_not_refresh_keys():
    """Usable retained predictions count despite a new evidence key; expired inputs remain unavailable."""
    now = datetime.now(UTC)
    demand = SimpleNamespace(
        configuration=SimpleNamespace(version="demand"),
        forecast=SimpleNamespace(
            configuration_version="demand", freshness_at=now, weather_valid_until=None
        ),
        last_key="old",
        key=lambda _now: "new",
    )
    site = object()
    solar = SimpleNamespace(
        configuration=SimpleNamespace(version="solar", sources=("pv",)),
        forecast=SimpleNamespace(
            configuration_version="solar",
            location=site,
            issued_at=now,
            freshness_at=now,
            valid_until=None,
        ),
        location=site,
        last_key="old",
        key=lambda _now: "new",
    )
    assert initial_preparation._forecast_progress(
        demand, solar, now
    ) == initial_preparation.WorkProgress(2, 2)
    assert initial_preparation._forecast_progress(
        demand, solar, now + timedelta(minutes=15)
    ) == initial_preparation.WorkProgress(2, 2)
    demand.forecast.weather_valid_until = now + timedelta(minutes=16)
    solar.forecast.valid_until = now + timedelta(minutes=16)
    assert initial_preparation._forecast_progress(
        demand, solar, now + timedelta(minutes=16)
    ) == initial_preparation.WorkProgress(0, 2)
    demand.forecast.weather_valid_until = None
    demand.forecast.configuration_version = "replaced"
    solar.forecast.valid_until = None
    assert initial_preparation._forecast_progress(
        demand, solar, now + timedelta(minutes=17)
    ) == initial_preparation.WorkProgress(1, 2)
    demand.forecast.configuration_version = "demand"
    solar.configuration.sources = ()
    assert initial_preparation._forecast_progress(
        demand, solar, now + timedelta(minutes=17)
    ) == initial_preparation.WorkProgress(1, 1)
