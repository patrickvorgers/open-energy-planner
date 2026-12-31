"""Isolated paired contract test HTTP app and cached input fixtures."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from aiohttp import ClientSession, web

from open_energy_planner.app import create_app
from open_energy_planner.home_assistant.observations import PlanningBasis
from open_energy_planner.optimization.domain import Battery, Interval
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from tests.app.contract.support.pricing import price_series
from tests.app.installation.support.problems import installation_problem
from tests.app.planning.solver_support import Solver
from tests.database.support.archive import make_store

TOKEN = "local-test-only-0123456789abcdef"


class CachedFuture:
    """Provide declared energy forecasts. The production contract adapter must supply rates."""

    def __init__(self, now):
        """Initialize a two-quarter fixture with deliberately incorrect placeholder tariffs."""
        self.problem = installation_problem(
            (
                Interval(now, 0.25, 999, 999, load_kwh=0.25),
                Interval(now + timedelta(minutes=15), 0.25, 999, 999),
            ),
            battery=Battery(1, 0.5, charge_limit_w=0, discharge_limit_w=0),
        )

    def current(self, config, now, *, report=None):
        """Expose immutable forecasts and limits without pretending they are production predictions."""
        return PlanningBasis(
            config.revision,
            "test-energy-forecast",
            "placeholder",
            now + timedelta(minutes=30),
            self.problem,
        )


@asynccontextmanager
async def running(path, *, with_export=False):
    """Run the real app with isolated cached sources and no external provider or physical device calls."""
    now = datetime.now(UTC)
    original = price_series()
    shift = now - original.points[0].start
    series = replace(
        original,
        received_at=now,
        issued_at=now,
        points=tuple(
            replace(point, start=point.start + shift, end=point.end + shift)
            for point in original.points
        ),
    )
    store = make_store(path, PriceStore)
    store.save((series,))

    @asynccontextmanager
    async def prices(_database_engine):
        """Yield accepted typed prices without enabling network retrieval."""
        yield PriceService("NL", None, None, store)

    future = CachedFuture(now)
    if with_export:
        future.problem = installation_problem(
            tuple(
                replace(step, pv_kwh=pv)
                for step, pv in zip(future.problem.intervals, (0.75, 1), strict=True)
            ),
            battery=future.problem.batteries[0].battery,
        )
    runner = web.AppRunner(
        create_app(
            path,
            TOKEN,
            source="home_assistant",
            basis_source=future,
            solver=Solver(),
            price_factory=prices,
        )
    )
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    try:
        async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
            yield session, url
    finally:
        await runner.cleanup()
