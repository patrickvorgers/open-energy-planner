"""Prove that responsive price charts render backend whole-day selections without ranking prices."""

import re
from contextlib import closing
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from open_energy_planner.prices.daily import DailyPrices
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.contract.support.settings import settings
from tests.frontend.browser import price_daily_fixture
from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.helpers import TOKEN, discover


@pytest.mark.parametrize("day,count", [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)])
def test_visual_price_fixture_respects_actual_dst_days(tmp_path, monkeypatch, day, count):
    """Synthetic published days remain final with 92 spring or 100 autumn quarters and adjacent forecasts."""
    now = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12)
    monkeypatch.setattr(price_daily_fixture, "datetime", SimpleNamespace(now=lambda _zone: now))
    with closing(SqlPlanRepository(tmp_path)) as repository:
        documents = SqlDocuments(repository.engine, "prices")
        service = PriceService("NL", None, None, PriceStore(documents))
        price_daily_fixture.seed(service, repository.engine)
        zone = ZoneInfo("Europe/Amsterdam")
        assert len(service.series[0].points) == count
        for index, source in enumerate(service.series):
            expected_day = day + timedelta(days=index)
            assert all(
                point.start.astimezone(zone).date() == expected_day for point in source.points
            )
            assert source.points[-1].end.astimezone(zone).date() == expected_day + timedelta(days=1)
        assert service.series[0].points[-1].end == service.series[1].points[0].start
        final = DailyPrices(documents).read(
            "NL",
            "Europe/Amsterdam",
            service.series[0].points[0].start,
            service.series[0].points[-1].end,
        )[0]
        assert final["status"] == "final" and len(final["quarters"]) == count


