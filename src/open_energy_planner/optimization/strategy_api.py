"""Expose authenticated planning-objective settings independently of plan archives."""

from dataclasses import asdict
from functools import partial

from aiohttp import web

from .domain import FinancialTolerance, Strategy

_STRATEGY_KEYS = {"strategy", "expected_strategy"}
_TOLERANCE_KEYS = {"financial_tolerance", "expected_financial_tolerance"}


def _parse_write(body):
    """Decode an old goal-only write or a compare-and-set of all preferences."""
    if not isinstance(body, dict) or set(body) not in (
        _STRATEGY_KEYS,
        _STRATEGY_KEYS | _TOLERANCE_KEYS,
    ):
        raise ValueError("Strategy and expected strategy required")
    candidate = Strategy(body["strategy"])
    if "financial_tolerance" not in body:
        return candidate, None, None
    return (
        candidate,
        FinancialTolerance(**body["financial_tolerance"]),
        FinancialTolerance(**body["expected_financial_tolerance"]),
    )


async def _apply_write(store, persist, expected_strategy, update):
    """Compare and persist one goal or a complete preference change under the caller's lock."""
    candidate, tolerance, expected = update
    saved_tolerance = store.financial_tolerance
    if expected is None:
        expected = saved_tolerance
    if (expected_strategy, expected) != (store.current, saved_tolerance):
        raise web.HTTPConflict(text="Planning preferences changed. Reload before saving")
    goal_changed = candidate != store.current or store.issue is not None
    if not goal_changed and tolerance in (None, saved_tolerance):
        return
    write = store.save if tolerance is None else partial(store.save, tolerance=tolerance)
    await persist(
        write,
        candidate,
        contract_input=False,
        force_replan=goal_changed,
        defer_refresh=not goal_changed,
    )


def register(app, store, lock, persist):
    """Expose an authenticated manual choice. Retain current commands until validated replacement."""

    def state():
        """Return saved intent and its configuration issue without reading historical plans."""
        return {
            "requested": store.current.value,
            "issue": store.issue,
            "financial_tolerance": asdict(store.financial_tolerance),
        }

    async def read(_request):
        """Read the saved preference consistently with configuration writes."""
        async with lock:
            return web.json_response(state())

    async def write(request):
        """Compare-and-set manual intent without resetting measurements, reference or history."""
        if persist is None:
            raise web.HTTPConflict(text="Strategy settings require Home Assistant mode")
        try:
            body = await request.json()
            update = _parse_write(body)
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(text="Invalid planning strategy") from None
        async with lock:
            await _apply_write(store, persist, body["expected_strategy"], update)
            return web.json_response(state())

    app.router.add_get("/v1/strategy", read)
    app.router.add_put("/v1/strategy", write)
