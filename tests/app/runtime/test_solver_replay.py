"""Verify local one-shot capture and replay with independently generated solver inputs."""

import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from os import environ
from pathlib import Path

import pytest

from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
from open_energy_planner.contracts.model import TariffEvidence
from open_energy_planner.installation.valuation import derive
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import (
    FinancialTolerance,
    SolveOptions,
    SolveResult,
    Status,
    Strategy,
)
from open_energy_planner.runtime.diagnostics.solver_replay import (
    CAPTURE_ARM,
    CAPTURE_FILE,
    CAPTURE_NEXT,
    LocalSolveCapture,
    ReplayInput,
    read_capture,
    replay,
    restore_problem,
)
from open_energy_planner.storage.adapters.lifecycle import files
from tests.app.planning.test_ev_fallback import snapshot


@pytest.mark.parametrize("startup_delay_s", [0, 60])
def test_restore_archived_ev_startup_delay(startup_delay_s):
    """Replay sparse EV evidence and preserve a recorded startup delay."""
    original = snapshot()
    (charging,) = original.problem.ev_work
    problem = replace(
        original.problem, ev_work=(replace(charging, startup_delay_s=startup_delay_s),)
    )
    archived = replace(original, problem=problem).record()["problem"]
    assert ("startup_delay_s" in archived["ev_work"][0]) is bool(startup_delay_s)
    assert restore_problem(archived) == problem


@pytest.mark.parametrize("after_replacement", [False, True])
def test_capture_identity_follows_visible_replacement(monkeypatch, tmp_path, after_replacement):
    """Keep the original identity on write failure and return the new ID after replacement."""
    store = LocalSolveCapture(tmp_path)
    primary = (snapshot().problem, SolveOptions(120), 125)
    result = SolveResult(Status.NO_CANDIDATE, None, "native_time_limit", 0, 0, None)
    store.schedule("next")
    original_id = store.store(primary, result)
    assert original_id
    atomic_json = files.atomic_json

    def fail_write(target, document, **options):
        if after_replacement:
            atomic_json(target, document, **options)
            raise files.BootstrapDurabilityError("synthetic directory flush failure")
        raise OSError("synthetic replacement failure")

    monkeypatch.setattr(files, "atomic_json", fail_write)
    store.schedule("next")
    capture_id = store.store(primary, result)
    record = json.loads((tmp_path / CAPTURE_FILE).read_bytes())
    if after_replacement:
        assert capture_id and capture_id != original_id
        assert record["capture_id"] == capture_id
    else:
        assert capture_id is None
        assert record["capture_id"] == original_id


def test_replay_dispatches_the_tolerance_restored_for_each_lane(monkeypatch, tmp_path):
    """Use each capture lane's own limit and tolerance when dispatching a replay."""
    problem = snapshot().problem
    base = uncontrolled_snapshot(snapshot()).problem
    inputs = ReplayInput(
        problem, SolveOptions(120, financial_tolerance=FinancialTolerance(0.7, 0.9)), 125
    )
    alternative = ReplayInput(
        base, SolveOptions(30, financial_tolerance=FinancialTolerance(0.1, 0.2)), 35
    )
    result = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    (tmp_path / CAPTURE_ARM).touch()
    LocalSolveCapture(tmp_path).store(
        (problem, inputs.options, inputs.timeout_s),
        result,
        base=(base, alternative.options, alternative.timeout_s),
        base_reason=result.stop_reason,
    )
    dispatched = []

    async def solve(_solver, problem, **options):
        dispatched.append((problem, options["financial_tolerance"]))
        return result

    monkeypatch.setattr(ProcessSolver, "solve", solve)
    for lane in read_capture(tmp_path / CAPTURE_FILE):
        assert asyncio.run(replay(lane)) == result
    assert dispatched == [
        (problem, inputs.options.financial_tolerance),
        (base, alternative.options.financial_tolerance),
    ]


