"""Keep Activity browser evidence on its installation day across UTC and DST boundaries."""

import asyncio
from datetime import datetime
from threading import Event
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.activities.api import register
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.frontend.browser import activity_fixture


@pytest.mark.parametrize(
    ("instant", "day", "start", "end"),
    [
        (
            "2026-11-05T22:30:00+00:00",
            "2026-11-05",
            "2026-11-04T23:00:00+00:00",
            "2026-11-05T23:00:00+00:00",
        ),
        (
            "2026-11-05T23:30:00+00:00",
            "2026-11-06",
            "2026-11-05T23:00:00+00:00",
            "2026-11-06T23:00:00+00:00",
        ),
        (
            "2026-11-06T00:30:00+00:00",
            "2026-11-06",
            "2026-11-05T23:00:00+00:00",
            "2026-11-06T23:00:00+00:00",
        ),
        (
            "2026-06-30T22:30:00+00:00",
            "2026-07-01",
            "2026-06-30T22:00:00+00:00",
            "2026-07-01T22:00:00+00:00",
        ),
        (
            "2026-03-28T23:30:00+00:00",
            "2026-03-29",
            "2026-03-28T23:00:00+00:00",
            "2026-03-29T22:00:00+00:00",
        ),
        (
            "2026-10-24T22:30:00+00:00",
            "2026-10-25",
            "2026-10-24T22:00:00+00:00",
            "2026-10-25T23:00:00+00:00",
        ),
    ],
)
def test_activity_fixture_history_matches_installation_day(
    tmp_path, monkeypatch, instant, day, start, end
):
    """All 107 records remain pageable on HA's current day, including 23-hour and 25-hour days."""
    now = datetime.fromisoformat(instant)

    class Clock(datetime):
        """Control only the fixture's captured instant, leaving real event storage and API date rules intact."""

        @classmethod
        def now(cls, tz=None):
            """Return the independent boundary instant without depending on the host timezone."""
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(activity_fixture, "datetime", Clock)

    async def scenario():
        """Publish the real synthetic records and read both pages through the actual activity route."""
        repository = SqlPlanRepository(tmp_path)
        app = web.Application()
        events = register(
            app,
            repository.engine,
            SimpleNamespace(document=lambda: {"notifications": []}),
            lambda: "Europe/Amsterdam",
        )
        events.clock = lambda: now
        try:
            async with TestClient(TestServer(app)) as client:
                await activity_fixture.seed(app)
                response = await client.get("/v1/activities", params={"day": day})
                assert response.status == 200
                first = await response.json()
                assert first["day"] == day and first["timezone"] == "Europe/Amsterdam"
                assert len(first["activities"]) == 100
                second = await (
                    await client.get("/v1/activities", params={"day": day, "before": first["next"]})
                ).json()
                assert len(second["activities"]) == 7 and second["next"] is None
                rows = first["activities"] + second["activities"]
                assert len({row["id"] for row in rows}) == 107
                assert all(start <= row["started_at"] < end for row in rows)
                assert events.clock() == now
        finally:
            repository.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "instant",
    [
        "2026-11-06T22:58:20+00:00",
        "2026-11-06T23:08:20+00:00",
        "2026-11-07T00:08:20+00:00",
        "2026-11-07T13:08:20+00:00",
        "2026-03-28T23:30:00+00:00",
        "2026-10-24T22:30:00+00:00",
    ],
)
def test_activity_fixture_new_work_precedes_seeds(tmp_path, monkeypatch, instant):
    """Night, day and DST host clocks cannot hide new fixture work behind future seed rows."""
    now = datetime.fromisoformat(instant)

    class Clock(datetime):
        """Expose a controlled host wall clock to the fixture."""

        @classmethod
        def now(cls, tz=None):
            """Keep wall time independent of the fixture's chosen scenario instant."""
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(activity_fixture, "datetime", Clock)

    async def scenario():
        """Read real persisted context and plan-link events from the first page after seeding."""
        repository = SqlPlanRepository(tmp_path)
        app = web.Application()
        events = register(
            app,
            repository.engine,
            SimpleNamespace(document=lambda: {"notifications": []}),
            lambda: "Europe/Amsterdam",
        )
        events.clock = lambda: now
        activity_fixture.register(app)
        try:
            async with TestClient(TestServer(app)) as client:
                await activity_fixture.seed(app)
                assert (await client.post("/_test/activity-contexts")).status == 200
                assert (
                    await client.post("/_test/activity-plan", json={"plan_id": "fixture-plan"})
                ).status == 200
                document = await (
                    await client.get("/v1/activities", params={"day": "2026-11-06", "limit": 25})
                ).json()
                rows = document["activities"]
                assert len(rows) == 25 and document["next"] is not None
                assert all(row["started_at"] >= "2026-11-06T12:00:00+00:00" for row in rows[:10])
                assert all(row["started_at"] < "2026-11-06T12:00:00+00:00" for row in rows[10:])
                assert sum(row["title"] == "Recalculate plan value" for row in rows) == 3
                assert any(row["context"].get("plan_id") == "fixture-plan" for row in rows)
        finally:
            repository.close()

    asyncio.run(scenario())


def test_browser_fixture_waits_for_the_first_real_history_write(tmp_path, monkeypatch):
    """The test server cannot expose an incomplete Activity page while its archive writer is blocked."""

    async def scenario():
        """Release one native SQLite write explicitly and keep the original event loop responsive."""
        repo = SqlPlanRepository(tmp_path)
        app = web.Application()
        events = register(
            app,
            repo.engine,
            SimpleNamespace(document=lambda: {"notifications": []}),
            lambda: "Europe/Amsterdam",
        )
        activity_fixture.register(app)
        entered, release = Event(), Event()
        write = events.store.write

        def blocked_write(row, now):
            """Delay real persistence until the test has observed the fixture startup state."""
            entered.set()
            if not release.wait(5):
                raise TimeoutError("The synthetic Activity history writer was not released")
            write(row, now)

        monkeypatch.setattr(events.store, "write", blocked_write)
        try:
            async with TestClient(TestServer(app)) as client:
                seeded = asyncio.create_task(activity_fixture.seed(app))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    assert not seeded.done()
                finally:
                    release.set()
                    await seeded
                response = await client.get("/v1/activities", params={"limit": 25})
                assert response.status == 200
                page = await response.json()
                assert len(page["activities"]) == 25 and page["next"] is not None
        finally:
            repo.close()

    asyncio.run(scenario())
