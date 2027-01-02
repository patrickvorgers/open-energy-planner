"""The simplified Savings view keeps signed cash, gaps and recovery guidance clear."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN
from tests.frontend.browser.test_measured_savings import measured_response


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("saving", [None, 0, -1.23, 12.34])
def test_matched_cash_availability_keeps_zero_and_negative_values(app_page, saving):
    """Unavailable money stays unavailable, zero remains zero and losses receive an explicit extra-cost label."""
    page, url = app_page
    data = measured_response()
    data["cash"]["savings"] = saving
    if saving is None:
        data["cash"].update(actual_cost=None, without_battery_cost=None)
    elif saving == 0:
        data["cash"]["coverage_seconds"] = data["cash"]["expected_seconds"]
    page.route("**/v1/savings?**", lambda route: route.fulfill(json=data))
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#savings-total")).to_have_text(
        "Not available" if saving is None else f"{abs(saving):.2f} EUR"
    )
    expect(page.locator("#savings-outcome")).to_have_text(
        "Estimated extra electricity cost"
        if saving is not None and saving < 0
        else "Estimated battery saving"
    )
    status = page.locator("#savings-status")
    if saving is None:
        expect(status).to_contain_text("No savings estimate is available for this period.")
        expect(status).to_contain_text("Comparable measurement coverage: 95.0%")
        expect(status).to_contain_text("First recorded gap")
    else:
        expect(status).to_contain_text("All measured time" if saving == 0 else "Partial period")
        expect(status).to_contain_text("Includes reconstructed measurements.")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_signed_daily_chart_keeps_a_missing_day_and_keyboard_inspection(app_page):
    """The thirty-day chart retains negative bars and an unavailable day without converting either to zero."""
    page, url = app_page
    data = measured_response()
    page.route("**/v1/savings?**", lambda route: route.fulfill(json=data))
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#savings-status")).to_contain_text("Partial period")
    values = page.locator("#savings-chart").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets[0].data.map(point => point.y)"
    )
    assert values == [row["savings"] for row in data["cash"]["chart"]]
    assert None in values and min(value for value in values if value is not None) < 0
    canvas = page.locator("#savings-chart")
    canvas.focus()
    canvas.press("Home")
    for index, value in enumerate(values):
        if index:
            canvas.press("ArrowRight")
        if value is None:
            expect(page.locator("#savings-selected")).to_contain_text("No comparable measurements")
            break


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_pause_guidance_clears_after_refresh_while_preserving_cash(app_page):
    """Owned configuration guidance disappears after recovery without hiding existing matched costs."""
    page, url = app_page
    data = measured_response()
    data["issue"] = (
        "Installation location is required for settlement. Configure the location under Installation"
    )
    page.route("**/v1/savings?**", lambda route: route.fulfill(json=data))
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#savings-status")).to_contain_text(
        "Configure the location under Installation"
    )
    amount = page.locator("#savings-total").inner_text()
    data["issue"] = None
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#savings-status")).not_to_contain_text(
        "Configure the location under Installation"
    )
    expect(page.locator("#savings-total")).to_have_text(amount)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_monthly_bins_have_month_ranges_and_signed_money(app_page):
    """Long-period aggregates show monthly ranges rather than claiming each bar is a single day."""
    from tests.frontend.browser.helpers import choose_period

    page, url = app_page
    data = measured_response()
    data["cash"]["aggregation"] = "month"
    data["cash"]["chart"] = [
        {"start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z", "savings": 2.34},
        {"start": "2026-02-01T00:00:00Z", "end": "2026-03-01T00:00:00Z", "savings": -0.56},
    ]
    page.route("**/v1/savings?**", lambda route: route.fulfill(json=data))
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    choose_period(page, "2026-01-01", "2026-02-28", host="#savings-period")
    expect(page.locator("#savings-daily-heading")).to_have_text("Savings by month")
    canvas = page.locator("#savings-chart")
    expect(canvas).to_have_attribute("tabindex", "0")
    canvas.focus()
    canvas.press("Home")
    expect(page.locator("#savings-selected")).to_have_text("1/1/2026 – 1/31/2026: 2.34 EUR")
    canvas.press("End")
    expect(page.locator("#savings-selected")).to_have_text("2/1/2026 – 2/28/2026: -0.56 EUR")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_battery_inventory_alignment_and_missing_boundary(app_page):
    """Daily kWh shares euro dates and colors, and missing evidence remains readable on desktop and mobile."""
    from pathlib import Path

    from tests.frontend.browser.helpers import choose_period

    page, url = app_page
    width = page.viewport_size["width"]
    data = measured_response()
    bins = data["cash"]["chart"]
    for index, row in enumerate(bins):
        row["battery_inventory"] = {"kwh": round(((index * 7) % 26 - 12) / 2, 1)}
    bins[0]["battery_inventory"] = {"kwh": 7.5}
    bins[1]["battery_inventory"] = {"kwh": -5}
    bins[2]["battery_inventory"] = {
        "missing": [{"name": "Garage battery", "sensor": "sensor.garage_soc", "edges": ["end"]}],
    }
    page.route("**/v1/savings?**", lambda route: route.fulfill(json=data))
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    choose_period(page, "2026-09-30", "2026-10-30", host="#savings-period")
    expect(page.locator("#savings-status")).to_contain_text("Partial period")
    stock = page.locator("#savings-inventory-chart")
    expect(stock).to_be_visible()
    plots = stock.evaluate(
        """canvas => {
            const stock = Chart.getChart(canvas);
            const cash = Chart.getChart("savings-chart");
            return {
                stock: stock.data.datasets[0].data.slice(0, 3).map(point => point.y),
                colors: stock.data.datasets[0].backgroundColor.slice(0, 2),
                gap: Math.max(...cash.getDatasetMeta(0).data.map((bar, index) =>
                    Math.abs(bar.x - stock.getDatasetMeta(0).data[index].x))),
            };
        }"""
    )
    assert plots["stock"] == [7.5, -5, None]
    assert plots["colors"] == ["#439884", "#b76b4b"]
    assert plots["gap"] < 1
    screenshots = Path("results/ci/screenshots/savings-inventory")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.locator("section[aria-labelledby=savings-daily-heading]").screenshot(
        path=screenshots / f"savings-inventory-{width}.png"
    )

    stock.scroll_into_view_if_needed()
    cash = page.locator("#savings-chart")
    cash.evaluate("canvas => canvas.focus({preventScroll: true})")
    page.keyboard.press("Home")
    expect(page.get_by_role("tooltip")).to_be_visible()
    page.keyboard.press("Tab")
    expect(stock).to_be_focused()
    expect(page.get_by_role("tooltip")).to_be_hidden()
    cash.evaluate("canvas => canvas.focus({preventScroll: true})")
    first = stock.evaluate(
        "canvas => {const chart = Chart.getChart(canvas); return {x: chart.getDatasetMeta(0).data[0].x, y: chart.chartArea.top + 6}}"
    )
    if width < 500:
        stock.tap(position=first)
    else:
        stock.click(position=first)
    expect(page.get_by_role("tooltip")).to_contain_text("+7.5 kWh")
    stock.focus()
    page.keyboard.press("Home")
    expect(page.get_by_role("tooltip")).to_contain_text("+7.5 kWh")
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tooltip")).to_contain_text("-5 kWh")
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tooltip")).to_contain_text("End measurement missing: Garage battery")
    page.keyboard.press("Escape")
    expect(page.get_by_role("tooltip")).to_be_hidden()
