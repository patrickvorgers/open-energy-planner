"""Responsive app-owned setup against real authenticated API/storage, without physical devices."""

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from open_energy_planner.savings.evidence import evidence as plan_evidence
from tests.frontend.browser.helpers import (
    TOKEN,
    open_chart_series,
    open_primary_navigation,
    wait_for_product_reads,
)


@pytest.fixture
def automatic_plan_overview(app_page, request):
    """Serve immutable synthetic plan versions while controlling publication and browser time.

    The seeded plan begins on a UTC quarter boundary. Pause the browser clock 14 minutes
    later, leaving four 15-second publication polls until the next quarter. Older and newer
    versions clone that plan under distinct identities. The newer plan's first buy price is
    0.91, while the older plan uses 0.17. Current prices reuse the seeded tariff intervals with a buy price of 0.3 by default.
    Publication tests change that current price to 0.88.
    """
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    original = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0]
    comparison = page.request.get(
        url + f"/v1/plans/{original['plan_id']}/comparison", headers=headers
    ).json()
    beginning = datetime.fromisoformat(
        comparison["plan"]["input_snapshot"]["problem"]["intervals"][0]["start"]
    )
    older = {**original, "plan_id": "older-plan"}
    newer = {**original, "plan_id": "newly-published-plan", "strategy": "minimize consumption"}
    older_comparison = deepcopy(comparison)
    older_comparison["plan"].update(plan_id=older["plan_id"], strategy="minimize consumption")
    older_comparison["plan"]["input_snapshot"]["tariff_evidence"][0]["buy_price"] = 0.17
    older_comparison["plan"]["input_snapshot"]["problem"]["intervals"][0]["buy_price"] = 0.17
    new_comparison = deepcopy(comparison)
    new_comparison["plan"].update(plan_id=newer["plan_id"], strategy=newer["strategy"])
    new_comparison["plan"]["input_snapshot"]["tariff_evidence"][0]["buy_price"] = 0.91
    state = {
        "page": page,
        "beginning": beginning,
        "plans": [] if getattr(request, "param", None) == "preview" else [original, older],
        "original": original,
        "newer": newer,
        "comparisons": {
            original["plan_id"]: comparison,
            older["plan_id"]: older_comparison,
            newer["plan_id"]: new_comparison,
        },
        "comparison_reads": [],
        "failed_plans": set(),
        "failed_prices": False,
        "hold_comparison": False,
        "held_comparisons": [],
        "hold_prices": False,
        "held_prices": [],
        "poll_reads": 0,
        "hold_poll": False,
        "held_polls": [],
        "current_buy_price": 0.3,
        "older_page": [],
    }

    def plan_listing(route):
        """Expose a publication only when the controlled archive makes it available."""
        query = parse_qs(urlsplit(route.request.url).query)
        if query.get("limit") == ["1"]:
            state["poll_reads"] += 1
            if state["hold_poll"]:
                state["held_polls"].append(route)
                return
            route.fulfill(json={"plans": state["plans"][:1], "next_before": None})
        elif "before" in query:
            route.fulfill(json={"plans": state["older_page"], "next_before": None})
        else:
            route.fulfill(
                json={
                    "plans": state["plans"],
                    "next_before": "older-page" if state["older_page"] else None,
                }
            )

    def plan_comparison(route):
        """Count actual detail loads and allow a temporary failure of a newly published plan."""
        plan_id = route.request.url.rsplit("/", 2)[1]
        state["comparison_reads"].append(plan_id)
        if state["hold_comparison"]:
            state["held_comparisons"].append(route)
            page.evaluate("window.__oepComparisonHeld = true")
        elif plan_id in state["failed_plans"]:
            route.fulfill(status=503, body="Temporary archive failure")
        else:
            route.fulfill(json=state["comparisons"][plan_id])

    def current_prices(route):
        """Use independent current prices so a publication must reload both kinds of chart data."""
        if state["hold_prices"]:
            state["held_prices"].append(route)
            return
        if state["failed_prices"]:
            route.fulfill(status=503, body="Temporary price read failure")
            return
        intervals = deepcopy(comparison["plan"]["input_snapshot"]["tariff_evidence"])
        for interval in intervals:
            interval["buy_price"] = state["current_buy_price"]
        route.fulfill(
            json={"as_of": beginning.isoformat(), "currency": "EUR", "intervals": intervals}
        )

    page.clock.install(time=beginning)
    page.clock.pause_at(beginning + timedelta(minutes=14))
    page.add_init_script(
        "window.forceHidden = false; Object.defineProperty(document, 'hidden', {get: () => window.forceHidden});"
    )
    page.route("**/v1/plans?**", plan_listing)
    page.route("**/v1/plans/*/comparison?view=plan", plan_comparison)

    def simulations(route):
        """Keep supplemental replay paired with the synthetic plan selected by the first-stage route."""
        plan_id = route.request.url.rsplit("/", 2)[1]
        body = state["comparisons"][plan_id]
        route.fulfill(
            json={
                "plan_id": plan_id,
                **{key: value for key, value in body.items() if key not in ("plan", "evidence")},
            }
        )

    page.route("**/v1/plans/*/comparison?view=simulations", simulations)
    page.route("**/v1/prices/inputs", current_prices)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    if getattr(request, "param", None) == "preview":
        expect(page.locator("#current-price-status")).to_contain_text("Current tariff preview")
    else:
        expect(page.locator("#current-price-status")).to_be_empty()
    wait_for_product_reads(page)
    page.evaluate("window.initialPlanChart = Chart.getChart(document.getElementById('plan-chart'))")
    return state


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("select_latest_before_paging", [False, True])
def test_new_publication_and_list_refresh_keep_selected_historical_plan(
    automatic_plan_overview, select_latest_before_paging
):
    """Keep the original plan and price when a refreshed first page omits it."""
    state = automatic_plan_overview
    page = state["page"]
    selector = page.locator("#plan-version")
    selector.select_option("older-plan")
    expect(page.locator("#overview-status")).to_have_text("Connected")
    original_label = selector.locator("option:checked").inner_text()
    state["older_page"] = [state["plans"][1]]
    state["plans"] = [state["newer"], state["original"]]

    with page.expect_response("**/v1/plans?limit=1"):
        page.clock.run_for(15000)
    expect(selector.locator("option").first).to_have_attribute("value", state["newer"]["plan_id"])
    expect(selector).to_have_value("older-plan")

    page.get_by_role("button", name="Refresh overview", exact=True).click()
    wait_for_product_reads(page)
    expect(selector).to_have_value("older-plan")
    expect(selector.locator("option:checked")).to_have_text(original_label)
    assert state["newer"]["plan_id"] not in state["comparison_reads"]
    assert (
        page.locator("#price-chart").evaluate(
            "canvas => Chart.getChart(canvas).data.datasets[1].data[0].y"
        )
        == 0.17
    )
    width = page.viewport_size["width"]
    page.screenshot(path=f"results/ci/historical-selection-{width}.png")

    newest = state["newer"]["plan_id"]
    if select_latest_before_paging:
        selector.select_option(newest)
        expect(page.locator("#overview-status")).to_have_text("Connected")
    page.get_by_role("button", name="Load older plans", exact=True).click()
    expect(page.get_by_role("button", name="Load older plans", exact=True)).to_be_hidden()
    expect(selector).to_have_value(newest if select_latest_before_paging else "older-plan")
    expect(selector.locator('option[value="older-plan"]')).to_have_count(1)
    if not select_latest_before_paging:
        selector.select_option(newest)
        expect(page.locator("#overview-status")).to_have_text("Connected")
    assert state["comparison_reads"][-1] == newest


def add_frozen_household_component(plan):
    """Represent 1.5 kWh of original demand with 1 kWh remaining per quarter."""
    snapshot = plan["input_snapshot"]
    steps = [
        {"start": interval["start"], "duration_h": interval["duration_h"], "kwh": 1.0}
        for interval in snapshot["problem"]["intervals"]
    ]
    snapshot["load_components"] = [
        {
            "entity_id": None,
            "forecast_version": "synthetic-frozen-demand",
            "steps": steps,
            "forecast_steps": [{**step, "kwh": 1.5} for step in steps],
        }
    ]


