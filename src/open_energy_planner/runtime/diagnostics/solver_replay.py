"""Capture and replay one opt-in local solve without opening an execution API."""

import argparse
import asyncio
import json
import logging
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from types import UnionType
from typing import get_args, get_origin, get_type_hints
from uuid import uuid4

from open_energy_planner.build_info import BUILD_INFO
from open_energy_planner.contracts.model import TariffEvidence
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.installation.valuation import TerminalValuation
from open_energy_planner.optimization.domain import SolveOptions

from .logging import configure_logging

# Module execution uses __main__, but must keep the app's logging level.
_LOGGER = logging.getLogger(__spec__.name if __spec__ is not None else __name__)
CAPTURE_ARM = "capture-next-solver-failure"
CAPTURE_NEXT = "capture-next-solve"
CAPTURE_FILE = "solver-failure.json"
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
MAX_REPLAY_SECONDS = 300
PRIVATE_CAPTURE_MODE = 0o600
REPLAY_FIELD_TYPES = {TerminalValuation: {"tariff_evidence": tuple[TariffEvidence, ...]}}


@dataclass(frozen=True)
class ReplayInput:
    """Bind the exact domain problem, strategy and worker/solver budgets of a lane."""

    problem: InstallationProblem
    options: SolveOptions
    timeout_s: float

    def __post_init__(self):
        """Keep offline replay bounded even if the local JSON was edited."""
        if (
            not 0 < self.timeout_s <= MAX_REPLAY_SECONDS
            or self.options.time_limit_s > MAX_REPLAY_SECONDS
        ):
            raise ValueError("Invalid local replay time limit")


class LocalSolveCapture:
    """Consume one filesystem opt-in and atomically replace one private local record."""

    def __init__(self, directory):
        """Use only the app's local data directory, independent of the database."""
        self.directory = Path(directory)
        self.lock = Lock()

    def pending(self):
        """Report the next capture mode using the same precedence as the worker."""
        with self.lock:
            return self._pending()

    def schedule(self, mode):
        """Arm one recording without replacing an earlier request or saved capture."""
        with self.lock:
            pending = self._pending()
            if pending is None:
                marker = CAPTURE_NEXT if mode == "next" else CAPTURE_ARM
                (self.directory / marker).touch(exist_ok=True)
            return pending is None

    def cancel(self):
        """Cancel pending recording only, leaving the last complete file in place."""
        with self.lock:
            for marker in (CAPTURE_NEXT, CAPTURE_ARM):
                (self.directory / marker).unlink(missing_ok=True)

    def _pending(self):
        """Read the fixed local opt-in markers under the capture lock."""
        if (self.directory / CAPTURE_NEXT).is_file():
            return "next"
        return "failure" if (self.directory / CAPTURE_ARM).is_file() else None

    def store(self, primary, result, *, base=None, base_reason=None):
        """Return the matching history ID only after one explicitly armed write succeeds."""
        with self.lock:
            armed = self._consume(CAPTURE_NEXT)
            if not armed and result.plan is None:
                armed = self._consume(CAPTURE_ARM)
            if armed:
                return self._record(primary, result, base, base_reason)
        return None

    def _consume(self, marker):
        """Take one marker, preserving failure-only opt-in across successful solves."""
        try:
            (self.directory / marker).unlink()
        except FileNotFoundError:
            return False
        except OSError:
            _LOGGER.warning(
                "Local solver capture could not read its opt-in. Check access to the data directory."
            )
            return False
        return True

    def _record(self, primary, result, base, base_reason):
        """Keep the original file contract and add only an opaque correlation ID."""
        capture_id = uuid4().hex
        try:
            self._write(
                {
                    "capture_id": capture_id,
                    "build": BUILD_INFO,
                    "primary": asdict(ReplayInput(*primary)),
                    "primary_reason": result.stop_reason,
                    "primary_timeout_progress": asdict(result.timeout_progress)
                    if result.timeout_progress is not None
                    else None,
                    "base": asdict(ReplayInput(*base)) if base is not None else None,
                    "base_reason": base_reason,
                }
            )
        except (OSError, ValueError, TypeError):
            _LOGGER.warning(
                "Local solver capture could not be saved. Check data-directory access and capture size."
            )
            return None
        return capture_id

    def _write(self, record):
        """Write owner-readable JSON with a bounded scratch name and atomic replacement."""
        from open_energy_planner.storage.adapters.lifecycle.files import (
            BootstrapDurabilityError,
            atomic_json,
        )

        payload = json.dumps(record, default=_encode, allow_nan=False).encode("utf-8")
        if len(payload) > MAX_CAPTURE_BYTES:
            raise ValueError("Local solver capture is too large")
        target = self.directory / CAPTURE_FILE
        scratch = target.with_suffix(".tmp")
        scratch.unlink(missing_ok=True)
        try:
            atomic_json(target, json.loads(payload), mode=PRIVATE_CAPTURE_MODE)
        except BootstrapDurabilityError:
            _LOGGER.warning("Local solver capture was saved, but directory flush failed.")
        finally:
            scratch.unlink(missing_ok=True)


