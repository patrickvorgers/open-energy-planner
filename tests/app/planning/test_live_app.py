"""Authenticated real-HTTP observation ingress through the existing planner/solver."""

import asyncio
import logging
import threading
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from open_energy_planner import synthetic
from open_energy_planner.app import create_app
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS
from open_energy_planner.home_assistant.observation_wire import configuration_document
from open_energy_planner.home_assistant.observations import MAX_OBSERVATION_AGE_SECONDS
from open_energy_planner.optimization.domain import (
    DEFAULT_FINANCIAL_TOLERANCE,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
    Strategy,
)
from open_energy_planner.planning import CommandMapper
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.planning.solver_support import Solver
from tests.database.support.archive import list_plans, read_plan, read_state
from tests.ha_contract.support.observations import configuration, report_body
from tests.ha_contract.test_observation_inputs import basis

TOKEN = "local-test-only-0123456789abcdef"


def test_ev_forecast_blocker_logs_no_source_identity_but_keeps_authenticated_context(
    tmp_path, monkeypatch, caplog
):
    """Keep meter IDs out of logs while shared and EV notices retain accurate context."""
    from open_energy_planner.appliances.ev.service import EVService
    from open_energy_planner.planning import PlanningCoordinator
    from tests.app.ev.support.devices import NOW, settings

    captured = {}
    original_ev_init = EVService.__init__
    original_planner_init = PlanningCoordinator.__init__

    def capture_ev(service, *arguments, **keywords):
        """Retain the composed service without replacing any production behavior."""
        original_ev_init(service, *arguments, **keywords)
        captured["ev"] = service

    def capture_planner(planner, *arguments, **keywords):
        """Retain the real coordinator and its app-owned explanation callback."""
        original_planner_init(planner, *arguments, **keywords)
        captured["planner"] = planner

    monkeypatch.setattr(EVService, "__init__", capture_ev)
    monkeypatch.setattr(PlanningCoordinator, "__init__", capture_planner)

    async def scenario():
        """Use normal startup and cleanup while injecting only synthetic private-value sentinels."""
        async with running_app(tmp_path, FutureSource()) as (session, url):
            ev = captured["ev"]
            ev.state = {**ev.state, **settings(), "assignments": {}}
            ev.state["points"][0]["energy_entity"] = "sensor.private_ev_meter_sentinel"
            ev.consumers.sync({"entities": [], "suggestions": {"consumers": []}})
            ev.issue = "ev_energy_meter_missing"
            with caplog.at_level(logging.INFO, logger="open_energy_planner.planning"):
                captured["planner"].invalidate("ev_energy_meter_missing")
            assert "Planning blocked: ev_energy_meter_missing" in caplog.text
            assert "private_ev_meter_sentinel" not in caplog.text
            assert "sensor.charger_power" not in caplog.text
            assert (
                "sensor.private_ev_meter_sentinel" in ev.document(NOW, "Europe/Amsterdam")["issue"]
            )
            captured["planner"].invalidate("appliance_forecast_boundary_unavailable")
            async with session.get(url + "/v1/notifications") as response:
                assert response.ok
                notices = (await response.json())["notifications"]
            notice = next(
                item
                for item in notices
                if item["code"] == "appliance_forecast_boundary_unavailable"
            )
            assert notice["title"] == "Waiting for consumption forecasts"
            assert "selected consumption devices" in notice["message"]
            assert "charge point" not in notice["message"].lower()

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["synthetic", "home_assistant"])
def test_planning_workers_start_and_drain_through_app_lifecycle(tmp_path, monkeypatch, source):
    """Only synthetic starts a solve. Live clock cancellation drains before planner shutdown."""
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.planning import PlanningCoordinator

    events = []
    close_planner = PlanningCoordinator.close

    def submit(_coordinator, _snapshot):
        """Observe the startup submission without running an unrelated optimization."""
        events.append("synthetic-submitted")

    async def live_clock(_live, _lock):
        """Stand in for a clock that needs time to drain after cancellation."""
        events.append("live-started")
        clock_started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            events.append("live-drained")

    async def observe_close(coordinator):
        """Record when the real coordinator is closed."""
        events.append("planner-closed")
        await close_planner(coordinator)

    monkeypatch.setattr(PlanningCoordinator, "submit", submit)
    monkeypatch.setattr(PlanningCoordinator, "close", observe_close)
    monkeypatch.setattr(LiveInputs, "run", live_clock)
    clock_started = asyncio.Event()

    async def scenario():
        """Exercise aiohttp startup and cleanup on the app's public factory."""
        app = create_app(tmp_path, TOKEN, source=source, basis_source=FutureSource())
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            if source == "home_assistant":
                await asyncio.wait_for(clock_started.wait(), 2)
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
    if source == "synthetic":
        assert events == ["synthetic-submitted", "planner-closed"]
    else:
        assert events == ["live-started", "live-drained", "planner-closed"]


class FutureSource:
    """Explicit test forecast/price provider, never a production fallback."""

    def __init__(self):
        """Initialize an explicitly test-only future-input cache and availability switch."""
        self.future = None
        self.available = True

    def current(self, config, now, *, report=None):
        """Return independently configured future inputs for the current revision or explicit unavailability."""
        if not self.available:
            return None
        if self.future is None:
            self.future = basis(config, now=now)
        current = synthetic.capture(now).problem
        soc = next(reading.value for reading in report.readings if reading.key == "battery.soc")
        unit = current.batteries[0]
        return replace(
            self.future,
            config_revision=config.revision,
            problem=replace(
                current,
                intervals=self.future.problem.intervals,
                batteries=(replace(unit, battery=replace(unit.battery, initial_kwh=soc / 100)),),
            ),
        )


@asynccontextmanager
async def running_app(path, future=None, solver=None, *, price_factory=None):
    """Run an authenticated isolated live app over real local HTTP and always clean up its runner."""
    runner = web.AppRunner(
        create_app(
            path,
            TOKEN,
            source="home_assistant",
            basis_source=future,
            solver=solver or Solver(),
            price_factory=price_factory,
        )
    )
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    try:
        async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
            yield session, url
    finally:
        await runner.cleanup()


async def configure(session, url, revision=None):
    """Select explicit fixture sources against the expected revision and require successful app ownership."""
    async with session.put(
        url + "/v1/sources",
        json={
            "bindings": configuration_document(configuration())["bindings"],
            "expected_revision": revision,
        },
    ) as response:
        assert response.status == 200
        return await response.json()


async def send(session, url, config, *, soc=50, fault=False, now=None):
    # Wire configuration is mapped back to the immutable test contract for fixture creation.
    """Submit independently constructed normalized readings or a deliberate required-source fault."""
    selected = replace(configuration(), revision=config["revision"])
    body = report_body(selected, now=now or datetime.now(UTC), soc=soc)
    if fault:
        raw = body["readings"].pop()
        body["issues"].append(
            {"key": raw["key"], "entity_id": raw["entity_id"], "reason": "unavailable"}
        )
    async with session.post(url + "/v1/observations", json=body) as response:
        assert response.status == 200
        return await response.json()


async def wait_ready(session, url, *, polls=100):
    """Poll boundedly for completed planning and require a ready validated candidate."""
    for _ in range(polls):
        async with session.get(url + "/v1/snapshot") as response:
            state = await response.json()
        if state["planning"]["status"] in ("ready", "failed"):
            break
        await asyncio.sleep(0.01)
    assert state["planning"]["status"] == "ready", state["planning"]
    return state


