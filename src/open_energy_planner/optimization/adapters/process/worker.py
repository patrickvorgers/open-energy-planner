"""Bounded native worker process. No solver execution on the HTTP/HA event loop."""

import asyncio
import multiprocessing
from dataclasses import replace
from os import environ
from threading import Event
from time import monotonic

from open_energy_planner.appliances.ev.fallback import (
    EV_BASE_DELAY_SECONDS,
    EV_FALLBACK_BUDGET_SECONDS,
)
from open_energy_planner.optimization.domain import (
    DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    ReserveProofProgress,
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
    problem,
    sender,
    solver_time_limit,
    strategy=Strategy.COST,
    battery_directions=(),
    financial_tolerance=None,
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
            problem,
            SolveOptions(solver_time_limit, strategy, battery_directions, financial_tolerance),
        )
        report(SolveProgress(SolvePhase.RESULT_RETURN, result.plan is not None))
        sender.send(result)
    finally:
        sender.close()


class _BaseDispatch:
    """Open the base lane only after sustained EV search or an eligible early stop."""

    def __init__(self):
        """Own one event-loop timer and the pending lane's start signal."""
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.stop = Event()
        self.timer = None
        self.closed = False

    def observe(self, progress):
        """Transfer process-worker evidence to the event loop."""
        self.loop.call_soon_threadsafe(self._schedule, progress.phase)

    def _schedule(self, phase):
        """Cancel pending speculative work when the solver leaves EV search."""
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if not self.closed and not self.ready.is_set() and phase is SolvePhase.EV:
            self.timer = self.loop.call_later(EV_BASE_DELAY_SECONDS, self.ready.set)

    def close(self):
        """Prevent queued progress from opening a completed round's base lane."""
        self.closed = True
        self.stop.set()
        self._schedule(None)


