"""Synthetic activity evidence through the same publishers used by real background work."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import web
from playwright.sync_api import expect

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Health, Outcome
from open_energy_planner.prices.adapters.home_assistant import AutomaticPublishedPrices
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from tests.app.price.test_ha_prices import report
from tests.frontend.browser.helpers import TOKEN, wait_for_product_reads

ACTIVITY_SCENARIO_TIME = datetime(2026, 11, 6, 12, tzinfo=UTC)


def open_activity_with_held_snapshot(page, url):
    """Connect with the real history reader while holding only the initial live response."""
    page.goto(url + "/activity")
    pending, history = [], []

    def record_history(request):
        if "/v1/activities?" in request.url:
            history.append(request)

    page.route("**/v1/events", lambda route: pending.append(route))
    page.on("request", record_history)
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    return pending, history


def release_activity_snapshot(page, url, pending):
    """Release the actual current snapshot, including its cursor, then settle any history reads."""
    snapshot = page.request.get(url + "/v1/events", headers={"Authorization": f"Bearer {TOKEN}"})
    assert snapshot.ok
    (route,) = pending
    route.fulfill(json=snapshot.json())
    expect(page.locator("#activity-health")).to_contain_text("Jeroen.nl")
    wait_for_product_reads(page)


def _register_market_rollover(app):
    """Use the real HA price owner and Activity writer around Dutch market midnight."""
    events = app[EVENTS]
    before = ACTIVITY_SCENARIO_TIME.replace(hour=22, minute=59)
    now = [before]
    service = None

    async def open_admission(_request):
        nonlocal service
        source = AutomaticPublishedPrices("NL", AsyncMock())
        service = PriceService(
            "NL", source, None, PriceStore(SqlDocuments(events.store.engine, "prices"))
        )
        service.events = events
        events.clock = lambda: now[0]
        source.receive(report(source, before), before)
        await service.refresh(before)
        identity = service.activity_requests[service.activity_owner(source), before.date()]
        return web.json_response({"activity_id": identity})

    async def roll_over(_request):
        if service is None:
            raise web.HTTPConflict(text="Open a market price activity first")
        now[0] = before + timedelta(minutes=2)
        await service.refresh(now[0])
        return web.json_response({"accepted": True})

    app.router.add_post("/_test/market-price-activity/open", open_admission)
    app.router.add_post("/_test/market-price-activity/rollover", roll_over)


def register(app):
    """Pin synthetic publishers and install test-only triggers before freezing the router."""
    started = monotonic()
    app[EVENTS].clock = lambda: ACTIVITY_SCENARIO_TIME + timedelta(seconds=monotonic() - started)
    error_body_release = asyncio.Event()

    async def streamed_error(request):
        """Send real 503 headers while retaining an unfinished synthetic response body."""
        response = web.StreamResponse(status=503, headers={"Content-Type": "text/plain"})
        await response.prepare(request)
        await response.write(b"PRIVATE_ACTIVITY_ERROR_BODY")
        await error_body_release.wait()
        # Browser cancellation intentionally closes the fixture response before release.
        with suppress(ConnectionResetError):
            await response.write_eof()
        return response

    async def release_error_body(_request):
        """Release the fixture writer even when the browser has already cancelled its stream."""
        error_body_release.set()
        return web.json_response({"accepted": True})

    async def live(_request):
        """Publish a real same-process transition while the browser is subscribed."""
        events = app[EVENTS]
        identity = await events.start("weather", "weather", "Live weather refresh")
        await events.finish(
            identity, Outcome.COMPLETED, "A usable weather forecast was received.", usable=True
        )
        return web.json_response({"accepted": True})

    async def history_state(request):
        """Publish synthetic persistence health transitions through the real event subscription."""
        events = app[EVENTS]
        events.history_available = (await request.json())["available"]
        events.publish("history", {"available": events.history_available, "lost_updates": 0})
        return web.json_response({"accepted": True})

    async def finish(request):
        """Complete an older synthetic execution through the real live publisher."""
        body = await request.json()
        identity = body["activity_id"]
        await app[EVENTS].finish(
            identity, Outcome.COMPLETED, "Older activity completed successfully.", usable=True
        )
        if body.get("reset"):
            app[EVENTS].epoch = uuid4().hex
            app[EVENTS].availability("weather", Health.AVAILABLE, "Missed completion recovered.")
        return web.json_response({"accepted": True})

    async def progress(request):
        """Publish a running update before a deliberately missed terminal event."""
        await app[EVENTS].update(
            (await request.json())["activity_id"], "Still running before reset."
        )
        app[EVENTS].availability("weather", Health.AVAILABLE, "Pre-reset progress received.")
        return web.json_response({"accepted": True})

    async def reset(request):
        """Invalidate the real replay cursor and wake subscriptions with an authoritative snapshot."""
        events = app[EVENTS]
        events.epoch = uuid4().hex
        events.availability("weather", Health.AVAILABLE, (await request.json())["detail"])
        return web.json_response({"accepted": True})

    async def burst(_request):
        """Produce enough real terminal updates to exercise bounded browser retention and paging."""
        events = app[EVENTS]
        for activity_index in range(150):
            identity = await events.start("weather", "weather", f"Weather burst {activity_index}")
            await events.finish(
                identity, Outcome.COMPLETED, "Usable synthetic weather.", usable=True
            )
        await events.flush()
        return web.json_response({"accepted": True})

    async def health(request):
        """Change or withdraw one synthetic source through the real live publisher."""
        body = await request.json()
        if body.get("state") is None:
            app[EVENTS].withdraw(body["owner"])
        else:
            app[EVENTS].availability(body["owner"], Health(body["state"]), body["detail"])
        return web.json_response({"accepted": True})

    async def contexts(_request):
        """Publish independent synthetic subjects and two failed plan valuations without hiding either."""
        events = app[EVENTS]
        start = datetime(2026, 10, 25, 0, 0, 17, tzinfo=UTC)
        end = start + timedelta(hours=2)
        subjects = [
            (
                "demand",
                "training",
                "Update consumption forecast",
                {"label": "Household consumption"},
            ),
            ("solar", "training", "Update solar forecast", {"label": "East roof, West roof"}),
            ("appliances", "history", "Learn appliance cycles", {"label": "Laundry <img src=x>"}),
            ("models", "training", "Compare forecast models", {"label": "East roof"}),
            (
                "forecast-quality",
                "quality",
                "Archive daily forecast",
                {"start": start.isoformat(), "end": end.isoformat()},
            ),
            (
                "planning",
                "planning",
                "Calculate energy plan",
                {"start": start.isoformat(), "end": end.isoformat()},
            ),
            (
                "settlement",
                "settlement",
                "Evaluate measured savings",
                {"start": start.isoformat(), "end": end.isoformat()},
            ),
        ]
        for owner, kind, title, context in subjects:
            if owner == "settlement":
                context.update(
                    waiting_start=(start + timedelta(hours=1)).isoformat(),
                    waiting_end=end.isoformat(),
                )
            identity = await events.start(owner, kind, title, context=context)
            await events.finish(
                identity,
                Outcome.SKIPPED,
                "This attempt processed 1 of 2 measured intervals. Published electricity prices are missing for the indicated interval. The next background check tries again. Previous published financial results remain available."
                if owner == "settlement"
                else "The captured period is being investigated.",
            )
        for offset in (0, 1):
            identity = await events.start(
                "contract-valuations",
                "settlement",
                "Recalculate plan value",
                context={
                    "label": "Archived plan",
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "plan_generated_at": (
                        start - timedelta(days=1) + timedelta(hours=10, minutes=offset * 15)
                    ).isoformat(),
                    "plan_strategy": "minimize cost",
                    "plan_id": f"example-plan-{offset}",
                },
            )
            await events.finish(
                identity,
                Outcome.FAILED,
                "Could not update the financial estimate for this archived plan. Its last successful estimate is retained. "
                "This does not change the active energy plan or its device commands. "
                "Open the corresponding plan under Planning to check its cost information and review Contract settings. "
                "If the cause is still unclear, report this activity for investigation.",
            )
        events.scheduled(
            "solar",
            "training",
            "Update solar forecast",
            events.clock() + timedelta(minutes=30),
            context={"label": "East roof, West roof"},
        )
        await events.flush()
        return web.json_response({"accepted": True})

    async def plan_link(request):
        """Publish a synthetic correction referencing an independently seeded real archive."""
        events = app[EVENTS]
        identity = await events.start(
            "contract-valuations",
            "settlement",
            "Recalculate plan value",
            context=await request.json(),
        )
        await events.finish(
            identity,
            Outcome.FAILED,
            "The prior estimate is retained. View the original plan to inspect its evidence.",
        )
        await events.flush()
        return web.json_response({"accepted": True})

    async def bonus_wait(_request):
        """Publish an independent historical-bonus message to test safe activity presentation."""
        start = datetime(2026, 11, 1, 12, 15, tzinfo=UTC)
        end = start + timedelta(minutes=15)
        events = app[EVENTS]
        identity = await events.start(
            "settlement",
            "settlement",
            "Evaluate measured savings",
            context={"start": start.isoformat(), "end": end.isoformat()},
        )
        await events.finish(
            identity,
            Outcome.SKIPPED,
            "This attempt processed 0 of 96 measured intervals. The historical bonus calculation needs stored export measurements around its checkpoint. Do not change a valid contract start date or enter an estimated bonus total to bypass this wait. Previous published financial results remain available.",
            context={"waiting_start": start.isoformat(), "waiting_end": end.isoformat()},
        )
        await events.flush()
        return web.json_response({"accepted": True})

    app.router.add_post("/_test/activity-bonus-wait", bonus_wait)

    app.router.add_post("/_test/activity-burst", burst)
    app.router.add_post("/_test/activity", live)
    app.router.add_post("/_test/activity-history", history_state)
    app.router.add_post("/_test/activity-health", health)
    app.router.add_post("/_test/activity-finish", finish)
    app.router.add_post("/_test/activity-progress", progress)
    app.router.add_get("/_test/activity-streamed-error", streamed_error)
    app.router.add_post("/_test/activity-release-error-body", release_error_body)
    app.router.add_post("/_test/activity-reset", reset)
    app.router.add_post("/_test/activity-contexts", contexts)
    app.router.add_post("/_test/activity-plan", plan_link)
    _register_market_rollover(app)


async def _seed_previous_activity_day(events, seed_time):
    """Populate the preceding day for cursor and selection tests."""
    for activity_index in range(32):
        events.clock = lambda activity_index=activity_index: (
            seed_time - timedelta(days=1, minutes=32 - activity_index)
        )
        identity = await events.start(
            "prices:nord_pool", "prices", f"Earlier-day prices {activity_index}"
        )
        await events.finish(identity, Outcome.COMPLETED, "Synthetic prices accepted.", usable=True)


async def _seed_current_price_activity(events, seed_time):
    """Create the two current pages with distinct providers and one unfinished row."""
    for activity_index in range(104):
        events.clock = lambda activity_index=activity_index: (
            seed_time - timedelta(minutes=110 - activity_index)
        )
        owner, title, provider = "prices:nord_pool", "Fetch published prices", "Nord Pool"
        if activity_index == 103:
            owner, title, provider = "prices:jeroen_nl:NL", "Fetch price forecast", "Jeroen.nl"
        elif activity_index == 102:
            owner, provider = "prices:epex_predictor:NL", "EpexPredictor"
            title = "Fetch price forecast for the next planning horizon and retain previously accepted prices"
        identity = await events.start(owner, "prices", title)
        if activity_index == 50:
            continue
        await events.finish(
            identity,
            Outcome.COMPLETED,
            f"Adapter: {provider}. Market: NL. Price data accepted.",
            usable=True,
        )


async def seed(app):
    """Seed the Amsterdam scenario's pinned local day, recovery and upcoming work."""
    events = app[EVENTS]
    now = events.clock()
    scenario_clock = events.clock
    seed_time = (
        now.astimezone(ZoneInfo("Europe/Amsterdam"))
        .replace(hour=12, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    try:
        await _seed_previous_activity_day(events, seed_time)
        await _seed_current_price_activity(events, seed_time)
        events.clock = lambda: seed_time - timedelta(minutes=3)
        identity = await events.start("weather", "weather", "Fetch weather")
        await events.finish(
            identity,
            Outcome.FAILED,
            "The provider request failed. Calendar forecasting remains available.",
        )
        events.clock = lambda: seed_time - timedelta(minutes=2)
        identity = await events.start("weather", "weather", "Fetch weather")
        await events.finish(identity, Outcome.COMPLETED, "Usable weather received.", usable=True)
        events.clock = lambda: seed_time - timedelta(minutes=1)
        await events.start("models", "training", "Update forecast model")
    finally:
        events.clock = scenario_clock
    events.availability("weather", Health.AVAILABLE, "Current weather is usable.")
    events.availability("solar-weather", Health.DEGRADED, "Retaining valid solar weather.")
    events.availability("temperature-weather", Health.AVAILABLE, "Current temperature is usable.")
    events.availability("models", Health.UNKNOWN, "Waiting for the current training outcome.")
    events.availability("prices:nord_pool:NL", Health.AVAILABLE, "Published NL prices are usable.")
    events.availability(
        "prices:epex_predictor:NL",
        Health.UNAVAILABLE,
        "NL forecast unavailable. Published prices remain usable.",
    )
    events.availability("prices:jeroen_nl:NL", Health.AVAILABLE, "NL forecast is usable.")
    events.scheduled("weather", "weather", "Fetch weather", now + timedelta(minutes=55))
    events.scheduled("models", "training", "Later model training", now + timedelta(hours=7))
    # The first browser read must see the prepared history, even on a slow test host.
    await events.flush()