def test_replay_round_trips_both_exact_lanes_and_only_creates_one_local_file(monkeypatch, tmp_path):
    """Preserve post-horizon tariff evidence and run the actual fallback in a spawned child."""
    original = snapshot()
    last = original.problem.intervals[-1]
    end = last.start + timedelta(hours=last.duration_h)
    tariff = TariffEvidence(
        end,
        end + timedelta(hours=1),
        0.1,
        0.2,
        0.3,
        "published",
        60,
        "source",
        "price",
        "contract",
        0,
    )
    problem = replace(original.problem, terminal_valuations=derive(original.problem, (tariff,)))
    original = replace(original, problem=problem)
    base = uncontrolled_snapshot(original).problem
    tolerance = FinancialTolerance(0.25, 0.5)
    inputs = ReplayInput(problem, SolveOptions(120, financial_tolerance=tolerance), 150)
    alternative = ReplayInput(base, SolveOptions(30, financial_tolerance=tolerance), 60)
    result = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    capture = LocalSolveCapture(tmp_path)
    capture.store((problem, inputs.options, inputs.timeout_s), result)
    assert not list(tmp_path.iterdir())
    (tmp_path / CAPTURE_ARM).touch()
    solver = ProcessSolver(solve_capture=capture)
    run = solver._run

    def stop_controlled(dispatched, strategy, **options):
        """Inject the EV stop while running the base through its real subprocess."""
        if dispatched is problem:
            return result
        assert dispatched is base and strategy is Strategy.COST
        assert options["financial_tolerance"] == tolerance
        return run(dispatched, strategy, **options)

    monkeypatch.setattr(solver, "_run", stop_controlled)
    selected, attempt = asyncio.run(
        solver.solve_with_ev_fallback(problem, base, financial_tolerance=tolerance)
    )
    assert attempt.used
    assert selected.status is Status.OPTIMAL
    path = tmp_path / CAPTURE_FILE
    assert list(tmp_path.iterdir()) == [path]
    assert read_capture(path) == (inputs, alternative)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["primary_reason"] == "ev_service_time_limit"
    assert record["base_reason"] == "optimal"
    captured = path.read_bytes()
    capture.store((problem, inputs.options, inputs.timeout_s), result)
    assert path.read_bytes() == captured
    assert [flow.grid_import for flow in selected.plan.flows] == [3, 4]
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "open_energy_planner.runtime.diagnostics.solver_replay",
            path.name,
            "--base",
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")},
        timeout=40,
        check=True,
    )
    assert "Local solver replay completed. Status: optimal." in cli.stdout + cli.stderr
    for lane in ("primary", "base"):
        saved_tolerance = record[lane]["options"].pop("financial_tolerance")
        path.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(KeyError, match="financial_tolerance"):
            read_capture(path)
        record[lane]["options"]["financial_tolerance"] = saved_tolerance


def test_solver_capture_receives_the_dispatched_problem_and_limits(monkeypatch, tmp_path):
    """Bind the compiled failed input and actual worker settings through the production solver port."""
    problem = snapshot().problem
    lane = ProcessSolver(15, 10, solve_capture=LocalSolveCapture(tmp_path))
    (tmp_path / CAPTURE_ARM).touch()

    def stop(dispatched, strategy):
        """Return synthetic failure while checking exact typed dispatch and strategy."""
        assert dispatched is problem
        assert strategy is Strategy.CONSUMPTION
        return SolveResult(Status.NO_CANDIDATE, None, "reserve_recovery_time_limit", 0, 0, None)

    monkeypatch.setattr(lane, "_run", stop)
    asyncio.run(lane.solve(problem, strategy=Strategy.CONSUMPTION))
    assert read_capture(tmp_path / CAPTURE_FILE) == (
        ReplayInput(problem, SolveOptions(10, Strategy.CONSUMPTION), 15),
        None,
    )


def test_failure_capture_marker_survives_the_general_marker(tmp_path):
    """Arming both markers reserves two distinct one-shot captures."""
    inputs = (snapshot().problem, SolveOptions(120), 125)
    failure = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    capture = LocalSolveCapture(tmp_path)
    (tmp_path / CAPTURE_NEXT).touch()
    (tmp_path / CAPTURE_ARM).touch()

    next_id = capture.store(inputs, failure)
    assert next_id
    assert not (tmp_path / CAPTURE_NEXT).exists()
    assert (tmp_path / CAPTURE_ARM).exists()
    failure_id = capture.store(inputs, failure)
    assert failure_id and failure_id != next_id
    assert not (tmp_path / CAPTURE_ARM).exists()
    assert json.loads((tmp_path / CAPTURE_FILE).read_bytes())["capture_id"] == failure_id
    assert capture.store(inputs, failure) is None


