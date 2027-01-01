"""History activity distinguishes examined coverage from actual usable paired measurements."""

import asyncio
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import get_ident

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Events, Outcome
from open_energy_planner.appliances.cycles import history
from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.storage.adapters.activities import ActivityStore
from tests.app.appliance.support import ENTITY, POWER, register_appliance_routes

OPERATIONS = {
    "fine_history": ("5minute", 300, True),
    "hourly_history": ("hour", 3600, True),
    "recent_fine": ("5minute", 300, False),
    "recent_hour": ("hour", 3600, False),
}
CASES = [
    (operation, quality)
    for operation in OPERATIONS
    for quality in ("empty", "baseline", "missing", "invalid", "gap", "reset", "usable")
] + [(operation, "outside_core") for operation in ("fine_history", "hourly_history")]


def _history_start(service, now, resolution, bounded):
    """Provide the initial sample start and the app-owned range for a bounded delivery."""
    if not bounded:
        return now - timedelta(days=1), {}
    first, old_end = now - timedelta(days=40), now - timedelta(days=20)
    for end in (old_end, now):
        history.scan(
            service,
            history.ScanUpdate(
                (ENTITY, POWER),
                "processing",
                (first.isoformat(), end.isoformat()),
                resolution=resolution,
            ),
            now,
        )
    pending = history.request(service.state["devices"][ENTITY], resolution=resolution)
    return instant(pending["start"]), pending


def _paired_rows(start, step):
    """Provide two valid consecutive readings at the chosen cadence."""
    return [
        {"at": (start - step).isoformat(), "power_w": 0, "kwh": 1},
        {"at": start.isoformat(), "power_w": 0, "kwh": 1},
    ]


def _rows_with_quality(start, step, quality):
    """Change one aspect of the independent readings for each evidence case."""
    rows = _paired_rows(start, step)
    match quality:
        case "empty":
            return []
        case "baseline":
            return rows[1:]
        case "missing":
            rows[1]["kwh"] = None
        case "invalid":
            rows[1]["power_w"] = 20001
        case "gap":
            rows[0]["at"] = (start - 2 * step).isoformat()
        case "reset":
            rows[0]["kwh"] = 2
        case "outside_core":
            for row in rows:
                row["at"] = (instant(row["at"]) - 2 * step).isoformat()
    return rows


async def _submit_history(client, endpoint, body, events):
    """Return the single terminal activity event from the live Events buffer."""
    cursor = events.cursor
    async with client.post("/v1/appliances/" + endpoint, json=body) as response:
        assert response.status == 200
    terminal = [
        row["value"]
        for row in events.changes(cursor)["events"]
        if row["topic"] == "activity" and row["value"]["state"] != "running"
    ]
    assert len(terminal) == 1
    return terminal[0]


def _assert_activity(terminal, usable):
    """Only newly admitted usable paired evidence can close a failed episode."""
    assert terminal["state"] == ("completed" if usable else "skipped")
    assert terminal["usable"] is usable
    assert terminal["recovered"] is usable


def _assert_scan_progress(service, resolution):
    """Keep the original full expected count for each seven-day batch."""
    progress = service.state["devices"][ENTITY][
        "fine_import" if resolution == "5minute" else "history_import"
    ]
    assert progress["expected_intervals"] == 7 * 24 * (12 if resolution == "5minute" else 1)


def _assert_sampled_detail(terminal, replay, usable):
    """Distinguish a replay receipt from a newly completed but unusable scan."""
    if replay:
        assert terminal["detail"] == "This appliance history batch was already processed."
    elif not usable:
        assert "no usable paired measurements" in terminal["detail"]


def _history_request(service, now, operation, quality):
    """Prepare a bounded or recent request with the original quality fixture."""
    resolution, cadence_seconds, bounded = OPERATIONS[operation]
    step = timedelta(seconds=cadence_seconds)
    start, pending = _history_start(service, now, resolution, bounded)
    body = {
        "entity_id": ENTITY,
        "power_entity": POWER,
        "rows": _rows_with_quality(start, step, quality),
        "synthetic": False,
        **pending,
    }
    if not bounded:
        body["resolution"] = resolution
    return body, (operation if bounded else "history"), start


@pytest.mark.parametrize("operation,quality", CASES)
def test_history_activity_recovers_only_for_real_usable_intervals(service, operation, quality):
    """Fresh empty/faulty reads and batch replays cannot clear a failure episode. Real paired deltas can."""

    async def scenario():
        """Exercise actual HTTP admission, durable progress, domain evidence and ActivityStore events."""
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        resolution, cadence_seconds, bounded = OPERATIONS[operation]
        body, endpoint, start = _history_request(service, now, operation, quality)

        events = Events(ActivityStore(service.documents.engine))
        app = web.Application()
        app[EVENTS] = events
        register_appliance_routes(app, service)
        failure = await events.start("appliances", "history", "Earlier failed read")
        await events.finish(failure, Outcome.FAILED, "Synthetic history fault.")

        try:
            async with TestClient(TestServer(app)) as client:
                for replay in range(2 if bounded else 1):
                    terminal = await _submit_history(client, endpoint, body, events)
                    usable = quality == "usable" and not replay
                    _assert_activity(terminal, usable)
                    assert (("appliances", "history") in events.failed) is (quality != "usable")
                    if bounded:
                        _assert_scan_progress(service, resolution)
                        _assert_sampled_detail(terminal, replay, usable)

                if quality != "usable":
                    recovery = dict(body)
                    if bounded:
                        recovery.update(
                            history.request(service.state["devices"][ENTITY], resolution=resolution)
                        )
                        start = instant(recovery["start"])
                    recovery["rows"] = _paired_rows(start, timedelta(seconds=cadence_seconds))
                    terminal = await _submit_history(client, endpoint, recovery, events)
                    _assert_activity(terminal, True)
                    assert ("appliances", "history") not in events.failed
        finally:
            await events.close()

    asyncio.run(scenario())


