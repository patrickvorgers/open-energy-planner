"""One native solver lifecycle. No device physics, IO or publication policy."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from math import isfinite
from time import perf_counter

import highspy

from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.optimization.adapters.highs.calibration import prioritize_calibration
from open_energy_planner.optimization.adapters.highs.consumption import prioritize_consumption
from open_energy_planner.optimization.adapters.highs.ere import compare_timing
from open_energy_planner.optimization.adapters.highs.installation import InstallationModelFactory
from open_energy_planner.optimization.adapters.highs.priority_candidate import (
    proved_plan_at_deadline,
    reuse_start_columns,
)
from open_energy_planner.optimization.adapters.highs.progress import FinancialProgress
from open_energy_planner.optimization.adapters.highs.recovery import (
    prioritize_reserve,
    set_time_budget,
)
from open_energy_planner.optimization.domain import (
    FinancialCandidateProgress,
    FinancialTolerance,
    ReserveProofProgress,
    SolveOptions,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
    Strategy,
)

NATIVE_OPTIONS = {
    "threads": 1,
    "random_seed": 0,
    "mip_rel_gap": 0,
    "mip_abs_gap": 0,
    "primal_feasibility_tolerance": 1e-8,
    "mip_feasibility_tolerance": 1e-8,
}
LEGACY_FINANCIAL_TOLERANCE = FinancialTolerance(0, 0.5)


@dataclass(frozen=True)
class SolveDisposition:
    """Map native termination and candidate availability to explicit domain result semantics."""

    status: Status
    reason: str
    use_candidate: bool

    @classmethod
    def from_native(cls, model_status, candidate: bool):
        """Distinguish optimal, interrupted-feasible and no-candidate outcomes without inventing optimality."""
        ms = highspy.HighsModelStatus
        terminal = {
            ms.kOptimal: (Status.OPTIMAL, "optimal"),
            ms.kInfeasible: (Status.INFEASIBLE, "infeasible"),
            ms.kUnbounded: (Status.UNBOUNDED, "unbounded"),
        }
        if model_status in terminal:
            status, reason = terminal[model_status]
            if status == Status.OPTIMAL and not candidate:
                return cls(Status.ERROR, "optimal_without_candidate", False)
            return cls(status, reason, status == Status.OPTIMAL)
        stopped = {
            ms.kTimeLimit: "time_limit",
            ms.kIterationLimit: "iteration_limit",
            ms.kSolutionLimit: "solution_limit",
            ms.kInterrupt: "interrupted",
            ms.kObjectiveBound: "objective_bound",
            ms.kObjectiveTarget: "objective_target",
            ms.kMemoryLimit: "memory_limit",
            ms.kHighsInterrupt: "interrupted",
        }
        if model_status in stopped:
            return cls(
                Status.FEASIBLE if candidate else Status.NO_CANDIDATE,
                stopped[model_status],
                candidate,
            )
        return cls(Status.ERROR, "ambiguous_or_native_error", False)


def _report_progress(observer, phase, financial_candidate_seen=False):
    """Send optional stage evidence through the owning worker, without publishing a plan."""
    if observer is not None:
        observer(SolveProgress(phase, financial_candidate_seen))


def _prioritize_service(model, problem, deadline, observer, *, retain_ev_incumbent=False):
    """Prove reserve and device priorities in order within the shared deadline."""
    _report_progress(observer, SolvePhase.RESERVE)

    def report_reserve(evidence):
        """Publish the latest counters on the existing worker progress channel."""
        observer(ReserveProofProgress(SolvePhase.RESERVE, evidence=evidence))

    if observer is None:
        recovery_issue = prioritize_reserve(model, problem, deadline)
    else:
        recovery_issue = prioritize_reserve(model, problem, deadline, observe=report_reserve)
    if recovery_issue:
        status = {
            "reserve_recovery_infeasible": Status.INFEASIBLE,
            "reserve_recovery_native_error": Status.ERROR,
            "reserve_recovery_invalid_objective": Status.ERROR,
        }.get(recovery_issue, Status.NO_CANDIDATE)
        return (status, recovery_issue), None
    from .thermal import prioritize_service as prioritize_thermal

    _report_progress(observer, SolvePhase.THERMAL)
    thermal_issue = prioritize_thermal(model, problem, deadline)
    if thermal_issue:
        return _device_priority_stop(problem, thermal_issue), None

    from .appliances import prioritize_tasks

    _report_progress(observer, SolvePhase.APPLIANCES)
    appliance_issue = prioritize_tasks(model, problem, deadline)
    if appliance_issue:
        status = {"appliance_admission_infeasible": Status.INFEASIBLE}.get(
            appliance_issue, Status.NO_CANDIDATE
        )
        return (status, appliance_issue), None

    from .ev import prioritize_service as prioritize_ev

    _report_progress(observer, SolvePhase.EV)
    incumbent = None

    def retain(columns):
        nonlocal incumbent
        incumbent = columns

    retain_candidate = retain if retain_ev_incumbent else None
    ev_issue = prioritize_ev(model, problem, deadline, retain=retain_candidate)
    if ev_issue:
        return _device_priority_stop(problem, ev_issue), None
    _report_progress(observer, SolvePhase.CALIBRATION)
    if calibration_issue := prioritize_calibration(
        model, deadline, incumbent=incumbent, retain=retain_candidate
    ):
        return _device_priority_stop(problem, calibration_issue), None
    return None, incumbent


def _device_priority_stop(problem, issue):
    """Preserve native island infeasibility without changing grid-connected stop reasons."""
    if issue.endswith("_infeasible"):
        if problem.islanded:
            return Status.INFEASIBLE, "infeasible"
        issue = issue.removesuffix("_infeasible") + "_unproven"
    return Status.NO_CANDIDATE, issue


def _configure_native(native, problem, time_limit):
    """Choose native presolve for the installation model before solving or replaying it."""
    options = dict(NATIVE_OPTIONS, time_limit=time_limit)
    battery_inverters = {battery.inverter_id for battery in problem.batteries}
    shared_battery_inverter = len(battery_inverters) < len(problem.batteries)
    active_calibration = any(
        unit.calibration_charge
        or unit.calibration_due_at is not None
        or unit.calibration_hold_until is not None
        for unit in problem.batteries
    )
    if active_calibration or (shared_battery_inverter and not problem.ev_work):
        # Full HiGHS 1.16 presolve can misclassify feasible calibration phases.
        # Light presolve also finds a candidate faster for the shared-inverter battery model.
        options["presolve_mode"] = 2
    for key, value in options.items():
        if native.setOptionValue(key, value) != highspy.HighsStatus.kOk:
            raise ValueError(f"Rejected native option: {key}")


def _offer_battery_directions(model, directions):
    """Offer a sparse MIP start to the new model without constraining any variable."""
    if not directions:
        return
    context = model.context
    native = context.native
    try:
        columns = {
            int(context.binding("bat:" + identity).variables["direction"][index]): direction
            for index, identity, direction in directions
        }
        status = native.setSolution(len(columns), list(columns), list(columns.values()))
    except (IndexError, KeyError, RuntimeError, TypeError, ValueError):
        status = highspy.HighsStatus.kError
    if status != highspy.HighsStatus.kOk:
        native.clearSolver()


@dataclass(frozen=True)
class _PriorityRequest:
    """Model and solve policy shared while proving device service priorities."""

    model: object
    problem: object
    options: object
    deadline: float
    observer: object


def _prove_priorities(request):
    """Prove device service and any requested consumption optimum before financial search."""
    model, problem, options = request.model, request.problem, request.options
    deadline, observer = request.deadline, request.observer
    retain_ev_incumbent = options.strategy == Strategy.COST
    stopped, proven_incumbent = _prioritize_service(
        model, problem, deadline, observer, retain_ev_incumbent=retain_ev_incumbent
    )
    if stopped is not None:
        return None, None, stopped
    if problem.monthly_peak is not None:
        from .monthly_peak import prioritize_monthly_peak

        prioritize_monthly_peak(model, problem.monthly_peak, deadline, incumbent=proven_incumbent)
    if options.strategy != Strategy.CONSUMPTION:
        return None, _financial_ev_seed(problem, options, proven_incumbent), None
    _report_progress(observer, SolvePhase.CONSUMPTION)
    optimum, issue = prioritize_consumption(model, problem, deadline)
    if not issue:
        return optimum, None, None
    status = {
        "consumption_infeasible": Status.INFEASIBLE,
        "consumption_native_error": Status.ERROR,
        "consumption_invalid_objective": Status.ERROR,
    }.get(issue, Status.NO_CANDIDATE)
    return None, None, (status, issue)


def _financial_ev_seed(problem, options, incumbent):
    """Keep only the final EV incumbent for a cost solve without later model locks."""
    if options.strategy != Strategy.COST:
        return None
    if not problem.ev_work:
        return None
    if problem.monthly_peak is not None:
        return None
    if any(unit.calibration_due_at is not None for unit in problem.batteries):
        return None
    return incumbent


def _offer_financial_ev_seed(native, incumbent):
    """Keep a valid native start or reoffer the proved EV vector when it is still feasible."""
    reuse_start_columns(native, incumbent)


def _prepare_financial_search(native, deadline, tolerance):
    """Set financial precision only when this round has solver time left."""
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return False
    tolerance = tolerance if tolerance is not None else LEGACY_FINANCIAL_TOLERANCE
    for option, gap in (
        ("mip_abs_gap", tolerance.absolute),
        ("mip_rel_gap", tolerance.relative_percent / 100),
    ):
        if native.setOptionValue(option, gap) != highspy.HighsStatus.kOk:
            raise ValueError("Rejected financial optimality tolerance")
    set_time_budget(native, remaining)
    return True


def _financial_evidence(native):
    """Interpret native candidate status and bound before extracting any model output."""
    info, solution = native.getInfo(), native.getSolution()
    candidate = bool(
        solution.value_valid
        and info.primal_solution_status == highspy.SolutionStatus.kSolutionStatusFeasible
    )
    disposition = SolveDisposition.from_native(native.getModelStatus(), candidate)
    bound = info.mip_dual_bound if info.mip_node_count >= 0 else None
    bound = float(bound) if bound is not None and isfinite(bound) else None
    return disposition, candidate, bound


@dataclass(frozen=True)
class _SolveSummary:
    """Timings and shared evidence passed to financial result assembly."""

    model: object
    build_seconds: float
    solve_seconds: float
    consumption_optimum: object
    progress: object
    financial_started: float
    observer: object


def _financial_result(summary):
    """Extract a proven or feasible candidate and the native bound without assuming optimality."""
    model = summary.model
    native = model.context.native
    disposition, candidate, bound = _financial_evidence(native)
    _report_progress(summary.observer, SolvePhase.RESULT_ASSEMBLY, candidate)
    plan = model.extract() if disposition.use_candidate else None
    if disposition.status == Status.OPTIMAL and bound is None:
        bound = float(native.getObjectiveValue())
    if candidate:
        summary.progress.finish(
            float(native.getObjectiveValue()), bound if bound is not None else float("nan")
        )
    return SolveResult(
        disposition.status,
        plan,
        disposition.reason,
        summary.build_seconds,
        summary.solve_seconds,
        bound,
        summary.consumption_optimum,
        tuple(summary.progress.samples),
        summary.financial_started,
        summary.progress.first_candidate_seconds,
    )


@dataclass(frozen=True)
class _FinancialRun:
    """Carry the proved model, budget and timing evidence into the monetary search."""

    priority: _PriorityRequest
    started: float
    started_at: datetime
    build_seconds: float
    consumption_optimum: float | None
    ev_incumbent: object | None


class HighsSolver:
    """Build and solve an isolated HiGHS model behind the domain solver port."""

    def __init__(self, factory=None, observe_progress=None, checkpoint_candidate=None):
        """Build current installation models, allowing explicit construction fault injection in tests."""
        self.factory = factory if factory is not None else InstallationModelFactory()
        self.observe_progress = observe_progress
        self.checkpoint_candidate = checkpoint_candidate

    def solve(
        self,
        problem: InstallationProblem,
        options: SolveOptions | None = None,
    ) -> SolveResult:
        """Return a candidate and native evidence without publishing device commands.

        Extracted candidates require independent physical and financial validation.
        Known build, native and extraction failures return an error without a
        partial plan. Unproved service priorities also return no candidate.
        Timings and the retained shared preparation/service/search budget are
        seconds. The objective and bound use the problem's contract currency.
        """
        options = options or SolveOptions()
        started_at = datetime.now(UTC)
        return replace(
            self._solve(problem, options, started_at),
            time_limit_seconds=options.time_limit_s,
            started_at=started_at,
        )

    def _solve(
        self,
        problem: InstallationProblem,
        options: SolveOptions,
        started_at: datetime,
    ) -> SolveResult:
        """Return a candidate, termination reason, timings and bound without publishing commands.

        Known build/native/extraction failures return an error without a partial plan.
        Extracted candidates still require independent physical and financial validation.
        The deadline starts on entry and includes model construction. Reserve
        recovery precedes thermal comfort and ending-stock service, appliance
        service, EV service by earliest departure, then scheduled calibration.
        An unproved service stage returns NO_CANDIDATE with its stop reason,
        including ev_service_time_limit, ev_service_error or ev_service_unproven.
        Consumption proves corrected grid-side import within 1 Wh of the minimum
        after reserve recovery, then caps it for the financial solve. Every stage shares the
        deadline. An unproved primary stage returns no candidate and an explicit
        consumption_* stop reason. consumption_optimum_kwh is present only with
        proved primary evidence. FEASIBLE means the financial tie-breaker stopped
        with a candidate, not that either priority was silently relaxed.
        Only the final financial stage uses the configured objective gap.
        Retain the native dual bound even when that tolerance reports optimal.
        """
        started, build_seconds = perf_counter(), 0.0
        observer = self.observe_progress
        try:
            model = self._build_native_model(problem, options, observer)
            build_seconds = perf_counter() - started
            solving = perf_counter()
            deadline = started + options.time_limit_s
            priority = _PriorityRequest(model, problem, options, deadline, observer)
            consumption_optimum, ev_incumbent, stopped = _prove_priorities(priority)
            if stopped is not None:
                status, reason = stopped
                return SolveResult(
                    status, None, reason, build_seconds, perf_counter() - solving, None
                )
            return self._run_financial(
                _FinancialRun(
                    priority,
                    started,
                    started_at,
                    build_seconds,
                    consumption_optimum,
                    ev_incumbent,
                )
            )
        except (RuntimeError, ValueError, TypeError, IndexError, KeyError) as exc:
            # No partial candidate escapes build, native or extraction failures.
            elapsed = perf_counter() - started
            return SolveResult(
                Status.ERROR,
                None,
                f"adapter_error:{type(exc).__name__}",
                build_seconds or elapsed,
                elapsed - build_seconds if build_seconds else 0.0,
                None,
            )

    def _run_financial(self, run):
        """Use the remaining deadline to optimize money on the already locked model."""
        model, problem, options, deadline, observer = (
            run.priority.model,
            run.priority.problem,
            run.priority.options,
            run.priority.deadline,
            run.priority.observer,
        )
        native = model.context.native
        solving = run.started + run.build_seconds
        if not _prepare_financial_search(native, deadline, options.financial_tolerance):
            return proved_plan_at_deadline(
                model, run.build_seconds, solving, run.consumption_optimum, observer
            )
        financial_started = perf_counter() - run.started
        if run.ev_incumbent is not None:
            _offer_financial_ev_seed(native, run.ev_incumbent)
            remaining = deadline - perf_counter()
            if remaining <= 0:
                return proved_plan_at_deadline(
                    model, run.build_seconds, solving, run.consumption_optimum, observer
                )
            set_time_budget(native, remaining)
        progress = FinancialProgress(
            run.started,
            first_observed=lambda: _report_progress(observer, SolvePhase.FINANCIAL, True),
            checkpoint=self._checkpoint(run, financial_started),
        )
        progress.subscribe(native)
        _report_progress(observer, SolvePhase.FINANCIAL)
        run_status = native.run()
        progress.checkpoint = None
        solve_seconds = perf_counter() - solving
        if run_status == highspy.HighsStatus.kError:
            return SolveResult(
                Status.ERROR, None, "native_run_error", run.build_seconds, solve_seconds, None
            )
        result = _financial_result(
            _SolveSummary(
                model,
                run.build_seconds,
                solve_seconds,
                run.consumption_optimum,
                progress,
                financial_started,
                observer,
            )
        )
        if problem.ere_credits and result.plan is not None:
            _report_progress(observer, SolvePhase.ERE_COMPARISON)
        return compare_timing(model, result, deadline, solving)

    def _checkpoint(self, run, financial_started):
        """Create a callback for detaching solutions from the locked financial model."""
        if self.checkpoint_candidate is None:
            return None
        column_count = run.priority.model.context.native.getNumCol()

        def save(values, sample, first_candidate):
            """Detach a complete callback candidate without querying the active native solution."""
            if len(values) != column_count:
                raise ValueError("Incomplete financial candidate")
            result = SolveResult(
                Status.FEASIBLE,
                run.priority.model.extract(values),
                "time_limit",
                run.build_seconds,
                sample.elapsed_seconds - run.build_seconds,
                sample.best_bound,
                consumption_optimum_kwh=run.consumption_optimum,
                progress=(sample,),
                financial_started_seconds=financial_started,
                first_candidate_seconds=first_candidate,
                time_limit_seconds=run.priority.options.time_limit_s,
                started_at=run.started_at,
            )
            self.checkpoint_candidate(
                FinancialCandidateProgress(SolvePhase.FINANCIAL, True, candidate=result)
            )

        return save

    def _build_native_model(self, problem, options, observer):
        """Build the installation and apply native options and optional directions."""
        _report_progress(observer, SolvePhase.MODEL_BUILD)
        model = self.factory.build(problem)
        _configure_native(model.context.native, problem, options.time_limit_s)
        _offer_battery_directions(model, options.battery_directions)
        return model
