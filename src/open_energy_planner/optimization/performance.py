"""Retain completed planning observations by installation-local day without rerunning plans."""

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import web

from open_energy_planner.runtime.diagnostics.logging import failure_trace

CALCULATION_DAY = web.AppKey("calculation_day", Callable)
CALCULATION_DETAIL = web.AppKey("calculation_detail", Callable)
MAX_PENDING_HISTORY_RECORDS = 32
HISTORY_RETENTION_DAYS = 14
HISTORY_PRUNE_BATCH_ROWS = 128
HISTORY_CLOCK_POLL_SECONDS = 60
_LOGGER = logging.getLogger(__name__)


def retained_days(now, timezone):
    """Return the fourteen installation-local calendar dates including today, independently of UTC day length."""
    last = now.astimezone(ZoneInfo(timezone)).date()
    return last - timedelta(days=HISTORY_RETENTION_DAYS - 1), last


@dataclass(frozen=True, slots=True)
class CalculationTiming:
    """Carry the wall-clock bounds and disposition of one completed planning attempt."""

    started: datetime
    finished: datetime
    reason: str


class CalculationHistory:
    """Use one existing planning document per UTC start day, with direct reads for local days.

    Only the serialized history writer writes. Each day document is atomic.
    UTC partitioning preserves day lookup when the installation timezone changes.
    """

    def __init__(self, documents):
        """Borrow the app-owned active document store without retaining solver or HA objects."""
        self.documents = documents

    def record(self, snapshot, outcome, started, finished, reason):
        """Synchronously append an observation for fixtures and explicit offline use."""
        self.write(self.capture(snapshot, outcome, CalculationTiming(started, finished, reason)))

    def capture(self, snapshot, outcome, timing: CalculationTiming):
        """Detach bounded observation data without retaining a snapshot, plan or native solver."""
        result, document, attempt = (
            (outcome.result, outcome.document, outcome.ev_fallback_attempt)
            if outcome
            else (None, None, None)
        )
        fallback_measurements = _fallback_measurements(attempt)
        return {
            "id": uuid4().hex,
            "started_at": timing.started.isoformat(),
            "finished_at": timing.finished.isoformat(),
            "duration_seconds": max(0, (timing.finished - timing.started).total_seconds()),
            "snapshot_id": snapshot.snapshot_id,
            "strategy": snapshot.strategy,
            "intervals": len(snapshot.problem.intervals),
            "reason": timing.reason,
            "plan_id": document["plan_id"] if document and timing.reason == "published" else None,
            "currency": document.get("currency") if document else None,
            **_solver_measurements(result, timing.started),
            **fallback_measurements,
        }

    def write(self, observation):
        """Atomically persist one detached observation and its lightweight daily summary."""
        row = dict(observation)
        samples = row.pop("progress")
        attempt = row.pop("ev_fallback_attempt", None)
        timeout_progress = row.pop("timeout_progress", None)
        reserve_proof = row.pop("reserve_proof", None)
        solver_status = row.pop("solver_status", None)
        started = datetime.fromisoformat(row["started_at"])
        key = "calculations-" + started.astimezone(UTC).date().isoformat() + ".json"
        with self.documents.transaction():
            rows = self.documents.read(key) if self.documents.exists(key) else []
            detail = {**row, "progress": samples}
            if timeout_progress is not None:
                detail["timeout_progress"] = timeout_progress
            if reserve_proof is not None:
                detail["reserve_proof"] = reserve_proof
            if solver_status is not None:
                detail["solver_status"] = solver_status
            if attempt is not None:
                detail["ev_fallback_attempt"] = attempt
                row["time_limit_seconds"] = attempt["primary_budget_seconds"]
            self.documents.write("calculation-" + row["id"] + ".json", detail)
            self.documents.write(key, [*rows, row])

    def detail(self, identity):
        """Read one retained observation without transferring every curve for its day."""
        return self.documents.read(_detail_key(identity))

    def prune(self, before):
        """Atomically remove at most 128 expired summaries and their curves before an aware UTC cutoff.

        Indexes are UTC partitions. The boundary partition can also contain
        retained local-day rows. Plans and other document identities are untouched.
        Return whether a bounded batch changed data so the writer can resume.
        """
        boundary = "calculations-" + (before.date() + timedelta(days=1)).isoformat() + ".json"
        with self.documents.transaction():
            entry = self.documents.first_before("calculations-", boundary)
            if entry is None:
                return False
            name, rows = entry
            expired = [row for row in rows if datetime.fromisoformat(row["started_at"]) < before][
                :HISTORY_PRUNE_BATCH_ROWS
            ]
            if rows and not expired:
                return False
            identities = {row["id"] for row in expired}
            self._remove_expired(name, rows, identities)
            return True

    def _remove_expired(self, name, rows, identities):
        """Remove verified detail keys and update their index within the caller's transaction."""
        keys = [_detail_key(identity) for identity in identities]
        for key in keys:
            self.documents.delete(key)
        remaining = [row for row in rows if row["id"] not in identities]
        if remaining:
            self.documents.write(name, remaining)
        else:
            self.documents.delete(name)

    def day(self, selected, timezone, *, include_previous=False):
        """Read UTC partitions surrounding a real local date, including 23-hour and 25-hour days."""
        selected = date.fromisoformat(selected)
        zone = ZoneInfo(timezone)
        keys = []
        for offset in (-1, 0, 1):
            try:
                partition = selected + timedelta(days=offset)
            except OverflowError:
                continue
            keys.append("calculations-" + partition.isoformat() + ".json")
        rows, preceding = [], None
        midnight = datetime.combine(selected, time.min, tzinfo=zone).astimezone(UTC)
        for values in self.documents.read_many(keys).values():
            for row in values:
                started = datetime.fromisoformat(row["started_at"])
                if started.astimezone(zone).date() == selected:
                    rows.append(row)
                elif (
                    include_previous
                    and self._crosses_midnight(row, started, midnight)
                    and (
                        preceding is None
                        or started > datetime.fromisoformat(preceding["started_at"])
                    )
                ):
                    preceding = row
        rows.sort(key=lambda row: datetime.fromisoformat(row["started_at"]))
        return [preceding, *rows] if preceding is not None else rows

    @staticmethod
    def _crosses_midnight(row, started, midnight):
        """Include only a calculation from the preceding quarter that crosses the day boundary."""
        return (
            midnight - timedelta(minutes=15) <= started < midnight
            and datetime.fromisoformat(row["finished_at"]) > midnight
        )


