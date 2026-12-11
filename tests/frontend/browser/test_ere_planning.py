"""Display frozen ERE timing evidence on actual charging in the original plan."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.flexible_reference_fixture import zonneplan_spot_prices
from tests.frontend.browser.helpers import TOKEN, wait_for_product_reads


@pytest.mark.parametrize(
    ("app_site", "charge_point_color", "screenshot_stem"),
    [
        ("ere_planning", "#b86f8e", "ere-planning"),
        ("ere_planning_with_idle_point", "#087893", "ere-planning-with-idle-point"),
    ],
    indirect=["app_site"],
)
def test_optimizer_marks_ere_on_charging_quarters_only(
    app_page, charge_point_color, screenshot_stem
):
    """Use a real solved archived EV plan to check the tooltip on desktop and mobile."""
    page, url = app_page
    page.clock.install(time=START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    wait_for_product_reads(page)
    page.locator('[data-hours="0"]').click()
    wait_for_product_reads(page)
    chart = page.locator("#plan-chart")
    colors = chart.evaluate(
        """canvas => {
            const datasets = Chart.getChart(canvas).data.datasets;
            const labels = ["Example car: Scheduled", "Battery charge: DC", "Example car: SoC"];
            return labels.map(label => datasets.find(row => row.label === label).swatchColor);
        }"""
    )
    assert colors == [charge_point_color, "#8560b5", "#a75a17"]
    reference_colors = page.evaluate(
        """() => ["self-consumption-chart", "reference-chart"].map(id =>
            Chart.getChart(id).data.datasets.find(row =>
                row.label === "Example car: Scheduled").swatchColor
        )"""
    )
    assert reference_colors == [charge_point_color, charge_point_color]
    tooltip = page.locator("#plan-chart-tooltip")
    pick_quarter(chart, active=True)
    expect(tooltip).to_contain_text("Example car: Scheduled")
    expect(tooltip.locator(".chart-tooltip-explanation").filter(has_text="ERE")).to_have_count(1)
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=f"results/ci/{screenshot_stem}-{page.viewport_size['width']}.png")
    pick_quarter(chart, active=False)
    expect(tooltip).to_be_visible()
    expect(tooltip.locator(".chart-tooltip-explanation").filter(has_text="ERE")).to_have_count(0)


@pytest.mark.parametrize("app_site", ["ere_planning"], indirect=True)
def test_price_days_allocate_the_original_ere_estimate(app_page):
    """Reach the actual archived plan and verify the booking increase across both dates."""
    page, url = app_page
    page.clock.set_fixed_time(START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    wait_for_product_reads(page)
    page.locator('[data-hours="0"]').click()
    wait_for_product_reads(page)
    plan_id = page.locator("#plan-version").input_value()
    comparison = f"{url}/v1/plans/{plan_id}/comparison"
    auth = {"Authorization": "Bearer " + TOKEN}
    original = page.request.get(comparison + "?view=plan", headers=auth).json()["plan"]
    assert original["ere"]["expected_income"] > 0
    headings = (
        page.locator("#price-chart")
        .locator("..")
        .get_by_role("button", name="Expected electricity costs for", exact=False)
    )
    tooltip = page.locator("#price-chart-tooltip")
    earned = []
    end = START + timedelta(days=1)
    for index, (left, right) in enumerate(((START, end), (end, end + timedelta(days=1)))):
        response = page.request.get(
            comparison, params={"start": left.isoformat(), "end": right.isoformat()}, headers=auth
        )
        assert response.ok
        costs = response.json()["scenarios"]["optimizer"]["costs"]
        income = costs["ere_income"]
        net = costs["electricity_cost"] - income
        earned.append(income)
        headings.nth(index).focus()
        line = tooltip.get_by_role("row", name="Estimated ERE", exact=False)
        expect(line.get_by_role("cell").last).to_have_text(f"{income:,.2f}")
        total = tooltip.get_by_role("row", name="Net cost incl. ERE", exact=False)
        expect(total.get_by_role("cell").last).to_have_text(f"{net:,.2f}")
        if income > 0:
            directory = Path("results/ci/price-day-costs")
            directory.mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=str(directory / f"price-day-ere-{page.viewport_size['width']}.png")
            )
    assert sum(earned) == pytest.approx(original["ere"]["expected_income"])


@pytest.mark.parametrize("app_site", ["ere_planning"], indirect=True)
def test_price_chart_defaults_to_the_ere_price_on_charging_quarters(app_page):
    """Show the conditional rate by default and honor the legend preference."""
    page, url = app_page
    page.clock.set_fixed_time(START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.locator('[data-hours="0"]').click()
    wait_for_product_reads(page)
    price_chart = page.locator("#price-chart")
    tooltip = page.locator("#price-chart-tooltip")
    legend = page.locator("#price-chart-legend")
    series_menu = legend.get_by_text("Chart series", exact=True)
    label = "Import rate incl. ERE"
    series_menu.click()
    conditional_price = legend.get_by_role("checkbox", name=label)
    expect(conditional_price).to_be_checked()
    series_menu.click()
    selected = select_price_quarter(price_chart, active=True)
    plan_id = page.locator("#plan-version").input_value()
    response = page.request.get(
        f"{url}/v1/plans/{plan_id}/comparison?view=plan",
        headers={"Authorization": "Bearer " + TOKEN},
    )
    assert response.ok
    original = response.json()["plan"]
    credits = original["ere"]["interval_credits"]
    assert sum(row["estimated_income"] for row in credits.values()) == pytest.approx(
        original["ere"]["expected_income"]
    )
    credit = original_interval_credit(original, selected["time"])
    estimated_rate = credit["estimated_income"] / credit["charging_kwh"]
    expected = selected["buy"] - estimated_rate
    rates = tooltip.locator(".chart-linked-rates")
    expect(rates.get_by_role("rowheader")).to_have_text(
        ["Spot market rate", "Import rate", label, "Export rate"]
    )
    expect(rates.get_by_role("row", name=label)).to_contain_text(f"{expected:.2f}")
    expect(tooltip.get_by_role("row", name="Estimated ERE credit")).to_have_count(0)
    expect(tooltip.locator(".chart-tooltip-explanation").filter(has_text="ERE")).to_have_count(0)

    series_menu.click()
    color = "rgb(36, 82, 214)"
    expect(conditional_price.locator("..").locator(".series-swatch")).to_have_css(
        "background-color", color
    )
    series_menu.click()
    swatch = legend.locator(".planning-series").filter(has_text=label).locator(".series-swatch")
    expect(swatch).to_have_css("background-color", color)
    expect(swatch).to_have_css("border-top-style", "none")
    assert price_chart.evaluate(
        """(canvas, label) => {
        const chart = Chart.getChart(canvas);
        const index = chart.data.datasets.findIndex(dataset => dataset.label === label);
        const {borderColor, borderDash, data} = chart.data.datasets[index];
        return chart.isDatasetVisible(index) && borderColor === "#2452d6" && borderDash.length === 2
            && data.some(point => Number.isFinite(point.y));
    }""",
        label,
    )
    directory = Path("results/ci/ere-price")
    directory.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.keyboard.press("Escape")
    price_chart.scroll_into_view_if_needed()
    expect(tooltip).to_be_hidden()
    page.screenshot(path=str(directory / f"ere-price-line-{width}.png"))

    select_price_quarter(price_chart, active=True)
    expect(tooltip.get_by_role("row", name=label)).to_contain_text(f"{expected:.2f}")
    page.screenshot(path=str(directory / f"ere-price-{width}.png"))

    quiet = select_price_quarter(price_chart, active=False)
    expect(tooltip).to_be_visible()
    expect(tooltip.get_by_role("row", name=label)).to_have_count(0)
    assert price_chart.evaluate(
        """(canvas, {label, time}) => {
        const {data} = Chart.getChart(canvas).data.datasets.find(dataset => dataset.label === label);
        return !data.some((point, index) => {
            const next = data[index + 1];
            return Number.isFinite(point.y) && Number.isFinite(next?.y)
                && point.x <= time && time < next.x;
        });
    }""",
        {"label": label, "time": quiet["time"]},
    )

    series_menu.click()
    conditional_price.uncheck()
    expect(conditional_price).not_to_be_checked()
    series_menu.click()
    expect(legend.locator(".planning-series").filter(has_text=label)).to_be_hidden()
    assert price_chart.evaluate(
        """(canvas, label) => {
        const chart = Chart.getChart(canvas);
        const index = chart.data.datasets.findIndex(dataset => dataset.label === label);
        return index >= 0 && !chart.isDatasetVisible(index);
    }""",
        label,
    )


def original_interval_credit(plan, time):
    """Match the selected point to the original interval and its booked credit."""
    intervals = plan["input_snapshot"]["problem"]["intervals"]
    index = max(
        index
        for index, interval in enumerate(intervals)
        if datetime.fromisoformat(interval["start"]).timestamp() * 1000 <= time
    )
    return plan["ere"]["interval_credits"][str(index)]


def select_price_quarter(price_chart, *, active):
    """Select a plotted charging or quiet quarter and return its frozen import price."""
    price_chart.scroll_into_view_if_needed()
    readout = price_chart.evaluate(
        """(canvas, active) => {
        const priceChart = Chart.getChart(canvas);
        const plan = Chart.getChart(document.getElementById("plan-chart"));
        const charging = plan.data.datasets.find(item => item.label === "Example car: Scheduled");
        const quarter = charging.data.find(point =>
            (Math.abs(point.y) > 0.01) === active && point.start >= priceChart.scales.x.min
                && point.end <= priceChart.scales.x.max);
        const time = (quarter.start + quarter.end) / 2;
        const buy = priceChart.data.datasets.find(item => item.label === "Import rate");
        const point = buy.data.findLast(point => point.x <= time);
        return {
            x: priceChart.scales.x.getPixelForValue(time),
            y: (priceChart.chartArea.top + priceChart.chartArea.bottom) / 2,
            buy: point.y, time,
        };
    }""",
        active,
    )
    price_chart.click(position={"x": readout["x"], "y": readout["y"]})
    return readout


def pick_quarter(chart, *, active):
    """Choose one plotted quarter with the requested EV energy and use its actual chart position."""
    chart.scroll_into_view_if_needed()
    position = chart.evaluate(
        """(canvas, active) => {
        const chart = Chart.getChart(canvas);
        const series = chart.data.datasets.find(row => row.label === "Example car: Scheduled");
        const point = series.data.find(point =>
            (Math.abs(point.y) > 0.01) === active && point.start >= chart.scales.x.min
                && point.end <= chart.scales.x.max);
        const x = chart.scales.x.getPixelForValue((point.start + point.end) / 2);
        return {x, y: (chart.chartArea.top + chart.chartArea.bottom) / 2};
    }""",
        active,
    )
    chart.click(position=position)


@pytest.mark.parametrize("app_site", ["zonneplan_ere_planning"], indirect=True)
def test_price_inputs_show_bonus_and_ere_together(app_page):
    """Document both conditional rates on the same charging quarter and preserve base rates."""
    page, url = app_page
    plans = page.request.get(url + "/v1/plans", headers={"Authorization": "Bearer " + TOKEN})
    message = {
        "phase": "confirmed",
        "title": "Plan confirmed by Home Assistant",
        "active_plan": True,
        "plan_id": plans.json()["plans"][0]["plan_id"],
    }
    page.route("**/v1/planning-readiness", lambda route: route.fulfill(json={"message": message}))
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.clock.set_fixed_time(START)
    page.route("**/v1/notifications", lambda route: route.fulfill(json={"notifications": []}))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.get_by_role("button", name="Full period", exact=True).click()
    wait_for_product_reads(page)
    legend = page.locator("#price-chart-legend")
    expect(legend).to_contain_text("Import rate incl. ERE")
    expect(legend).to_contain_text("Export rate incl. bonus")
    assert page.locator("#plan-chart").evaluate(
        """canvas => {
            const chart = Chart.getChart(canvas);
            const series = chart.data.datasets;
            const showsProduction = label => {
                const index = series.findIndex(dataset => dataset.label === label);
                return index >= 0 && chart.isDatasetVisible(index)
                    && series[index].data.some(point => point.y > 0);
            };
            const car = series.find(dataset => dataset.label === "Example car: SoC");
            const soc = series.filter(dataset => dataset.label.endsWith(": SoC"));
            return showsProduction("Solar production: AC") && showsProduction("Solar production: DC")
                && soc.length === 2 && soc.some(dataset => dataset.label === "Example home battery: SoC")
                && car.data.some(point => Math.abs(point.y - 90) < 0.01);
        }"""
    )
    expect(
        page.get_by_role("region", name="Current battery decisions", include_hidden=True)
    ).to_have_count(0)
    assert all(not url.endswith("/v1/connection-check") for url in requests)
    directory = Path("results/ci/connection-check")
    directory.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    readiness = page.locator("#planning-readiness")
    expect(readiness.get_by_text("Plan confirmed by Home Assistant", exact=True)).to_be_visible()
    readiness.evaluate("""notice => {
        window.scrollTo(0, window.scrollY + notice.getBoundingClientRect().top - 88);
        return document.fonts.ready;
    }""")
    page.screenshot(path=str(directory / f"planning-top-{width}.png"))

    selected = select_price_quarter(page.locator("#price-chart"), active=True)
    tooltip = page.locator("#price-chart-tooltip")
    expect(tooltip.locator(".chart-linked-rates").get_by_role("rowheader")).to_have_text(
        [
            "Spot market rate",
            "Import rate",
            "Import rate incl. ERE",
            "Export rate",
            "Export rate incl. bonus",
        ]
    )
    expect(tooltip.get_by_role("row", name="Revenue incl. bonus")).to_be_visible()
    index = int((selected["time"] / 1000 - START.timestamp()) // (15 * 60))
    market = zonneplan_spot_prices()[index]
    buy = market * 1.21 + 0.130765
    sell = market + 0.019965
    expect(tooltip.locator(".chart-linked-rates .chart-tooltip-value")).to_have_text(
        [f"{rate:.2f}" for rate in (market, buy, buy - 0.083, sell, sell * 1.10)]
    )
    page.screenshot(path=str(directory / f"price-inputs-{width}.png"))
    tooltip.screenshot(path=str(directory / f"price-inputs-detail-{width}.png"))
    page.keyboard.press("Escape")
    expect(tooltip).to_be_hidden()
    page.evaluate("document.activeElement?.blur(); document.fonts.ready")
    page.locator(".settings-mobilebar").evaluate("header => header.remove()")
    page.locator(".optimizer-scenario").screenshot(path=str(directory / f"optimizer-{width}.png"))