def assert_original_household_views(page):
    """Keep original 6 kW forecast and remaining negative 4 kW AC use distinct."""
    assert (
        page.locator("#forecast-chart").evaluate(
            "canvas => Chart.getChart(canvas).data.datasets[0].data[0].y"
        )
        == 6
    )
    balance = page.locator("#plan-chart").evaluate(
        """canvas => Chart.getChart(canvas).data.datasets
            .find(dataset => dataset.label === 'Household base: AC')?.data[0]?.y"""
    )
    assert balance == -4


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_retained_original_keeps_frozen_demand_physical_balance_and_costs(automatic_plan_overview):
    """Publication and manual archive refresh keep one selected original as the evidence owner."""
    state = automatic_plan_overview
    page = state["page"]
    original = state["comparisons"]["older-plan"]
    add_frozen_household_component(original["plan"])
    selector = page.locator("#plan-version")
    selector.select_option("older-plan")
    expect(page.locator("#overview-status")).to_have_text("Connected")
    assert_original_household_views(page)
    cards = page.locator("#ems-costs > dl dd")
    expected = cards.all_text_contents()
    assert expected and all("EUR" in value for value in expected)

    state["plans"] = [state["newer"], state["original"]]
    with page.expect_response("**/v1/plans?limit=1"):
        page.clock.run_for(15000)
    expect(selector).to_have_value("older-plan")
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    wait_for_product_reads(page)
    expect(selector).to_have_value("older-plan")
    assert_original_household_views(page)
    expect(cards).to_have_text(expected)
    assert state["newer"]["plan_id"] not in state["comparison_reads"]


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("historical", [False, True])
def test_price_poll_preserves_original_plan_markers(automatic_plan_overview, historical):
    """Latest and historical plans retain their final daily marks during refresh polling."""
    state = automatic_plan_overview
    page = state["page"]
    start = state["beginning"]
    end = start + timedelta(minutes=15)
    day = {
        "day": start.date().isoformat(),
        "status": "final",
        "currency": "EUR",
        "quarters": [{"start": start.isoformat(), "end": end.isoformat(), "market_price": 0.1}],
        "cheapest": [start.isoformat()],
        "most_expensive": [],
    }
    page.route("**/v1/prices/daily?*", lambda route: route.fulfill(json={"days": [day]}))
    if historical:
        page.locator("#plan-version").select_option("older-plan")
    else:
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    wait_for_product_reads(page)
    expect(page.locator("#price-daily-status")).to_contain_text("Final selections are retained")
    page.evaluate(
        "window.originalPriceChart = Chart.getChart(document.getElementById('price-chart'))"
    )
    original = page.evaluate(
        "({rates: window.originalPriceChart.data.datasets, marks: window.originalPriceChart.dailyPriceQuarters})"
    )
    assert original["marks"]
    detail_reads = list(state["comparison_reads"])
    page.clock.run_for(15000)
    wait_for_product_reads(page)
    assert page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')) === window.originalPriceChart"
    )
    assert (
        page.evaluate(
            "({rates: window.originalPriceChart.data.datasets, marks: window.originalPriceChart.dailyPriceQuarters})"
        )
        == original
    )
    assert state["comparison_reads"] == detail_reads


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("refresh", ["publication", "manual"])
def test_plan_refresh_keeps_complete_comparison_until_replacement_arrives(
    automatic_plan_overview, refresh
):
    """A delayed refresh retains the original amounts and evidence until a complete response arrives."""
    state = automatic_plan_overview
    page = state["page"]
    page.evaluate("window.initialPlanTooltip = document.getElementById('plan-chart-tooltip')")
    benefit = page.locator("#ems-costs [data-benefit-state] dd").inner_text()
    costs = page.locator("#ems-costs").inner_text()
    evidence = page.locator("#plan-evidence").inner_text()
    description = page.locator("#plan-description").inner_text()
    page.evaluate("window.__oepComparisonHeld = false")
    state["hold_comparison"] = True
    if refresh == "publication":
        state["plans"].insert(0, state["newer"])
        page.clock.run_for(15000)
    else:
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#ems-costs [data-benefit-state] dd")).to_have_text(benefit)
    expect(page.locator("#overview-status")).to_contain_text("Showing the previously loaded plan")
    page.wait_for_function("() => window.__oepComparisonHeld === true")
    assert state["held_comparisons"]
    assert page.locator("#ems-costs").inner_text() == costs
    assert page.locator("#plan-evidence").inner_text() == evidence
    expect(page.locator("#plan-description")).to_have_text(description)
    expect(page.locator("#inspect-time")).to_be_enabled()
    assert page.evaluate(
        "window.initialPlanChart === Chart.getChart(document.getElementById('plan-chart'))"
    )
    assert page.evaluate(
        "window.initialPlanTooltip === document.getElementById('plan-chart-tooltip')"
    )
    page.locator(".optimizer-scenario").screenshot(
        path=f"results/ci/planning-retained-{refresh}-{page.viewport_size['width']}.png"
    )
    page.locator("#overview-status").scroll_into_view_if_needed()
    page.screenshot(
        path=f"results/ci/planning-refresh-status-{refresh}-{page.viewport_size['width']}.png"
    )
    held = state["held_comparisons"].pop()
    plan_id = held.request.url.rsplit("/", 2)[1]
    held.fulfill(json=state["comparisons"][plan_id])
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#plan-chart-tooltip")).to_have_count(1)
    assert page.evaluate("!window.initialPlanTooltip.isConnected")
    if refresh == "publication":
        expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("failed", [False, True])
def test_historical_selection_clears_previous_plan_until_its_own_read_succeeds(
    automatic_plan_overview, failed
):
    """Another selection never presents the previous plan's graphs or tables as its own, even on failure."""
    state = automatic_plan_overview
    page = state["page"]
    page.locator("#price-chart").press("Home")
    expect(page.locator("#linked-chart-reading")).to_contain_text("Revenue")
    state["hold_comparison"] = True
    with page.expect_request("**/v1/plans/older-plan/comparison?view=plan"):
        page.locator("#plan-version").select_option("older-plan")
    expect(page.locator("#overview-status")).to_have_text("Loading selected plan…")
    expect(page.locator("#plan-description")).to_have_text("Loading selected plan…")
    expect(page.locator("#linked-chart-reading")).to_be_empty()
    for rows in ("plan-rows", "plan-battery-rows", "plan-solar-rows", "expected-cost-rows"):
        expect(page.locator(f"#{rows}")).to_have_count(0)
    assert page.evaluate("""() => ['plan-chart', 'reference-chart', 'self-consumption-chart',
        'energy-chart', 'forecast-chart', 'price-chart'].every(id =>
        Chart.getChart(document.getElementById(id)).data.datasets.length === 0)""")
    expect(page.locator("#ems-costs [data-benefit-state] dd")).to_have_text("-")
    expect(page.locator("#inspect-time")).to_be_disabled()
    held = state["held_comparisons"].pop()
    if failed:
        held.fulfill(status=503, body="Temporary archive read failure")
        expect(page.locator("#plan-description")).to_have_text("Selected plan could not be loaded.")
        expect(page.locator("#inspect-time")).to_be_disabled()
        assert page.evaluate(
            "Chart.getChart(document.getElementById('plan-chart')).data.datasets.length === 0"
        )
    else:
        held.fulfill(json=state["comparisons"]["older-plan"])
        expect(page.locator("#overview-status")).to_contain_text("Connected")
        expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
        expect(page.locator("#inspect-time")).to_have_attribute("max", "1")
    expect(page.locator("#linked-chart-reading")).to_be_empty()


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_current_plan_moves_at_quarter_boundary_without_reloading_data(automatic_plan_overview):
    """Exact quarter rollover clips elapsed advice while an unchanged plan keeps its chart and data."""
    state = automatic_plan_overview
    page, beginning = state["page"], state["beginning"]
    original_reads = list(state["comparison_reads"])
    page.clock.run_for(59999)
    assert page.evaluate("window.initialPlanChart.scales.x.min") == beginning.timestamp() * 1000
    page.clock.run_for(1)
    expected_start = (beginning + timedelta(minutes=15)).timestamp() * 1000
    assert (
        page.evaluate("""() => ['plan-chart', 'reference-chart', 'self-consumption-chart',
        'forecast-chart', 'price-chart'].map(id =>
        Chart.getChart(document.getElementById(id)).scales.x.min)""")
        == [expected_start] * 5
    )
    assert state["comparison_reads"] == original_reads
    assert page.evaluate(
        "window.initialPlanChart === Chart.getChart(document.getElementById('plan-chart'))"
    )


