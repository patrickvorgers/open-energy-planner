"""Saved strategy preferences remain independent of published and acknowledged plans."""

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.optimization.domain import DEFAULT_FINANCIAL_TOLERANCE, Strategy
from open_energy_planner.optimization.strategy_api import register


@pytest.mark.parametrize("issue", [None, "invalid_strategy"])
def test_strategy_preferences_read_save_and_compare_without_an_archive(issue):
    """Read intent, retain configuration issues and reject stale writes without needing a plan repository."""

    async def scenario():
        """Exercise HTTP validation and persistence with only the settings dependencies."""
        saved = []
        store = SimpleNamespace(
            current=Strategy.COST,
            issue=issue,
            financial_tolerance=DEFAULT_FINANCIAL_TOLERANCE,
            solver_budget_s=120,
        )

        def save(candidate, *, tolerance=None, solver_budget_s=None):
            """Record the persisted preference and clear the configuration issue."""
            saved.append(candidate)
            store.current = candidate
            store.issue = None
            if tolerance is not None:
                store.financial_tolerance = tolerance
            if solver_budget_s is not None:
                store.solver_budget_s = solver_budget_s

        store.save = save

        async def persist(save, candidate, **_kwargs):
            """Apply the same serialized persistence boundary without a planner."""
            save(candidate)

        app = web.Application()
        register(app, store, asyncio.Lock(), persist)
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/v1/strategy")
            assert response.status == 200
            initial = await response.json()
            assert initial == {
                "requested": "minimize cost",
                "issue": issue,
                "currency": None,
                "solver_budget_s": 120,
                "solver_budget_bounds_s": [120, 240],
                "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
            }
            response = await client.put(
                "/v1/strategy",
                json={"strategy": "minimize consumption", "expected_strategy": "minimize cost"},
            )
            assert response.status == 200
            assert await response.json() == {
                **initial,
                "requested": "minimize consumption",
                "issue": None,
            }
            assert saved == [Strategy.CONSUMPTION]
            response = await client.put(
                "/v1/strategy",
                json={"strategy": "minimize cost", "expected_strategy": "minimize cost"},
            )
            assert response.status == 409
            assert saved == [Strategy.CONSUMPTION]
            update = {
                "strategy": "minimize consumption",
                "expected_strategy": "minimize consumption",
                "financial_tolerance": {"absolute": 0, "relative_percent": 2},
                "expected_financial_tolerance": initial["financial_tolerance"],
            }
            response = await client.put("/v1/strategy", json=update)
            assert response.status == 200
            assert (await response.json())["financial_tolerance"] == update["financial_tolerance"]
            assert (await client.put("/v1/strategy", json=update)).status == 409
            unchanged = {**update, "expected_financial_tolerance": update["financial_tolerance"]}
            assert (await client.put("/v1/strategy", json=unchanged)).status == 200
            for invalid in (
                {"absolute": -1, "relative_percent": 0},
                {"absolute": True, "relative_percent": 0},
                {"absolute": 1, "relative_percent": 101},
                {"absolute": 1, "relative_percent": "0.5"},
                {"absolute": 10**400, "relative_percent": 1},
                {"absolute": 1, "relative_percent": True},
                {"absolute": 1},
            ):
                assert (
                    await client.put(
                        "/v1/strategy", json={**update, "financial_tolerance": invalid}
                    )
                ).status == 400
            assert saved == [Strategy.CONSUMPTION, Strategy.CONSUMPTION]
            budget = {
                "strategy": "minimize consumption",
                "expected_strategy": "minimize consumption",
                "solver_budget_s": 180,
                "expected_solver_budget_s": 120,
            }
            for invalid in (119, 241, True, 180.5, "180"):
                assert (
                    await client.put("/v1/strategy", json={**budget, "solver_budget_s": invalid})
                ).status == 400
            response = await client.put("/v1/strategy", json=budget)
            assert response.status == 200
            assert (await response.json())["solver_budget_s"] == 180
            assert (await client.put("/v1/strategy", json=budget)).status == 409

    asyncio.run(scenario())
