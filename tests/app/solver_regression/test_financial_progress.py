"""Financial telemetry is bounded, honest and cannot replace or block independently checked plans."""

from dataclasses import replace
from random import Random
from time import perf_counter
from types import SimpleNamespace

import highspy
import pytest

from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.highs.progress import FinancialProgress
from open_energy_planner.optimization.adapters.highs.recovery import RESERVE_PRIORITY_TOLERANCE_KWH
from open_energy_planner.optimization.adapters.highs.solver import _prepare_financial_search
from open_energy_planner.optimization.domain import (
    FinancialTolerance,
    SolveOptions,
    SolvePhase,
    Status,
)
from tests.app.solver_regression.cases import CORE


def test_progress_preserves_first_latest_and_real_zero_without_infinite_bounds():
    """Retain zero as a candidate and unknown bounds as null, compacting intermediate observations."""
    progress = FinancialProgress(perf_counter())
    progress.record(float("inf"), -1, 0)
    progress.record(1e30, -1, 0)
    assert progress.samples == []
    progress.record(0, -1e30, 1)
    progress.record(0, float("inf"), 2)
    assert len(progress.samples) == 1
    for sample_index in range(1, 1000):
        progress.record(-sample_index / 1000, -1, sample_index + 1)
    assert len(progress.samples) <= 256
    assert progress.samples[0].objective == 0
    assert progress.samples[0].best_bound is None
    assert progress.samples[-1].objective == -0.999
    assert progress.first_candidate_seconds is None


def test_callback_faults_do_not_escape_and_final_fallback_is_not_a_first_candidate():
    """Broken native event payloads remain telemetry failures, never solver failures or fake timings."""
    progress = FinancialProgress(perf_counter())
    progress.observe(None)
    progress.record(-0.28, -0.28, 3)
    assert progress.first_candidate_seconds is None
    progress.observe(
        SimpleNamespace(data_out=SimpleNamespace(mip_primal_bound=-0.3, mip_dual_bound=-0.4))
    )
    assert progress.first_candidate_seconds is not None


def test_only_strict_financial_improvements_checkpoint_complete_candidates():
    """Keep the first and better plans while bound-only changes remain telemetry."""
    retained = []
    progress = FinancialProgress(
        perf_counter(),
        checkpoint=lambda values, sample, _first: retained.append((values, sample.objective)),
    )

    def event(objective, bound, values):
        """Supply the same evidence shape as a native MIP callback."""
        return SimpleNamespace(
            data_out=SimpleNamespace(
                mip_primal_bound=objective, mip_dual_bound=bound, mip_solution=values
            )
        )

    progress.observe_improvement(event(9, 0, (1, 0)))
    progress.observe(event(9, 2, (1, 0)))
    progress.observe_improvement(event(9, 3, (0, 1)))
    progress.observe_improvement(event(8, 3, (1, 1)))
    assert retained == [((1, 0), 9), ((1, 1), 8)]
    assert len(progress.samples) == 4


def test_a_later_search_cannot_replace_the_primary_financial_checkpoint(monkeypatch):
    """Run the real primary solve and emulate a better number under a different objective."""
    from open_energy_planner.optimization.adapters.highs import solver

    callbacks = []
    saved = []
    native_subscribe = FinancialProgress.subscribe

    def subscribe(progress, native):
        """Keep the original callback and expose it to the comparison probe."""
        callbacks.append(progress)
        native_subscribe(progress, native)

    def compare(model, primary_result, _deadline, _solving):
        """Emit an apparent improvement after the primary objective has ended."""
        assert saved
        event = SimpleNamespace(
            data_out=SimpleNamespace(
                mip_primal_bound=-100,
                mip_dual_bound=-101,
                mip_solution=model.context.native.getSolution().col_value,
            )
        )
        saved_count = len(saved)
        callbacks[0].observe_improvement(event)
        assert len(saved) == saved_count
        return primary_result

    monkeypatch.setattr(FinancialProgress, "subscribe", subscribe)
    monkeypatch.setattr(solver, "compare_timing", compare)
    result = HighsSolver(checkpoint_candidate=saved.append).solve(CORE[0].problem)
    assert result.status == Status.OPTIMAL
    assert validate(CORE[0].problem, saved[-1].candidate.plan).objective == pytest.approx(-0.28)