@pytest.mark.parametrize("automatic_plan_overview", ["preview"], indirect=True)
@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("late_response", ["success", "failure"])
def test_late_current_preview_cannot_replace_selected_plan_prices(
    automatic_plan_overview, late_response
):
    """A late preview from an older refresh cannot replace or clear a newly selected plan."""
    state = automatic_plan_overview
    page = state["page"]
    state["hold_prices"] = True
    with page.expect_request("**/v1/prices/inputs"):
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    page.evaluate("Promise.resolve()")
    assert len(state["held_prices"]) == 1
    state["plans"].insert(0, state["newer"])
    with page.expect_response("**/v1/plans/newly-published-plan/comparison?view=plan"):
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_be_empty()
    if late_response == "failure":
        state["held_prices"][0].fulfill(status=503, body="Late preview failure")
    else:
        original = state["comparisons"][state["original"]["plan_id"]]["plan"]
        tariffs = deepcopy(original["input_snapshot"]["tariff_evidence"])
        for tariff in tariffs:
            tariff["buy_price"] = 0.88
        state["held_prices"][0].fulfill(
            json={"as_of": state["beginning"].isoformat(), "currency": "EUR", "intervals": tariffs}
        )
    wait_for_product_reads(page)
    assert (
        page.evaluate(
            "Chart.getChart(document.getElementById('price-chart')).data.datasets[1].data[0].y"
        )
        == 0.91
    )
    expect(page.locator("#current-price-status")).to_be_empty()
    expect(page.get_by_role("heading", name="Price inputs", exact=True)).to_have_count(1)
    expect(page.get_by_role("heading", name="Original plan prices", exact=True)).to_have_count(0)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_completed_publication_refreshes_plan_and_prices_without_manual_refresh(
    automatic_plan_overview,
):
    """A new archive identity replaces current chart values and keeps the chosen six-hour range."""
    state = automatic_plan_overview
    page = state["page"]
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    state["plans"].insert(0, state["newer"])
    state["current_buy_price"] = 0.88
    page.clock.run_for(15000)
    expect(page.locator("#plan-version")).to_have_value("newly-published-plan")
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
    page.wait_for_function("""() => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === 0.91""")
    assert page.evaluate("""() => ['price-chart'].map(id =>
        Chart.getChart(document.getElementById(id)).data.datasets[1].data[0].y)""") == [0.91]
    assert (
        page.evaluate("""() => {
        const graph = Chart.getChart(document.getElementById('plan-chart'));
        return graph.scales.x.max - graph.scales.x.min;
    }""")
        == 6 * 3600000
    )
    expect(page.get_by_role("button", name="Next 6 hours", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    page.locator("figure").filter(has=page.locator("#plan-chart")).screenshot(
        path=f"results/ci/planning-auto-refresh-{page.viewport_size['width']}.png"
    )
    page.locator('[data-hours="0"]').click()
    price_figure = page.locator("figure").filter(has=page.locator("#price-chart"))
    price_figure.scroll_into_view_if_needed()
    page.evaluate(
        "window.scrollBy(0, -(document.querySelector('.settings-mobilebar')?.getBoundingClientRect().height || 0))"
    )
    price_figure.screenshot(
        path=f"results/ci/latest-plan-price-inputs-{page.viewport_size['width']}.png"
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("recovery", ["same", "new"])
def test_repeated_publication_poll_failure_reports_retained_plan(automatic_plan_overview, recovery):
    """An unavailable archive leaves the current plan visible and reports that it may be stale."""
    state = automatic_plan_overview
    page = state["page"]
    connection = page.locator("#overview-status")
    status = page.locator("#plan-publication-status")
    listing = "**/v1/plans?limit=1"
    expect(connection).to_have_text("Connected")
    expect(status).to_be_hidden()
    if recovery == "new":
        state["plans"].insert(0, state["newer"])
    page.route(listing, lambda route: route.fulfill(status=503))

    for attempt in range(2):
        with page.expect_response(listing) as unavailable:
            page.clock.run_for(15000)
        assert unavailable.value.status == 503
        wait_for_product_reads(page)
        expect(page.locator("#plan-version")).to_have_value(state["original"]["plan_id"])
        assert page.evaluate(
            "window.initialPlanChart === Chart.getChart(document.getElementById('plan-chart'))"
        )
        expect(connection).to_have_text("Connected")
        if attempt == 0:
            expect(status).to_be_hidden()
        else:
            expect(status).to_be_visible()
            expect(status).to_have_text(
                "Latest plan updates are temporarily unavailable. Showing the last loaded plan."
            )

    page.unroute(listing)
    with page.expect_response(listing) as resumed:
        page.clock.run_for(15000)
    assert resumed.value.ok
    expect(page.locator("#plan-version")).to_have_value(state["plans"][0]["plan_id"])
    expect(connection).to_have_text("Connected")
    expect(status).to_be_hidden()


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("leave", ["historical", "savings", "manual"])
def test_late_publication_failure_cannot_warn_another_view(automatic_plan_overview, leave):
    """An old poll does not report a second failure after a view or explicit read supersedes it."""
    state = automatic_plan_overview
    page = state["page"]
    listing = "**/v1/plans?limit=1"
    pending = []

    def hold(route):
        pending.append(route)
        page.locator("body").evaluate(
            "(body, count) => body.dataset.heldPublicationPolls = String(count)", len(pending)
        )

    page.route(listing, hold)
    page.clock.run_for(15000)
    expect(page.locator("body")).to_have_attribute("data-held-publication-polls", "1")
    [first] = pending
    with page.expect_response(listing):
        first.fulfill(status=503)
    wait_for_product_reads(page)
    page.clock.run_for(15000)
    expect(page.locator("body")).to_have_attribute("data-held-publication-polls", "2")
    [_, held] = pending
    if leave == "historical":
        page.locator("#plan-version").select_option("older-plan")
        expect(page.locator("#overview-status")).to_have_text("Connected")
    elif leave == "savings":
        open_primary_navigation(page)
        page.get_by_role("link", name="Savings", exact=True).click()
        expect(page.locator("#savings-view")).to_be_visible()
        expect(page.locator("#savings-status")).not_to_contain_text("Loading")
    else:
        page.route("**/v1/plans?limit=20", lambda route: route.fulfill(status=503))
        page.get_by_role("button", name="Refresh overview", exact=True).click()
        expect(page.locator("#overview-status")).to_have_text("Cannot read this view (503).")

    with page.expect_response(listing):
        held.fulfill(status=503)
    wait_for_product_reads(page)
    status = page.locator("#plan-publication-status")
    expect(status).to_have_attribute("hidden", "")
    if leave == "manual":
        expect(page.locator("#overview-status")).to_have_text("Cannot read this view (503).")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("plan_view", ["empty", "historical"])
def test_current_prices_recover_independently_of_plan_selection(automatic_plan_overview, plan_view):
    """Retry the no-plan preview, while a historical selection retains its own frozen prices."""
    state = automatic_plan_overview
    page = state["page"]
    state["failed_prices"] = True
    if plan_view == "empty":
        state["plans"].clear()
    if plan_view == "historical":
        original_id = state["original"]["plan_id"]
        with page.expect_response(f"**/v1/plans/{original_id}/comparison?view=plan"):
            page.get_by_role("button", name="Refresh overview", exact=True).click()
    else:
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    if plan_view == "historical":
        with page.expect_response("**/v1/plans/older-plan/comparison?view=plan") as selected:
            page.locator("#plan-version").select_option("older-plan")
        assert selected.value.json()["plan"]["strategy"] == "minimize consumption"
        expect(page.locator("#plan-version")).to_have_value("older-plan")
        expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
        expect(page.locator("#current-price-status")).to_be_empty()
    else:
        expect(page.locator("#current-price-status")).to_have_text("Cannot read this view (503).")
        expect(page.locator("#plan-version option")).to_have_count(0)
    wait_for_product_reads(page)
    comparisons = list(state["comparison_reads"])
    state["failed_prices"] = False
    state["current_buy_price"] = 0.88
    page.clock.run_for(15000)
    page.wait_for_function(
        """expected => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === expected""",
        arg=0.17 if plan_view == "historical" else 0.88,
    )
    if plan_view == "historical":
        expect(page.locator("#current-price-status")).to_be_empty()
    else:
        expect(page.locator("#current-price-status")).to_contain_text("Current tariff preview")
    assert state["comparison_reads"] == comparisons
    expect(page.locator("#plan-version")).to_have_value(
        "older-plan" if plan_view == "historical" else ""
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("failed_view", ["plan", "prices"])
def test_failed_overview_reload_recovers_without_a_new_publication(
    automatic_plan_overview, failed_view
):
    """Retry the same latest plan or prices after a failed manual reload without redrawing good data."""
    state = automatic_plan_overview
    page = state["page"]
    open_chart_series(page, "price-chart").get_by_label("Import rate", exact=True).uncheck()
    current = state["plans"][0]["plan_id"]
    state["current_buy_price"] = 0.88
    if failed_view == "plan":
        state["failed_plans"].add(current)
    else:
        state["plans"].clear()
        state["failed_prices"] = True
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    status = "#overview-status" if failed_view == "plan" else "#current-price-status"
    expect(page.locator(status)).to_have_text(
        "Cannot read this view (503). Showing the previously loaded plan. The update is not available yet."
        if failed_view == "plan"
        else "Cannot read this view (503)."
    )
    wait_for_product_reads(page)
    comparisons = state["comparison_reads"].count(current)
    state["failed_plans"].clear()
    state["failed_prices"] = False
    page.clock.run_for(15000)
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    if failed_view == "plan":
        expect(page.locator("#current-price-status")).to_be_empty()
    else:
        expect(page.locator("#current-price-status")).to_contain_text("Current tariff preview")
    expect(page.locator("#plan-evidence-status")).not_to_contain_text("could not be loaded")
    expect(page.locator("#plan-version")).to_have_value(current if failed_view == "plan" else "")
    expect(
        open_chart_series(page, "price-chart").get_by_label("Import rate", exact=True)
    ).not_to_be_checked()
    assert page.evaluate(
        "!Chart.getChart(document.getElementById('price-chart')).isDatasetVisible(1)"
    )
    page.wait_for_function(
        """expected => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === expected""",
        arg=0.3 if failed_view == "plan" else 0.88,
    )
    assert state["comparison_reads"].count(current) == comparisons + (failed_view == "plan")


@pytest.mark.parametrize("automatic_plan_overview", ["preview"], indirect=True)
@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("manual_timing", ["before_poll", "during_poll"])
def test_poll_retry_preserves_an_active_manual_price_read(automatic_plan_overview, manual_timing):
    """A poll cannot replace manual prices while another overview read fails or archive polling resumes."""
    state = automatic_plan_overview
    page = state["page"]
    state["failed_prices"] = True
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_have_text("Cannot read this view (503).")
    wait_for_product_reads(page)
    if manual_timing == "before_poll":
        page.clock.run_for(14000)
        page.route(
            "**/v1/plans?limit=20",
            lambda route: route.fulfill(status=503, body="Archive unavailable"),
        )
    else:
        state["hold_poll"] = True
        with page.expect_request("**/v1/plans?limit=1"):
            page.clock.run_for(15000)
    state["failed_prices"] = False
    state["hold_prices"] = True
    with page.expect_response("**/v1/plans?limit=20"), page.expect_request("**/v1/prices/inputs"):
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    if manual_timing == "before_poll":
        page.clock.run_for(1000)
        assert state["poll_reads"] == 0
    else:
        with page.expect_event(
            "requestfinished", predicate=lambda request: "limit=1" in request.url
        ):
            state["held_polls"][0].fulfill(json={"plans": state["plans"][:1], "next_before": None})
        page.evaluate("Promise.resolve()")
    assert len(state["held_prices"]) == 1
    current = state["original"]["plan_id"]
    intervals = deepcopy(state["comparisons"][current]["plan"]["input_snapshot"]["tariff_evidence"])
    for interval in intervals:
        interval["buy_price"] = 0.88
    state["held_prices"][0].fulfill(
        json={
            "as_of": state["beginning"].isoformat(),
            "currency": "EUR",
            "intervals": intervals,
        }
    )
    page.wait_for_function("""() => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === 0.88""")
    expect(page.locator("#current-price-status")).to_contain_text("Saved contract rates")
    assert len(state["held_prices"]) == 1


@pytest.mark.parametrize("automatic_plan_overview", ["preview"], indirect=True)
@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_pending_price_retry_reads_after_publication_detection(automatic_plan_overview):
    """A pending price retry reads the new snapshot after archive detection, once per poll."""
    state = automatic_plan_overview
    page = state["page"]
    state["failed_prices"] = True
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_have_text("Cannot read this view (503).")
    wait_for_product_reads(page)
    state["failed_prices"] = False
    state["hold_poll"] = True
    page.evaluate("""() => {
        const originalFetch = window.fetch;
        window.priceReads = 0;
        window.fetch = (input, options) => {
            if (String(input).includes('/v1/prices/inputs')) window.priceReads++;
            return originalFetch(input, options);
        };
    }""")
    with page.expect_request("**/v1/plans?limit=1"):
        page.clock.run_for(15000)
    assert page.evaluate("window.priceReads") == 0
    state["plans"].insert(0, state["newer"])
    state["current_buy_price"] = 0.88
    state["held_polls"][0].fulfill(json={"plans": state["plans"][:1], "next_before": None})
    page.wait_for_function("""() => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === 0.91""")
    assert page.evaluate("window.priceReads") == 1


@pytest.mark.parametrize("automatic_plan_overview", ["plan", "preview"], indirect=True)
@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("failure", ["network", "json"])
def test_price_read_failures_never_display_private_exception_values(
    automatic_plan_overview, failure
):
    """Network and malformed JSON failures show owned recovery text without private exception values."""
    state = automatic_plan_overview
    page = state["page"]
    selected = bool(state["plans"])
    endpoint = "/v1/plans/older-plan/comparison" if selected else "/v1/prices/inputs"
    if failure == "json":
        page.route(
            "**" + endpoint + ("?view=plan" if selected else ""),
            lambda route: route.fulfill(
                content_type="application/json", body="PRIVATE_REVIEW_SENTINEL is not JSON"
            ),
        )
        explanation = "Cannot read this view: The response is unreadable. Please retry."
    else:
        page.evaluate(
            """endpoint => {
            const originalFetch = window.fetch;
            window.fetch = (input, options) => String(input).includes(endpoint)
                ? Promise.reject(new Error('PRIVATE_REVIEW_SENTINEL connection detail'))
                : originalFetch(input, options);
        }""",
            endpoint,
        )
        explanation = "Cannot read this view: Check the connection and retry."
    if selected:
        page.locator("#plan-version").select_option("older-plan")
    else:
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_contain_text(explanation)
    assert "PRIVATE" not in page.locator("body").inner_text()
    expect(page.locator("#price-chart")).to_be_hidden()


@pytest.mark.parametrize("automatic_plan_overview", ["preview"], indirect=True)
@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_empty_price_preview_is_explicitly_unavailable(automatic_plan_overview):
    """A successful read with no intervals cannot claim that saved rates are visible."""
    state = automatic_plan_overview
    page = state["page"]
    page.route(
        "**/v1/prices/inputs",
        lambda route: route.fulfill(
            json={"as_of": state["beginning"].isoformat(), "currency": "EUR", "intervals": []}
        ),
    )
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_have_text(
        "Current price preview unavailable: No price intervals available."
    )
    expect(page.locator("#price-chart")).to_be_hidden()
    assert page.evaluate("""() => Chart.getChart(document.getElementById('price-chart'))
        .data.datasets.every(series => series.data.length === 0)""")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_initial_plan_lookup_never_flashes_current_tariff_preview(app_page):
    """The initial pending archive lookup cannot briefly show unrelated current prices as plan inputs."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    listing = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()
    held, preview_reads = [], []
    page.route("**/v1/plans?limit=20", lambda route: held.append(route))
    page.route("**/v1/prices/inputs", lambda route: preview_reads.append(route))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    with page.expect_request("**/v1/plans?limit=20"):
        page.get_by_role("button", name="Connect", exact=True).click()
    page.evaluate("Promise.resolve()")
    assert len(held) == 1
    assert preview_reads == []
    expect(page.locator("#current-price-status")).not_to_contain_text("Current tariff preview")
    held[0].fulfill(json=listing)
    expect(page.locator("#current-price-status")).to_be_empty()
    expect(page.locator("#price-chart-legend")).to_contain_text("Import rate")
    assert preview_reads == []


@pytest.mark.parametrize("automatic_plan_overview", ["preview"], indirect=True)
@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_no_plan_preview_reads_after_the_listing_timeout(automatic_plan_overview):
    """A timed-out listing cannot spend the independent healthy preview read's timeout budget."""
    state = automatic_plan_overview
    page = state["page"]
    held = []
    page.route("**/v1/plans?limit=20", lambda route: held.append(route))
    state["current_buy_price"] = 0.88
    with page.expect_request("**/v1/plans?limit=20"):
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    page.clock.run_for(5001)
    expect(page.locator("#current-price-status")).to_contain_text("Current tariff preview")
    expect(page.locator("#price-chart")).to_be_visible()
    page.wait_for_function("""() => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === 0.88""")
    assert len(held) == 1
    held[0].fulfill(json={"plans": [], "next_before": None})


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("hung_view", ["listing", "simulations", "comparison", "prices"])
def test_stalled_overview_load_cancels_before_publication_poll(automatic_plan_overview, hung_view):
    """A bounded overview load releases polling even when one of its view reads never responds."""
    state = automatic_plan_overview
    page = state["page"]
    if hung_view == "prices":
        state["plans"].clear()
    pattern = {
        "listing": "**/v1/plans?limit=20",
        "simulations": "**/v1/plans/*/comparison?view=simulations",
        "comparison": "**/v1/plans/*/comparison?view=plan",
        "prices": "**/v1/prices/inputs",
    }[hung_view]
    held = []

    def hold_read(route):
        """Keep only the selected overview request open until its deadline cancels it."""
        held.append(route)

    page.route(pattern, hold_read)
    with page.expect_request(pattern):
        page.get_by_role("button", name="Refresh overview", exact=True).click()
    with page.expect_event(
        "requestfailed", predicate=lambda request: request.url == held[0].request.url
    ):
        page.clock.run_for(5001)
    assert len(held) == 1
    held[0].fulfill(status=503, body="Late response after cancellation")
    page.unroute(pattern, hold_read)
    wait_for_product_reads(page)
    state["plans"].insert(0, state["newer"])
    with page.expect_response("**/v1/plans/newly-published-plan/comparison?view=plan"):
        page.clock.run_for(15000 - 5001)
    expect(page.locator("#plan-version")).to_have_value("newly-published-plan")
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
    expect(page.locator("#overview-status")).to_contain_text("Connected")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_historical_selection_survives_publication_and_quarter_rollover(automatic_plan_overview):
    """New advice never replaces the selected historical prices, time range or legend choice."""
    state = automatic_plan_overview
    page = state["page"]
    page.locator("#plan-version").select_option("older-plan")
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
    open_chart_series(page, "price-chart").get_by_label("Import rate", exact=True).uncheck()
    before = page.evaluate("""() => {
        window.historicalChart = Chart.getChart(document.getElementById('plan-chart'));
        return {start: window.historicalChart.scales.x.min,
            data: window.historicalChart.data.datasets.map(dataset => dataset.data)};
    }""")
    original_reads = list(state["comparison_reads"])
    state["plans"].insert(0, state["newer"])
    state["current_buy_price"] = 0.88
    page.clock.run_for(15000)
    page.wait_for_function("""() => Chart.getChart(document.getElementById('price-chart'))
        ?.data.datasets[1]?.data[0]?.y === 0.17""")
    page.clock.run_for(45000)
    expect(
        open_chart_series(page, "price-chart").get_by_label("Import rate", exact=True)
    ).not_to_be_checked()
    assert page.evaluate(
        "!Chart.getChart(document.getElementById('price-chart')).isDatasetVisible(1)"
    )
    expect(page.locator("#plan-version option")).to_have_count(3)
    expect(page.locator("#plan-version")).to_have_value("older-plan")
    assert (
        page.evaluate("""() => ({start: window.historicalChart.scales.x.min,
        data: window.historicalChart.data.datasets.map(dataset => dataset.data)})""")
        == before
    )
    assert state["comparison_reads"] == original_reads
    assert page.evaluate(
        "window.historicalChart === Chart.getChart(document.getElementById('plan-chart'))"
    )
    open_chart_series(page, "price-chart").get_by_label("Import rate", exact=True).check()
    price_figure = page.locator("figure").filter(has=page.locator("#price-chart"))
    price_figure.scroll_into_view_if_needed()
    page.evaluate(
        "window.scrollBy(0, -(document.querySelector('.settings-mobilebar')?.getBoundingClientRect().height || 0))"
    )
    price_figure.screenshot(
        path=f"results/ci/historical-plan-price-inputs-{page.viewport_size['width']}.png"
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("failed_view", ["plan", "prices"])
def test_failed_new_plan_comparison_retries_without_another_publication(
    automatic_plan_overview, failed_view
):
    """Retry a failed publication read without another identity or unnecessary successful-plan redraw."""
    state = automatic_plan_overview
    page = state["page"]
    state["plans"].insert(0, state["newer"])
    state["current_buy_price"] = 0.88
    if failed_view == "plan":
        state["failed_plans"].add("newly-published-plan")
    else:
        state["failed_prices"] = True
    page.clock.run_for(15000)
    expect(page.locator("#plan-version")).to_have_value("newly-published-plan")
    if failed_view == "plan":
        expect(page.locator("#overview-status")).to_have_text(
            "Cannot read this view (503). Showing the previously loaded plan. The update is not available yet."
        )
        assert page.evaluate(
            "window.initialPlanChart === Chart.getChart(document.getElementById('plan-chart'))"
        )
    else:
        expect(page.locator("#current-price-status")).to_be_empty()
        expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
        page.evaluate(
            "window.publishedPlanChart = Chart.getChart(document.getElementById('plan-chart'))"
        )
    state["failed_plans"].clear()
    state["failed_prices"] = False
    page.clock.run_for(15000)
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#current-price-status")).to_be_empty()
    assert (
        page.evaluate(
            "Chart.getChart(document.getElementById('price-chart')).data.datasets[1].data[0].y"
        )
        == 0.91
    )
    assert state["comparison_reads"].count("newly-published-plan") == (
        2 if failed_view == "plan" else 1
    )
    if failed_view == "prices":
        assert page.evaluate(
            "window.publishedPlanChart === Chart.getChart(document.getElementById('plan-chart'))"
        )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("hung_view", ["comparison", "prices"])
def test_hung_publication_read_times_out_before_the_next_completed_plan(
    automatic_plan_overview, hung_view
):
    """The read deadline cancels a hanging batch so a later completed publication can load."""
    state = automatic_plan_overview
    page = state["page"]
    state["plans"].insert(0, state["newer"])
    state["hold_" + hung_view] = True
    if hung_view == "prices":
        with page.expect_response("**/v1/plans/newly-published-plan/comparison?view=plan"):
            page.clock.run_for(15000)
        expect(page.locator("#overview-status")).to_contain_text("Connected")
        expect(page.locator("#current-price-status")).to_be_empty()
        assert state["held_prices"] == []
        assert (
            page.evaluate(
                "Chart.getChart(document.getElementById('price-chart')).data.datasets[1].data[0].y"
            )
            == 0.91
        )
        return
    held_path = (
        "/v1/plans/newly-published-plan/comparison?view=plan"
        if hung_view == "comparison"
        else "/v1/prices/inputs"
    )
    with page.expect_event(
        "requestfailed", predicate=lambda request: request.url.endswith(held_path), timeout=8000
    ) as cancelled:
        # The archive response must start the bounded read before advancing its deadline.
        with page.expect_request("**" + held_path):
            page.clock.run_for(15000)
        page.clock.run_for(5001)
    assert cancelled.value.failure
    assert len(state["held_comparisons" if hung_view == "comparison" else "held_prices"]) == 1
    if hung_view == "comparison":
        expect(page.locator("#overview-status")).not_to_contain_text("Connected")
    else:
        expect(page.locator("#price-chart")).to_be_hidden()
    state["held_comparisons" if hung_view == "comparison" else "held_prices"][0].fulfill(
        status=503, body="Late response after cancellation"
    )
    wait_for_product_reads(page)
    state["hold_" + hung_view] = False
    later = {**state["newer"], "plan_id": "later-completed-plan", "strategy": "minimize cost"}
    details = deepcopy(state["comparisons"]["newly-published-plan"])
    details["plan"].update(plan_id=later["plan_id"], strategy=later["strategy"])
    details["plan"]["input_snapshot"]["tariff_evidence"][0]["buy_price"] = 0.73
    state["comparisons"][later["plan_id"]] = details
    state["plans"].insert(0, later)
    with page.expect_response(
        "**/v1/plans/later-completed-plan/comparison?view=plan", timeout=8000
    ):
        # Reach the next poll without skipping past that request's new deadline.
        page.clock.run_for(15000 - 5001)
    expect(page.locator("#plan-version")).to_have_value("later-completed-plan")
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize cost")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    assert (
        page.evaluate(
            "Chart.getChart(document.getElementById('price-chart')).data.datasets[1].data[0].y"
        )
        == 0.73
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_hidden_page_resumes_once_and_slow_poll_keeps_user_selection(automatic_plan_overview):
    """A late newest-plan response leaves the user's selected historical identity, exact rates and chart state intact."""
    state = automatic_plan_overview
    page = state["page"]
    page.evaluate("window.forceHidden = true")
    page.clock.run_for(30000)
    assert state["poll_reads"] == 0
    state["plans"].insert(0, state["newer"])
    state["current_buy_price"] = 0.88
    state["hold_poll"] = True
    with page.expect_request("**/v1/plans?limit=1"):
        page.evaluate(
            "window.forceHidden = false; document.dispatchEvent(new Event('visibilitychange'))"
        )
    page.clock.run_for(3000)
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    assert len(state["held_polls"]) == 1
    assert state["poll_reads"] == 1
    page.locator("#plan-version").select_option("older-plan")
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize consumption")
    price_state = """() => {
        const chart = Chart.getChart(document.getElementById('price-chart'));
        return {rate: chart.data.datasets[1].data[0].y, ranks: chart.dailyPriceQuarters};
    }"""
    page.wait_for_function(
        """() => {
            const chart = Chart.getChart(document.getElementById('price-chart'));
            return chart?.data.datasets[1]?.data[0]?.y === 0.17
                && !chart.dailyPricePending && Array.isArray(chart.dailyPriceQuarters);
        }"""
    )
    frozen = page.evaluate(price_state)
    assert frozen["rate"] == 0.17
    reads = list(state["comparison_reads"])
    state["held_polls"][0].fulfill(json={"plans": state["plans"][:1], "next_before": None})
    expect(page.locator("#plan-version option")).to_have_count(3)
    expect(page.locator("#plan-version")).to_have_value("older-plan")
    assert state["comparison_reads"] == reads
    wait_for_product_reads(page)
    assert page.evaluate(price_state) == frozen
    expect(page.locator("#current-price-status")).to_be_empty()
    expect(page.locator("#price-daily-status")).to_contain_text(
        "Spot market prices ranked across each complete installation day"
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_cached_page_restore_restarts_one_poll_and_updates_the_time_window(automatic_plan_overview):
    """Page exit stops timers and restoration immediately catches up without duplicate polling intervals."""
    state = automatic_plan_overview
    page = state["page"]
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    page.clock.run_for(900000)
    assert state["poll_reads"] == 0
    assert (
        page.evaluate("window.initialPlanChart.scales.x.min")
        == state["beginning"].timestamp() * 1000
    )
    with page.expect_response("**/v1/plans?limit=1"):
        page.evaluate(
            "window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))"
        )
    expected_start = (state["beginning"] + timedelta(minutes=15)).timestamp() * 1000
    assert page.evaluate("window.initialPlanChart.scales.x.min") == expected_start
    assert state["poll_reads"] == 1
    with page.expect_response("**/v1/plans?limit=1"):
        page.clock.run_for(15000)
    assert state["poll_reads"] == 2


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_future_strategy_choice_shares_measured_soc_and_shows_baseline_benefit(app_page):
    """Both spend 2 kWh at 0.20 EUR stored value instead of 0.30 EUR grid cost, saving 0.20 EUR."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    document = page.request.get(url + f"/v1/plans/{plan_id}/comparison", headers=headers).json()
    beginning = datetime.fromisoformat(
        document["plan"]["input_snapshot"]["problem"]["intervals"][0]["start"]
    )
    page.clock.install(time=beginning)
    page.clock.pause_at(beginning + timedelta(minutes=1))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#self-consumption-chart")).to_be_visible()
    expect(page.locator("#expected-benefit")).to_be_empty()
    expect(page.locator("#self-consumption-issue")).to_be_empty()
    for cost_id in ("ems-costs", "self-consumption-costs"):
        expect(page.locator(f"#{cost_id} > dl dd")).to_have_text(["0.40 EUR", "0.20 EUR"])
        expect(page.locator(f"#{cost_id} [data-benefit-state]")).to_have_attribute(
            "data-benefit-state", "positive"
        )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.locator("#ems-costs").scroll_into_view_if_needed()
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=f"results/ci/common-soc-choice-{page.viewport_size['width']}.png")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize(
    "kinds",
    [
        ("published", "forecast"),
        ("forecast", "published"),
        ("published", "published"),
        ("forecast", "forecast"),
        (None, None),
        ("unrecognized", "unrecognized"),
    ],
)
def test_forecast_price_intervals_are_dotted_in_current_and_original_charts(app_page, kinds):
    """All tariff lines use dotted forecasts and solid published rates on desktop/mobile.

    The saved fixture has exactly two 15-minute tariff intervals for the strict
    classification pairing. Its added bonus produces four price datasets: spot,
    import, export and bonus-inclusive export. Each dataset must retain the
    independently specified style of both intervals.
    """
    page, url = app_page
    current = _provide_plan_price_classifications(page, url, kinds)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#price-chart-legend")).to_contain_text("Export rate incl. bonus")

    assert page.evaluate("""() => Chart.getChart(document.getElementById('price-chart'))
        .data.datasets.map(series => series.borderColor)""") == [
        "#d9a300",
        "#d56788",
        "#399bc1",
        "#9255b7",
    ]
    expected = [[kind == "forecast" for kind in kinds]] * 4
    for chart_id in ("price-chart",):
        assert _rendered_plan_price_intervals(page, chart_id) == expected
        open_chart_series(page, chart_id).get_by_label("Import rate", exact=True).uncheck()
        open_chart_series(page, chart_id).get_by_label("Import rate", exact=True).check()
        assert _rendered_plan_price_intervals(page, chart_id) == expected
    _assert_price_tooltip_excludes_provenance(page, kinds)
    if kinds == ("published", "forecast"):
        page.locator("#price-chart").scroll_into_view_if_needed()
        page.screenshot(path=f"results/ci/current-price-lines-{page.viewport_size['width']}.png")
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    assert _rendered_plan_price_intervals(page, "price-chart") == expected
    for tariff in current["intervals"]:
        tariff["price_kind"] = "published"
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    wait_for_product_reads(page)
    assert _rendered_plan_price_intervals(page, "price-chart") == expected
    page.route(
        "**/v1/plans?**", lambda route: route.fulfill(json={"plans": [], "next_before": None})
    )
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_contain_text("Current tariff preview")
    assert _rendered_plan_price_intervals(page, "price-chart") == [[False, False]] * 4
    assert page.evaluate("""() => Chart.getChart(document.getElementById('price-chart'))
        .data.datasets.map(series => series.borderColor)""") == [
        "#d9a300",
        "#d56788",
        "#399bc1",
        "#9255b7",
    ]
    page.unroute("**/v1/plans?**")
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_be_empty()
    assert _rendered_plan_price_intervals(page, "price-chart") == expected
    if kinds == ("published", "forecast"):
        page.locator('[data-hours="0"]').click()
        page.locator("#price-chart").scroll_into_view_if_needed()
        page.screenshot(path=f"results/ci/forecast-price-lines-{page.viewport_size['width']}.png")


def _provide_plan_price_classifications(page, url, kinds):
    """Preserve saved interval classification alongside a separate current-price input."""
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    comparison = page.request.get(url + f"/v1/plans/{plan_id}/comparison", headers=headers).json()
    snapshot = comparison["plan"]["input_snapshot"]
    tariffs = snapshot["tariff_evidence"]
    page.clock.set_fixed_time(datetime.fromisoformat(tariffs[0]["start"]))
    for tariff, kind in zip(tariffs, kinds, strict=True):
        tariff["price_kind"] = kind
        # Source names must not override explicit published/forecast classification.
        tariff["source_id"] = "nord_pool" if kind == "forecast" else "other_market"
        tariff["total_export_price"] = 0.05
    snapshot["problem"]["export_bonuses"] = [{"rates": [0.05, 0.05]}]
    current = {
        "as_of": tariffs[0]["start"],
        "currency": "EUR",
        "has_bonus": True,
        "coverage": "complete",
        "issue": None,
        "intervals": deepcopy(tariffs),
    }
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=comparison))
    page.route("**/v1/prices/inputs", lambda route: route.fulfill(json=current))
    return current


def _rendered_plan_price_intervals(page, chart_id):
    """Read the segment styles Chart.js uses to stroke each original interval."""
    return page.evaluate(
        """id => {
            const chart = Chart.getChart(document.getElementById(id));
            return chart.data.datasets.map((dataset, index) => {
                const line = chart.getDatasetMeta(index).dataset;
                return [0, 2].map(start => {
                    const segment = line.segments.find(segment => segment.start <= start && segment.end >= start + 1);
                    return (segment?.style?.borderDash || line.options.borderDash).length > 0;
                });
            });
        }""",
        chart_id,
    )


def _assert_price_tooltip_excludes_provenance(page, kinds):
    """Keep the price tooltip compact while the chart retains the original rate strokes."""
    for interval_index in range(len(kinds)):
        page.evaluate(
            """index => {
                const chart = Chart.getChart(document.getElementById('price-chart'));
                chart.tooltip.setActiveElements([{datasetIndex: 0, index: index * 2}], {x: 0, y: 0});
                chart.update('none');
            }""",
            interval_index,
        )
        tooltip = page.locator("#price-chart-tooltip")
        expect(tooltip).to_be_visible()
        expect(tooltip).not_to_contain_text("market rate provenance")
        expect(tooltip).not_to_contain_text("Published market rate")
        expect(tooltip).not_to_contain_text("Forecast market rate")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_missing_middle_tariff_segment_stays_a_gap_in_all_original_price_series(app_page):
    """Two recorded rates separated by a missing quarter have null breaks, never an invented connecting rate."""
    page, url = app_page

    def missing_quarter(route):
        """Keep exact original endpoint rates while making a deliberately incomplete tariff archive."""
        body = route.fetch().json()
        tariffs = body["plan"]["input_snapshot"]["tariff_evidence"]
        later = deepcopy(tariffs[-1])
        later["start"] = (
            datetime.fromisoformat(later["start"]) + timedelta(minutes=15)
        ).isoformat()
        later["end"] = (datetime.fromisoformat(later["end"]) + timedelta(minutes=15)).isoformat()
        later["price_kind"] = "forecast"
        body["plan"]["input_snapshot"]["tariff_evidence"] = [tariffs[0], later]
        route.fulfill(json=body)

    page.route("**/v1/plans/*/comparison?view=plan", missing_quarter)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    state = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).data.datasets.map(dataset => dataset.data.map(point => point.y))"
    )
    assert state == [
        [0.1, 0.1, None, None, 0.1, 0.1],
        [0.3, 0.3, None, None, 0.3, 0.3],
        [0, 0, None, None, 0, 0],
    ]


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_partial_first_interval_uses_quarter_axis_without_inventing_prior_energy(app_page):
    """Partial opening and closing quarters keep full widths, explicit coverage and aligned shared time axes."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    identity = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(url + f"/v1/plans/{identity}/comparison", headers=headers).json()
    first = body["plan"]["input_snapshot"]["problem"]["intervals"][0]
    beginning = datetime.fromisoformat(first["start"])
    partial = beginning + timedelta(minutes=10)
    first["start"] = partial.isoformat()
    first["duration_h"] = 5 / 60
    body["plan"]["input_snapshot"]["problem"]["intervals"][-1]["duration_h"] = 5 / 60
    body["comparison"] = None
    body["scenarios"] = {}
    page.clock.set_fixed_time(partial)
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=body))
    page.route(
        "**/v1/plans/*/comparison?view=simulations",
        lambda route: route.fulfill(
            json={
                "plan_id": body["plan"]["plan_id"],
                **{key: value for key, value in body.items() if key not in ("plan", "evidence")},
            }
        ),
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    state = page.evaluate("""() => ({
        forecastTicks: Chart.getChart(document.getElementById("forecast-chart")).scales.x.ticks.map(tick => tick.value),
        axes: ['plan-chart','reference-chart','self-consumption-chart','forecast-chart','price-chart'].map(id => Chart.getChart(document.getElementById(id)).scales.x.min),
        ends: ['plan-chart','reference-chart','self-consumption-chart','forecast-chart','price-chart'].map(id => Chart.getChart(document.getElementById(id)).scales.x.max),
        first: Chart.getChart(document.getElementById('plan-chart')).data.datasets[0].data[0],
        last: Chart.getChart(document.getElementById('plan-chart')).data.datasets[0].data.at(-1)
    })""")
    assert state["axes"] == [beginning.timestamp() * 1000] * 5
    assert state["forecastTicks"] == [
        (beginning + timedelta(minutes=minutes)).timestamp() * 1000 for minutes in (0, 15, 30)
    ]
    assert state["first"]["start"] == beginning.timestamp() * 1000
    assert state["first"]["end"] == (beginning + timedelta(minutes=15)).timestamp() * 1000
    assert state["first"]["coveredStart"] == partial.timestamp() * 1000
    assert state["ends"] == [(beginning + timedelta(minutes=30)).timestamp() * 1000] * 5
    assert state["last"]["start"] == (beginning + timedelta(minutes=15)).timestamp() * 1000
    assert state["last"]["end"] == (beginning + timedelta(minutes=30)).timestamp() * 1000
    assert state["last"]["coveredStart"] == (beginning + timedelta(minutes=15)).timestamp() * 1000
    assert state["last"]["coveredEnd"] == (beginning + timedelta(minutes=20)).timestamp() * 1000
    page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('plan-chart'));
        chart.tooltip.setActiveElements([{datasetIndex:0,index:0}],{x:0,y:0});
        chart.update('none');
    }""")
    expect(page.locator("#plan-chart-tooltip")).to_contain_text(
        "Partial quarter: Mean power covers"
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_missing_spot_price_is_a_gap_while_original_effective_prices_remain_visible(app_page):
    """Old plans without wholesale evidence show null spot values and preserve import/export interval prices."""
    page, url = app_page

    def remove_prices(route):
        """Omit historical wholesale evidence without altering the retained physical/effective plan input."""
        response = route.fetch()
        body = response.json()
        body["plan"]["input_snapshot"]["tariff_evidence"] = []
        route.fulfill(json=body)

    page.route("**/v1/plans/*/comparison?view=plan", remove_prices)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    state = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).data.datasets.map(dataset => dataset.data)"
    )
    assert not state[0] or all(point["y"] is None for point in state[0])
    assert {point["y"] for point in state[1]} == {0.3}
    assert {point["y"] for point in state[2]} == {0}


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("wear_rate", [0.025, 0.004])
def test_original_wear_coefficient_preserves_precision_without_changing_other_money(
    app_page, wear_rate
):
    """Desktop/mobile retain the exact wear coefficient while totals, other rates, watts and percentages keep their display rules."""
    from open_energy_planner.savings.evidence import evidence

    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    identity = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(url + f"/v1/plans/{identity}/comparison", headers=headers).json()
    plan = body["plan"]
    plan["input_snapshot"]["problem"]["batteries"][0]["battery"]["wear_cost_per_kwh"] = wear_rate
    plan["input_snapshot"]["problem"]["terminal_valuations"][0]["rate"] = 0.004
    plan["independent_costs"]["import_cost"] = 0.025
    body["evidence"] = evidence(plan)
    page.route(
        "**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json={"plan": plan})
    )
    page.route(
        "**/v1/plans/*/comparison?view=evidence",
        lambda route: route.fulfill(json={"plan_id": identity, "evidence": body["evidence"]}),
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.get_by_text("Understand this plan", exact=True).click()
    page.get_by_text("Inputs and assumptions for this plan", exact=True).click()
    panel = page.locator("#plan-evidence")
    coefficient = panel.locator("dt", has_text="Wear per internal kWh discharged").locator("+ dd")
    expect(coefficient).to_have_text(f"{wear_rate} EUR/kWh")
    expect(panel.locator("dt", has_text="Import cost").locator("+ dd")).to_have_text("0.03 EUR")
    expect(panel.locator("dt", has_text="Net value per internal kWh").locator("+ dd")).to_have_text(
        "0.00 EUR/kWh"
    )
    expect(panel.locator("dt", has_text="Grid import limit").locator("+ dd")).to_have_text(
        "10,000 W"
    )
    expect(panel.get_by_text("Charge efficiency", exact=True).locator("+ dd")).to_have_text(
        "100.0 %"
    )
    panel.locator("article").filter(has_text=": Starting conditions").screenshot(
        path=f"results/ci/battery-wear-precision/evidence-{wear_rate}-{page.viewport_size['width']}.png"
    )


@pytest.mark.parametrize("app_site", ["savings", "savings_corrected"], indirect=True)
def test_plan_evidence_is_readable_original_and_follows_selected_interval(app_page):
    """Desktop/mobile inspect original .3 prices, 4000-W discharge and 25→0% SoC even after a contract correction."""
    page, url = app_page
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.get_by_text("Understand this plan", exact=True).click()
    page.get_by_text("Selected interval details", exact=True).click()
    panel = page.locator("#interval-evidence")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("Discharge power limit reached")
    expect(panel).to_contain_text("25.0 %")
    price_card = panel.get_by_role("heading", name="Electricity rates", exact=True).locator("..")
    expect(price_card).to_contain_text("0.30 EUR/kWh")
    expect(price_card).to_contain_text("Published")
    expect(page.locator("#plan-evidence-panel")).to_contain_text(
        "Alternatives have not been evaluated"
    )
    expect(page.locator("#evidence-period")).to_contain_text(
        "All totals below cover this whole period"
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    archived_plan = page.request.get(
        url + f"/v1/plans/{plan_id}/comparison", headers=headers
    ).json()["plan"]
    seeded_period_start = datetime.fromisoformat(archived_plan["generated_at"])
    formatted_timestamps = page.evaluate(
        "values => values.map(value => new Date(value).toLocaleString('en-US', {year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZone: 'UTC'}))",
        [
            (seeded_period_start + timedelta(minutes=minute_offset)).isoformat()
            for minute_offset in (0, 15, 30)
        ],
    )
    expect(page.locator("#evidence-period")).to_contain_text(
        f"From {formatted_timestamps[0]} to {formatted_timestamps[2]}"
    )
    expect(page.locator("#evidence-time")).to_contain_text(
        f"From {formatted_timestamps[0]} to {formatted_timestamps[1]}"
    )
    expect(page.locator("#evidence-time")).to_contain_text("15 minutes")
    expect(page.locator("#evidence-time")).to_contain_text(
        "Energy quantities apply to this interval"
    )
    expect(page.locator("#forecast-chart-legend")).to_contain_text("Household demand forecast")
    expect(page.locator("#forecast-chart-legend")).to_contain_text("Available solar forecast")
    page.get_by_text("Inputs and assumptions for this plan", exact=True).click()
    expect(page.locator("#plan-evidence")).to_contain_text("Initial stored energy")
    expect(page.locator("#plan-evidence")).to_contain_text(
        "Estimated from a repeated trailing price window."
    )
    page.locator("#inspect-time").fill("1")
    page.locator("#inspect-time").dispatch_event("input")
    expect(panel).to_contain_text("Stored energy ends at the configured reserve")
    expect(panel).to_contain_text("0 %")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_evidence_loading_failure_and_retry_do_not_show_stale_values(app_page):
    """Desktop/mobile preserve loading status on forced slider input, show a real failure, and recover on retry."""
    page, url = app_page
    held = []
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: held.append(route))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.get_by_text("Understand this plan", exact=True).click()
    page.get_by_text("Selected interval details", exact=True).click()
    expect(page.locator("#evidence-issue")).to_contain_text("Loading")
    expect(page.locator("#ems-costs > dl dd")).to_have_text(["- ", "- "])
    expect(page.locator("#inspect-time")).to_be_disabled()
    page.locator("#inspect-time").dispatch_event("input")
    expect(page.locator("#evidence-issue")).to_contain_text("Loading")
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    assert held
    held[0].fulfill(status=503, body="Temporary archive read failure")
    expect(page.locator("#evidence-issue")).to_contain_text("could not be loaded")
    expect(page.locator("#plan-evidence-status")).to_contain_text("could not be loaded")
    expect(page.locator("#ems-costs > dl dd")).to_have_text(["- ", "- "])
    expect(page.locator("#inspect-time")).to_be_disabled()
    page.unroute("**/v1/plans/*/comparison?view=plan")
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#inspect-time")).to_be_enabled()
    expect(page.locator("#interval-evidence")).to_contain_text("Electricity rates")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_same_named_batteries_keep_independent_graph_series(app_page):
    """Duplicate batteries retain distinct SoC/modes and the original 0.35-kWh legacy grid import after evidence loads."""
    page, url = app_page
    plan = provide_legacy_duplicate_battery_archive(page, url)
    page.clock.set_fixed_time(datetime.fromisoformat(plan["steps"][0]["start"]))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#plan-chart-legend")).to_contain_text("Shared battery: 1: SoC")
    expect(page.locator("#plan-chart-legend")).to_contain_text("Shared battery: 2: SoC")
    assert page.evaluate(
        "Chart.getChart(document.getElementById('plan-chart')).data.datasets.filter(dataset => dataset.yAxisID === 'soc').map(dataset => dataset.data.map(point => point.y))"
    ) == [[50, 25, 25, 0], [75, 75, 75, 75]]
    battery = page.locator("#inspect-values article").filter(
        has=page.get_by_role("heading", name="Shared battery: 2", exact=True, include_hidden=True)
    )
    expect(battery).to_contain_text("Zero on the meter")
    assert (
        page.locator("#inspect-values")
        .get_by_text("Grid import", exact=True)
        .evaluate("term => term.nextElementSibling.textContent")
        == "0.35 kWh"
    )
    page.locator("#price-chart").press("End")
    expect(page.locator("#inspect-time")).to_have_value("1")
    expect(battery).to_contain_text("125 W fixed power")
    page.locator("#price-chart").press("Home")
    expect(page.locator("#inspect-time")).to_have_value("0")
    page.get_by_text("Understand this plan", exact=True).click()
    page.get_by_text("Selected interval details", exact=True).click()
    expect_duplicate_battery_evidence(page)


def provide_legacy_duplicate_battery_archive(page, url):
    """Preserve two exact storage identities and a legacy split grid import in the viewed archive."""
    headers = {"Authorization": "Bearer " + TOKEN}
    identity = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(url + f"/v1/plans/{identity}/comparison", headers=headers).json()
    plan = body["plan"]
    plan["comparison_names"] = {"battery": "Shared battery", "spare": "Shared battery"}
    second = deepcopy(plan["input_snapshot"]["problem"]["batteries"][0])
    second["device_id"] = "spare"
    second["battery"]["initial_kwh"] = 3
    second["can_follow_grid"] = True
    plan["input_snapshot"]["problem"]["batteries"].append(second)
    curves = plan["input_snapshot"]["problem"].get("terminal_valuations", [])
    if curves:
        curves.append({**curves[0], "device_id": "spare"})
    for flow in plan["expected_flows"]:
        flow["batteries"].append(
            {"device_id": "spare", "charge_kwh": 0, "discharge_kwh": 0, "end_kwh": 3}
        )
    for step in plan["steps"]:
        step["devices"]["spare"] = {"mode": "follow_grid_target", "power_w": None}
    plan["steps"][-1]["devices"]["spare"] = {"mode": "fixed_power", "power_w": 125}
    plan["expected_flows"][0].pop("grid_import")
    plan["expected_flows"][0].update(grid_to_load=0.25, grid_to_battery=0.1)
    projected = plan_evidence(plan)
    assert projected["intervals"]
    page.route(
        "**/v1/plans/*/comparison?view=evidence",
        lambda route: route.fulfill(json={"plan_id": identity, "evidence": projected}),
    )
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=body))
    page.route(
        "**/v1/plans/*/comparison?view=simulations",
        lambda route: route.fulfill(
            json={
                "plan_id": body["plan"]["plan_id"],
                **{key: value for key, value in body.items() if key not in ("plan", "evidence")},
            }
        ),
    )
    return plan


def expect_duplicate_battery_evidence(page):
    """The inspector binds both exact command modes and the original AC import to their identities."""
    for ordinal, mode in (
        (1, "Fixed power"),
        (2, "Zero on the meter: Local regulation is active."),
    ):
        recorded = page.locator("#interval-evidence article").filter(
            has=page.get_by_role(
                "heading", name=f"Shared battery: {ordinal}: Planned battery", exact=True
            )
        )
        expect(recorded).to_be_visible()
        assert (
            recorded.get_by_text("Control mode", exact=True).evaluate(
                "term => term.nextElementSibling.textContent"
            )
            == mode
        )
    grid = page.locator("#interval-evidence article").filter(
        has=page.get_by_role("heading", name="Planned grid exchange: AC", exact=True)
    )
    expect(grid).to_be_visible()
    assert (
        grid.get_by_text("Import", exact=True).evaluate(
            "term => term.nextElementSibling.textContent"
        )
        == "0.35 kWh"
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_plan_detail_failure_survives_initial_load_and_recovers(app_page):
    """An original-plan detail outage remains visible, and a successful refresh restores the actual comparison."""
    page, url = app_page
    page.route(
        "**/v1/plans/*/comparison?view=plan",
        lambda route: route.fulfill(status=503, body="Unavailable"),
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_have_text("Cannot read this view (503).")
    expect(page.locator("#ems-costs > dl dd")).to_have_text(["- ", "- "])
    page.unroute("**/v1/plans/*/comparison?view=plan")
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#inspect-time")).to_have_attribute("max", "1")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("late", ["plan", "simulations"])
def test_stale_initial_plan_success_cannot_hide_newer_selection_failure(app_page, late):
    """A late initial plan or simulation response must not overwrite a newer failed plan selection."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    listing = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()
    original = listing["plans"][0]
    details = page.request.get(
        url + "/v1/plans/" + original["plan_id"] + "/comparison", headers=headers
    ).json()
    listing["plans"].append({**original, "plan_id": "second-plan"})
    simulations = {key: value for key, value in details.items() if key not in ("plan", "evidence")}
    simulations["plan_id"] = original["plan_id"]
    held = []

    def comparison_route(route):
        """Keep the first request pending while a different plan fails through the normal reader."""
        if "/second-plan/" in route.request.url:
            route.fulfill(status=503, body="Unavailable")
        elif late == "plan":
            held.append(route)
        else:
            route.fulfill(json=details)

    page.route("**/v1/plans?**", lambda route: route.fulfill(json=listing))
    page.route("**/v1/plans/*/comparison?view=plan", comparison_route)
    if late == "simulations":
        page.route("**/comparison?view=simulations", lambda route: held.append(route))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#plan-version option")).to_have_count(2)
    if late == "simulations":
        expect(page.locator("#inspect-time")).to_have_attribute("max", "1")
    page.locator("#plan-version").select_option("second-plan")
    expect(page.locator("#overview-status")).to_have_text("Cannot read this view (503).")
    original_reads = [
        route for route in held if f"/{original['plan_id']}/comparison" in route.request.url
    ]
    assert len(original_reads) == 1
    with page.expect_response(
        lambda response_item: (
            response_item.url.endswith("/" + original["plan_id"] + "/comparison?view=plan")
            if late == "plan"
            else response_item.url.endswith(
                "/" + original["plan_id"] + "/comparison?view=simulations"
            )
        )
    ) as completed:
        original_reads[0].fulfill(json=details if late == "plan" else simulations)
    completed.value.finished()
    expect(page.locator("#overview-status")).to_have_text("Cannot read this view (503).")


@pytest.mark.parametrize("locale", ["en-US", "nl-NL"])
def test_percentage_display_preserves_precise_edits_and_saved_state(app_page, browser, locale):
    """Desktop/mobile show one locale decimal, retain unknowns and preserve exact percentage drafts across focus and blur."""
    original_page, url = app_page
    context = browser.new_context(locale=locale, viewport=original_page.viewport_size)
    try:
        page = context.new_page()
        page.goto(url + "/contract")
        formatted = page.evaluate("""async () => {
            const display = await import('/setup/display.js');
            const {SaveBar} = await import('/setup/save-bar.js');
            const form = document.createElement('form'); form.id = 'percentage-test';
            const input = document.createElement('input'); input.type = 'number';
            input.step = 'any'; input.min = '0'; input.max = '100'; input.id = 'percentage-input';
            form.append(input); document.body.append(form);
            const bar = document.createElement('div'); bar.id = 'percentage-bar';
            for (const id of ['percentage-save', 'percentage-discard', 'percentage-state']) {
                const element = document.createElement(id.endsWith('state') ? 'span' : 'button');
                element.id = id; bar.append(element);
            }
            document.body.append(bar); display.percentageInput(input, 12.3456);
            const state = new SaveBar({form: form.id, bar: bar.id, save: 'percentage-save',
                discard: 'percentage-discard', status: 'percentage-state'});
            state.loaded(); window.percentageTest = {display, state};
            return [0, 50, 12.3456, 12.35, null, NaN, Infinity].map(value => display.percentage(value));
        }""")
        decimal = "," if locale == "nl-NL" else "."
        unavailable = "Niet beschikbaar" if locale == "nl-NL" else "Unavailable"
        assert formatted == [
            f"0{decimal}0%",
            f"50{decimal}0%",
            f"12{decimal}3%",
            f"12{decimal}4%",
            unavailable,
            unavailable,
            unavailable,
        ]
        field = page.locator("#percentage-input")
        expect(field).to_have_value("12.3")
        field.focus()
        expect(field).to_have_value("12.3456")
        field.press("Tab")
        expect(field).to_have_value("12.3")
        assert page.evaluate("window.percentageTest.state.dirty") is False
        assert (
            page.evaluate(
                "window.percentageTest.display.inputNumber(document.getElementById('percentage-input'))"
            )
            == 12.3456
        )
        field.fill("8.7654")
        field.press("Tab")
        expect(field).to_have_value("8.8")
        assert page.evaluate("window.percentageTest.state.dirty") is True
        assert (
            page.evaluate(
                "window.percentageTest.display.inputNumber(document.getElementById('percentage-input'))"
            )
            == 8.7654
        )
        field.fill("12.35")
        field.press("Tab")
        expect(field).to_have_value("12.4")
        assert (
            page.evaluate(
                "window.percentageTest.display.inputNumber(document.getElementById('percentage-input'))"
            )
            == 12.35
        )
        field.fill("")
        field.press("Tab")
        expect(field).to_have_value("")
        assert (
            page.evaluate(
                "window.percentageTest.display.inputNumber(document.getElementById('percentage-input'))"
            )
            is None
        )
        field.fill("-0.04")
        field.press("Tab")
        expect(field).to_have_value("-0.04")
        assert field.evaluate("input => input.validity.rangeUnderflow") is True
        field.fill("100.04")
        field.press("Tab")
        expect(field).to_have_value("100.04")
        assert field.evaluate("input => input.validity.rangeOverflow") is True
        assert (
            page.evaluate(
                "window.percentageTest.display.inputNumber(document.getElementById('percentage-input'))"
            )
            is None
        )
    finally:
        context.close()


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_current_price_click_does_not_open_original_plan_evidence(app_page):
    """Click a current tariff inside the second archived plan interval. The original inspector must retain its first selection."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans", headers=headers).json()["plans"][0]["plan_id"]
    plan = page.request.get(url + f"/v1/plans/{plan_id}", headers=headers).json()
    plan_intervals = plan["input_snapshot"]["problem"]["intervals"][:2]
    page.clock.set_fixed_time(datetime.fromisoformat(plan_intervals[0]["start"]))
    rows = [
        {
            "start": interval["start"],
            "end": (
                datetime.fromisoformat(interval["start"]) + timedelta(hours=interval["duration_h"])
            ).isoformat(),
            "market_price": 0.10,
            "buy_price": 0.20,
            "sell_price": 0.08,
            "total_export_price": 0.11,
            "bonus_issue": None,
        }
        for interval in plan_intervals
    ]
    page.route(
        "**/v1/prices/inputs",
        lambda route: route.fulfill(
            json={
                "as_of": plan_intervals[0]["start"],
                "currency": "EUR",
                "has_bonus": True,
                "coverage": "complete",
                "intervals": rows,
                "issue": None,
            }
        ),
    )
    page.route(
        "**/v1/plans?**", lambda route: route.fulfill(json={"plans": [], "next_before": None})
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#price-chart-legend")).to_contain_text("Import rate")
    expect(page.locator("#current-price-status")).to_contain_text("Current tariff preview")
    inspector = page.locator("#inspect-time")
    before = inspector.input_value()
    point = page.evaluate("""() => {
        const chart=Chart.getChart(document.getElementById('price-chart'));
        const point=chart.getDatasetMeta(0).data[2];
        return {x:point.x,y:point.y};
    }""")
    page.locator("#price-chart").click(position=point)
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    assert inspector.input_value() == before
    assert page.locator("#interval-evidence-panel").get_attribute("open") is None


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_financial_reference_issue_keeps_physical_bars_visible(app_page):
    """Desktop/mobile retain reference bars and SoC while the missing bonus baseline hides costs and benefit."""
    page, url = app_page

    def unknown_budget(route):
        """Keep the API's original physical evidence while withholding financial comparison values."""
        body = route.fetch().json()
        reference = body["scenarios"]["self_consumption"]
        reference["issue"] = "Continuous reference bonus state is missing"
        reference["comparison"]["reference_costs"] = None
        reference["comparison"]["expected_savings"] = None
        reference.pop("expected_savings_vs_without_battery", None)
        route.fulfill(json=body)

    page.route("**/v1/plans/*/comparison?view=simulations", unknown_budget)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#self-consumption-chart")).to_be_visible()
    expect(page.locator("#self-consumption-chart-legend")).to_contain_text("SoC")
    expect(page.locator("#self-consumption-costs")).to_contain_text("Expected costs unavailable")
    expect(page.locator("#self-consumption-issue")).to_have_text(
        "Continuous reference bonus state is missing"
    )
    assert page.evaluate("""() => {
        const graph = Chart.getChart(document.getElementById('self-consumption-chart'));
        return graph.data.datasets.some(series => series.type === 'bar' && series.data.some(point => point.y !== null));
    }""")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("view_after_request", ["savings", "newer-refresh", "same-refresh"])
def test_planning_listing_failure_only_updates_the_current_overview(
    automatic_plan_overview, view_after_request
):
    """A failed list read reports only for the visible view and newest refresh."""
    state = automatic_plan_overview
    page = state["page"]
    held = []

    def hold_first_listing(route):
        """Let newer listing requests use the existing successful archive fixture."""
        if held:
            route.fallback()
        else:
            held.append(route)
            page.locator("body").evaluate("body => body.dataset.heldPlanListing = 'true'")

    page.route("**/v1/plans?limit=20", hold_first_listing)
    refresh = page.get_by_role("button", name="Refresh overview", exact=True)
    refresh.click()
    expect(page.locator("body")).to_have_attribute("data-held-plan-listing", "true")
    assert len(held) == 1
    status = page.locator("#overview-status")
    if view_after_request == "savings":
        open_primary_navigation(page)
        with page.expect_response("**/v1/savings?*") as savings:
            page.get_by_role("link", name="Savings", exact=True).click()
        assert savings.value.ok
        expect(page.locator("#savings-view")).to_be_visible()
        expect(page.locator("#savings-status")).not_to_contain_text("Loading")
    elif view_after_request == "newer-refresh":
        with page.expect_response(
            f"**/v1/plans/{state['original']['plan_id']}/comparison?view=plan"
        ) as plan:
            refresh.click()
        assert plan.value.ok
    expect(status).to_contain_text("Connected")

    held[0].fulfill(status=503, body="Temporary synthetic plan listing failure")
    wait_for_product_reads(page)
    if view_after_request == "same-refresh":
        expect(status).to_have_text("Cannot read this view (503).")
        refresh.click()
        expect(status).to_contain_text("Connected")
    else:
        expect(status).to_contain_text("Connected")


@pytest.mark.parametrize("app_site", ["savings_corrected"], indirect=True)
def test_incomplete_cost_scenario_preserves_the_original_plan_link(app_page):
    """The scenario issue and a working history link share one selected-period caption."""
    page, url = app_page
    identity = "browser-original-plan"
    history = f"{url}/v1/plans/{identity}"
    original = page.request.get(history, headers={"Authorization": "Bearer " + TOKEN}).json()
    first = datetime.fromisoformat(original["input_snapshot"]["problem"]["intervals"][0]["start"])
    page.goto(url + f"/overview?plan={identity}")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#ems-costs > dl dd").first).to_have_text("0.80 EUR")

    issue = "Expected costs for this period are unavailable. Original plan evidence is incomplete."

    def incomplete_reference(route):
        """Keep the live server's period and the other scenarios while one reference is unavailable."""
        costs = route.fetch().json()
        costs["scenarios"]["without_battery"] = {"issue": issue}
        route.fulfill(json=costs)

    page.route("**/comparison?start=**", incomplete_reference)
    page.clock.set_fixed_time(first + timedelta(minutes=15))
    page.locator("#plan-version").dispatch_event("change")
    caption = page.locator("#reference-costs").locator("..").locator(".scenario-period")
    expect(caption).to_contain_text(issue)
    link = caption.get_by_role("link", name="Open full original plan", exact=True)
    expect(link).to_be_visible()
    assert parse_qs(urlsplit(link.get_attribute("href")).query)["plan"] == [identity]

    full_projection = history + "/comparison?view=plan"
    with page.expect_response(lambda response: response.url == full_projection) as original_read:
        link.click()
    assert original_read.value.ok
    expect(caption).not_to_contain_text(issue)
    expect(page.locator("#ems-costs > dl dd").first).to_have_text("0.80 EUR")
    expect(page.locator("#plan-version")).to_have_value(identity)