def _fallback_measurements(attempt):
    """Detach one real fallback attempt, omitting unavailable optional proof fields."""
    if attempt is None:
        return {}
    evidence = asdict(attempt)
    for key in (
        "primary_timeout_progress",
        "fallback_timeout_progress",
        "primary_reserve_proof",
        "fallback_reserve_proof",
    ):
        if evidence.get(key) is None:
            evidence.pop(key, None)
    return {"ev_fallback_attempt": evidence} if evidence else {}


_NATIVE_SOLVER_FIELDS = (
    "time_limit_seconds",
    "stop_reason",
    "build_seconds",
    "solve_seconds",
    "financial_started_seconds",
)


def _solver_measurements(result, started):
    """Detach native solver metrics and express progress on the whole-round clock."""
    measurements = dict.fromkeys(_NATIVE_SOLVER_FIELDS)
    if result:
        measurements.update({field: getattr(result, field) for field in _NATIVE_SOLVER_FIELDS})
        measurements["solver_status"] = result.status
        if result.capture_id is not None:
            measurements["capture_id"] = result.capture_id
        for field in ("timeout_progress", "reserve_proof"):
            evidence = getattr(result, field)
            if evidence is not None:
                measurements[field] = asdict(evidence)
    return {**measurements, **_worker_timing(result, started)}


def _worker_timing(result, started):
    """Keep unknown timestamps distinct from measured zero-second offsets."""
    if not result:
        return {"first_candidate_seconds": None, "worker_start_seconds": None, "progress": []}

    worker_start = None
    if result.started_at:
        worker_start = max(0, (result.started_at - started).total_seconds())
    offset = worker_start or 0
    candidate = result.first_candidate_seconds
    return {
        "first_candidate_seconds": candidate + offset if candidate is not None else None,
        "worker_start_seconds": worker_start,
        "progress": [
            {**asdict(sample), "elapsed_seconds": sample.elapsed_seconds + offset}
            for sample in result.progress
        ],
    }


def _detail_key(identity):
    """Validate an observation identifier before using it as a document key."""
    if not re.fullmatch(r"[0-9a-f]{32}", identity):
        raise ValueError("Invalid calculation identity")
    return "calculation-" + identity + ".json"


def _retention_cutoff(zone):
    """Convert the first retained local midnight into a UTC boundary."""
    if not zone:
        return None
    first, _ = retained_days(datetime.now(UTC), zone)
    return datetime.combine(first, time(), ZoneInfo(zone)).astimezone(UTC)


class _RetentionCleanup:
    """Track cutoff coverage and rate-limit retries while the writer stays available."""

    def __init__(self, history):
        """Start with no completed cutoff and no retry delay."""
        self.history = history
        self.cleaned_before = None
        self.failed = False
        self.retry_at = 0.0

    async def step(self, before):
        """Prune at most one batch and return whether another pass may be useful."""
        if before is None or before == self.cleaned_before:
            return False
        if asyncio.get_running_loop().time() < self.retry_at:
            return False
        try:
            more = await asyncio.to_thread(self.history.prune, before)
            if self.failed:
                _LOGGER.info("Calculation history cleanup recovered. Automatic retention resumed")
            self.failed = False
            if not more:
                self.cleaned_before = before
            return more
        except Exception as error:  # noqa: BLE001 - Isolate diagnostic maintenance and log only sanitized traces.
            self._record_failure(error)
            return False

    def _record_failure(self, error):
        """Log each failure episode once and back off independently of writes."""
        if not self.failed:
            _LOGGER.error(
                "Calculation history cleanup failed (%s). Planning is unaffected. Retrying after the next clock check.\n%s",
                type(error).__name__,
                failure_trace(error),
            )
        self.failed = True
        self.retry_at = asyncio.get_running_loop().time() + HISTORY_CLOCK_POLL_SECONDS