def test_scheduled_replan_hints_from_committed_live_plan(tmp_path, monkeypatch):
    """Run two valid live publications through the default process solver and real database."""
    from open_energy_planner import app, live_inputs, planning
    from open_energy_planner.optimization.adapters.process import worker
    from open_energy_planner.runtime import observation_ingress

    start = datetime.now(UTC)
    start = start.replace(minute=start.minute // 15 * 15, second=0, microsecond=0)
    current = start
    ticks = asyncio.Queue()
    native_calls = []
    run_child = worker.run_child

    class ClockType(type):
        def __instancecheck__(cls, value):
            """Keep real datetimes recognizable to the snapshot serializer."""
            return isinstance(value, datetime)

    class Clock(datetime, metaclass=ClockType):
        @classmethod
        def now(cls, tz=None):
            """Share a deterministic clock across capture, validation and publication."""
            return current.astimezone(tz)

    async def wait_for_tick(_live, _boundary, _sleep):
        """Drive the real scheduler with explicit clock ticks."""
        return await ticks.get()

    def observe_worker(target, problem, timeout, options, **kwargs):
        """Record hints on the real transport without replacing the spawned optimizer."""
        native_calls.append(
            (options.battery_directions, options.financial_tolerance, options.time_limit_s, timeout)
        )
        return run_child(target, problem, timeout, options, **kwargs)

    for module in (app, live_inputs, observation_ingress, planning):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(live_inputs.LiveInputs, "_wait_until", wait_for_tick)
    monkeypatch.setattr(worker, "run_child", observe_worker)

    async def scenario():
        """Publish from HA reports, then let the next quarter trigger the second solve."""
        nonlocal current
        async with (
            TestServer(
                create_app(tmp_path, TOKEN, source="home_assistant", basis_source=FutureSource())
            ) as server,
            ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
        ):
            url = str(server.make_url("/")).rstrip("/")
            state = await configure(session, url)
            await send(session, url, state["measurement_config"], now=current)
            original = (await wait_ready(session, url, polls=1000))["plan"]
            original_record = read_plan(tmp_path, original["plan_id"])
            assert original_record["expected_flows"][1]["batteries"][0]["discharge_kwh"] > 0
            assert native_calls == [((), DEFAULT_FINANCIAL_TOLERANCE, 120, 150)]
            async with session.put(
                url + "/v1/strategy",
                json={
                    "strategy": "minimize cost",
                    "expected_strategy": "minimize cost",
                    "solver_budget_s": 180,
                    "expected_solver_budget_s": 120,
                },
            ) as response:
                assert response.status == 200
                assert (await response.json())["solver_budget_s"] == 180
            assert len(native_calls) == 1

            current += timedelta(minutes=15)
            await send(session, url, state["measurement_config"], now=current, soc=0)
            await ticks.put(current)
            async with asyncio.timeout(10):
                while True:
                    async with session.get(url + "/v1/snapshot") as response:
                        updated = (await response.json())["plan"]
                    if updated and updated["plan_id"] != original["plan_id"]:
                        break
                    await asyncio.sleep(0.01)
            assert native_calls == [
                ((), DEFAULT_FINANCIAL_TOLERANCE, 120, 150),
                (((0, "battery", 0),), DEFAULT_FINANCIAL_TOLERANCE, 180, 210),
            ]
            assert read_plan(tmp_path, original["plan_id"]) == original_record
            record = read_plan(tmp_path, updated["plan_id"])
            assert record["expected_flows"][0]["batteries"][0]["discharge_kwh"] == 0

    asyncio.run(scenario())


def test_device_preparation_does_not_block_authenticated_plan_history(tmp_path, monkeypatch):
    """History stays readable over real HTTP while a snapshot owns slow appliance preparation."""
    from open_energy_planner.appliances.cycles.service import ApplianceService

    entered, release = threading.Event(), threading.Event()
    original_prepare = ApplianceService.prepare
    loop_thread = threading.get_ident()

    def slow_prepare(service, *args, **kwargs):
        """Hold the domain worker long enough to observe a concurrent history request."""
        assert threading.get_ident() != loop_thread
        entered.set()
        assert release.wait(3)
        return original_prepare(service, *args, **kwargs)

    async def scenario():
        """Read an authenticated cheap endpoint before permitting preparation to finish."""
        future = FutureSource()
        original_current = future.current

        def current_basis(*args, **kwargs):
            """Assert actual HTTP capture and publication revalidation use the source-owning loop."""
            assert threading.get_ident() == loop_thread
            return original_current(*args, **kwargs)

        monkeypatch.setattr(future, "current", current_basis)
        async with running_app(tmp_path, future) as (session, url):
            state = await configure(session, url)
            monkeypatch.setattr(ApplianceService, "prepare", slow_prepare)
            pending = asyncio.create_task(send(session, url, state["measurement_config"]))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                async with asyncio.timeout(1):
                    async with session.get(url + "/v1/plans?limit=1") as response:
                        assert response.status == 200
                        await response.json()
                assert not pending.done()
            finally:
                release.set()
            await pending
            ready = await wait_ready(session, url)
            archived = read_plan(tmp_path, ready["plan"]["plan_id"])
            assert archived["input_snapshot"]["price_version"] == future.future.price_version

    asyncio.run(scenario())


def test_manual_strategy_switch_retains_old_plan_until_valid_replacement(tmp_path, monkeypatch):
    """A delayed consumption solve preserves cost commands/history. Only its complete accepted replacement changes strategy."""

    observed_at = datetime(2026, 10, 24, 22, 1, tzinfo=UTC)
    _set_live_clock(monkeypatch, lambda: observed_at)

    async def scenario():
        """Use real HTTP, active storage and a gated native solve to observe the pending transition."""
        gate, entered = asyncio.Event(), asyncio.Event()

        class DelayedSolver(Solver):
            """Pause only consumption rounds, leaving the baseline plan available."""

            async def solve(self, problem, *, strategy=Strategy.COST, financial_tolerance=None):
                """Wait for explicit release before solving the newly requested objective."""
                if strategy == Strategy.CONSUMPTION:
                    entered.set()
                    await asyncio.wait_for(gate.wait(), 5)
                return await super().solve(
                    problem, strategy=strategy, financial_tolerance=financial_tolerance
                )

        async with running_app(tmp_path, FutureSource(), solver=DelayedSolver()) as (session, url):
            state = await configure(session, url)
            await send(session, url, state["measurement_config"], now=observed_at)
            original = await wait_ready(session, url)
            plan = original["plan"]
            original_record = read_plan(tmp_path, plan["plan_id"])
            async with session.post(url + "/v1/ack", json={"plan_id": plan["plan_id"]}) as response:
                assert response.status == 200
            async with session.put(
                url + "/v1/strategy",
                json={"strategy": "minimize consumption", "expected_strategy": "minimize cost"},
            ) as response:
                assert response.status == 200
                status = await response.json()
            await asyncio.wait_for(entered.wait(), 5)
            assert status["requested"] == "minimize consumption"
            assert status == {
                "requested": "minimize consumption",
                "issue": None,
                "currency": None,
                "solver_budget_s": 120,
                "solver_budget_bounds_s": [120, 240],
                "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
            }
            async with session.get(url + "/v1/snapshot") as response:
                assert (await response.json())["plan"] == plan
            async with session.put(
                url + "/v1/strategy",
                json={"strategy": "minimize cost", "expected_strategy": "minimize cost"},
            ) as response:
                assert response.status == 409
            gate.set()
            replacement = await wait_ready(session, url)
            assert replacement["plan"]["strategy"] == "minimize consumption"
            assert replacement["plan"]["config_revision"] == plan["config_revision"]
            assert replacement["plan"]["consumption_objective"]["proven_optimum_kwh"] >= 0
            assert read_plan(tmp_path, plan["plan_id"]) == original_record
            async with session.get(url + "/v1/strategy") as response:
                status = await response.json()
            assert status == {
                "requested": "minimize consumption",
                "issue": None,
                "currency": None,
                "solver_budget_s": 120,
                "solver_budget_bounds_s": [120, 240],
                "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
            }
            async with session.post(
                url + "/v1/ack", json={"plan_id": replacement["plan"]["plan_id"]}
            ) as response:
                assert response.status == 200
            async with session.get(url + "/v1/strategy") as response:
                assert await response.json() == {
                    "requested": "minimize consumption",
                    "issue": None,
                    "currency": None,
                    "solver_budget_s": 120,
                    "solver_budget_bounds_s": [120, 240],
                    "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
                }

    asyncio.run(scenario())


@pytest.mark.parametrize("expire_report", [False, True])
def test_publication_revalidates_inputs_without_logging_expected_invalidation_as_error(
    tmp_path, monkeypatch, caplog, expire_report
):
    """Discard a candidate when inputs become unavailable between validation and publication."""
    from open_energy_planner.live_inputs import LiveInputs

    captured_live = []
    initialize = LiveInputs.__init__

    def capture_live(live, *args, **kwargs):
        initialize(live, *args, **kwargs)
        captured_live.append(live)

    monkeypatch.setattr(LiveInputs, "__init__", capture_live)

    async def scenario():
        """Invalidate exactly between mapping a valid candidate and its locked publication."""
        future = FutureSource()
        async with running_app(tmp_path, future) as (session, url):
            state = await configure(session, url)
            selected_config = state["measurement_config"]
            await send(session, url, selected_config)
            original = await wait_ready(session, url)
            (live,) = captured_live
            clock = live.clock
            archive = original["plan"]["plan_id"]
            archived = read_plan(tmp_path, archive)
            archives = list_plans(tmp_path)
            build = CommandMapper.build
            mapped = asyncio.Event()
            loop = asyncio.get_running_loop()
            expiry = None

            def invalidate_after_mapping(mapper, *args):
                """Remove future inputs only once the candidate has passed independent checks."""
                nonlocal expiry
                document = build(mapper, *args)
                if expire_report:
                    expiry = live.report.captured_at + timedelta(
                        seconds=MAX_OBSERVATION_AGE_SECONDS
                    )
                    live.clock = lambda: expiry
                else:
                    future.available = False
                loop.call_soon_threadsafe(mapped.set)
                return document

            monkeypatch.setattr(CommandMapper, "build", invalidate_after_mapping)
            caplog.clear()
            async with session.post(url + "/v1/replan") as response:
                assert response.status == 200
            await asyncio.wait_for(mapped.wait(), 5)
            assert list_plans(tmp_path) == archives
            async with session.get(url + "/v1/snapshot") as response:
                state = await response.json()
            assert state["plan"] is None
            assert state["planning"]["status"] == "not_ready"
            if expire_report:
                async with session.get(url + "/v1/notifications") as response:
                    assert response.status == 200
                    notices = (await response.json())["notifications"]
                (notice,) = [row for row in notices if row["code"] == "report_expired"]
                assert notice["expired_at"] == expiry.isoformat()
            assert list_plans(tmp_path) == archives
            assert read_plan(tmp_path, archive) == archived
            assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
            monkeypatch.setattr(CommandMapper, "build", build)
            live.clock = clock
            future.available = True
            if expire_report:
                recovery = await send(session, url, selected_config)
                assert recovery["planning"]["status"] in ("calculating", "ready")
            else:
                async with session.post(url + "/v1/replan") as response:
                    assert response.status == 200
            restored = await wait_ready(session, url)
            assert restored["plan"]["plan_id"] != archive

    asyncio.run(scenario())


def test_synthetic_submission_waits_for_inflight_publication(tmp_path, monkeypatch):
    """Block a synthetic publication save. A newer replan must wait before replacing the coordinator generation."""

    async def scenario():
        """Use real HTTP and thread events to exercise the publication/submission lock boundary."""
        from open_energy_planner.planning import PlanningCoordinator

        captured = asyncio.Event()
        original_capture = synthetic.capture

        def observe_capture(*args, **kwargs):
            """Signal arrival of the second HTTP request before it waits for publication ownership."""
            result = original_capture(*args, **kwargs)
            if kwargs.get("initial_kwh") == 0.5:
                captured.set()
            return result

        monkeypatch.setattr(synthetic, "capture", observe_capture)
        async with (
            TestServer(create_app(tmp_path, TOKEN, solver=Solver())) as server,
            ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
        ):
            url = str(server.make_url("/")).rstrip("/")
            await wait_ready(session, url)
            started, release = threading.Event(), threading.Event()
            submissions = []
            save, submit = SqlPlanRepository.save, PlanningCoordinator.submit

            def slow_save(repository):
                """Keep publication inside its lock until the test releases disk persistence."""
                started.set()
                if not release.wait(5):
                    raise AssertionError("Publication save was not released")
                save(repository)

            def observe_submit(coordinator, snapshot):
                """Record whether the newer generation bypassed the outstanding publication."""
                submissions.append(release.is_set())
                submit(coordinator, snapshot)

            monkeypatch.setattr(SqlPlanRepository, "save", slow_save)
            # The first response can also wait for publication while assembling its snapshot.
            initial_request = asyncio.create_task(
                session.post(url + "/v1/replan", json={"initial_kwh": 0.25})
            )
            pending = None
            try:
                assert await asyncio.to_thread(started.wait, 5)
                monkeypatch.setattr(PlanningCoordinator, "submit", observe_submit)
                pending = asyncio.create_task(
                    session.post(url + "/v1/replan", json={"initial_kwh": 0.5})
                )
                await asyncio.wait_for(captured.wait(), 5)
                assert not submissions
                assert not pending.done()
            finally:
                release.set()
                for request in (initial_request, pending):
                    if request is not None:
                        response = await request
                        await response.read()
                        response.release()
                        assert response.status == 200
            assert submissions == [True]
            await wait_ready(session, url)

    asyncio.run(scenario())


@pytest.mark.parametrize(("soc", "allowed"), [(49, True), (99, False)])
def test_publication_checks_new_soc_even_without_a_queued_round(
    tmp_path, monkeypatch, soc, allowed
):
    """A safe stock update permits publication. Insufficient space waits for a scheduled or explicit round."""

    async def scenario():
        """Hold the solver while real HTTP delivers a newer measurement below the ordinary replan interval."""
        async with running_app(tmp_path, FutureSource()) as (session, url):
            state = await configure(session, url)
            config = state["measurement_config"]
            await send(session, url, config)
            await wait_ready(session, url)
            started, release = asyncio.Event(), asyncio.Event()
            solve, build = Solver.solve, CommandMapper.build
            mapped = []

            async def delayed_solve(solver, problem, **options):
                """Keep input delivery possible during the active calculation."""
                started.set()
                await release.wait()
                return await solve(solver, problem, **options)

            def observe_mapping(mapper, *args):
                """Retain candidate identities to distinguish rejected and persisted documents."""
                document = build(mapper, *args)
                mapped.append(document)
                return document

            monkeypatch.setattr(Solver, "solve", delayed_solve)
            monkeypatch.setattr(CommandMapper, "build", observe_mapping)
            async with session.post(url + "/v1/replan") as response:
                before = await response.json()
            await asyncio.wait_for(started.wait(), 5)
            try:
                after = await send(session, url, config, soc=soc)
                assert (
                    after["planning"]["requested_snapshot_id"]
                    == before["planning"]["requested_snapshot_id"]
                )
            finally:
                release.set()
            if allowed:
                await wait_ready(session, url)
            else:
                for _ in range(100):
                    async with session.get(url + "/v1/snapshot") as response:
                        state = await response.json()
                    if state["planning"]["status"] == "not_ready":
                        break
                    await asyncio.sleep(0.01)
                assert state["planning"]["reason"] == "battery_dispatch_unavailable"
                assert len(mapped) == 1
                async with session.post(url + "/v1/replan") as response:
                    assert response.status == 200
                await wait_ready(session, url)
            assert mapped
            assert (read_plan(tmp_path, mapped[0]["plan_id"]) is not None) is allowed
            assert len(mapped) == (1 if allowed else 2)

    asyncio.run(scenario())


@pytest.mark.parametrize("save_fails", [False, True])
def test_live_replan_waits_for_publication_save_before_invalidating(
    tmp_path, monkeypatch, save_fails
):
    """Block successful/failing publication saves. Require concurrent invalidation to wait and finally clear memory/disk pointers."""

    async def scenario():
        """Release the held publication independently of either HTTP response's scheduling."""
        future = FutureSource()
        async with running_app(tmp_path, future) as (session, url):
            state = await configure(session, url)
            await send(session, url, state["measurement_config"])
            original = await wait_ready(session, url)
            archive = original["plan"]["plan_id"]
            archived = read_plan(tmp_path, archive)
            started, release = threading.Event(), threading.Event()
            save = SqlPlanRepository.save
            blocked = False

            def slow_save(repository):
                nonlocal blocked
                if not blocked:
                    blocked = True
                    started.set()
                    if not release.wait(5):
                        raise AssertionError("Publication save was not released")
                    if save_fails:
                        raise OSError("Injected publication failure")
                else:
                    assert release.is_set(), "Concurrent repository writes"
                save(repository)

            monkeypatch.setattr(SqlPlanRepository, "save", slow_save)
            # The initial snapshot may wait behind the publication writer too.
            publication = asyncio.create_task(session.post(url + "/v1/replan"))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                future.available = False
                pending = asyncio.create_task(session.post(url + "/v1/replan"))
                await asyncio.sleep(0.05)
                assert not pending.done(), "Invalidation bypassed the publication lock"
            finally:
                release.set()
            async with await publication as response:
                assert response.status == 200
            async with await pending as response:
                assert response.status == 200
                state = await response.json()
            assert state["plan"] is None
            assert state["planning"] == {
                "status": "not_ready",
                "reason": "forecast_or_prices_unavailable",
                "requested_snapshot_id": None,
            }
            assert read_state(tmp_path)["plan"] is None
            assert read_plan(tmp_path, archive) == archived

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["captured_at", "observed_at", "reported_at"])
def test_naive_observation_timestamp_is_rejected_before_using_host_timezone(
    tmp_path, monkeypatch, field
):
    """Reject an invalid timestamp without applying the host timezone or replacing live evidence."""
    from open_energy_planner.home_assistant import observation_wire

    class LocalTimeUnavailable(datetime):
        """Model the host conversion error when a naive timestamp is outside its local clock range."""

        def astimezone(self, tz=None):
            """Normalize explicit offsets but reject resolving naive input through the host."""
            if self.utcoffset() is None:
                raise OSError(22, "Synthetic local time is out of range")
            return super().astimezone(tz)

    async def scenario():
        """Confirm the real HTTP contract retains the acknowledged measurement on rejection."""
        monkeypatch.setattr(observation_wire, "datetime", LocalTimeUnavailable)
        async with running_app(tmp_path) as (session, url):
            configured = (await configure(session, url))["measurement_config"]
            accepted = await send(session, url, configured)
            selected = replace(configuration(), revision=configured["revision"])
            body = report_body(selected, now=datetime.now(UTC))
            owner = body if field == "captured_at" else body["readings"][0]
            owner[field] = "1969-12-31T23:00:00"
            async with session.post(url + "/v1/observations", json=body) as response:
                assert response.status == 400
                assert await response.text() == "Invalid observation report"
            async with session.get(url + "/v1/snapshot") as response:
                assert response.status == 200
                current = await response.json()
            assert current["observations"] == accepted["observations"]
            assert current["measurement_config"] == configured

    asyncio.run(scenario())