def test_rejected_base_capture_preserves_native_stop_reason(monkeypatch, tmp_path):
    """Keep the real base solver stop distinct from an independent rejection."""
    original = snapshot()
    primary = original.problem
    fallback = uncontrolled_snapshot(original).problem
    worker = ProcessSolver(solve_capture=LocalSolveCapture(tmp_path))
    native = worker._run
    failure = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)

    def run(problem, strategy, **options):
        """Stop the primary and let the native worker solve the base."""
        return failure if problem is primary else native(problem, strategy, **options)

    async def reject(result):
        """Decline a real native base candidate before it can be selected."""
        assert result.status is Status.OPTIMAL and result.plan is not None
        return False

    monkeypatch.setattr(worker, "_run", run)
    (tmp_path / CAPTURE_ARM).touch()
    selected, attempt = asyncio.run(
        worker.solve_with_ev_fallback(primary, fallback, check_fallback=reject)
    )
    assert selected.stop_reason == "ev_service_time_limit"
    assert not attempt.used
    assert attempt.fallback_reason == "candidate_rejected"
    captured = json.loads((tmp_path / CAPTURE_FILE).read_bytes())
    assert captured["capture_id"] == selected.capture_id
    assert captured["base_reason"] == "optimal"


@pytest.mark.parametrize("with_buffer", [False, True])
def test_replay_restores_thermal_work_with_or_without_a_buffer(tmp_path, with_buffer):
    """Ordinary and coupled thermal work both resolve their nested runtime types."""
    from open_energy_planner.appliances.thermal.model import BufferMode, BufferWork
    from tests.app.thermal.test_thermal_solver import problem, work

    buffer = BufferWork(40, 35, 55, 1, 15, 0, 3000, 2000, 3, 3) if with_buffer else None
    from open_energy_planner.runtime.diagnostics.solver_replay import restore_problem

    heater = work(3, buffer=buffer)
    if with_buffer:
        heater = replace(
            heater,
            state_at=heater.ready_at,
            initially_heating=True,
            continuation_mode=BufferMode.USE,
            continuation_until=heater.ready_at + timedelta(minutes=3),
        )
    original = problem(heater)
    (tmp_path / CAPTURE_ARM).touch()
    options = SolveOptions(120, Strategy.COST)
    result = SolveResult(Status.NO_CANDIDATE, None, "native_time_limit", 0, 0, None)
    LocalSolveCapture(tmp_path).store((original, options, 125), result)
    capture = tmp_path / CAPTURE_FILE
    assert read_capture(capture) == (ReplayInput(original, options, 125), None)
    if not with_buffer:
        archived = json.loads(capture.read_bytes())["primary"]["problem"]
        for row in archived["thermal_work"]:
            del row["continuation_mode"], row["continuation_until"]
        assert restore_problem(archived) == original


def test_replay_rejects_mismatched_build_and_oversized_input(tmp_path):
    """Refuse capture files outside the app identity and size boundary before solving."""
    path = tmp_path / CAPTURE_FILE
    path.write_text('{"build": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="another app build"):
        read_capture(path)
    path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="too large"):
        read_capture(path)


@pytest.mark.parametrize(
    ("field_path", "value"),
    [
        pytest.param(("timeout_s",), True, id="boolean-timeout"),
        pytest.param(("options", "strategy"), 1, id="numeric-strategy"),
    ],
)
def test_replay_rejects_an_invalid_scalar_in_a_same_build_capture(tmp_path, field_path, value):
    """Reject wrong JSON types after a matching build admits the input to typed replay."""
    problem = snapshot().problem
    inputs = ReplayInput(problem, SolveOptions(10, Strategy.COST), 15)
    failure = SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None)
    (tmp_path / CAPTURE_ARM).touch()
    LocalSolveCapture(tmp_path).store((problem, inputs.options, inputs.timeout_s), failure)
    path = tmp_path / CAPTURE_FILE
    assert read_capture(path) == (inputs, None)

    record = json.loads(path.read_text(encoding="utf-8"))
    owner = record["primary"]
    for field in field_path[:-1]:
        owner = owner[field]
    owner[field_path[-1]] = value
    path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(ValueError, match="^Invalid local solver input value$"):
        read_capture(path)


