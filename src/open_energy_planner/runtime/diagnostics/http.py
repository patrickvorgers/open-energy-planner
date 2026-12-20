"""Expose bounded operation durations through standard HTTP diagnostics, never request data."""

import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager
from time import perf_counter
from uuid import UUID

from aiohttp import web

REQUEST_STARTED = web.RequestKey("oep-request-started", float)
REQUEST_PHASES = web.RequestKey("oep-request-phases", dict)
MILLISECONDS_PER_SECOND = 1000
REQUEST_ID_HEADER = "X-OEP-Request-ID"
HA_REQUESTS_PATH = "/v1/ha/requests"
SLOW_REQUEST_SECONDS = 4
SLOW_LOG_INTERVAL_SECONDS = 15
_LOGGER = logging.getLogger(__name__)


def _request_id(value):
    """Accept only the canonical UUID4 representation used by the integration."""
    if len(value) != 32:
        return None
    try:
        parsed = UUID(hex=value)
    except ValueError:
        return None
    return value if parsed.version == 4 and parsed.hex == value else None


def _durations(request, elapsed):
    """Combine repeated phases into a bounded set of fixed application names."""
    durations = {"app": elapsed * MILLISECONDS_PER_SECOND}
    for name, duration in request.get(REQUEST_PHASES, {}).items():
        durations[name] = duration
    return ", ".join(f"{name};dur={duration:.3f}" for name, duration in durations.items())


def _record_phase(request, name, started, *, ended=None):
    """Attach diagnostic metadata only to requests managed by aiohttp."""
    if isinstance(request, web.Request):
        timings = request.setdefault(REQUEST_PHASES, {})
        elapsed = (perf_counter() if ended is None else ended) - started
        timings[name] = timings.get(name, 0) + elapsed * MILLISECONDS_PER_SECOND


@contextmanager
def phase(request, name):
    """Measure one app-owned phase, including any awaited worker admission and execution.

    Names are fixed literals supplied by application code. Never use request
    paths, query values, entity identifiers or exception text as a metric name.
    """
    started = perf_counter()
    try:
        yield
    finally:
        _record_phase(request, name, started)


@asynccontextmanager
async def timed_lock(request, name, lock):
    """Record acquisition latency separately from work performed while holding the lock."""
    started = perf_counter()
    entered = False
    try:
        async with lock:
            entered = True
            _record_phase(request, name, started)
            yield
    finally:
        if not entered:
            _record_phase(request, name, started)


async def timed_thread(request, wait_phase, work_phase, operation, *args):
    """Distinguish admission to the default executor from work inside its worker."""
    submitted = perf_counter()
    timing = []

    def run():
        """Measure on the worker without mutating the HTTP request from that thread."""
        entered = perf_counter()
        timing.append((wait_phase, entered, submitted))
        try:
            return operation(*args)
        finally:
            timing.append((work_phase, perf_counter(), entered))

    try:
        return await asyncio.to_thread(run)
    finally:
        if not timing:
            _record_phase(request, wait_phase, submitted)
        for name, ended, started in timing:
            _record_phase(request, name, started, ended=ended)


def register(app):
    """Measure dispatch through response preparation without persistence or background sampling."""

    next_slow_log = 0.0

    @web.middleware
    async def started(request, handler):
        """Start after event-loop dispatch, before authentication and route handling."""
        nonlocal next_slow_log
        began = request[REQUEST_STARTED] = perf_counter()
        try:
            return await handler(request)
        finally:
            ended = perf_counter()
            timings = request.get(REQUEST_PHASES, {})
            if (
                request.path == HA_REQUESTS_PATH
                and timings
                and ended - began >= SLOW_REQUEST_SECONDS
                and ended >= next_slow_log
            ):
                next_slow_log = ended + SLOW_LOG_INTERVAL_SECONDS
                correlation = _request_id(request.headers.get(REQUEST_ID_HEADER, ""))
                _LOGGER.info(
                    "Slow HA service request (%s): %s",
                    correlation or "no request ID",
                    _durations(request, ended - began),
                )

    async def prepared(request, response):
        """Publish duration-only metadata for successful and failed responses before headers are sent."""
        began = request.get(REQUEST_STARTED)
        if began is not None:
            response.headers["Server-Timing"] = _durations(request, perf_counter() - began)

    app.middlewares.insert(0, started)
    app.on_response_prepare.append(prepared)