class ProcessSolver:
    """Isolate native optimization behind a timed child process and asynchronous solver port."""

    def __init__(
        self,
        timeout_s=DEFAULT_WORKER_TIMEOUT_SECONDS,
        solver_time_limit_s=DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
        *,
        failed_capture=None,
    ):
        """Set positive parent/solver deadlines in seconds. The parent also bounds worker transport."""
        self.timeout_s, self.solver_time_limit_s = timeout_s, solver_time_limit_s
        self.failed_capture = failed_capture
        if timeout_s <= 0 or solver_time_limit_s <= 0:
            raise ValueError("Worker deadlines must be positive")

    async def solve(
        self, problem, *, strategy=Strategy.COST, battery_directions=(), financial_tolerance=None
    ):
        """Offload child-process orchestration to a thread instead of blocking the event loop."""
        hints = {"battery_directions": battery_directions} if battery_directions else {}
        if financial_tolerance is not None:
            hints["financial_tolerance"] = financial_tolerance
        result = await asyncio.to_thread(self._run, problem, strategy, **hints)
        await self._capture_failure(
            problem, strategy, result, battery_directions, financial_tolerance
        )
        return result

    async def solve_with_ev_fallback(
        self,
        problem,
        fallback,
        *,
        strategy=Strategy.COST,
        check_fallback=None,
        battery_directions=(),
        financial_tolerance=None,
    ):
        """Give controlled work priority and prepare a verified reserve lane during slow EV search."""
        from open_energy_planner.appliances.ev.fallback import EVFallbackAttempt, eligible_ev_stop

        hints = {"battery_directions": battery_directions} if battery_directions else {}
        if financial_tolerance is not None:
            hints["financial_tolerance"] = financial_tolerance
        dispatch = _BaseDispatch()
        base = asyncio.create_task(
            self._prepare_fallback(
                fallback, strategy, dispatch, check_fallback, financial_tolerance
            )
        )
        try:
            started = monotonic()
            primary = await asyncio.to_thread(
                self._run, problem, strategy, observe=dispatch.observe, **hints
            )
            primary_seconds = monotonic() - started
            if not eligible_ev_stop(primary):
                await self._capture_failure(
                    problem, strategy, primary, battery_directions, financial_tolerance
                )
                return primary, None

            dispatch.ready.set()
            alternative, fallback_seconds, usable = await base
            attempt = EVFallbackAttempt(
                primary.stop_reason,
                primary_seconds,
                self.solver_time_limit_s,
                "candidate_rejected"
                if alternative.plan is not None and not usable
                else alternative.stop_reason,
                fallback_seconds,
                EV_FALLBACK_BUDGET_SECONDS,
                usable,
                alternative.timeout_progress,
                primary.timeout_progress,
                primary_reserve_proof=primary.reserve_proof,
                fallback_reserve_proof=alternative.reserve_proof,
            )
            if self.failed_capture is not None:
                base_input = (
                    fallback,
                    SolveOptions(
                        EV_FALLBACK_BUDGET_SECONDS,
                        strategy,
                        financial_tolerance=financial_tolerance,
                    ),
                    EV_FALLBACK_BUDGET_SECONDS + WORKER_OVERHEAD_SECONDS,
                )
                await self._capture_failure(
                    problem,
                    strategy,
                    primary,
                    battery_directions,
                    financial_tolerance,
                    base=base_input,
                    base_reason=alternative.stop_reason,
                )
            return (alternative if usable else primary), attempt
        finally:
            dispatch.close()
            if not base.done():
                base.cancel()
            await asyncio.gather(base, return_exceptions=True)

    async def _capture_failure(
        self, problem, strategy, result, battery_directions, financial_tolerance, **alternative
    ):
        """Use the opt-in local recorder only for an unsuccessful controlled solve."""
        if self.failed_capture is None or result.plan is not None:
            return
        inputs = (
            problem,
            SolveOptions(
                self.solver_time_limit_s, strategy, battery_directions, financial_tolerance
            ),
            self.timeout_s,
        )
        await asyncio.to_thread(self.failed_capture.store, inputs, result, **alternative)

    async def _prepare_fallback(self, problem, strategy, dispatch, check, financial_tolerance):
        """Wait for dispatch before spending CPU on the independently checked base."""
        await dispatch.ready.wait()
        started = monotonic()
        result = await asyncio.to_thread(
            self._run,
            problem,
            strategy,
            timeout_s=EV_FALLBACK_BUDGET_SECONDS + WORKER_OVERHEAD_SECONDS,
            solver_time_limit_s=EV_FALLBACK_BUDGET_SECONDS,
            cancel=dispatch.stop,
            **(
                {"financial_tolerance": financial_tolerance}
                if financial_tolerance is not None
                else {}
            ),
        )
        elapsed = monotonic() - started
        usable = result.plan is not None and (check is None or await check(result))
        return result, elapsed, usable

    def _run(
        self,
        problem,
        strategy=Strategy.COST,
        *,
        timeout_s=None,
        solver_time_limit_s=None,
        cancel=None,
        observe=None,
        battery_directions=(),
        financial_tolerance=None,
    ):
        """Use the shared bounded child lifecycle and retain the existing solver failure contract."""
        last_progress = None
        reserve_proof = None

        def remember(progress):
            """Carry a native candidate observation forward even if the worker entered another phase."""
            nonlocal last_progress, reserve_proof
            if isinstance(progress, ReserveProofProgress):
                reserve_proof = progress.evidence
                return
            if last_progress is not None and last_progress.financial_candidate_seen:
                progress = replace(progress, financial_candidate_seen=True)
            last_progress = progress
            if observe is not None:
                observe(progress)

        solver_options = (battery_directions,) if battery_directions else ()
        if financial_tolerance is not None:
            solver_options = (battery_directions, financial_tolerance)
        try:
            result = run_child(
                solve_in_child,
                problem,
                timeout_s or self.timeout_s,
                solver_time_limit_s or self.solver_time_limit_s,
                strategy,
                *solver_options,
                on_progress=remember,
                **({"cancel": cancel} if cancel is not None else {}),
            )
            return _checked_child_result(result, reserve_proof)
        except TimeoutError:
            return SolveResult(
                Status.ERROR,
                None,
                "worker_timeout",
                0,
                0,
                None,
                timeout_progress=last_progress,
                reserve_proof=reserve_proof,
            )
        except (OSError, RuntimeError, ValueError):
            return SolveResult(
                Status.ERROR, None, "worker_failed", 0, 0, None, reserve_proof=reserve_proof
            )


def _checked_child_result(result, reserve_proof):
    """Admit only a solver result and attach independently observed reserve evidence."""
    if not isinstance(result, SolveResult):
        raise ValueError("Invalid worker result")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
    return replace(result, reserve_proof=reserve_proof) if reserve_proof else result


def _receive_child_result(receiver, timeout_s, cancel, on_progress):
    """Drain progress without changing the deadline for the eventual child result."""
    deadline = monotonic() + timeout_s
    while isinstance(message := _await_child_message(receiver, deadline, cancel), SolveProgress):
        if on_progress is not None:
            on_progress(message)
    return message


def _await_child_message(receiver, deadline, cancel):
    """Wait for one message within the existing deadline and optional cancellation interval."""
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
            return receiver.recv()
        except EOFError:
            raise RuntimeError("worker_failed") from None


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