def test_real_measurements_reach_solver_preserved_plan_and_known_fault_revokes_it(tmp_path):
    """Forward measured SoC into real optimization. Retain evidence, then revoke commands on a known required-source fault."""

    async def scenario():
        future = FutureSource()
        async with running_app(tmp_path, future) as (session, url):
            state = await configure(session, url)
            config = state["measurement_config"]
            assert state["plan"] is None
            await send(session, url, config, soc=75)
            state = await wait_ready(session, url)
            plan = state["plan"]
            assert plan["input_snapshot"]["source"] == "home_assistant"
            assert (
                plan["input_snapshot"]["problem"]["batteries"][0]["battery"]["initial_kwh"] == 0.75
            )
            assert plan["input_snapshot"]["forecast_version"] == "forecast-1"
            assert plan["input_snapshot"]["price_version"] == "prices-1"
            assert plan["input_snapshot"]["measurement_evidence"][1]["entity_id"] == "sensor.soc"
            archived = plan["plan_id"]
            original = read_plan(tmp_path, archived)
            state = await send(session, url, config, fault=True)
            assert state["plan"] is None
            assert state["plan_invalidated"] is True
            assert state["planning"]["reason"] == "required_measurement_unavailable"
            assert read_plan(tmp_path, archived) == original
            await send(session, url, config, soc=25)
            restored = await wait_ready(session, url)
            assert restored["plan"]["plan_id"] != plan["plan_id"]
            assert (
                restored["plan"]["input_snapshot"]["problem"]["batteries"][0]["battery"][
                    "initial_kwh"
                ]
                == 0.25
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("drain", ["normal", "fault_again", "task_failed"])
def test_measurement_recovery_rechecks_latest_input_after_busy_solver(
    tmp_path, monkeypatch, caplog, drain
):
    """A recovered source requests one fresh plan after the revoked round drains."""
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.planning import PlanningCoordinator

    live_instances = []

    async def idle_clock(live, _lock):
        """Capture the real coordinator without running the ordinary boundary clock."""
        live_instances.append(live)
        await asyncio.Future()

    monkeypatch.setattr(LiveInputs, "run", idle_clock)

    async def scenario():
        """Disable scheduled wakes and observe the replacement solve before snapshot polling."""
        started = asyncio.Event()
        recovered_attempt = asyncio.Event()
        release = asyncio.Event()
        finish_activity = PlanningCoordinator._finish_round_activity

        async def finish_or_fail(planner, *args):
            """Inject a failure after the revoked round enters the normal audit path."""
            await finish_activity(planner, *args)
            if drain == "task_failed" and not recovered_attempt.is_set():
                raise RuntimeError("private recovery test sentinel")

        monkeypatch.setattr(PlanningCoordinator, "_finish_round_activity", finish_or_fail)

        class HeldSolver(Solver):
            """Hold the first calculation across the incoming measurement transitions."""

            attempts = 0

            async def solve(self, problem, *, strategy=Strategy.COST, financial_tolerance=None):
                """Record each attempt and release the first only when the test asks."""
                self.attempts += 1
                if self.attempts == 1:
                    started.set()
                    await release.wait()
                elif self.attempts == 2:
                    recovered_attempt.set()
                return await super().solve(
                    problem, strategy=strategy, financial_tolerance=financial_tolerance
                )

        solver = HeldSolver()
        future = FutureSource()
        async with running_app(tmp_path, future, solver) as (session, url):
            config = (await configure(session, url))["measurement_config"]
            try:
                await send(session, url, config, soc=75)
                await asyncio.wait_for(started.wait(), 3)
                fault = await send(session, url, config, fault=True)
                assert fault["planning"]["reason"] == "required_measurement_unavailable"

                future.available = False
                still_waiting = await send(session, url, config, soc=35)
                assert still_waiting["planning"]["status"] == "not_ready"
                future.available = True
                await send(session, url, config, soc=30)
                await send(session, url, config, soc=25)
                async with session.get(url + "/v1/planning-readiness") as response:
                    message = (await response.json())["message"]
                assert message["phase"] == "calculating"
                assert not message["active_plan"]
                assert solver.attempts == 1
                if drain == "fault_again":
                    blocked = await send(session, url, config, fault=True)
                    assert blocked["planning"]["reason"] == "required_measurement_unavailable"
            finally:
                release.set()

            if drain == "fault_again":
                await asyncio.wait_for(live_instances[0].planner.wait(), 3)
                assert solver.attempts == 1
                await send(session, url, config, soc=25)
            # Observe the new solve before any snapshot request can refresh the inputs.
            await asyncio.wait_for(recovered_attempt.wait(), 3)
            if drain == "task_failed":
                assert "Previous planning task failed while draining (RuntimeError)" in caplog.text
                assert "finish_or_fail" in caplog.text
                assert "private recovery test sentinel" not in caplog.text
            restored = await wait_ready(session, url)
            battery = restored["plan"]["input_snapshot"]["problem"]["batteries"][0]["battery"]
            assert battery["initial_kwh"] == 0.25
            await send(session, url, config, soc=25)
            assert solver.attempts == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("sensor_fault", "stale_prices"), [(False, False), (True, False), (False, True)]
)
def test_installation_save_replans_once_from_current_measurements(
    tmp_path, monkeypatch, sensor_fault, stale_prices
):
    """Announce synchronization and recalculate off schedule only after usable current inputs."""
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
    from open_energy_planner.prices.service import PriceService
    from open_energy_planner.prices.storage.adapters.store import PriceStore
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from tests.app.contract.support.settings import settings

    original_init = LiveInputs.__init__
    instances = []

    def observe_init(live, *args, **kwargs):
        """Retain the live clock seam for deterministic notification aging."""
        original_init(live, *args, **kwargs)
        instances.append(live)

    async def hold_schedule(_live, _boundary, _sleep):
        """Ensure no periodic tick can trigger the tested second calculation."""
        await asyncio.Future()

    monkeypatch.setattr(LiveInputs, "__init__", observe_init)
    monkeypatch.setattr(LiveInputs, "_wait_until", hold_schedule)

    class GridBasis:
        """Supply independent current forecast and price fixtures for one grid meter."""

        available = True

        def current(self, config, now, **_context):
            """Keep the plan basis published only while the fixture provider is available."""
            return basis(config, now=now, battery=False) if self.available else None

    @asynccontextmanager
    async def prices(engine):
        """Supply fresh or bounded older cached prices for the planning horizon."""
        now = datetime.now(UTC)
        start = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
        quarter = timedelta(minutes=15)
        kind = PriceKind.FORECAST if stale_prices else PriceKind.PUBLISHED
        expiry = now - timedelta(minutes=1) if stale_prices else None
        points = tuple(
            PricePoint(start + index * quarter, start + (index + 1) * quarter, 0.2, kind, 15)
            for index in range(192)
        )
        store = PriceStore(SqlDocuments(engine, "prices"))
        store.save((PriceSeries("price-fixture", "NL", "EUR", now, now, expiry, points),))
        yield PriceService("NL", None, None, store)

    async def scenario():
        """Save real settings, decline stale or incomplete evidence, and publish one new plan."""
        future = GridBasis()
        async with running_app(tmp_path, future, price_factory=prices) as (session, url):
            async with session.put(url + "/v1/contracts", json=settings()) as response:
                assert response.ok, await response.text()
            physical = {
                "grid_power_entity": "sensor.grid",
                "import_limit_w": 5000,
                "export_limit_w": 4000,
            }
            async with session.put(url + "/v1/installation", json=physical) as response:
                assert response.ok, await response.text()
                initial = await response.json()
            old = replace(
                configuration(battery=False), revision=initial["measurement_config"]["revision"]
            )
            async with session.post(
                url + "/v1/observations", json=report_body(old, now=datetime.now(UTC))
            ) as response:
                assert response.ok, await response.text()
            first = (await wait_ready(session, url))["plan"]
            if stale_prices:
                await assert_stale_notice(session, url)
            revision = initial["installation"]["configuration"]["version"]
            async with session.put(
                url + "/v1/installation",
                json={**physical, "export_limit_w": 3500, "expected_version": revision},
            ) as response:
                assert response.ok, await response.text()
                saved = await response.json()
            assert saved["plan"] is None
            current = replace(old, revision=saved["measurement_config"]["revision"])
            assert current.revision != old.revision

            async def waiting_notice():
                """Read the real notification matching the active measurement wait."""
                async with session.get(url + "/v1/notifications") as response:
                    assert response.ok
                    notices = (await response.json())["notifications"]
                return next(
                    notice for notice in notices if notice["code"] == "waiting_for_measurements"
                )

            notice = await waiting_notice()
            assert notice["title"] == "Installation saved. Updating measurements"
            live = instances[0]
            clock = live.clock
            live.clock = lambda: clock() + timedelta(seconds=31)
            assert (await waiting_notice())["action_path"] == "/setup#connection-check"
            live.clock = clock

            async with session.post(
                url + "/v1/observations",
                headers={"X-OEP-View": "commands"},
                json=report_body(old, now=datetime.now(UTC)),
            ) as response:
                assert response.status == 409
            if sensor_fault:
                await assert_sensor_blocker(session, url, current)
            await restore_forecast(future, session, url, current)
            updated = (await wait_ready(session, url))["plan"]
            assert updated["config_revision"] == current.revision
            assert updated["plan_id"] != first["plan_id"]
            assert live.installation_saved_at is None
            async with session.post(
                url + "/v1/observations", json=report_body(current, now=datetime.now(UTC))
            ) as response:
                assert response.ok, await response.text()
            assert len(list_plans(tmp_path)) == 2

    async def restore_forecast(future, session, url, current):
        """Exercise the normal submission path before and after the forecast recovers."""
        future.available = False
        async with session.post(
            url + "/v1/observations", json=report_body(current, now=datetime.now(UTC))
        ) as response:
            assert response.ok, await response.text()
            assert (await response.json())["plan"] is None
        future.available = True
        async with session.post(
            url + "/v1/observations", json=report_body(current, now=datetime.now(UTC))
        ) as response:
            assert response.ok, await response.text()

    async def assert_stale_notice(session, url):
        """The accepted fallback is visible as a notice without blocking a new plan."""
        async with session.get(url + "/v1/notifications") as response:
            notices = (await response.json())["notifications"]
        (notice,) = [row for row in notices if row["code"] == "market_price_forecast_stale"]
        assert "price-fixture" in notice["message"]
        assert notice["blocks"] == []

    async def assert_sensor_blocker(session, url, current):
        """A matching report with a missing reading names the source and still blocks planning."""
        incomplete = report_body(current, now=datetime.now(UTC))
        reading = incomplete["readings"].pop()
        incomplete["issues"].append(
            {"key": reading["key"], "entity_id": reading["entity_id"], "reason": "unavailable"}
        )
        async with session.post(url + "/v1/observations", json=incomplete) as response:
            assert response.ok, await response.text()
            assert (await response.json())["plan"] is None
        async with session.get(url + "/v1/notifications") as response:
            notices = (await response.json())["notifications"]
        (problem,) = [row for row in notices if row["code"] == "required_measurement_unavailable"]
        assert "sensor.grid" in problem["message"]

    asyncio.run(scenario())