async def _write_retained(history, observation, timezone):
    """Check retention again after waiting for an observation to arrive."""
    try:
        before = await asyncio.to_thread(_retention_cutoff, timezone())
        if before is None or datetime.fromisoformat(observation["started_at"]) >= before:
            await asyncio.to_thread(history.write, observation)
    except Exception as error:  # noqa: BLE001 - Preserve optional recording isolation with sanitized traces.
        _LOGGER.error(
            "Calculation history write failed (%s). Planning is unaffected.\n%s",
            type(error).__name__,
            failure_trace(error),
        )


def register(app, documents, timezone):
    """Register an authenticated daily view and return the coordinator's nonblocking recorder."""
    history = CalculationHistory(documents)
    pending = asyncio.Queue(maxsize=MAX_PENDING_HISTORY_RECORDS)

    async def write_pending():
        """Serialize bounded cleanup and writes off-loop, including startup and idle clock changes."""
        cleanup = _RetentionCleanup(history)
        while True:
            before = await asyncio.to_thread(_retention_cutoff, timezone())
            more = await cleanup.step(before)
            if more and pending.empty():
                continue
            try:
                observation = await asyncio.wait_for(pending.get(), HISTORY_CLOCK_POLL_SECONDS)
            except TimeoutError:
                continue
            try:
                if observation is None:
                    return
                await _write_retained(history, observation, timezone)
            finally:
                pending.task_done()

    async def lifecycle(_app):
        """Drain after planning stops and before the app-owned archive engine closes."""
        worker = asyncio.create_task(write_pending())
        try:
            yield
        finally:
            await pending.put(None)
            await pending.join()
            await worker

    app.cleanup_ctx.append(lifecycle)

    async def read_day(day=None, *, include_previous=False):
        """Default to today's HA calendar day. Reject invalid dates and sanitize storage failures."""
        zone = timezone()
        if not zone:
            raise web.HTTPConflict(text="Home Assistant timezone is not available yet")
        now = datetime.now(UTC)
        local_zone = await asyncio.to_thread(ZoneInfo, zone)
        first, last = retained_days(now, zone)
        selected = day if day is not None else last.isoformat()
        try:
            selected = date.fromisoformat(selected).isoformat()
        except ValueError:
            raise web.HTTPBadRequest(text="Choose a valid calendar day") from None
        try:
            rows = (
                await asyncio.to_thread(
                    history.day,
                    selected,
                    zone,
                    include_previous=include_previous and selected > first.isoformat(),
                )
                if first.isoformat() <= selected <= last.isoformat()
                else []
            )
        except (OSError, TypeError, KeyError, ValueError):
            raise web.HTTPServiceUnavailable(text="Calculation history unavailable") from None
        preceding = None
        if rows and include_previous:
            started = datetime.fromisoformat(rows[0]["started_at"]).astimezone(local_zone)
            if started.date().isoformat() != selected:
                preceding = rows.pop(0)
        return {
            "day": selected,
            "timezone": zone,
            "calculations": rows,
            **({"preceding_calculation": preceding} if preceding is not None else {}),
            "retention": {
                "days": HISTORY_RETENTION_DAYS,
                "min_day": first.isoformat(),
                "max_day": last.isoformat(),
            },
        }

    async def read_detail(identity):
        """Read one retained calculation by its recorded identity."""
        if not re.fullmatch(r"[0-9a-f]{32}", identity):
            raise web.HTTPBadRequest(text="Invalid calculation identity")
        zone = timezone()
        if not zone:
            raise web.HTTPConflict(text="Home Assistant timezone is not available yet")
        try:
            value = await asyncio.to_thread(history.detail, identity)
            local_zone = await asyncio.to_thread(ZoneInfo, zone)
            first, last = retained_days(datetime.now(UTC), zone)
            started = datetime.fromisoformat(value["started_at"]).astimezone(local_zone).date()
            if not first <= started <= last:
                raise web.HTTPGone(text="Calculation is outside the retained period")
        except FileNotFoundError:
            raise web.HTTPNotFound(text="Calculation not found") from None
        except (OSError, TypeError, KeyError, ValueError):
            raise web.HTTPServiceUnavailable(text="Calculation details unavailable") from None
        return value

    async def daily(request):
        """Return the selected calculation day."""
        return web.json_response(await read_day(request.query.get("day"), include_previous=True))

    async def detail(request):
        """Return details for one retained calculation."""
        return web.json_response(await read_detail(request.match_info["identity"]))

    async def record(snapshot, outcome, timing: CalculationTiming):
        """Enqueue bounded detached data without making the next round wait for SQL."""
        observation = history.capture(snapshot, outcome, timing)
        try:
            pending.put_nowait(observation)
        except asyncio.QueueFull:
            _LOGGER.warning("Calculation history queue is full. This observation was not recorded")

    app[CALCULATION_DAY] = read_day
    app[CALCULATION_DETAIL] = read_detail
    app.router.add_get("/v1/planning-performance", daily)
    app.router.add_get("/v1/planning-performance/{identity}", detail)
    return record