@pytest.mark.parametrize("app_site", ["prices_daily"], indirect=True)
def test_price_daily_marks_and_accessible_description_follow_backend(app_page):
    """Complete-day selections stay identical when the visible window shrinks, with desktop/mobile evidence."""
    page, url = app_page
    discover(page, url)
    response = page.request.put(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}, data=settings()
    )
    assert response.ok
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#price-daily-status")).to_contain_text("including elapsed quarters")
    expect(page.locator("#price-daily-status")).to_contain_text("Final selections are retained")
    actual = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).dailyPriceQuarters"
    )
    daily = page.request.get(
        url + "/v1/prices/daily", headers={"Authorization": "Bearer " + TOKEN}
    ).json()["days"]
    expected = {
        (datetime.fromisoformat(start).timestamp() * 1000, extreme)
        for day in daily
        if day["status"] != "incomplete"
        for extreme in ("cheapest", "most_expensive")
        for start in day[extreme]
    }
    assert {(row["start"], row["extreme"]) for row in actual} == expected
    expect(page.get_by_label("Whole-day spot-price selections", exact=True)).to_have_count(0)
    expect(page.locator("#price-daily-detail")).to_have_count(0)
    description = page.get_by_role("img", name="Price inputs", exact=True)
    expect(description).to_have_accessible_description(
        re.compile("Most expensive spot-price quarters")
    )
    expect(
        description.locator("..").get_by_role("list", name="Chart calendar days")
    ).to_be_visible()
    page.get_by_role("button", name="Full period", exact=True).click()
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    page.locator(".linked-price").screenshot(
        path=str(directory / f"daily-prices-{page.viewport_size['width']}.png")
    )
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    assert (
        page.evaluate("Chart.getChart(document.getElementById('price-chart')).dailyPriceQuarters")
        == actual
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_original_plan_keeps_frozen_prices_and_uses_final_daily_ranks(app_page):
    """The same day marks survive a switch from a full-day plan to its last five quarters."""
    page, url = app_page
    start = datetime(2026, 11, 4, tzinfo=UTC)
    boundaries = [start + timedelta(minutes=15 * index) for index in range(97)]
    headers = {"Authorization": "Bearer " + TOKEN}
    listed = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0]
    plan_id = listed["plan_id"]
    late_id = "late-day-plan"
    page.clock.set_fixed_time(start)

    quarters = [
        {"start": begin.isoformat(), "end": end.isoformat(), "market_price": 0.1 + index / 1000}
        for index, (begin, end) in enumerate(pairwise(boundaries))
    ]
    selection = {
        "day": "2026-11-04",
        "status": "provisional",
        "currency": "EUR",
        "quarters": deepcopy(quarters),
        "cheapest": [row["start"] for row in quarters[:12]],
        "most_expensive": [row["start"] for row in quarters[-12:][::-1]],
    }
    plan_document = page.request.get(
        url + f"/v1/plans/{plan_id}/comparison?view=plan", headers=headers
    ).json()

    def plan_slice(route, identity, first):
        """Show the same tariff ladder in two archived plans with different time coverage."""
        document = deepcopy(plan_document)
        plan = document["plan"]
        snapshot = plan["input_snapshot"]
        interval = snapshot["problem"]["intervals"][0]
        tariff = snapshot["tariff_evidence"][0]
        command = plan["steps"][0]
        flow = plan["expected_flows"][0]
        plan.update(plan_id=identity, generated_at=boundaries[first].isoformat())
        plan["valid_until"] = boundaries[-1].isoformat()
        plan["steps"], plan["expected_flows"] = [], []
        snapshot["problem"]["intervals"], snapshot["tariff_evidence"] = [], []
        for market in quarters[first:]:
            begin, end, rate = market["start"], market["end"], market["market_price"]
            effective = {"start": begin, "buy_price": rate + 0.2, "sell_price": rate - 0.01}
            snapshot["problem"]["intervals"].append({**interval, **effective})
            snapshot["tariff_evidence"].append(
                {**tariff, **effective, "end": end, "market_price": rate}
            )
            plan["steps"].append({**command, "start": begin, "end": end})
            plan["expected_flows"].append(flow)
        route.fulfill(json=document)

    page.route(
        "**/v1/plans?*",
        lambda route: route.fulfill(
            json={
                "plans": [
                    {**listed, "generated_at": start.isoformat()},
                    {**listed, "plan_id": late_id, "generated_at": boundaries[91].isoformat()},
                ],
                "next_before": None,
            }
        ),
    )
    page.route(
        f"**/v1/plans/{plan_id}/comparison?view=plan", lambda route: plan_slice(route, plan_id, 0)
    )
    page.route(
        f"**/v1/plans/{late_id}/comparison?view=plan", lambda route: plan_slice(route, late_id, 91)
    )
    page.route("**/v1/prices/daily?*", lambda route: route.fulfill(json={"days": [selection]}))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    status = page.locator("#price-daily-status")
    canvas = page.locator("#price-chart")
    read_marks = "canvas => Chart.getChart(canvas).dailyPriceQuarters"
    suspect = boundaries[93].timestamp() * 1000
    expect(status).to_contain_text("Provisional selections can change")
    provisional = canvas.evaluate(read_marks)
    assert len(provisional) == 24
    assert suspect in {mark["start"] for mark in provisional}

    # A new forecast removes the late quarter before the published ranking arrives.
    selection["quarters"][93]["market_price"] = 0.15
    selection["most_expensive"].remove(quarters[93]["start"])
    selection["most_expensive"].append(quarters[83]["start"])
    refresh = page.get_by_role("button", name="Refresh overview")
    with page.expect_response("**/v1/prices/daily?*"):
        refresh.click()
    page.wait_for_function(
        """time => Chart.getChart(document.getElementById('price-chart'))
            ?.dailyPriceQuarters?.some(mark => mark.start === time && mark.extreme === 'most_expensive')""",
        arg=boundaries[83].timestamp() * 1000,
    )
    changed = canvas.evaluate(read_marks)
    assert suspect not in {mark["start"] for mark in changed}
    assert all(mark["status"] == "provisional" for mark in changed)

    selection["status"] = "final"
    refresh.click()
    expect(status).to_contain_text("Final selections are retained")
    fixed = canvas.evaluate(read_marks)
    assert len(fixed) == 24
    assert len({mark["start"] for mark in fixed}) == 24
    assert suspect not in {mark["start"] for mark in fixed}
    page.get_by_role("button", name="Next 24 hours", exact=True).click()
    canvas.press("Home")
    expect(page.locator("#price-chart-tooltip")).to_contain_text("cheapest spot-price quarters")
    canvas.press("Escape")
    width = page.viewport_size["width"]
    page.locator("section").filter(has=canvas).filter(
        has=page.locator("#price-daily-status")
    ).last.screenshot(path=f"results/ci/final-plan-price-bands-{width}.png")
    held_rankings = []
    page.route("**/v1/prices/daily?*", lambda route: held_rankings.append(route))
    with page.expect_request("**/v1/prices/daily?*"):
        page.locator("#plan-version").select_option(late_id)
    page.wait_for_function(
        """() => {
            const chart = Chart.getChart(document.getElementById('price-chart'));
            return chart?.data.datasets[0]?.data.length === 10 && chart.dailyPricePending;
        }"""
    )
    assert len(held_rankings) == 1
    held_rankings[0].fulfill(json={"days": [selection]})
    page.wait_for_function(
        """count => {
            const chart = Chart.getChart(document.getElementById('price-chart'));
            return chart?.dailyPriceQuarters?.length === count
                && chart.dailyPriceQuarters.every(mark => mark.status === 'final');
        }""",
        arg=len(fixed),
    )
    expect(status).to_contain_text("Final selections are retained")
    assert canvas.evaluate(read_marks) == fixed
    canvas.press("Home")
    expect(page.locator("#price-chart-tooltip")).to_contain_text(
        "most expensive spot-price quarters"
    )
    canvas.press("ArrowRight")
    canvas.press("ArrowRight")
    expect(page.locator("#price-chart-tooltip")).not_to_contain_text("spot-price quarters")
    assert canvas.evaluate(
        "canvas => Chart.getChart(canvas).data.datasets[1].data.map(point => point.y)"
    ) == [row["market_price"] + 0.2 for row in quarters[91:] for _ in range(2)]


