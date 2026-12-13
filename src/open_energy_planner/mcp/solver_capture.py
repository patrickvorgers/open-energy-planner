"""Read a retained calculation and its optional exact local replay link."""

import asyncio

from ..optimization.domain import SolvePhase, Status, Strategy
from ..runtime.diagnostics.capture_summary import capture_summary, public_stop_reason
from .planning import _instant

_PHASES = frozenset(SolvePhase)
_STATUSES = frozenset(Status)
_STRATEGIES = frozenset(Strategy)
_OUTCOMES = frozenset(
    {
        "battery_dispatch_unavailable",
        "candidate_input_mismatch",
        "configuration_changed",
        "consumption_objective_rejected",
        "ev_capacity_unavailable",
        "ev_control_deferred",
        "ev_session_unavailable",
        "input_expired_during_solve",
        "inputs_changed",
        "inputs_unavailable",
        "interrupted",
        "planning_error",
        "planning_work_changed",
        "publication_inputs_expired",
        "published",
        "stale_input",
        "thermal_dispatch_window_elapsed",
        "unsupported_strategy",
        "validated",
    }
)
_TIMINGS = (
    "duration_seconds",
    "worker_start_seconds",
    "build_seconds",
    "solve_seconds",
    "first_candidate_seconds",
    "financial_started_seconds",
    "time_limit_seconds",
)


def _timings(owner, fields):
    """Expose recorded seconds and leave missing or invalid values unavailable."""
    values = {field: owner.get(field) for field in fields}
    return {
        field: value if type(value) in (float, int) and 0 <= value < float("inf") else None
        for field, value in values.items()
    }


def _selected(value, choices):
    """Return one of the known literal states without forwarding arbitrary stored data."""
    return value if isinstance(value, str) and value in choices else None


def _last_phase(progress):
    """Keep only the known phase, without financial or measurement payloads."""
    phase = progress.get("phase") if isinstance(progress, dict) else None
    return _selected(phase, _PHASES)


def _recorded_instant(owner, field):
    """Preserve trustworthy recorded dates while omitting malformed legacy values."""
    try:
        return _instant(owner.get(field)).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def _fallback(attempt):
    """Read primary and conservative lane timings as archived by Planning Performance."""
    if not isinstance(attempt, dict) or not attempt:
        return None
    return {
        "used": attempt.get("used") if type(attempt.get("used")) is bool else None,
        "primary_stop_reason": public_stop_reason(attempt.get("primary_reason")),
        "fallback_stop_reason": public_stop_reason(attempt.get("fallback_reason")),
        "primary_last_phase": _last_phase(attempt.get("primary_timeout_progress")),
        "fallback_last_phase": _last_phase(attempt.get("fallback_timeout_progress")),
        **_timings(
            attempt,
            (
                "primary_seconds",
                "primary_budget_seconds",
                "fallback_seconds",
                "fallback_budget_seconds",
            ),
        ),
    }


async def _linked_capture(directory, identity):
    """Only attach a capture when this specific calculation recorded its exact identifier."""
    if identity is None:
        return {"status": "not_recorded"}
    local = await asyncio.to_thread(capture_summary, directory)
    if local["status"] == "unavailable" or local.get("capture_id") == identity:
        return local
    return {"status": "no_longer_available"}


async def calculation_capture(directory, calculation_id, recorded):
    """Project the selected solver and separate fallback evidence for one retained attempt."""
    reason = recorded.get("reason")
    return {
        "calculation": {
            "id": calculation_id,
            "started_at": _recorded_instant(recorded, "started_at"),
            "finished_at": _recorded_instant(recorded, "finished_at"),
            "outcome": _selected(reason, _OUTCOMES) or public_stop_reason(reason),
            "strategy": _selected(recorded.get("strategy"), _STRATEGIES),
            "solver_status": _selected(recorded.get("solver_status"), _STATUSES),
            "stop_reason": public_stop_reason(recorded.get("stop_reason")),
            "last_phase": _last_phase(recorded.get("timeout_progress")),
            "timings": _timings(recorded, _TIMINGS),
            "ev_fallback": _fallback(recorded.get("ev_fallback_attempt")),
        },
        "local_capture": await _linked_capture(directory, recorded.get("capture_id")),
    }
