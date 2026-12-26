"""Show the peak evidence and explicit acknowledgement on two real browser viewports."""

import pytest
from playwright.sync_api import expect

from tests.app.notifications.monthly_peak_fixture import WARNING
from tests.frontend.browser.plan_helpers import open_plan
from tests.frontend.browser.sensor_picker import choose_sensor_in_dialog, open_sensor_picker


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
        intervals = payload["plan"]["input_snapshot"]["problem"]["intervals"]
        payload["plan"]["monthly_peaks"] = [
            {
                **WARNING,
                "limit_changes": [
                    [intervals[0]["start"], 5],
                    [intervals[len(intervals) // 2]["start"], 11],
                ],
            }
        ]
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
    open_plan(page, url)
    peak = page.locator("#grid-exchange-comparison")
    canvas = peak.locator("canvas")
    expect(peak.locator(".planning-series").filter(has_text="Monthly peak limit")).to_be_visible()
    assert page.locator("#monthly-peaks").count() == 0
    values = canvas.evaluate(
        """canvas => Chart.getChart(canvas).data.datasets
            .find(item => item.label === "Monthly peak limit").data.map(point => point.y)"""
    )
    assert values == [5000, 5000, 11000, 11000]
    canvas.scroll_into_view_if_needed()
    position = canvas.evaluate(
        """canvas => {
            const chart = Chart.getChart(canvas);
            const {left, top, right, bottom} = chart.chartArea;
            return {x: (left + right) / 2, y: (top + bottom) / 2};
        }"""
    )
    canvas.hover(position=position, timeout=5000)
    tooltip = page.locator(".chart-tooltip").filter(has_text="Planned peak")
    expect(tooltip).to_contain_text("Peak target: 5 kW")
    expect(tooltip).to_contain_text("Measured peak: 4 kW")
    expect(tooltip).to_contain_text("Planned peak: 11 kW")
    expect(tooltip).to_contain_text("EV charging is scheduled")
    details = peak.locator("#monthly-peak-details summary")
    details.focus()
    details.press("Enter")
    expect(peak.locator("#monthly-peak-detail-values")).to_contain_text(
        "October 2026: Peak target: 5 kW: Measured peak: 4 kW: Planned peak: 11 kW"
    )
    details.press("Enter")
    peak.screenshot(path=f"results/ci/monthly-peak-plan-{page.viewport_size['width']}.png")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    warning = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(warning).to_contain_text("Monthly peak target exceeded in the plan")
    assert not seen
    warning.get_by_role("button", name="Seen", exact=True).click()
    expect(warning).to_be_hidden()
    assert seen == ["POST"]
    expect(peak.locator(".planning-series").filter(has_text="Monthly peak limit")).to_be_visible()

    selector = page.locator("#plan-version")
    selector.evaluate("element => element.add(new Option('Unavailable plan', 'missing-plan'))")
    page.route("**/v1/plans/missing-plan/comparison?view=plan", lambda route: route.abort())
    selector.select_option("missing-plan")
    expect(peak.locator("#monthly-peak-details")).to_be_hidden()
    expect(peak.locator("#monthly-peak-detail-values")).to_be_empty()


def test_monthly_peak_setting_saves_and_reopens_optional_goal(app_page):
    """Save a 5 kW target and its source through the actual installation editor."""
    from tests.frontend.browser.helpers import (
        TOKEN,
        discover,
        finish,
        grid,
        installation_area,
        read_settings,
    )
    from tests.frontend.browser.helpers import connect as connect_setup

    page, url = app_page
    catalogue = discover(page, url)
    connect_setup(page)
    settings = page.locator("#monthly-peak-settings")
    target = settings.get_by_label("Monthly peak target (kW)", exact=True)
    source = settings.locator("#monthly-peak-entity select")
    expect(target).to_have_value("")
    target.fill("5")
    expect(source).to_have_value("")
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["installation"]
    assert saved["monthly_peak_target_kw"] == 5
    assert saved.get("monthly_peak_entity") is None
    page.reload()
    connect_setup(page)
    installation_area(page, 0)
    page.get_by_role("tab", name="Connection and household settings", exact=True).click()
    page.get_by_role("button", name="Edit installation", exact=True).click()
    expect(target).to_have_value("5")
    expect(source).to_have_value("")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        full_page=True, path=f"results/ci/monthly-peak-settings-{page.viewport_size['width']}.png"
    )

    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/ha/source-choices/monthly_peak")
        )
    ) as request:
        trigger, dialog = open_sensor_picker(page, "Monthly peak sensor")
    discover_peak_sensor(page, url, catalogue, dialog, TOKEN, request.value.json()["id"])
    expect(trigger).to_contain_text("sensor.p1_monthly_peak")
    expect(trigger).not_to_contain_text("Current selection outside this list")


def discover_peak_sensor(page, url, catalogue, dialog, token, request_id):
    """Supply a compatible sensor absent from the initial installation catalogue."""
    peak = {
        "entity_id": "sensor.p1_monthly_peak",
        "name": "P1 monthly peak",
        "unit": "W",
        "device_class": "power",
        "state_class": "measurement",
        "device_id": "",
    }
    path = "/v1/ha/source-choices"
    headers = {"Authorization": f"Bearer {token}"}
    result = page.request.post(
        url + path,
        headers=headers,
        data={
            "scope": "monthly_peak",
            "id": request_id,
            "page": {**catalogue, "entities": [*catalogue["entities"], peak]},
        },
    )
    assert result.ok
    dialog.get_by_role("searchbox").fill("P1 monthly peak")
    choose_sensor_in_dialog(dialog, peak["entity_id"])
