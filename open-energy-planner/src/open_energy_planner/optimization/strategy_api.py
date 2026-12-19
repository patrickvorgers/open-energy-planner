"""Expose authenticated planning-objective settings independently of plan archives."""

from dataclasses import asdict
from functools import partial

from aiohttp import web

from .domain import (
    DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
    MAX_SOLVER_TIME_LIMIT_SECONDS,
    FinancialTolerance,
    Strategy,
    validate_solver_budget,
)

_STRATEGY_KEYS = {"strategy", "expected_strategy"}
_PREFERENCES = {
    "financial_tolerance": ("tolerance", lambda value: FinancialTolerance(**value)),
    "solver_budget_s": ("solver_budget_s", validate_solver_budget),
}


def _parse_write(body):
    """Decode goal-only writes and independently compare-and-set each edited preference."""
    if not isinstance(body, dict) or not _STRATEGY_KEYS <= body.keys():
        raise ValueError("Strategy and expected strategy required")
    candidate = Strategy(body["strategy"])
    expected, changes = {}, {}
    unused = body.keys() - _STRATEGY_KEYS
    for name, (argument, parse) in _PREFERENCES.items():
        expected_name = f"expected_{name}"
        if name in unused:
            changes[argument] = parse(body[name])
            expected[name] = parse(body[expected_name])
            unused -= {name, expected_name}
    if unused:
        raise ValueError("Unexpected planning preferences")
    return candidate, changes, expected


async def _apply_write(store, persist, expected_strategy, update):
    """Compare and persist one goal or a complete preference change under the caller's lock."""
    candidate, changes, expected = update
    current = {name: getattr(store, name) for name in expected}
    if expected_strategy != store.current or expected != current:
        raise web.HTTPConflict(text="Planning preferences changed. Reload before saving")
    goal_changed = candidate != store.current or store.issue is not None
    if not goal_changed and all(
        changes[_PREFERENCES[name][0]] == value for name, value in current.items()
    ):
        return
    write = partial(store.save, **changes) if changes else store.save
    await persist(
        write,
        candidate,
        contract_input=False,
        force_replan=goal_changed,
        defer_refresh=not goal_changed,
    )


def register(app, store, lock, persist, *, currency=lambda: None):
    """Expose an authenticated manual choice. Retain current commands until validated replacement."""

    def state():
        """Return saved intent and its configuration issue without reading historical plans."""
        return {
            "requested": store.current.value,
            "issue": store.issue,
            "financial_tolerance": asdict(store.financial_tolerance),
            "currency": currency(),
            "solver_budget_s": store.solver_budget_s,
            "solver_budget_bounds_s": [
                DEFAULT_SOLVER_TIME_LIMIT_SECONDS,
                MAX_SOLVER_TIME_LIMIT_SECONDS,
            ],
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