@pytest.mark.parametrize("broken", [False, True])
def test_native_progress_leaves_independent_negative_cost_and_budget_unchanged(monkeypatch, broken):
    """Buying at 0.12 and selling at 0.40 retains the independent -0.28 result with broken telemetry."""
    if broken:
        monkeypatch.setattr(FinancialProgress, "observe", lambda *_: None)
    phases = []
    result = HighsSolver(observe_progress=phases.append).solve(
        CORE[0].problem, SolveOptions(time_limit_s=7)
    )
    native_reports = [
        report.financial_candidate_seen for report in phases if report.phase == SolvePhase.FINANCIAL
    ]
    assert native_reports == ([False] if broken else [False, True])
    assert result.status == Status.OPTIMAL
    assert validate(CORE[0].problem, result.plan).objective == pytest.approx(-0.28)
    assert result.time_limit_seconds == 7
    assert result.progress[-1].objective == pytest.approx(-0.28)
    assert result.financial_started_seconds >= result.build_seconds
    if broken:
        assert result.first_candidate_seconds is None
    else:
        assert result.first_candidate_seconds is not None
        assert result.first_candidate_seconds >= result.financial_started_seconds
        assert result.first_candidate_seconds == result.progress[0].elapsed_seconds


@pytest.mark.parametrize("tolerance", [None, FinancialTolerance(0.25, 1)])
def test_financial_telemetry_begins_only_after_proved_reserve(monkeypatch, tolerance):
    """Use the real native stages and verify the money result after restoring a 0.25 kWh reserve."""
    base = CORE[0].problem
    unit = base.batteries[0]
    battery = replace(unit.battery, minimum_kwh=0.25, recover_reserve=True)
    problem = replace(base, batteries=(replace(unit, battery=battery),))
    phases = []
    native_run, subscribe = highspy.Highs.run, FinancialProgress.subscribe

    def gaps(native):
        """Read the native absolute and relative gaps in order at a solver-stage boundary."""
        return tuple(native.getOptionValue(option)[1] for option in ("mip_abs_gap", "mip_rel_gap"))

    def run(native):
        """Record precision at each actual native run."""
        phases.append(("run", gaps(native)))
        return native_run(native)

    def observe_start(progress, native):
        """Leave native callbacks intact and capture their stage boundary."""
        phases.append(("subscribe", gaps(native)))
        subscribe(progress, native)

    monkeypatch.setattr(highspy.Highs, "run", run)
    monkeypatch.setattr(FinancialProgress, "subscribe", observe_start)
    result = HighsSolver().solve(problem, SolveOptions(financial_tolerance=tolerance))
    assert result.status == Status.OPTIMAL
    expected = (0, 0.005) if tolerance is None else (0.25, 0.01)
    assert phases == [
        ("run", (RESERVE_PRIORITY_TOLERANCE_KWH, 0)),
        ("subscribe", expected),
        ("run", expected),
    ]
    objective = validate(problem, result.plan).objective
    if tolerance is None:
        assert objective == pytest.approx(-0.18)
    else:
        # An exact proven optimum can have a tiny negative floating-point gap.
        assert -1e-12 <= objective - result.best_bound <= tolerance.absolute
    assert result.plan.flows[-1].batteries[0].end_kwh >= 0.25 - RESERVE_PRIORITY_TOLERANCE_KWH
    assert result.progress[-1].objective == pytest.approx(objective)
    assert result.progress[0].elapsed_seconds >= result.financial_started_seconds