def test_missing_forecasts_never_use_demo_inputs_and_restart_needs_fresh_reports(tmp_path):
    """Withhold future inputs or restart live mode. Remain not ready instead of reusing demo data or old reports."""

    async def scenario():
        async with running_app(tmp_path) as (session, url):
            state = await configure(session, url)
            config = state["measurement_config"]
            state = await send(session, url, config)
            assert state["plan"] is None
            assert state["planning"]["reason"] == "waiting_for_energy_configuration"
            assert state["observations"]["measurement_version"] is not None
        async with running_app(tmp_path, FutureSource()) as (session, url):
            async with session.get(url + "/v1/snapshot") as response:
                state = await response.json()
            assert state["measurement_config"] == config
            assert state["plan"] is None
            assert state["observations"]["measurement_version"] is None
            assert state["planning"]["reason"] == "waiting_for_measurements"

    asyncio.run(scenario())


def test_startup_readiness_follows_input_admission_timeout_and_exact_ha_ack(tmp_path, monkeypatch):
    """Report the first live round through genuine input admission, recovery and command authority."""
    from open_energy_planner.live_inputs import LiveInputs

    instances = []
    original_init = LiveInputs.__init__

    def observe_init(live, *args, **kwargs):
        original_init(live, *args, **kwargs)
        instances.append(live)

    monkeypatch.setattr(LiveInputs, "__init__", observe_init)

    async def scenario():
        future = FutureSource()
        future.available = False
        started = asyncio.Event()
        release_timeout = asyncio.Event()

        class FirstTimeoutSolver(Solver):
            """Fail before first publication and again while an acknowledged plan remains active."""

            attempts = 0

            async def solve(self, problem, *, strategy=Strategy.COST, financial_tolerance=None):
                self.attempts += 1
                if self.attempts == 2:
                    assert instances[0].prioritizing_first_plan
                    return await super().solve(
                        problem, strategy=strategy, financial_tolerance=financial_tolerance
                    )
                if self.attempts > 2:
                    return SolveResult(
                        Status.NO_CANDIDATE, None, "consumption_time_limit", 0.1, 120, None
                    )
                started.set()
                await release_timeout.wait()
                return SolveResult(
                    Status.NO_CANDIDATE,
                    None,
                    "worker_timeout",
                    0.1,
                    120,
                    None,
                    timeout_progress=SolveProgress(SolvePhase.RESERVE),
                )

        async with running_app(tmp_path, future, FirstTimeoutSolver()) as (session, url):

            async def readiness():
                async with session.get(url + "/v1/planning-readiness") as response:
                    assert response.status == 200
                    assert response.headers["Cache-Control"] == "no-store"
                    return (await response.json())["message"]

            config = (await configure(session, url))["measurement_config"]
            live = instances[0]
            assert (await readiness())["title"] == "Waiting for Home Assistant measurements"
            assert not live.prioritizing_first_plan
            await send(session, url, config)
            assert (await readiness())["phase"] == "waiting"
            assert not started.is_set()

            future.available = True
            try:
                async with session.post(url + "/v1/replan") as response:
                    assert response.status == 200
                await asyncio.wait_for(started.wait(), 2)
                calculating = await readiness()
                assert calculating["title"] == "Calculating the first plan"
                assert not calculating["active_plan"]
                assert live.prioritizing_first_plan
                for path in ("/v1/ha/requests", "/v1/appliances"):
                    async with session.get(url + path) as response:
                        assert (await response.json())["background_paused"] is True
            finally:
                release_timeout.set()

            async with asyncio.timeout(3):
                while (retry := await readiness())["phase"] != "retry" or live.planner.busy:
                    await asyncio.sleep(0.01)
            assert retry["title"] == "Planning timed out during battery reserve recovery"
            assert not retry["active_plan"]
            assert not live.prioritizing_first_plan

            async with session.post(url + "/v1/replan") as response:
                assert response.status == 200
            plan = (await wait_ready(session, url))["plan"]
            assert (await readiness())["phase"] == "confirming"
            async with session.post(url + "/v1/ack", json={"plan_id": "older-plan"}) as response:
                assert response.status == 409
            assert (await readiness())["phase"] == "confirming"
            async with session.post(url + "/v1/ack", json={"plan_id": plan["plan_id"]}) as response:
                assert response.status == 200
            confirmed = await readiness()
            assert confirmed["phase"] == "confirmed"
            assert confirmed["active_plan"]
            assert confirmed["plan_id"] == plan["plan_id"]
            async with session.post(url + "/v1/replan") as response:
                assert response.status == 200
            async with asyncio.timeout(3):
                while (replacement := await readiness())["phase"] != "retry":
                    await asyncio.sleep(0.01)
            assert replacement["title"] == "Planning timed out during self-consumption optimization"
            assert replacement["plan_id"] == plan["plan_id"]
            assert "The current plan remains confirmed by Home Assistant." in replacement["detail"]

    asyncio.run(scenario())