@pytest.mark.planner_scenario
def test_exported_capture_replays_compiled_contract_in_clean_directory(tmp_path, monkeypatch):
    """Use only the portable JSON to recreate validated 0.116 EUR of export revenue.

    The single kWh earns EUR 0.10 plus (100 - 99.60) * 0.04 = EUR 0.016.
    Design X07 in design/PLANNER-SCENARIOS.md specifies the frozen inputs.
    """
    from open_energy_planner.installation.validation import validate
    from open_energy_planner.optimization.domain import Interval
    from tests.app.contract.test_contract_bonuses import measured_inputs, rule
    from tests.app.contract.test_contract_prices import NOW, Future, contract, input_source

    installation = tmp_path / "installation"
    installation.mkdir()
    config, report, book = measured_inputs()
    inputs = input_source(
        installation,
        rules=replace(contract(buy="0.31", sell="0.10"), bonuses=(rule(),)),
        future=Future(
            (
                Interval(NOW, 0.25, 999, 999, pv_kwh=1),
                Interval(NOW + timedelta(minutes=15), 0.25, 999, 999),
            )
        ),
    )
    inputs.counters = lambda: book
    problem = inputs.current(config, NOW, report=report).problem
    store = LocalSolveCapture(installation)
    store.schedule("failure")
    stop = SolveResult(Status.NO_CANDIDATE, None, "native_time_limit", 0, 0, None)
    assert store.store((problem, SolveOptions(120), 125), stop)

    clean = tmp_path / "fresh"
    clean.mkdir()
    exported = clean / "export.json"
    exported.write_bytes((installation / CAPTURE_FILE).read_bytes())
    (installation / CAPTURE_FILE).unlink()
    replayed, fallback = read_capture(exported)
    assert fallback is None
    assert replayed.problem == problem
    assert replayed.problem.intervals[0].buy_price == 0.31
    assert replayed.problem.intervals[0].sell_price == 0.10
    assert replayed.problem.export_bonuses[0].initial_kwh == 99.6

    monkeypatch.chdir(clean)
    result = asyncio.run(replay(replayed))
    assert result.status == Status.OPTIMAL, result.stop_reason
    costs = validate(replayed.problem, result.plan)
    assert [flow.grid_export for flow in result.plan.flows] == pytest.approx((1, 0), abs=1e-6)
    assert costs.export_income == pytest.approx(0.10, abs=1e-6)
    assert costs.bonus_income == pytest.approx(0.016, abs=1e-6)
    assert costs.cash_cost == pytest.approx(-0.116, abs=1e-6)
    assert list(clean.iterdir()) == [exported]


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    "incident", ["unreachable-grid-load", "night-curtailment", "negative-price-ev"]
)
def test_solver_capture_incident_corpus_has_independent_expected_behavior(tmp_path, incident):
    """Replay synthetic reproductions for three distinct failure modes without installation data.

    Check infeasible load, daylight-only curtailment and capped EV charging.
    The arithmetic for each outcome is documented in _incident_inputs.
    """
    inputs = _incident_inputs(incident)
    store = LocalSolveCapture(tmp_path)
    store.schedule("failure")
    stop = SolveResult(Status.NO_CANDIDATE, None, "native_time_limit", 0, 0, None)
    assert store.store((inputs, SolveOptions(120), 125), stop)
    path = tmp_path / CAPTURE_FILE
    saved = path.read_bytes()
    recovered, base = read_capture(path)
    assert base is None
    outcome = asyncio.run(replay(recovered))
    assert path.read_bytes() == saved

    if incident == "unreachable-grid-load":
        assert outcome.status == Status.INFEASIBLE
        assert outcome.plan is None
        return

    from open_energy_planner.installation.validation import validate

    assert outcome.status == Status.OPTIMAL, outcome.stop_reason
    plan = outcome.plan
    costs = validate(recovered.problem, plan)
    if incident == "night-curtailment":
        assert [flow.solar[0].enabled for flow in plan.flows] == [True, False]
        assert costs.cash_cost == pytest.approx(0, abs=1e-6)
    else:
        stored = sum(flow.ev[0].stored_kwh for flow in plan.flows)
        imported = sum(flow.grid_import for flow in plan.flows)
        assert stored == pytest.approx(0.5, abs=1e-6)
        assert imported == pytest.approx(0.5, abs=1e-6)
        assert costs.cash_cost == pytest.approx(-0.15, abs=1e-6)


def _incident_inputs(incident):
    """Build portable small inputs independently from any production capture.

    The three outcomes follow design/PLANNER-SCENARIOS.md X09. A 2 kWh load
    exceeds the quarter's 4 kW * 0.25 h import allowance. Only the daylight
    quarter produces PV and curtailing it avoids the negative export price.
    A 10 kWh EV at 0% needs 0.50 kWh to reach 5%, costing EUR -0.15.
    """
    from open_energy_planner.appliances.ev.model import EVWork, refine
    from tests.app.solver_regression.cases import START, installation, intervals

    if incident == "unreachable-grid-load":
        return installation(intervals((0.2,), (0,), load=2))
    if incident == "night-curtailment":
        dark, daylight = intervals((0.2, 0.2), (-0.2, -0.2), pv=1)
        return installation((replace(dark, pv_kwh=0), daylight), can_curtail=True)
    car = EVWork(
        "session",
        "point",
        "vehicle",
        START,
        START + timedelta(minutes=30),
        10,
        0,
        5,
        0,
        4000,
        "variable",
        ((4000, 100),),
    )
    return refine(installation(intervals((-0.3, -0.2), (0, 0))), (car,))
