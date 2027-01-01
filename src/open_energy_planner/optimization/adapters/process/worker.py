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
    EVFallbackAttempt,
    eligible_ev_stop,
)
from open_energy_planner.optimization.domain import (
    DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    FinancialCandidateProgress,
    ReserveProofProgress,
    SolveOptions,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
    Strategy,
)

from .candidate_mailbox import CandidateMailbox

WORKER_OVERHEAD_SECONDS = 30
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


def solve_in_child(problem, sender, options):
    """Run whole-watt HiGHS optimization in a spawned child with bounded numeric thread counts."""

    with CandidateMailbox(sender) as mailbox:
        mailbox.send(SolveProgress(SolvePhase.WORKER_STARTUP))
        configure_worker_threads()
        from open_energy_planner.optimization.adapters.highs import HighsSolver

        result = HighsSolver(
            observe_progress=mailbox.send, checkpoint_candidate=mailbox.offer
        ).solve(problem, options)
        mailbox.send(SolveProgress(SolvePhase.RESULT_RETURN, result.plan is not None))
        mailbox.send(result)


class _BaseDispatch:
    """Open the base lane only after sustained EV search or an eligible early stop."""

    def __init__(self):
        """Own one event-loop timer and the pending lane's start signal."""
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.stop = Event()
        self.timer = None
        self.validation = None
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
        self.ready.set()
        self._schedule(None)
        if self.validation is not None:
            self.validation.cancel()


class _WorkerStop:
    """Combine whole-solver shutdown with optional speculative-lane cancellation."""

    def __init__(self, shutdown, lane):
        """Borrow thread-safe stop signals without exposing event-loop state."""
        self.shutdown, self.lane = shutdown, lane

    def is_set(self):
        """Stop a native child when either owning scope ends."""
        return self.shutdown.is_set() or (self.lane is not None and self.lane.is_set())


def _worker_hints(options):
    """Pass only provided hints across the thread boundary."""
    hints = {"battery_directions": options.battery_directions} if options.battery_directions else {}
    if options.financial_tolerance is not None:
        hints["financial_tolerance"] = options.financial_tolerance
    return hints


def _fallback_attempt(primary, primary_seconds, primary_budget, outcome):
    """Keep actual lane outcomes and separately record independent validation."""
    alternative, fallback_seconds, usable = outcome
    reason = alternative.stop_reason
    if alternative.plan is not None and not usable:
        reason = "candidate_rejected"
    return EVFallbackAttempt(
        primary.stop_reason,
        primary_seconds,
        primary_budget,
        reason,
        fallback_seconds,
        EV_FALLBACK_BUDGET_SECONDS,
        usable,
        alternative.timeout_progress,
        primary.timeout_progress,
        primary_reserve_proof=primary.reserve_proof,
        fallback_reserve_proof=alternative.reserve_proof,
    )