def test_forecast_workers_prioritize_first_calculation_only_when_coverage_exists(
    tmp_path, monkeypatch
):
    """Drive both actual poll loops and keep only their forecast availability under test control."""
    from open_energy_planner import app
    from open_energy_planner.demand import basis as demand_basis
    from open_energy_planner.installation import forecast_policy
    from open_energy_planner.solar import api as solar_api

    poll_checks = {"demand": 0, "solar": 0}
    admitted = {"demand": 0, "solar": 0}
    usable, demand_due = True, False
    entered = asyncio.Event()
    release = asyncio.Event()

    def demand_usable(_configuration, _forecast, _now):
        poll_checks["demand"] += 1
        return usable

    def solar_flags(_runtime, _now):
        poll_checks["solar"] += 1
        return usable, False

    def demand_job(_runtime, _now):
        admitted["demand"] += 1

    def solar_job(_runtime, _now):
        admitted["solar"] += 1

    async def wait_for_workers(counters, previous, increments=1):
        async with asyncio.timeout(5):
            while any(counters[name] < previous[name] + increments for name in previous):
                await asyncio.sleep(0.01)

    class HeldSolver(Solver):
        """Hold the real coordinator round open while the two clocks attempt refreshes."""

        async def solve(self, problem, *, strategy=Strategy.COST, financial_tolerance=None):
            entered.set()
            await release.wait()
            return await super().solve(
                problem, strategy=strategy, financial_tolerance=financial_tolerance
            )

    monkeypatch.setattr(app, "FORECAST_WORKER_POLL_SECONDS", 0.02)
    monkeypatch.setattr(solar_api, "SOLAR_WORKER_POLL_SECONDS", 0.02)
    monkeypatch.setattr(demand_basis, "forecast_usable", demand_usable)
    monkeypatch.setattr(forecast_policy, "forecast_refresh_due", lambda _forecast, _now: demand_due)
    monkeypatch.setattr(solar_api, "_forecast_flags", solar_flags)
    monkeypatch.setattr(app.DemandRuntime, "job", demand_job)
    monkeypatch.setattr(app.SolarRuntime, "job", solar_job)

    async def scenario():
        nonlocal usable, demand_due
        async with running_app(tmp_path, FutureSource(), HeldSolver()) as (session, url):
            await wait_for_workers(admitted, admitted.copy())
            config = (await configure(session, url))["measurement_config"]
            try:
                await send(session, url, config)
                await asyncio.wait_for(entered.wait(), 2)
                before = admitted.copy()
                await wait_for_workers(poll_checks, poll_checks.copy(), increments=4)
                assert admitted == before

                demand_due = True
                await wait_for_workers(poll_checks, poll_checks.copy(), increments=4)
                assert admitted["demand"] > before["demand"]
                assert admitted["solar"] == before["solar"]

                usable = False
                await wait_for_workers(admitted, before)
            finally:
                usable = True
                release.set()
            await wait_ready(session, url)
            await wait_for_workers(admitted, admitted.copy())

    asyncio.run(scenario())