def test_learning_round_request_uses_startup_import(service, monkeypatch):
    """An authenticated report must never trigger the feature import on the app loop."""

    async def scenario():
        events = Events(ActivityStore(service.documents.engine))
        app = web.Application()
        app[EVENTS] = events
        register_appliance_routes(app, service)
        main_thread = get_ident()

        handler_module = "open_energy_planner.appliances.cycles.learning_round"

        class CheckImportThread:
            """Observe a cold lookup without interfering with normal module resolution."""

            def find_spec(self, fullname, path=None, target=None):
                """The first report must not load this module on the app loop."""
                if fullname == handler_module:
                    assert get_ident() != main_thread, "Cold learning import on the app loop"

        try:
            async with TestClient(TestServer(app)) as client:
                report = {"id": "3" * 32, "results": {ENTITY: "completed"}}
                with monkeypatch.context() as patched:
                    patched.delitem(sys.modules, handler_module, raising=False)
                    patched.setattr(sys, "meta_path", [CheckImportThread(), *sys.meta_path])
                    result = await _submit_history(client, "learning_round", report, events)
                assert result["state"] == "completed"
        finally:
            await events.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("operation", "resolution", "progress_field", "advanced_edge"),
    [
        ("fine_history", "5minute", "fine_import", "start"),
        ("hourly_history", "hour", "history_import", "end"),
    ],
)
def test_history_activity_skips_replayed_checkpoint_without_batch_metadata(
    service, operation, resolution, progress_field, advanced_edge
):
    """A retained scan checkpoint can recognize a replay without per-batch evidence metadata."""

    async def scenario():
        """Open a scan through HTTP and replay a migrated checkpoint without batch metadata."""
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        events = Events(ActivityStore(service.documents.engine))
        app = web.Application()
        app[EVENTS] = events
        register_appliance_routes(app, service)
        try:
            async with TestClient(TestServer(app)) as client:
                async with client.post(
                    "/v1/appliances/history_scan",
                    json={
                        "entity_id": ENTITY,
                        "power_entity": POWER,
                        "phase": "processing",
                        "start": (now - timedelta(days=14)).isoformat(),
                        "end": now.isoformat(),
                        "resolution": resolution,
                    },
                ) as response:
                    assert response.status == 200
                pending = history.request(service.state["devices"][ENTITY], resolution=resolution)
                saved = deepcopy(service.state)
                progress = saved["devices"][ENTITY][progress_field]
                progress["cursor"] = pending[advanced_edge]
                assert "last_batch" not in progress
                service.commit(saved)

                terminal = await _submit_history(
                    client,
                    operation,
                    {
                        "entity_id": ENTITY,
                        "power_entity": POWER,
                        "rows": [],
                        "synthetic": False,
                        **pending,
                    },
                    events,
                )
            _assert_activity(terminal, False)
            _assert_sampled_detail(terminal, replay=True, usable=False)
            assert service.state["devices"][ENTITY][progress_field] == progress
        finally:
            await events.close()

    asyncio.run(scenario())


def test_daily_round_groups_imports_and_failure_into_one_activity(service):
    """Suppress individual uploads and publish the failed source once through Activity."""

    async def scenario():
        events = Events(ActivityStore(service.documents.engine))
        app = web.Application()
        app[EVENTS] = events
        register_appliance_routes(app, service)
        async with TestClient(TestServer(app)) as client:
            now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            cursor = events.cursor
            for resolution in ("hour", "5minute"):
                payload = {
                    "entity_id": ENTITY,
                    "power_entity": POWER,
                    "rows": [],
                    "synthetic": True,
                    "resolution": resolution,
                    "daily_until": now.isoformat(),
                }
                async with client.post("/v1/appliances/history", json=payload) as response:
                    assert response.status == 200
                    assert (await response.json())["result"] is False
            assert not [
                event for event in events.changes(cursor)["events"] if event["topic"] == "activity"
            ]
            report = {
                "id": "0" * 32,
                "results": {"sensor.removed_energy": "completed", ENTITY: "failed"},
            }
            result = await _submit_history(client, "learning_round", report, events)
            assert result["title"] == "Learn appliance profiles"
            assert result["state"] == "failed"
            assert result["detail"] == "Washer: Failed"
            assert result["context"]["appliance_results"] == [
                {"label": "Washer", "outcome": "failed"}
            ]
            cursor = events.cursor
            async with client.post("/v1/appliances/learning_round", json=report) as response:
                assert response.status == 200
            assert events.cursor == cursor
            empty_round = {"id": "1" * 32, "results": {ENTITY: "skipped"}}
            skipped = await _submit_history(client, "learning_round", empty_round, events)
            assert skipped["state"] == "skipped"
            assert ("appliances", "history") in events.failed
            async with client.post(
                "/v1/appliances/learning_round", json={**empty_round, "id": "z" * 32}
            ) as response:
                assert response.status == 400
        await events.close()

    asyncio.run(scenario())
