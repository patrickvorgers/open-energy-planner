"""Bounded native worker process. No solver execution on the HTTP/HA event loop."""

import asyncio
import multiprocessing
from dataclasses import replace
from os import environ
from time import monotonic

from open_energy_planner.optimization.domain import (
    DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    SolveOptions,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
    Strategy,
)

WORKER_OVERHEAD_SECONDS = 5
DEFAULT_WORKER_TIMEOUT_SECONDS = DEFAULT_SOLVER_TIME_LIMIT_SECONDS + WORKER_OVERHEAD_SECONDS
GRACEFUL_JOIN_SECONDS = 0.2
TERMINATE_JOIN_SECONDS = 1
WORKER_STOP_POLL_SECONDS = 0.2


def configure_worker_threads():
    """Bound numerical libraries inside each isolated native child before their imports."""
    for name in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "BLIS_NUM_THREADS",
    ):
        environ[name] = "1"


def solve_in_child(
    problem, sender, solver_time_limit, strategy=Strategy.COST, battery_directions=()
):
    """Run whole-watt HiGHS optimization in a spawned child with bounded numeric thread counts."""

    def report(progress):
        """Send bounded diagnostic evidence without changing the solver outcome."""
        try:
            sender.send(progress)
        except OSError:
            return

    try:
        report(SolveProgress(SolvePhase.WORKER_STARTUP))
        configure_worker_threads()
        from open_energy_planner.optimization.adapters.highs import HighsSolver

        result = HighsSolver(observe_progress=report).solve(
            problem, SolveOptions(solver_time_limit, strategy, battery_directions)
        )
        report(SolveProgress(SolvePhase.RESULT_RETURN, result.plan is not None))
        sender.send(result)
    finally:
        sender.close()


class ProcessSolver:
    """Isolate native optimization behind a timed child process and asynchronous solver port."""

    def __init__(
        self,
        timeout_s=DEFAULT_WORKER_TIMEOUT_SECONDS,
        solver_time_limit_s=DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    ):
        """Set positive parent/solver deadlines in seconds. The parent also bounds worker transport."""
        self.timeout_s, self.solver_time_limit_s = timeout_s, solver_time_limit_s
        if timeout_s <= 0 or solver_time_limit_s <= 0:
            raise ValueError("Worker deadlines must be positive")

    async def solve(self, problem, *, strategy=Strategy.COST, **hints):
        """Offload child-process orchestration to a thread instead of blocking the event loop."""
        return await asyncio.to_thread(self._run, problem, strategy, **hints)

    async def solve_with_ev_fallback(self, problem, fallback, *, strategy=Strategy.COST, **hints):
        """Use separate bounded children so the primary keeps its whole solver budget."""
        return await asyncio.to_thread(
            self._run_with_ev_fallback, problem, fallback, strategy, hints
        )

    def _run_with_ev_fallback(self, problem, fallback, strategy, hints):
        """Attempt one conservative retry only after an eligible EV stop."""
        from open_energy_planner.appliances.ev.fallback import (
            EV_FALLBACK_BUDGET_SECONDS,
            EV_FALLBACK_REASONS,
            EVFallbackAttempt,
        )

        start = monotonic()
        primary = self._run(problem, strategy, **hints)
        if primary.stop_reason not in EV_FALLBACK_REASONS:
            return primary, None

        fallback_start = monotonic()
        alternative = self._run(
            fallback,
            strategy,
            timeout_s=EV_FALLBACK_BUDGET_SECONDS + WORKER_OVERHEAD_SECONDS,
            solver_time_limit_s=EV_FALLBACK_BUDGET_SECONDS,
        )
        attempt = EVFallbackAttempt(
            primary.stop_reason,
            fallback_start - start,
            self.solver_time_limit_s,
            alternative.stop_reason,
            monotonic() - fallback_start,
            EV_FALLBACK_BUDGET_SECONDS,
            alternative.plan is not None,
            alternative.timeout_progress,
        )
        return (alternative if attempt.used else primary), attempt

    def _run(
        self,
        problem,
        strategy=Strategy.COST,
        *,
        timeout_s=None,
        solver_time_limit_s=None,
        battery_directions=(),
    ):
        """Use the shared bounded child lifecycle and retain the existing solver failure contract."""
        last_progress = None

        def remember(progress):
            """Carry a native candidate observation forward even if the worker entered another phase."""
            nonlocal last_progress
            if last_progress is not None and last_progress.financial_candidate_seen:
                progress = replace(progress, financial_candidate_seen=True)
            last_progress = progress

        try:
            result = run_child(
                solve_in_child,
                problem,
                timeout_s or self.timeout_s,
                solver_time_limit_s or self.solver_time_limit_s,
                strategy,
                *((battery_directions,) if battery_directions else ()),
                on_progress=remember,
            )
            if not isinstance(result, SolveResult):
                raise ValueError("Invalid worker result")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
            return result
        except TimeoutError:
            return SolveResult(
                Status.ERROR, None, "worker_timeout", 0, 0, None, timeout_progress=last_progress
            )
        except (OSError, RuntimeError, ValueError):
            return SolveResult(Status.ERROR, None, "worker_failed", 0, 0, None)


def _receive_child_result(receiver, timeout_s, cancel, on_progress):
    """Wait for one child result within its deadline and optional cancellation polling interval."""
    deadline = monotonic() + timeout_s
    while True:
        if cancel is not None and cancel.is_set():
            raise RuntimeError("worker_cancelled")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("worker_timeout")
        if not receiver.poll(
            min(remaining, WORKER_STOP_POLL_SECONDS) if cancel is not None else remaining
        ):
            continue
        try:
            message = receiver.recv()
        except EOFError:
            raise RuntimeError("worker_failed") from None
        if isinstance(message, SolveProgress):
            if on_progress is not None:
                on_progress(message)
            continue
        return message


def _join_or_stop_child(process):
    """Start with graceful cleanup and reap any child that still owns native resources."""
    if process.pid is not None:
        process.join(timeout=GRACEFUL_JOIN_SECONDS)
        if process.is_alive():
            process.terminate()
            process.join(timeout=TERMINATE_JOIN_SECONDS)
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


def run_child(target, payload, timeout_s, *options, cancel=None, on_progress=None):
    """Run one trusted local numerical operation, receiving before bounded child cleanup.

    Call only off the event loop. Payloads contain plain domain values, never
    live engines or credentials. Native failure/timeout cannot kill the app.
    Callers validate the returned operation-specific value.
    """
    if cancel is not None and cancel.is_set():
        raise RuntimeError("worker_cancelled")
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=target, args=(payload, sender, *options), daemon=True)
    try:
        process.start()
        sender.close()
        return _receive_child_result(receiver, timeout_s, cancel, on_progress)
    finally:
        sender.close()
        receiver.close()
        _join_or_stop_child(process)
