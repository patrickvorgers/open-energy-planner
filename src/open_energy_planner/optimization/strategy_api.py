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


def register(app, store, live, lock, persist):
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
        if live is None:
            raise web.HTTPConflict(text="Strategy settings require Home Assistant mode")
        try:
            body = await request.json()
            candidate, tolerance, expected = _parse_write(body)
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(text="Invalid planning strategy") from None
        async with lock:
            if body["expected_strategy"] != store.current or (
                expected is not None and expected != store.financial_tolerance
            ):
                raise web.HTTPConflict(text="Planning preferences changed. Reload before saving")
            goal_changed = candidate != store.current or store.issue is not None
            if goal_changed or (tolerance is not None and tolerance != store.financial_tolerance):
                await persist(
                    partial(store.save, tolerance=tolerance)
                    if tolerance is not None
                    else store.save,
                    candidate,
                    contract_input=False,
                    force_replan=goal_changed,
                    defer_refresh=not goal_changed,
                )
            return web.json_response(state())

    app.router.add_get("/v1/strategy", read)
    app.router.add_put("/v1/strategy", write)
