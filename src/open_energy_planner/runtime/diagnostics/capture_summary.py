"""Project safe metadata from the fixed local solver failure capture."""

import hashlib
import json
import os
import stat
from datetime import UTC, datetime

from open_energy_planner.build_info import BUILD_INFO

from .solver_replay import CAPTURE_FILE, MAX_CAPTURE_BYTES, MAX_REPLAY_SECONDS

_STOP_REASONS = frozenset(
    {
        "appliance_admission_time_limit",
        "battery_calibration_time_limit",
        "candidate_rejected",
        "consumption_infeasible",
        "consumption_time_limit",
        "ev_service_time_limit",
        "infeasible",
        "native_time_limit",
        "optimal",
        "optimal_without_candidate",
        "reserve_recovery_infeasible",
        "reserve_recovery_time_limit",
        "thermal_service_time_limit",
        "time_limit",
        "worker_cancelled",
        "worker_failed",
        "worker_timeout",
    }
)
_REPLAY_COMMAND = (
    "python -m open_energy_planner.runtime.diagnostics.solver_replay /data/solver-failure.json"
)


def _read(path):
    """Bound the read and reject symlinks and special files before parsing."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_CAPTURE_BYTES:
            raise ValueError
        raw = stream.read(MAX_CAPTURE_BYTES + 1)
    if len(raw) > MAX_CAPTURE_BYTES:
        raise ValueError
    return raw, datetime.fromtimestamp(metadata.st_mtime, UTC).isoformat()


def _seconds(value):
    """Only expose numeric budgets in the supported replay range."""
    if type(value) not in (int, float) or not 0 < value <= MAX_REPLAY_SECONDS:
        raise ValueError
    return value


def _lane(lane, reason):
    """Discard every payload field and reject malformed summary values."""
    if not isinstance(lane["problem"], dict):
        raise TypeError
    return {
        "worker_timeout_seconds": _seconds(lane["timeout_s"]),
        "solver_time_limit_seconds": _seconds(lane["options"]["time_limit_s"]),
        "stop_reason": reason if isinstance(reason, str) and reason in _STOP_REASONS else "other",
    }


def _summary(raw, modified_at):
    """Use build compatibility and expose only a bounded diagnostic projection."""
    record = json.loads(raw)
    if not isinstance(record["build"], dict):
        raise TypeError
    same_build = record["build"] == BUILD_INFO
    base = None if record["base"] is None else _lane(record["base"], record["base_reason"])
    return {
        "status": "available" if same_build else "different_build",
        "capture_id": hashlib.sha256(raw).hexdigest(),
        "file_modified_at": modified_at,
        "primary": _lane(record["primary"], record["primary_reason"]),
        "base": base,
        "local_replay": {
            "run_in": "Open Energy Planner app container",
            "primary_command": _REPLAY_COMMAND,
            "base_command": f"{_REPLAY_COMMAND} --base" if base is not None else None,
        }
        if same_build
        else None,
    }


def capture_summary(directory):
    """Find one local record without returning its private data or running a solve."""
    try:
        return _summary(*_read(directory / CAPTURE_FILE))
    except FileNotFoundError:
        return {"status": "not_captured"}
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {"status": "unavailable"}
