"""Project safe metadata from the fixed local solver capture."""

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from datetime import UTC, datetime

from open_energy_planner.build_info import BUILD_INFO

from .solver_replay import CAPTURE_FILE, MAX_CAPTURE_BYTES, MAX_REPLAY_SECONDS

_STOP_REASONS = frozenset(
    {
        "ambiguous_or_native_error",
        "appliance_admission_error",
        "appliance_admission_time_limit",
        "appliance_admission_infeasible",
        "appliance_admission_unproven",
        "battery_calibration_native_error",
        "battery_calibration_time_limit",
        "battery_calibration_unproven",
        "candidate_rejected",
        "consumption_infeasible",
        "consumption_invalid_objective",
        "consumption_native_error",
        "consumption_time_limit",
        "consumption_unproven",
        "ev_service_error",
        "ev_service_time_limit",
        "ev_service_unproven",
        "infeasible",
        "interrupted",
        "iteration_limit",
        "memory_limit",
        "native_run_error",
        "native_time_limit",
        "objective_bound",
        "objective_target",
        "optimal",
        "optimal_without_candidate",
        "reserve_recovery_infeasible",
        "reserve_recovery_invalid_objective",
        "reserve_recovery_native_error",
        "reserve_recovery_time_limit",
        "reserve_recovery_unproven",
        "solution_limit",
        "thermal_service_error",
        "thermal_service_time_limit",
        "thermal_service_unproven",
        "time_limit",
        "unbounded",
        "unproven",
        "worker_cancelled",
        "worker_failed",
        "worker_timeout",
    }
)
_REPLAY_COMMAND = f"python -m open_energy_planner.runtime.diagnostics.solver_replay {CAPTURE_FILE}"


@contextmanager
def open_regular(path):
    """Open a fixed technical file without following symlinks or blocking on a FIFO."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError
        yield stream, metadata


def read_bounded(stream, size, limit):
    """Check both the reported size and the bytes actually read."""
    if size > limit:
        raise ValueError
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError
    return raw


def _seconds(value):
    """Only expose numeric budgets in the supported replay range."""
    if type(value) not in (int, float) or not 0 < value <= MAX_REPLAY_SECONDS:
        raise ValueError
    return value


def public_stop_reason(reason):
    """Keep unknown free-form messages out of diagnostic replies."""
    if reason is None:
        return None
    return reason if isinstance(reason, str) and reason in _STOP_REASONS else "other"


def _lane(lane, reason):
    """Discard every payload field and reject malformed summary values."""
    if not isinstance(lane["problem"], dict):
        raise TypeError
    return {
        "worker_timeout_seconds": _seconds(lane["timeout_s"]),
        "solver_time_limit_seconds": _seconds(lane["options"]["time_limit_s"]),
        "stop_reason": public_stop_reason(reason),
    }


def capture_lanes(record):
    """Validate metadata for the primary and optional fallback solver lanes."""
    primary = _lane(record["primary"], record["primary_reason"])
    base = None if record["base"] is None else _lane(record["base"], record["base_reason"])
    return primary, base


def capture_identity(record, raw):
    """Use a stored history link or a stable fingerprint for pre-link captures."""
    identity = record.get("capture_id")
    if identity is None:
        return hashlib.sha256(raw).hexdigest()
    if not isinstance(identity, str) or re.fullmatch(r"[a-f0-9]{32}", identity) is None:
        raise ValueError
    return identity


def _summary(raw, modified_at):
    """Use build compatibility and expose only a bounded diagnostic projection."""
    record = json.loads(raw)
    if not isinstance(record["build"], dict):
        raise TypeError
    same_build = record["build"] == BUILD_INFO
    primary, base = capture_lanes(record)
    return {
        "status": "available" if same_build else "different_build",
        "capture_id": capture_identity(record, raw),
        "file_modified_at": modified_at,
        "primary": primary,
        "base": base,
        "local_replay": {
            "run_in": "Configured OEP data directory inside the app container",
            "primary_command": _REPLAY_COMMAND,
            "base_command": f"{_REPLAY_COMMAND} --base" if base is not None else None,
        }
        if same_build
        else None,
    }


def capture_summary(directory):
    """Find one local record without returning its private data or running a solve."""
    try:
        with open_regular(directory / CAPTURE_FILE) as (stream, metadata):
            raw = read_bounded(stream, metadata.st_size, MAX_CAPTURE_BYTES)
        return _summary(raw, datetime.fromtimestamp(metadata.st_mtime, UTC).isoformat())
    except FileNotFoundError:
        return {"status": "not_captured"}
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {"status": "unavailable"}