@pytest.mark.parametrize(
    ("offset", "tolerance", "dominant"),
    [
        (4.681, FinancialTolerance(0.006, 0.0001), "absolute"),
        (100, FinancialTolerance(0.001, 0.01), "relative"),
        (-100, FinancialTolerance(0.001, 0.01), "relative"),
    ],
)
def test_native_financial_stop_uses_larger_gap(offset, tolerance, dominant):
    """Stop with a nonzero certified gap at either threshold, including a zero-cost candidate."""
    rng = Random(13)
    native = highspy.Highs()
    native.setOptionValue("output_flag", False)
    native.setOptionValue("threads", 1)
    weights = [rng.randrange(10, 100) for _ in range(120)]
    values = [rng.randrange(10, 100) * 0.001 for _ in weights]
    chosen = native.addBinaries(len(weights))
    native.addConstr(
        native.qsum(weight * item for weight, item in zip(weights, chosen, strict=True))
        <= sum(weights) // 2
    )
    native.setObjective(
        offset - native.qsum(value * item for value, item in zip(values, chosen, strict=True))
    )
    started = perf_counter()
    assert _prepare_financial_search(native, started + 5, tolerance)
    native.run()
    assert native.getModelStatus() == highspy.HighsModelStatus.kOptimal
    info = native.getInfo()
    gap = info.objective_function_value - info.mip_dual_bound
    relative_amount = abs(info.objective_function_value) * tolerance.relative_percent / 100
    if dominant == "absolute":
        assert info.objective_function_value == pytest.approx(0)
        assert relative_amount < gap <= tolerance.absolute
    else:
        assert tolerance.absolute < gap <= relative_amount


@pytest.mark.parametrize(
    ("fault", "reason"), [("limit", "adapter_error:ValueError"), ("run", "native_run_error")]
)
def test_financial_native_failure_never_returns_a_partial_candidate(monkeypatch, fault, reason):
    """Distinguish rejected gap settings from a failing native financial search."""
    original_option = highspy.Highs.setOptionValue
    phases = []

    def set_option(native, name, value):
        """Reject the requested monetary gap after the native priority defaults."""
        if fault == "limit" and (name, value) == ("mip_abs_gap", 0.25):
            return highspy.HighsStatus.kError
        return original_option(native, name, value)

    def run(_native):
        """Inject a native error only when financial search is about to start."""
        assert fault == "run" and phases[-1].phase == SolvePhase.FINANCIAL
        return highspy.HighsStatus.kError

    monkeypatch.setattr(highspy.Highs, "setOptionValue", set_option)
    monkeypatch.setattr(highspy.Highs, "run", run)
    outcome = HighsSolver(observe_progress=phases.append).solve(
        CORE[0].problem, SolveOptions(financial_tolerance=FinancialTolerance(0.25, 0.5))
    )
    assert outcome.status is Status.ERROR
    assert outcome.stop_reason == reason
    assert outcome.plan is None
    assert outcome.best_bound is None


def test_broken_sample_collection_does_not_reject_native_candidate(monkeypatch):
    """Callback and terminal sample failures leave the real -0.28 candidate independently valid."""

    def fail_sample(*_arguments):
        """Inject a collector failure after native solving rather than changing the model."""
        raise ValueError("Simulated telemetry failure")

    monkeypatch.setattr(FinancialProgress, "record", fail_sample)
    result = HighsSolver().solve(CORE[0].problem)
    assert result.status == Status.OPTIMAL
    assert validate(CORE[0].problem, result.plan).objective == pytest.approx(-0.28)
    assert result.progress == ()
    assert result.first_candidate_seconds is None


@pytest.mark.parametrize("case", CORE, ids=lambda case: case.name)
def test_financial_progress_preserves_native_objective_units(case):
    """Hand-derived spread, negative prices and terminal-stock values retain the same currency objective."""
    result = HighsSolver().solve(case.problem)
    assert result.status == Status.OPTIMAL
    assert result.progress[-1].objective == pytest.approx(float(case.objective))
    assert validate(case.problem, result.plan).objective == pytest.approx(float(case.objective))
