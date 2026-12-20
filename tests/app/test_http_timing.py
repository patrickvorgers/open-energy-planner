"""HTTP duration diagnostics expose execution spans without identities or request secrets."""

import asyncio
import re
from datetime import UTC, datetime

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.build_info import BUILD_INFO
from open_energy_planner.runtime.diagnostics import http
from open_energy_planner.savings.runtime import SavingsRuntime


class FixedSettlementClock(datetime):
    """Keep HTTP cache proofs away from a real rolling Recorder cutoff."""

    @classmethod
    def now(cls, tz=None):
        """Return the same instant throughout settlement worker timing scenarios."""
        return datetime(2026, 12, 19, 12, 27, tzinfo=UTC).astimezone(tz)


def test_timing_reports_work_and_error_duration_without_request_values():
    """A deliberate delay appears in fixed numeric metrics. Error responses never echo request data."""

    async def check():
        """Exercise prepared response headers for an ordinary response and a raised HTTP failure."""
        app = web.Application()
        http.register(app)

        async def handler(request):
            """Model a small awaited archive operation and an independently selected failure."""
            with http.phase(request, "archive"):
                await asyncio.sleep(0.010)
            if request.path == "/failed":
                raise web.HTTPServiceUnavailable(text="Unavailable")
            return web.json_response({"ready": True})

        app.router.add_get("/{path}", handler)
        async with TestClient(TestServer(app)) as client:
            for path, status in (("/ready", 200), ("/failed", 503)):
                response = await client.get(
                    path + "?source=PRIVATE-QUERY-SENTINEL",
                    headers={"Authorization": "Bearer PRIVATE-TOKEN-SENTINEL"},
                )
                assert response.status == status
                header = response.headers["Server-Timing"]
                assert re.fullmatch(r"app;dur=\d+\.\d{3}, archive;dur=\d+\.\d{3}", header)
                durations = [float(metric.split("=")[1]) for metric in header.split(", ")]
                assert durations[0] >= durations[1] >= 5
                assert "PRIVATE" not in header

    asyncio.run(check())


def test_timed_lock_releases_after_direct_call_and_failed_timing(monkeypatch):
    """Direct handler calls need no HTTP mapping, and failed timing must leave the lock usable."""

    async def check():
        """Check direct invocation and inject a timing failure after acquisition."""
        request = object()
        lock = asyncio.Lock()
        with http.phase(request, "archive"):
            async with http.timed_lock(request, "archive_wait", lock):
                assert lock.locked()

        def fail_recording(*_arguments):
            """Raise at the point where acquisition latency would be recorded."""
            assert lock.locked()
            raise RuntimeError("timing failed")

        monkeypatch.setattr(http, "_record_phase", fail_recording)
        with pytest.raises(RuntimeError, match="timing failed"):
            async with http.timed_lock(request, "archive_wait", lock):
                pytest.fail("A failed timing hook entered the caller's lock body")
        assert not lock.locked()
        async with lock:
            assert lock.locked()

    asyncio.run(check())


