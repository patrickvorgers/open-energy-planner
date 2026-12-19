"""Exercise read-only battery simulation through the Planning dialog and real solver."""

from datetime import datetime
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import open_chart_series
from tests.frontend.browser.plan_helpers import HEADERS, open_plan


@pytest.mark.parametrize("app_site", ["battery_planning"], indirect=True)
@pytest.mark.parametrize(
    "app_page", [{"width": 1440, "height": 900}, {"width": 390, "height": 900}], indirect=True
)
def test_simulation_reuses_optimizer_and_price_canvases(app_page):
    """The actual scenario route changes saved dispatch only in a transient shared chart view."""
    page, url = app_page
    identity = open_plan(page, url)
    archive_url = f"{url}/v1/plans/{identity}"
    original = page.request.get(archive_url, headers=HEADERS).json()
    intervals = original["input_snapshot"]["problem"]["intervals"]
    quarter = next(
        datetime.fromisoformat(step["start"])
        for step, flow in zip(intervals, original["expected_flows"], strict=True)
        if any(
            battery["charge_kwh"] + battery["discharge_kwh"] > 0.01 for battery in flow["batteries"]
        )
        and datetime.fromisoformat(step["start"]).minute % 15 == 0
    )
    page.evaluate("window.originalOptimizerCanvas = document.querySelector('#plan-chart')")
    page.evaluate("window.originalPriceCanvas = document.querySelector('#price-chart')")
    optimizer = page.locator("#plan-chart")
    time = int(quarter.timestamp() * 1000) + 60_000
    click_optimizer_quarter(optimizer, time)
    details = page.locator("#inspect-values")
    original_details = details.text_content()
    page.locator("#battery-plan-panel > summary").click()
    page.get_by_role("button", name="Simulate period", exact=True).click()
    dialog = page.get_by_role("dialog", name="Battery simulation")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#battery-simulation-start")).to_have_value(
        str(int(quarter.timestamp() * 1000))
    )
    dialog.locator("#battery-simulation-end").select_option(
        str(int(quarter.timestamp() * 1000) + 3_600_000)
    )
    dialog.locator("#battery-simulation-action").select_option("idle")
    with page.expect_response(
        lambda response: response.url.endswith("/battery-simulation"), timeout=35_000
    ) as request:
        dialog.get_by_role("button", name="Simulate this period").click()
    assert request.value.ok
    response = request.value.json()
    assert response["status"] in {"optimal", "feasible"}, response
    assert response["plan"]["device_commands"] is False
    expect(dialog.locator("#battery-simulation-costs")).to_contain_text("Expected economic cost")
    expect(dialog.locator("#battery-simulation-costs tbody td")).to_have_count(3)
    assert page.evaluate("""() => {
        const dialog = document.querySelector('#battery-simulation');
        return dialog.contains(window.originalOptimizerCanvas) && dialog.contains(window.originalPriceCanvas);
    }""")
    captures = Path("results/ci/battery-simulation")
    captures.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    dialog.screenshot(path=str(captures / f"comparison-{width}.png"))
    dialog.locator(".linked-price").screenshot(path=str(captures / f"price-inputs-{width}.png"))
    assert_simulation_bands(dialog)
    assert_simulation_chart_controls(dialog)
    dialog.get_by_role("button", name="Original", exact=True).click()
    assert_simulation_bands(dialog)
    dialog.get_by_role("button", name="Simulated", exact=True).click()
    assert_original_interval_restored(dialog, time, original_details)
    expect(page.locator(".optimizer-scenario #price-chart")).to_be_visible()
    assert page.request.get(archive_url, headers=HEADERS).json() == original


def assert_original_interval_restored(dialog, time, original_details):
    """Require the original evidence to return after closing an inspected alternative."""
    click_optimizer_quarter(dialog.locator("#plan-chart"), time)
    page = dialog.page
    page.wait_for_function(
        "before => document.querySelector('#inspect-values').textContent !== before",
        arg=original_details,
    )
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(page.locator("#inspect-values")).to_have_text(original_details)
    expect(dialog).not_to_be_visible()


def click_optimizer_quarter(optimizer, time):
    """Inspect an absolute quarter using the shared chart in its current view."""
    point = optimizer.evaluate(
        """(canvas, time) => {
            const chart = Chart.getChart(canvas);
            return {x: chart.scales.x.getPixelForValue(time), y: chart.chartArea.top + 10};
        }""",
        time,
    )
    optimizer.click(position=point)


