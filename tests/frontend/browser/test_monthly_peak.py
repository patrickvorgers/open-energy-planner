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


def test_monthly_peak_setting_saves_and_reopens_optional_goal(app_page):
    """Save a 5 kW target and its source through the actual installation editor."""
    from tests.frontend.browser.helpers import connect as connect_setup
    from tests.frontend.browser.helpers import (
        discover,
        finish,
        grid,
        installation_area,
        read_settings,
    )

    page, url = app_page
    discover(page, url)
    connect_setup(page)
    settings = page.locator("#monthly-peak-settings")
    target = settings.get_by_label("Monthly peak target (kW)", exact=True)
    source = settings.get_by_label("Current-month peak sensor", exact=True)
    expect(target).to_have_value("")
    target.fill("5")
    source.fill("sensor.p1_monthly_peak")
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["installation"]
    assert saved["monthly_peak_target_kw"] == 5
    assert saved["monthly_peak_entity"] == "sensor.p1_monthly_peak"
    page.reload()
    connect_setup(page)
    installation_area(page, 0)
    page.get_by_role("tab", name="Connection and household settings", exact=True).click()
    page.get_by_role("button", name="Edit installation", exact=True).click()
    expect(target).to_have_value("5")
    expect(source).to_have_value("sensor.p1_monthly_peak")
    settings.screenshot(path=f"results/ci/monthly-peak-settings-{page.viewport_size['width']}.png")