@pytest.mark.parametrize("app_site", ["savings_corrected"], indirect=True)
def test_linked_price_readout_uses_original_cash_rates_and_keeps_missing_values_unknown(app_page):
    """A frozen 0.30 tariff gives 0.38 for 1.25 kWh, and missing energy cannot become zero."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    plan = page.request.get(
        url + f"/v1/plans/{plan_id}/comparison?view=plan", headers=headers
    ).json()["plan"]
    page.clock.set_fixed_time(
        datetime.fromisoformat(plan["input_snapshot"]["problem"]["intervals"][0]["start"])
    )

    def adjust_grid_evidence(route):
        """Supply one known amount followed by a gap to the original-plan view."""
        document = route.fetch().json()
        opening, missing = document["plan"]["expected_flows"]
        opening["grid_import"] = 1.25
        missing.pop("grid_import")
        route.fulfill(json=document)

    page.route("**/comparison?view=plan", adjust_grid_evidence)
    page.goto(url + "/overview?plan=" + plan_id)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    price = page.locator("#price-chart")
    price.press("Home")
    reading = page.locator("#linked-chart-reading")
    popup = page.locator("#price-chart-tooltip")
    expect(popup.locator(".chart-linked-cost th[scope=rowgroup]")).to_have_text(
        ["Grid import", "Grid export"]
    )
    imports = popup.locator(".chart-linked-cost tbody").first
    expect(imports.locator("th[scope=row]")).to_have_text(["Energy", "Rate", "Cost"])
    expect(imports.locator(".chart-tooltip-value")).to_have_text(["1.25", "0.30", "0.38"])
    expect(imports.locator(".chart-tooltip-unit")).to_have_text(["kWh", "EUR/kWh", "EUR"])
    expect(reading).to_contain_text("Grid import Energy 1.25 kWh Rate 0.30 EUR/kWh Cost 0.38 EUR")
    price.press("End")
    expect(imports.locator(".chart-tooltip-value")).to_have_text(
        ["Unavailable", "0.30", "Unavailable"]
    )


@pytest.mark.parametrize("app_site", ["documentation"], indirect=True)
def test_hovering_the_peer_chart_dismisses_a_different_pinned_interval(app_page):
    """Pin a price quarter, then hover a different quarter on the Optimizer chart."""
    page, url = app_page
    page.clock.set_fixed_time(START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    price = page.locator("#price-chart")
    optimizer = page.locator("#plan-chart")
    page.set_viewport_size({**page.viewport_size, "height": 1600})
    optimizer.evaluate("canvas => canvas.scrollIntoView({block: 'center', behavior: 'instant'})")
    scroll_before = page.evaluate("scrollY")
    positions = """(canvas, position) => {
        const {left, right, top, bottom} = Chart.getChart(canvas).chartArea;
        return {x: left + (right - left) * position, y: (top + bottom) / 2};
    }"""
    price.click(position=price.evaluate(positions, 0.25))
    pinned = page.locator("#price-chart-tooltip.chart-tooltip-linked")
    expect(pinned).to_be_visible()
    original_quarter = pinned.locator(".chart-tooltip-title").inner_text()
    reading = page.locator("#linked-chart-reading")
    expect(reading).to_contain_text(original_quarter)

    optimizer.hover(position=optimizer.evaluate(positions, 0.75))
    assert page.evaluate("scrollY") == scroll_before
    expect(pinned).to_be_hidden()
    expect(reading).to_be_empty()
    current_quarter = page.locator("#plan-chart-tooltip .chart-tooltip-title")
    expect(current_quarter).to_be_visible()
    assert current_quarter.inner_text() != original_quarter
    expect(page.locator("#plan-chart-tooltip .chart-linked-cost")).to_have_count(0)
    optimizer.press("Home")
    expect(page.locator("#plan-chart-tooltip")).to_contain_text("Total production")
    expect(reading).to_contain_text("Total production")
    expect(reading).not_to_contain_text("Revenue")


def _fixture_dst_quarters(start, count, status):
    """Build independently timed price quarters with a deliberately unavailable midpoint."""
    missing = count // 2
    rows = []
    for index in range(count):
        first = start + timedelta(minutes=15 * index)
        last = first + timedelta(minutes=15)
        rows.append(
            {
                "start": first.isoformat(),
                "end": last.isoformat(),
                "price_kind": "published" if status == "final" or index < missing else "forecast",
                "market_price": 0.1 if index != missing else None,
                "buy_price": 0.25 if index != missing else None,
                "sell_price": 0.05,
                "total_export_price": None,
                "bonus_issue": "fixture_missing_basis",
            }
        )
    return rows, missing


def _route_price_preview(page, now, selection, rows):
    """Supply complete-day market evidence independently of the preview tariff rows."""
    page.route(
        "**/v1/plans?*", lambda route: route.fulfill(json={"plans": [], "next_before": None})
    )
    page.route(
        "**/v1/prices/inputs",
        lambda route: route.fulfill(
            json={
                "as_of": now.isoformat(),
                "currency": "EUR",
                "has_bonus": True,
                "intervals": rows,
            }
        ),
    )
    page.route("**/v1/prices/daily?*", lambda route: route.fulfill(json={"days": [selection]}))


@pytest.mark.parametrize("app_site", ["prices_daily"], indirect=True)
@pytest.mark.parametrize(
    "day,count,status", [("2026-03-29", 92, "final"), ("2026-10-25", 100, "provisional")]
)
def test_preview_renders_dst_quarters_and_keeps_unknown_rates(app_page, day, count, status):
    """The price view keeps the whole backend ranking and exact interval gaps on DST days."""
    page, url = app_page
    zone = ZoneInfo("Europe/Amsterdam")
    start = datetime.fromisoformat(day).replace(tzinfo=zone).astimezone(UTC)
    now = start + timedelta(hours=12)
    end = start + timedelta(minutes=15 * count)
    assert end.astimezone(zone).date() == date.fromisoformat(day) + timedelta(days=1)
    page.clock.set_fixed_time(now)
    discover(page, url, timezone="Europe/Amsterdam")
    rows, missing = _fixture_dst_quarters(start, count, status)
    market = [
        {
            **row,
            "market_price": 0.05 if 51 <= index < 67 else 0.25 if index >= count - 12 else 0.1,
        }
        for index, row in enumerate(rows)
    ]
    chosen = {"cheapest": market[51:67], "most_expensive": market[-12:]}
    selection = {
        "day": day,
        "status": status,
        "currency": "EUR",
        "quarters": market,
        **{kind: [row["start"] for row in quarters] for kind, quarters in chosen.items()},
    }
    _route_price_preview(page, now, selection, rows)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#current-price-status")).to_contain_text("Missing values remain gaps")
    expected_state = (
        "Final selections are retained"
        if status == "final"
        else "Provisional selections can change"
    )
    expect(page.locator("#price-daily-status")).to_contain_text(expected_state)
    canvas = page.locator("#price-chart")
    marks = canvas.evaluate("canvas => Chart.getChart(canvas).dailyPriceQuarters")
    expected = [
        {
            "start": datetime.fromisoformat(row["start"]).timestamp() * 1000,
            "end": datetime.fromisoformat(row["end"]).timestamp() * 1000,
            "extreme": kind,
            "status": status,
        }
        for kind, quarters in chosen.items()
        for row in quarters
    ]
    assert marks == expected
    page.get_by_role("button", name="Full period", exact=True).click()
    legend = page.locator(".price-daily-key")
    expect(legend.get_by_text("Cheapest spot-price quarters", exact=True)).to_be_visible()
    expect(legend.get_by_text("Most expensive spot-price quarters", exact=True)).to_be_visible()
    expect(page.locator(".price-daily-key")).to_have_attribute(
        "title", "Includes all quarters tied at the cutoff price."
    )
    data = canvas.evaluate(
        "canvas => Chart.getChart(canvas).data.datasets.map(series => series.data)"
    )
    assert [len(series) for series in data] == [count * 2] * 4
    assert [point["y"] for point in data[0][missing * 2 : missing * 2 + 2]] == [None, None]
    assert [point["y"] for point in data[1][missing * 2 : missing * 2 + 2]] == [None, None]
    assert all(point["y"] is None for point in data[3])
    assert data[0][-1]["priceKind"] == ("published" if status == "final" else "forecast")
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    assert canvas.evaluate("canvas => Chart.getChart(canvas).dailyPriceQuarters") == expected
    expect(legend.get_by_text("Cheapest spot-price quarters", exact=True)).to_be_visible()
    expect(legend.get_by_text("Most expensive spot-price quarters", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["prices_daily"], indirect=True)
def test_flat_price_day_tooltip_shows_both_selections(app_page):
    """A flat-price day gives the first visible quarter both spot-price tooltip labels."""
    page, url = app_page
    zone = ZoneInfo("Europe/Amsterdam")
    start = datetime(2026, 11, 17, tzinfo=zone).astimezone(UTC)
    now = start + timedelta(hours=12)
    rows, _ = _fixture_dst_quarters(start, 96, "final")
    rows = [{**row, "market_price": 0.1, "buy_price": 0.25} for row in rows]
    starts = [row["start"] for row in rows]
    selection = {
        "day": "2026-11-17",
        "status": "final",
        "currency": "EUR",
        "quarters": rows,
        "cheapest": starts,
        "most_expensive": starts,
    }
    page.clock.set_fixed_time(now)
    discover(page, url, timezone="Europe/Amsterdam")
    _route_price_preview(page, now, selection, rows)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#price-daily-status")).to_contain_text("Final selections are retained")

    canvas = page.locator("#price-chart")
    position = canvas.evaluate(
        """(canvas, time) => {
            const chart = Chart.getChart(canvas);
            return {x: chart.scales.x.getPixelForValue(time), y: chart.chartArea.top + 15};
        }""",
        (now + timedelta(minutes=37)).timestamp() * 1000,
    )
    if page.viewport_size["width"] < 500:
        canvas.tap(position=position)
    else:
        canvas.hover(position=position)
    tooltip = page.locator("#price-chart-tooltip")
    expect(tooltip).to_contain_text("One of this day's cheapest spot-price quarters")
    expect(tooltip).to_contain_text("One of this day's most expensive spot-price quarters")
