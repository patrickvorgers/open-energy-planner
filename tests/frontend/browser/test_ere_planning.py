"""Display frozen ERE timing evidence on actual charging in the original plan."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.helpers import TOKEN, wait_for_product_reads


@pytest.mark.parametrize("app_site", ["ere_planning"], indirect=True)
def test_optimizer_marks_ere_on_charging_quarters_only(app_page):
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
    tooltip = page.locator("#plan-chart-tooltip")
    pick_quarter(chart, active=True)
    expect(tooltip).to_contain_text("Example car: Scheduled")
    expect(tooltip.locator(".chart-tooltip-explanation").filter(has_text="ERE")).to_have_count(1)
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=f"results/ci/ere-planning-{page.viewport_size['width']}.png")
    pick_quarter(chart, active=False)
    expect(tooltip).to_be_visible()
    expect(tooltip.locator(".chart-tooltip-explanation").filter(has_text="ERE")).to_have_count(0)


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