def test_ha_command_snapshot_attributes_waiting_settlement_to_its_own_phase(tmp_path, monkeypatch):
    """Return a real authenticated snapshot with numeric phase durations and no request values."""

    async def check():
        """Hold the settlement reader and release it from the event loop during the request."""
        from threading import Event

        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), Event()

        def settlement_request(*_arguments):
            """Represent an archive wait inside the request's settlement worker."""
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)

        monkeypatch.setattr(SavingsRuntime, "request", settlement_request)
        token = "PRIVATE-TEST-SNAPSHOT-TOKEN-1234567890"
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            request = asyncio.create_task(
                client.get(
                    "/v1/snapshot?source=PRIVATE-QUERY-SENTINEL",
                    headers={
                        "Authorization": "Bearer " + token,
                        "X-OEP-Release": BUILD_INFO["version"],
                        "X-OEP-Build": BUILD_INFO["build"] or "",
                    },
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.sleep(0.030)
            finally:
                release.set()
            response = await request
            assert response.status == 200
            body = await response.json()
            assert body["source"] == "home_assistant"
            assert body["settlement_request"] is None
            header = response.headers["Server-Timing"]
            assert "PRIVATE" not in header
            timings = {
                metric: float(duration)
                for metric, duration in (part.split(";dur=") for part in header.split(", "))
            }
            assert {
                "app",
                "snapshot_capture_wait",
                "snapshot_settlement",
                "snapshot_state_wait",
                "snapshot_appliance_tick",
                "snapshot_live_refresh",
                "snapshot_bonus_history",
                "snapshot_forecast_history",
                "snapshot_demand",
                "snapshot_projection_capture",
                "snapshot_document",
                "snapshot_json",
            } <= timings.keys()
            assert timings["app"] >= timings["snapshot_settlement"] >= 20
            assert all(value >= 0 for value in timings.values())

    asyncio.run(check())


def test_ha_requests_do_not_wait_for_settlement_archive(tmp_path, monkeypatch):
    """Repeated service polls return immediately and only start one settlement reader."""

    async def check():
        """Hold the real endpoint's worker, then check publication of the captured request."""
        from threading import Event

        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), Event()
        capture = {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:15:00+00:00"}
        from open_energy_planner.savings import api as savings_api

        reads = []
        ready = asyncio.Event()
        current_ticks = [0.0]

        def settlement_clock():
            """Expose the completed-cache timestamp without sleeping through a HA poll."""
            ready.set()
            return current_ticks[0]

        monkeypatch.setattr(savings_api, "monotonic", settlement_clock)
        monkeypatch.setattr(savings_api, "datetime", FixedSettlementClock)
        next_capture = {"start": capture["end"], "end": "2026-01-01T00:30:00+00:00"}
        committed = Event()

        def settlement_request(*_arguments):
            """Block storage before publishing the latest requested capture."""
            reads.append(True)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return next_capture if committed.is_set() else capture

        def receive(_runtime, expected, body, _now, _site):
            """Model validation failure and an accepted receipt advancing the interval."""
            assert expected == capture
            if body.get("reject"):
                raise ValueError("Invalid settlement frame")
            committed.set()

        monkeypatch.setattr(SavingsRuntime, "request", settlement_request)
        monkeypatch.setattr(SavingsRuntime, "receive", receive)
        token = "synthetic-ha-service-capture-test-token"
        headers = {
            "Authorization": "Bearer " + token,
            "X-OEP-Release": BUILD_INFO["version"],
            "X-OEP-Build": BUILD_INFO["build"] or "",
        }
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:

            async def poll():
                """Read the exact HA service route with a short deadline."""
                response = await asyncio.wait_for(client.get("/v1/ha/requests", headers=headers), 2)
                assert response.status == 200
                assert "snapshot_settlement" not in response.headers["Server-Timing"]
                return (await response.json())["settlement_request"]

            try:
                assert await poll() is None
                await asyncio.wait_for(entered.wait(), 2)
                assert await poll() is None
                assert reads == [True]
            finally:
                release.set()
            await asyncio.wait_for(ready.wait(), 2)
            current_ticks[0] = 45.0
            async with asyncio.timeout(2):
                while (request := await poll()) is None:
                    await asyncio.sleep(0.01)
            assert request == capture
            current_ticks[0] = 60.0
            assert await poll() == capture
            assert reads == [True]

            rejected = await client.post("/v1/settlement", headers=headers, json={"reject": True})
            assert rejected.status == 400
            assert await poll() == capture
            assert reads == [True, True]

            receipt = await client.post("/v1/settlement", headers=headers, json={})
            assert receipt.status == 200 and (await receipt.json())["accepted"]
            assert await poll() is None
            async with asyncio.timeout(2):
                while await poll() is None:
                    await asyncio.sleep(0.01)
            assert await poll() == next_capture
            assert reads == [True, True, True, True]

    asyncio.run(check())


@pytest.mark.parametrize("valid_empty", [False, True])
def test_ha_poll_distinguishes_settlement_idle_from_an_unconfirmed_read(
    tmp_path, monkeypatch, valid_empty
):
    """Only a successful empty archive read confirms there is no settlement work."""
    from open_energy_planner.savings import api as savings_api

    async def scenario():
        """Exercise the real HA service route before and after the cache receives its result."""
        published = asyncio.Event()

        def request(*_arguments):
            """Model an unavailable archive or an authoritative empty result."""
            if not valid_empty:
                raise RuntimeError("unavailable test archive")

        def cache_timestamp():
            """Signal the moment the sole result is published to the async app."""
            published.set()
            return 0.0

        monkeypatch.setattr(savings_api, "monotonic", cache_timestamp)
        monkeypatch.setattr(savings_api, "datetime", FixedSettlementClock)
        monkeypatch.setattr(SavingsRuntime, "request", request)
        token = "synthetic-settlement-idle-test-token"
        headers = {
            "Authorization": "Bearer " + token,
            "X-OEP-Release": BUILD_INFO["version"],
            "X-OEP-Build": BUILD_INFO["build"] or "",
        }
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            response = await client.get("/v1/ha/requests", headers=headers)
            assert response.status == 200
            assert (await response.json())["settlement_history_pending"] is True
            await asyncio.wait_for(published.wait(), 2)
            response = await client.get("/v1/ha/requests", headers=headers)
            assert response.status == 200
            data = await response.json()
            assert data["settlement_request"] is None
            assert data["settlement_history_pending"] is not valid_empty

    asyncio.run(scenario())


def test_slow_ha_request_logs_bounded_correlation_after_client_timeout(monkeypatch, caplog):
    """The slow server timing record is independent of whether the client receives headers."""

    async def check():
        """Time out the client while the server is waiting for its shared lock."""
        monkeypatch.setattr(http, "SLOW_REQUEST_SECONDS", 0)
        app = web.Application()
        http.register(app)
        lock = asyncio.Lock()
        entered, ended = asyncio.Event(), asyncio.Event()

        async def handler(request):
            """Make the server wait until after the HTTP client has timed out."""
            entered.set()
            async with http.timed_lock(request, "snapshot_state_wait", lock):
                ended.set()
            return web.json_response({})

        app.router.add_get("/v1/ha/requests", handler)
        correlation = "3a73f8a7a9ac4ff88caadc8761e6510a"
        async with TestClient(TestServer(app)) as client:
            async with lock:
                request = asyncio.create_task(
                    client.get(
                        "/v1/ha/requests?opaque=PRIVATE-QUERY-SENTINEL",
                        headers={"X-OEP-Request-ID": correlation},
                    )
                )
                await asyncio.wait_for(entered.wait(), 2)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(request, 0.02)
            await asyncio.wait_for(ended.wait(), 2)
        assert correlation in caplog.text
        assert "snapshot_state_wait;dur=" in caplog.text
        assert "PRIVATE-QUERY-SENTINEL" not in caplog.text

    with caplog.at_level("INFO", logger=http.__name__):
        asyncio.run(check())


@pytest.mark.parametrize("pause", [None, "missing_contract", "timezone"])
def test_daily_finalization_invalidates_capture_only_when_it_can_advance(
    tmp_path, monkeypatch, pause
):
    """Discard a read after finalization and retain it across either known pre-write pause."""
    advance = pause is None

    async def check():
        """Control the real financial worker and archive reader with independent barriers."""
        from threading import Event

        from open_energy_planner.savings import api as savings_api
        from open_energy_planner.savings.daily import (
            DailySavings,
            SavingsPrerequisiteMissing,
            SavingsTimezoneChanged,
        )

        monkeypatch.setattr(savings_api, "datetime", FixedSettlementClock)
        loop = asyncio.get_running_loop()
        reading, processed = asyncio.Event(), asyncio.Event()
        reads = []
        allow_read, allow_finalization, advanced = Event(), Event(), Event()
        old_capture = {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:15:00+00:00"}
        new_capture = {"start": old_capture["end"], "end": "2026-01-01T00:30:00+00:00"}

        def archive_request(*_arguments):
            """Read the old location before the daily archive advances."""
            reads.append(advanced.is_set())
            if advanced.is_set():
                return new_capture
            loop.call_soon_threadsafe(reading.set)
            assert allow_read.wait(5)
            return old_capture

        def finalize_day(*_arguments):
            """Model one durable finalized day on the financial worker."""
            assert allow_finalization.wait(5)
            if pause == "timezone":
                raise SavingsTimezoneChanged
            if pause == "missing_contract":
                raise SavingsPrerequisiteMissing(contract_missing=True)
            advanced.set()
            return {"finalized_at": "2026-01-02T00:00:00+00:00"}

        complete_write = savings_api.complete_write

        async def watch_finalization(operation, *arguments):
            """Signal after the app has drained the completed financial write."""
            try:
                return await complete_write(operation, *arguments)
            finally:
                if operation.__name__ == "process":
                    loop.call_soon(processed.set)

        monkeypatch.setattr(SavingsRuntime, "request", archive_request)
        monkeypatch.setattr(DailySavings, "process", finalize_day)
        monkeypatch.setattr(savings_api, "complete_write", watch_finalization)
        token = "synthetic-ha-daily-finalization-test-token"
        headers = {
            "Authorization": "Bearer " + token,
            "X-OEP-Release": BUILD_INFO["version"],
            "X-OEP-Build": BUILD_INFO["build"] or "",
        }
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:

            async def poll():
                """Read the application-owned capture from the authenticated service endpoint."""
                response = await client.get("/v1/ha/requests", headers=headers)
                assert response.status == 200
                return (await response.json())["settlement_request"]

            try:
                assert await poll() is None
                await asyncio.wait_for(reading.wait(), 2)
                allow_finalization.set()
                await asyncio.wait_for(processed.wait(), 2)
                allow_read.set()
                async with asyncio.timeout(2):
                    while (request := await poll()) is None:
                        await asyncio.sleep(0.01)
                assert request == (new_capture if advance else old_capture)
                assert reads == ([False, True] if advance else [False])
            finally:
                allow_finalization.set()
                allow_read.set()

    asyncio.run(check())


def test_settlement_capture_window_changes_at_recorder_cutoff():
    """Detect the Recorder quarter boundary without touching the settlement store."""
    from datetime import UTC, datetime, timedelta

    from open_energy_planner.savings.api import _capture_window_current
    from open_energy_planner.savings.runtime import SettlementRequest

    def bindings(instant):
        """Use identical binding identities while the Recorder window advances."""
        return SettlementRequest(instant, None, None, None, None)

    before_cutoff = datetime(2026, 12, 19, 12, 24, 58, tzinfo=UTC)
    captured = bindings(before_cutoff)
    assert _capture_window_current(captured, bindings(before_cutoff + timedelta(seconds=1)))
    assert not _capture_window_current(captured, bindings(before_cutoff + timedelta(seconds=2)))