def test_changed_sources_revoke_commands_and_stale_config_writes_are_rejected(tmp_path):
    """Replace source selection. Revoke old commands and reject writes from an editor holding the previous revision."""

    async def scenario():
        async with running_app(tmp_path, FutureSource()) as (session, url):
            state = await configure(session, url)
            old = state["measurement_config"]
            await send(session, url, old)
            await wait_ready(session, url)
            state = await configure(session, url, old["revision"])
            assert state["plan"] is None
            assert state["measurement_config"]["revision"] != old["revision"]
            async with session.put(
                url + "/v1/sources",
                json={
                    "bindings": old["bindings"],
                    "expected_revision": old["revision"],
                },
            ) as response:
                assert response.status == 409
            bad = report_body(
                replace(configuration(), revision=old["revision"]), now=datetime.now(UTC)
            )
            async with session.post(url + "/v1/observations", json=bad) as response:
                assert response.status == 400

            await _verify_current_peer_observations(session, url, bad, state["measurement_config"])

    asyncio.run(scenario())


async def _verify_current_peer_observations(session, url, stale, current):
    """Reject the old native revision and trace the new receipt into a published plan."""
    peer = {
        "X-OEP-View": "commands",
        **{header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()},
    }
    async with session.post(url + "/v1/observations", json=stale, headers=peer) as response:
        assert response.status == 409
        assert await response.text() == "The measurement configuration changed"
    selected = replace(configuration(), revision=current["revision"])
    report = report_body(selected, now=datetime.now(UTC), soc=35)
    async with session.post(url + "/v1/observations", json=report, headers=peer) as response:
        assert response.status == 200
        receipt = await response.json()
    assert receipt["accepted"] is True
    assert receipt["config_revision"] == current["revision"]
    assert "plan" not in receipt

    async with session.post(url + "/v1/replan") as response:
        assert response.status == 200
    published = await wait_ready(session, url)
    snapshot = published["plan"]["input_snapshot"]
    assert snapshot["config_revision"] == current["revision"]
    assert snapshot["measurement_version"] == receipt["observations"]["measurement_version"]
    assert snapshot["problem"]["batteries"][0]["battery"]["initial_kwh"] == 0.35