def _encode(value):
    """Serialize aware domain timestamps without importing provider data."""
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError("Unsupported local solver input value")


def _restore(value, expected):
    """Rebuild only types declared by the fixed internal solver contract."""
    origin = get_origin(expected)
    arguments = get_args(expected)
    if origin is UnionType:
        return None if value is None else _restore(value, arguments[0])
    if origin is tuple:
        return _restore_tuple(value, arguments)
    if is_dataclass(expected):
        hints = get_type_hints(expected) | REPLAY_FIELD_TYPES.get(expected, {})
        return expected(
            **{
                field.name: _restore(value[field.name], hints[field.name])
                for field in fields(expected)
            }
        )
    return _restore_scalar(value, expected)


def _restore_scalar(value, expected):
    """Decode primitives and typed timestamps without broadening the replay contract."""
    if expected is datetime:
        return datetime.fromisoformat(value)
    if expected is float and type(value) in (float, int):
        return value
    if type(value) is expected:
        return value
    if issubclass(expected, str) and isinstance(value, str):
        return expected(value)
    raise ValueError("Invalid local solver input value")


def _restore_tuple(value, arguments):
    """Recover immutable collection shapes and reject unexpected JSON objects."""
    if not isinstance(value, list):
        raise TypeError("Invalid local solver input sequence")
    if len(arguments) == 2 and arguments[1] is Ellipsis:
        return tuple(_restore(item, arguments[0]) for item in value)
    return tuple(_restore(item, kind) for item, kind in zip(value, arguments, strict=True))


def restore_problem(record):
    """Restore archived wiring, defaulting omitted device evidence without changing the evidence."""
    physical = {
        "connection_phases": None,
        "ev_phase_configured": False,
        "monthly_peak": None,
        "islanded": False,
        **record,
    }
    for collection, defaults in (
        ("inverters", {"phase": ""}),
        (
            "batteries",
            {"power_schedule": None, "schedule_timezone": None, "power_schedule_overridden": False},
        ),
        ("ev_work", {"phase": "", "startup_delay_s": 0}),
    ):
        rows = record[collection]
        if isinstance(rows, list):
            physical[collection] = [{**defaults, **row} for row in rows]
    thermal = record.get("thermal_work")
    if isinstance(thermal, list):
        physical["thermal_work"] = [
            {"continuation_mode": None, "continuation_until": None, **row} for row in thermal
        ]
    return _restore(physical, InstallationProblem)


def read_capture(path):
    """Load bounded JSON produced by this exact app build, with no executable objects."""
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_CAPTURE_BYTES + 1)
    if len(raw) > MAX_CAPTURE_BYTES:
        raise ValueError("Local solver capture is too large")
    record = json.loads(raw)
    if record["build"] != BUILD_INFO:
        raise ValueError("Local solver capture belongs to another app build")
    return _restore(record["primary"], ReplayInput), (
        _restore(record["base"], ReplayInput) if record["base"] is not None else None
    )


async def replay(inputs):
    """Run the same bounded isolated solver and independently verify any returned plan."""
    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver

    solver = ProcessSolver(inputs.timeout_s, inputs.options.time_limit_s)
    result = await solver.solve(
        inputs.problem,
        strategy=inputs.options.strategy,
        battery_directions=inputs.options.battery_directions,
        financial_tolerance=inputs.options.financial_tolerance,
    )
    if result.plan is not None:
        await asyncio.to_thread(validate, inputs.problem, result.plan)
    return result


def main():
    """Replay the chosen lane on the HA host and report status without input values."""
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--base", action="store_true", help="Replay the conservative EV-free lane")
    args = parser.parse_args()
    try:
        primary, base = read_capture(args.capture)
        inputs = base if args.base else primary
        if inputs is None:
            raise ValueError("The capture contains no conservative lane")
        result = asyncio.run(replay(inputs))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        _LOGGER.error("Local solver replay could not verify the capture or the resulting plan.")
        return 2
    _LOGGER.info(
        "Local solver replay completed. Status: %s. Reason: %s.", result.status, result.stop_reason
    )
    return 0 if result.plan is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