class ProcessSolver:
    """Isolate native optimization behind a timed child process and asynchronous solver port."""

    def __init__(
        self,
        timeout_s=DEFAULT_WORKER_TIMEOUT_SECONDS,
        solver_time_limit_s=DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
        *,
        solve_capture=None,
    ):
        """Set positive parent/solver deadlines in seconds. The parent also bounds worker transport."""
        self.timeout_s, self.solver_time_limit_s = timeout_s, solver_time_limit_s
        self.solve_capture = solve_capture
        self._shutdown = Event()
        if timeout_s <= 0 or solver_time_limit_s <= 0:
            raise ValueError("Worker deadlines must be positive")

    def request_stop(self):
        """Stop both native lanes at their next process-poll boundary during app shutdown."""
        self._shutdown.set()

    def _primary_timeout(self, options):
        """Keep the configured worker transport allowance when the solver budget changes."""
        return self.timeout_s + (options.time_limit_s - self.solver_time_limit_s)

    def _primary_hints(self, options):
        """Send the same primary budget to the native process and its parent watchdog."""
        hints = _worker_hints(options)
        if options.time_limit_s != self.solver_time_limit_s:
            hints.update(
                timeout_s=self._primary_timeout(options), solver_time_limit_s=options.time_limit_s
            )
        return hints

    async def solve(
        self,
        problem,
        *,
        strategy=Strategy.COST,
        battery_directions=(),
        financial_tolerance=None,
        solver_budget_s=None,
        worker_budget_s=None,
    ):
        """Offload child-process orchestration to a thread instead of blocking the event loop."""
        options = SolveOptions(
            solver_budget_s if solver_budget_s is not None else self.solver_time_limit_s,
            strategy,
            battery_directions,
            financial_tolerance,
        )
        hints = self._primary_hints(options)
        if worker_budget_s is not None:
            hints["timeout_s"] = min(worker_budget_s, self._primary_timeout(options))
        result = await asyncio.to_thread(self._run, problem, options.strategy, **hints)
        if self._shutdown.is_set():
            return result
        return await self._capture(problem, options, result, timeout_s=hints.get("timeout_s"))

    async def solve_with_ev_fallback(
        self,
        problem,
        fallback,
        *,
        strategy=Strategy.COST,
        check_fallback=None,
        battery_directions=(),
        financial_tolerance=None,
        solver_budget_s=None,
    ):
        """Give controlled work priority and prepare a verified reserve lane during slow EV search."""
        options = SolveOptions(
            solver_budget_s if solver_budget_s is not None else self.solver_time_limit_s,
            strategy,
            battery_directions,
            financial_tolerance,
        )
        base_options = SolveOptions(
            EV_FALLBACK_BUDGET_SECONDS, options.strategy, financial_tolerance=financial_tolerance
        )
        dispatch = _BaseDispatch()
        base = asyncio.create_task(
            self._prepare_fallback(fallback, base_options, dispatch, check_fallback)
        )
        try:
            started = monotonic()
            primary = await asyncio.to_thread(
                self._run,
                problem,
                options.strategy,
                observe=dispatch.observe,
                **self._primary_hints(options),
            )
            primary_seconds = monotonic() - started
            if self._shutdown.is_set():
                return primary, None
            if not eligible_ev_stop(primary):
                return await self._capture(problem, options, primary), None

            dispatch.ready.set()
            outcome = await base
            if self._shutdown.is_set():
                return primary, None
            attempt = _fallback_attempt(primary, primary_seconds, options.time_limit_s, outcome)
            alternative, _, usable = outcome
            captured = await self._capture(
                problem,
                options,
                primary,
                base=(fallback, base_options, base_options.time_limit_s + WORKER_OVERHEAD_SECONDS),
                base_reason=alternative.stop_reason,
            )
            selected = replace(alternative, capture_id=captured.capture_id) if usable else captured
            return selected, attempt
        finally:
            dispatch.close()
            await asyncio.gather(base, return_exceptions=True)

    async def _capture(self, problem, options, result, *, timeout_s=None, **alternative):
        """Keep the optional private file correlated to this exact dispatched solve."""
        if self.solve_capture is None:
            return result
        inputs = (problem, options, timeout_s or self._primary_timeout(options))
        capture_id = await asyncio.to_thread(
            self.solve_capture.store, inputs, result, **alternative
        )
        return replace(result, capture_id=capture_id) if capture_id else result

    async def _prepare_fallback(self, problem, options, dispatch, check):
        """Wait for dispatch before spending CPU on the independently checked base."""
        await dispatch.ready.wait()
        if dispatch.stop.is_set() or self._shutdown.is_set():
            return SolveResult(Status.ERROR, None, "worker_cancelled", 0, 0, None), 0, False
        started = monotonic()
        result = await asyncio.to_thread(
            self._run,
            problem,
            options.strategy,
            timeout_s=options.time_limit_s + WORKER_OVERHEAD_SECONDS,
            solver_time_limit_s=options.time_limit_s,
            cancel=dispatch.stop,
            **_worker_hints(options),
        )
        elapsed = monotonic() - started
        usable = (
            not dispatch.stop.is_set() and not self._shutdown.is_set() and result.plan is not None
        )
        if usable and check is not None:
            dispatch.validation = asyncio.ensure_future(check(result))
            usable = await dispatch.validation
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
        latest_candidate = None
        worker_started = monotonic()

        def remember(progress):
            """Carry a native candidate observation forward even if the worker entered another phase."""
            nonlocal last_progress, reserve_proof, latest_candidate
            if isinstance(progress, FinancialCandidateProgress):
                latest_candidate = progress.candidate
                return
            if isinstance(progress, ReserveProofProgress):
                reserve_proof = progress.evidence
                return
            if last_progress is not None and last_progress.financial_candidate_seen:
                progress = replace(progress, financial_candidate_seen=True)
            last_progress = progress
            if observe is not None:
                observe(progress)

        try:
            options = SolveOptions(
                solver_time_limit_s or self.solver_time_limit_s,
                strategy,
                battery_directions,
                financial_tolerance,
            )
            result = run_child(
                solve_in_child,
                problem,
                timeout_s or self.timeout_s,
                options,
                on_progress=remember,
                cancel=_WorkerStop(self._shutdown, cancel),
            )
            return _checked_child_result(result, reserve_proof)
        except TimeoutError:
            if latest_candidate is not None:
                return replace(
                    latest_candidate,
                    solve_seconds=max(
                        latest_candidate.solve_seconds,
                        monotonic() - worker_started - latest_candidate.build_seconds,
                    ),
                    timeout_progress=last_progress,
                    reserve_proof=reserve_proof,
                )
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
