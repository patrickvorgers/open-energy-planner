"""Render an actual validated island plan across midnight on desktop and mobile."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.island_plan_fixture import CUTOFF, START
from tests.frontend.browser.test_documentation_examples import authenticate, capture


@pytest.mark.parametrize("app_site", ["island_plan"], indirect=True)
def test_island_plan_marks_end_and_unplanned_period(app_page):
    """Show the overnight island forecast and empty later period in the original chart."""
    page, url = app_page
    page.clock.set_fixed_time(START)
    authenticate(page, url, "/overview")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.get_by_role("button", name="Next 24 hours").click()
    notice = page.locator("#island-plan-window")
    expect(notice).to_contain_text("Island plan until 11/5/2026, 8:15 AM")
    expect(notice).to_contain_text("No plan after 11/5/2026, 8:15 AM")
    expected = int(CUTOFF.timestamp() * 1000)
    assert page.locator("#plan-chart").evaluate(
        """(canvas, end) => {
            const chart = Chart.getChart(canvas);
            const bars = chart.data.datasets.find(series => series.type === "bar").data;
            return chart.config.plugins.some(plugin => plugin.id === "islandPlanMarker")
                && bars.at(-1).coveredEnd === end && chart.scales.x.max > end && bars.length > 50;
        }""",
        expected,
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture(page, "island-plan", ".optimizer-scenario")
    page.clock.set_fixed_time(CUTOFF.replace(hour=0, minute=0))
    expect(notice).to_contain_text("Island plan until 11/5/2026, 8:15 AM")