@pytest.mark.parametrize(
    ("primary_role", "quantity"),
    [("grid.power", "power"), ("grid.export_energy", "energy")],
)
def test_source_save_rejects_a_repeated_physical_grid_meter(tmp_path, primary_role, quantity):
    """Save distinct roles and preserve the operator and HA views after a rejected edit."""

    async def scenario():
        bindings = [
            {"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"},
            {"key": "grid.export_energy", "entity_id": "sensor.export", "quantity": "energy"},
            {
                "key": f"{primary_role}.additional",
                "entity_id": "sensor.additional",
                "quantity": quantity,
            },
        ]
        primary_entity = next(
            binding["entity_id"] for binding in bindings if binding["key"] == primary_role
        )
        async with running_app(tmp_path) as (session, url):
            async with session.put(url + "/v1/sources", json={"bindings": bindings}) as response:
                assert response.status == 200, await response.text()
                dashboard = await response.json()
            saved = dashboard["measurement_config"]
            revision = saved["revision"]
            source_ids = sorted(binding["entity_id"] for binding in bindings)
            assert dashboard["config_revision"] == revision
            assert dashboard["observations"]["config_revision"] == revision
            assert dashboard["installation"]["setup_source_entities"] == source_ids

            repeated = [*bindings[:-1], {**bindings[-1], "entity_id": primary_entity}]
            async with session.put(
                url + "/v1/sources",
                json={"bindings": repeated, "expected_revision": saved["revision"]},
            ) as response:
                assert response.status == 400, await response.text()
            async with session.get(url + "/v1/snapshot") as response:
                current = await response.json()
            assert current["measurement_config"] == saved
            assert current["config_revision"] == revision
            assert current["installation"]["setup_source_entities"] == source_ids

            async with session.get(url + "/v1/ha/requests") as response:
                assert response.status == 200
                peer = await response.json()
            assert peer["installation"]["setup_source_entities"] == source_ids
            assert {"measurement_config", "observations", "planning", "plan"}.isdisjoint(peer)
        assert read_state(tmp_path)["measurement_config"] == saved

    asyncio.run(scenario())


def test_restart_keeps_stored_ambiguous_grid_meters_inactive_until_replaced(tmp_path):
    """Allow startup and a corrected selection without trusting ambiguous archived roles."""

    async def scenario():
        clean = configuration(battery=False)
        repeated = replace(
            clean,
            bindings=(*clean.bindings, replace(clean.bindings[0], key="grid.power.additional")),
        )
        with closing(SqlPlanRepository(tmp_path)) as repository:
            repository.store_sources(repeated)

        async with running_app(tmp_path, FutureSource()) as (session, url):
            async with session.get(url + "/v1/snapshot") as response:
                assert response.status == 200, await response.text()
                state = await response.json()
            assert state["measurement_config"] is None
            assert state["plan"] is None
            assert read_state(tmp_path)["measurement_config"] == configuration_document(repeated)
            async with session.post(
                url + "/v1/observations", json=report_body(repeated, now=datetime.now(UTC))
            ) as response:
                assert response.status == 409, await response.text()
            restored = await configure(session, url)
            corrected = restored["measurement_config"]
            assert corrected["revision"] != repeated.revision
            await send(session, url, corrected)
            assert (await wait_ready(session, url))["plan"] is not None
        assert read_state(tmp_path)["measurement_config"] == corrected

    asyncio.run(scenario())