def assert_simulation_bands(dialog):
    """Keep the plan-change overlay on Optimizer and linked inspection on both charts."""
    expected = {"plan-chart": True, "price-chart": False}
    for chart_id, shaded in expected.items():
        chart = dialog.locator(f"#{chart_id}")
        assert chart.evaluate(
            """(canvas, shaded) => {
            const chart = Chart.getChart(canvas);
            return chart.isPluginEnabled("batteryScenarioBands") === shaded
                && chart.isPluginEnabled("linkedPlanCursor");
        }""",
            shaded,
        )


def assert_simulation_chart_controls(dialog):
    """Exercise inherited calendar tooltips and single/bulk legend controls."""
    for chart_id in ("plan-chart", "price-chart"):
        heading = dialog.locator(f".chart-day-headings:has(+ #{chart_id}) button").first
        heading.focus()
        expect(dialog.locator(f"#{chart_id}-tooltip")).to_contain_text(
            "Simulated day costs are unavailable."
        )
    legend = open_chart_series(dialog, "plan-chart")
    checkbox = legend.get_by_role("checkbox").first
    checkbox.uncheck()
    expect(checkbox).not_to_be_checked()
    bulk = legend.get_by_role("button", name="Select all", exact=True)
    bulk.click()
    expect(checkbox).to_be_checked()
    legend.get_by_text("Chart series", exact=True).click()


@pytest.mark.parametrize("app_site", ["battery_planning"], indirect=True)
def test_exact_power_requires_one_battery_and_reports_infeasibility(app_page):
    """The real route refuses a high terminal demand and never replaces the archived charts."""
    page, url = app_page
    open_plan(page, url)
    page.locator("#battery-plan-panel > summary").click()
    page.get_by_role("button", name="Simulate period", exact=True).click()
    dialog = page.get_by_role("dialog", name="Battery simulation")
    submit = dialog.get_by_role("button", name="Simulate this period")
    dialog.locator("#battery-simulation-action").select_option("charge")
    expect(submit).to_be_disabled()
    dialog.locator("#battery-simulation-device").select_option("battery")
    dialog.locator("#battery-simulation-power").fill("100000")
    expect(submit).to_be_enabled()
    with page.expect_response(
        lambda response: response.url.endswith("/battery-simulation")
    ) as request:
        submit.click()
    assert request.value.json()["status"] == "infeasible"
    expect(dialog.locator("#battery-simulation-status")).to_contain_text("infeasible")
    expect(dialog.locator("#plan-chart")).to_have_count(0)
    power = dialog.locator("#battery-simulation-power")
    power.fill("0")
    dialog.locator("#battery-simulation-action").select_option("idle")
    expect(power).to_be_disabled()
    with page.expect_response(
        lambda response: response.url.endswith("/battery-simulation")
    ) as retry:
        submit.click()
    assert retry.value.json()["status"] in {"optimal", "feasible"}
    expect(power).to_be_disabled()
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(page.locator(".optimizer-scenario #price-chart")).to_be_visible()


@pytest.mark.parametrize("app_site", ["ere_planning"], indirect=True)
def test_simulation_price_inputs_keep_earned_ere(app_page):
    """The real simulation produces quarter credits and the shared chart plots the ERE rate."""
    page, url = app_page
    open_plan(page, url)
    page.locator("#battery-plan-panel > summary").click()
    page.get_by_role("button", name="Simulate period", exact=True).click()
    dialog = page.get_by_role("dialog", name="Battery simulation")
    with page.expect_response(
        lambda response: response.url.endswith("/battery-simulation"), timeout=35_000
    ) as request:
        dialog.get_by_role("button", name="Simulate this period").click()
    response = request.value.json()
    assert response["status"] in {"optimal", "feasible"}, response
    plan = response["plan"]
    credits = plan["ere"]["interval_credits"]
    assert sum(row["estimated_income"] for row in credits.values()) == pytest.approx(
        plan["independent_costs"]["ere_income"]
    )
    assert sum(row["estimated_income"] for row in credits.values()) > 0
    legend = open_chart_series(dialog, "price-chart")
    expect(legend.get_by_role("checkbox", name="Import rate incl. ERE")).to_be_checked()
    assert dialog.locator("#price-chart").evaluate("""canvas => {
        const series = Chart.getChart(canvas).data.datasets.find(
            dataset => dataset.label === "Import rate incl. ERE"
        );
        return series.data.some(point => Number.isFinite(point.y));
    }""")
