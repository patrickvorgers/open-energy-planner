"""Show the peak evidence and explicit acknowledgement on two real browser viewports."""

import pytest
from playwright.sync_api import expect

from tests.app.notifications.test_monthly_peak_notice import WARNING
from tests.frontend.browser.test_planning_returns import connect


@pytest.mark.parametrize("app_site", ["documentation"], indirect=True)
def test_monthly_peak_plan_and_seen_action(app_page):
    """Read the recorded numbers and acknowledge the warning independently of the plan."""
    page, url = app_page
    seen = []
    notice = {
        "key": "monthly-peak:fixture",
        "owner": "monthly-peak",
        "code": "monthly_peak_exceeded",
        "title": "Monthly peak target exceeded in the plan",
        "message": "Review the scheduled devices and peak details in Planning.",
        "level": "warning",
        "state": "active",
        "blocks": [],
        "stale": False,
        "fallback": False,
    }

    def comparison(route):
        """Keep the original plan, attaching synthetic bounded peak evidence."""
        response = route.fetch()
        payload = response.json()
        payload["plan"]["monthly_peaks"] = [WARNING]
        route.fulfill(response=response, json=payload)

    def notifications(route):
        """Leave the warning visible until the acknowledged request succeeds."""
        route.fulfill(json={"notifications": [] if seen else [notice], "unavailable_sources": []})

    def acknowledge(route):
        """Record the explicit click and return the normal success shape."""
        seen.append(route.request.method)
        route.fulfill(json={"acknowledged": True})

    page.route("**/v1/plans/*/comparison?view=plan", comparison)
    page.route("**/v1/notifications", notifications)
    page.route("**/v1/notifications/monthly-peak-seen?*", acknowledge)
    connect(page, url)
    peak = page.locator("#monthly-peaks")
    expect(peak).to_contain_text("Peak target: 5 kW")
    expect(peak).to_contain_text("Measured peak: 4 kW")
    expect(peak).to_contain_text("Planned peak: 11 kW")
    expect(peak).to_contain_text("EV charging is scheduled")
    peak.screenshot(path=f"results/ci/monthly-peak-plan-{page.viewport_size['width']}.png")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    warning = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(warning).to_contain_text("Monthly peak target exceeded in the plan")
    assert not seen
    warning.get_by_role("button", name="Seen", exact=True).click()
    expect(warning).to_be_hidden()
    assert seen == ["POST"]
    expect(peak).to_contain_text("Planned peak: 11 kW")