def test_forecast_expiry_withdraws_only_new_command_offers(tmp_path):
    """Expire source evidence without withdrawing commands Home Assistant already accepted."""

    async def scenario():
        future = FutureSource()
        async with running_app(tmp_path, future) as (session, url):
            state = await configure(session, url)
            await send(session, url, state["measurement_config"])
            await wait_ready(session, url)
            future.future = replace(
                future.future, valid_until=datetime.now(UTC) - timedelta(seconds=1)
            )
            async with session.get(url + "/v1/snapshot") as response:
                state = await response.json()
            assert state["plan"] is not None
            assert state["planning"]["reason"] == "forecast_or_prices_invalid"
            async with session.get(url + "/v1/ha/plan-status") as response:
                status = await response.json()
            assert status["plan_id"] is None
            assert status["retain_local_commands"] is True

    asyncio.run(scenario())


def test_new_endpoints_require_existing_installation_authentication(tmp_path):
    """Call source/observation endpoints without the installation token. Require authentication rejection."""

    async def scenario():
        async with running_app(tmp_path) as (_session, url), ClientSession() as anonymous:
            for method, path in (
                ("PUT", "/v1/sources"),
                ("POST", "/v1/observations"),
                ("GET", "/v1/planning-readiness"),
            ):
                async with anonymous.request(method, url + path, json={}) as response:
                    assert response.status == 401
        assert read_state(tmp_path)["plan"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["before_cursor_execute", "after_cursor_execute"])
def test_failed_source_save_preserves_acknowledged_revision_report_plan_and_retry(
    tmp_path, monkeypatch, operation
):
    """Inject pre/post SQL update failure. Retain acknowledged state/archive content and allow retry with the original revision."""

    async def scenario():
        async with running_app(tmp_path, FutureSource()) as (session, url):
            selected = await configure(session, url)
            config = selected["measurement_config"]
            await send(session, url, config)
            original = await wait_ready(session, url)
            disk = read_state(tmp_path)
            archive = original["plan"]["plan_id"]
            archived = read_plan(tmp_path, archive)

            save = SqlPlanRepository.save

            def unavailable(repository):
                """Fail before or after the state UPDATE to exercise rollback of acknowledged configuration."""
                from sqlalchemy import event

                def fail(_connection, _cursor, statement, _parameters, _context, _many):
                    """Inject a storage failure only at the final active-state update."""
                    if statement.lstrip().upper().startswith("UPDATE OEP_ARCHIVE_STATE"):
                        raise OSError("Injected source persistence failure")

                event.listen(repository.engine, operation, fail)
                try:
                    save(repository)
                finally:
                    event.remove(repository.engine, operation, fail)

            with monkeypatch.context() as fault:
                fault.setattr(SqlPlanRepository, "save", unavailable)
                async with session.put(
                    url + "/v1/sources",
                    json={
                        "bindings": config["bindings"],
                        "expected_revision": config["revision"],
                    },
                ) as response:
                    assert response.status == 500
                async with session.get(url + "/v1/snapshot") as response:
                    retained = await response.json()
            assert retained["measurement_config"] == config
            assert retained["plan"]["plan_id"] == original["plan"]["plan_id"]
            assert (
                retained["observations"]["measurement_version"]
                == original["observations"]["measurement_version"]
            )
            assert read_state(tmp_path) == disk
            assert read_plan(tmp_path, archive) == archived
            retried = await configure(session, url, config["revision"])
            assert retried["measurement_config"]["revision"] != config["revision"]
            assert retried["plan"] is None

    asyncio.run(scenario())


@pytest.mark.planner_scenario
def test_repeated_live_replanning_crosses_outage_and_restart_without_reusing_authority(
    tmp_path, monkeypatch
):
    """Run several days of live admission and real solving without waiting in wall time.

    Publish from fresh measurements and withhold the unexpired plan on restart.

    The expected authority transitions are specified in design/PLANNER-SCENARIOS.md X10.
    """
    from open_energy_planner import live_inputs
    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver

    first = datetime(2026, 10, 24, 22, tzinfo=UTC)
    current = first

    ticks = asyncio.Queue()

    async def hold_tick(_live, _boundary, _sleep):
        """Wake the real scheduler explicitly at the recovery boundary."""
        return await ticks.get()

    _set_live_clock(monkeypatch, lambda: current)
    monkeypatch.setattr(live_inputs.LiveInputs, "_wait_until", hold_tick)

    async def run_days():
        nonlocal current
        provider = FutureSource()
        origins = {}
        async with running_app(tmp_path, provider, ProcessSolver()) as (session, url):
            initial = await configure(session, url)
            configuration = initial["measurement_config"]
            for elapsed, measured_soc in ((0, 75), (24, 25)):
                current = first + timedelta(hours=elapsed)
                if elapsed:
                    provider.available = False
                    outage = await send(session, url, configuration, now=current)
                    assert outage["plan"] is None
                    assert outage["planning"]["status"] == "not_ready"
                    current += timedelta(minutes=15)
                provider.available = True
                provider.future = None
                await send(session, url, configuration, now=current, soc=measured_soc)
                if elapsed:
                    ticks.put_nowait(current)
                plan = await _assert_measured_day(session, url, current, measured_soc)
                origins[plan["plan_id"]] = read_plan(tmp_path, plan["plan_id"])
            assert len(origins) == 2
            recovered_id = plan["plan_id"]
            recovered_until = datetime.fromisoformat(plan["valid_until"])
            async with session.get(url + "/v1/ha/plan-status") as response:
                assert response.status == 200
                assert (await response.json())["plan_id"] == recovered_id

        current += (recovered_until - current) / 2
        assert current < recovered_until
        async with running_app(tmp_path, FutureSource(), ProcessSolver()) as (session, url):
            async with session.get(url + "/v1/snapshot") as response:
                restored = await response.json()
            assert restored["measurement_config"] == configuration
            assert restored["plan"] is None
            assert restored["planning"]["reason"] == "waiting_for_measurements"
            async with session.get(url + "/v1/ha/plan-status") as response:
                assert response.status == 200
                assert (await response.json())["plan_id"] is None
            await send(session, url, configuration, now=current, soc=50)
            plan = await _assert_measured_day(session, url, current, 50)
            assert plan["plan_id"] not in origins
            for identity, original in origins.items():
                assert read_plan(tmp_path, identity) == original

    asyncio.run(run_days())


async def _assert_measured_day(session, url, current, measured_soc):
    """Check a newly published plan's physical input and authority interval."""
    plan = (await wait_ready(session, url, polls=1000))["plan"]
    assert datetime.fromisoformat(plan["generated_at"]) == current
    assert datetime.fromisoformat(plan["valid_until"]) > current
    measured = plan["input_snapshot"]["problem"]["batteries"][0]["battery"]["initial_kwh"]
    assert measured == pytest.approx(measured_soc / 100)
    return plan


def _set_live_clock(monkeypatch, now):
    """Use one simulated clock through observations, scheduling, and HA command expiry."""
    from open_energy_planner import app, live_inputs, planning
    from open_energy_planner.home_assistant import plan_api
    from open_energy_planner.runtime import observation_ingress

    class ClockType(type):
        def __instancecheck__(cls, value):
            """Preserve normal datetime checks on frozen data."""
            return isinstance(value, datetime)

    class Clock(datetime, metaclass=ClockType):
        @classmethod
        def now(cls, tz=None):
            """Give each live layer the same simulated clock."""
            return now().astimezone(tz)

    for module in (app, live_inputs, observation_ingress, plan_api, planning):
        monkeypatch.setattr(module, "datetime", Clock)
