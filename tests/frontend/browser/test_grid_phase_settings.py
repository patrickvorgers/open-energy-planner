"""Exercise the actual phase forms, saved state and migration notification."""

import json
import re

import pytest
from playwright.sync_api import expect

from tests.app.ev.support.devices import CAR, POINT, settings
from tests.frontend.browser.ev_request_fixture import configure_ev
from tests.frontend.browser.ev_settings_fixture import open_vehicle_section
from tests.frontend.browser.helpers import (
    TOKEN,
    connect,
    discover,
    finish,
    grid,
    installation_area,
    read_settings,
)


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 820, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_installation_phase_edit_persists_with_responsive_summary(app_page):
    """Check defaults, editable import, a required selection and saved amperes."""
    page, url = app_page
    discover(page, url)
    connect(page)
    phase = page.get_by_label("Grid connection type", exact=True)
    expect(phase).to_have_value("")
    assert phase.evaluate("(control) => control.validity.valueMissing")
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_role("alert").filter(has_text="Check Grid connection type")).to_be_visible()
    phase.select_option("3")
    fuse = page.get_by_label("Fuse per phase (A)", exact=True)
    fuse.fill("25")
    fuse.press("Tab")
    total = page.get_by_label("Maximum grid import (kW)", exact=True)
    expect(total).to_have_value("17.25")
    total.fill("13.8")
    page.get_by_label("Maximum grid export (kW)", exact=True).fill("8")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(
        path=f"results/ci/phase-installation-edit-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["installation"]
    assert (saved["connection_phases"], saved["fuse_a"], saved["import_limit_w"]) == (3, 25, 13800)

    page.reload()
    connect(page)
    installation_area(page, 0)
    page.get_by_role("tab", name="Connection and household settings", exact=True).click()
    summary = page.locator("#installation-summary")
    expect(summary).to_contain_text("3×25 A")
    for separate_label in ("Grid connection type", "Fuse per phase (A)", "Phase limit"):
        expect(summary.get_by_text(separate_label, exact=True)).to_have_count(0)
    cards = page.locator("#installation-capacities").get_by_role("group")
    expect(cards.nth(0)).to_have_accessible_name("Grid import limit summary")
    expect(cards.nth(1)).to_have_accessible_name("Grid export limit summary")
    expect(cards.nth(2)).to_have_accessible_name("Grid connection summary")
    connection_icon = cards.nth(2).locator("img")
    expect(connection_icon).to_have_attribute("src", re.compile(r"/icons/phases\.svg$"))
    expect(connection_icon).to_have_js_property("complete", True)
    assert connection_icon.evaluate("(image) => image.naturalWidth") > 0
    page.screenshot(
        path=f"results/ci/phase-installation-saved-{page.viewport_size['width']}.png",
        full_page=True,
    )


def test_seen_clears_the_legacy_phase_notice_across_reload(app_page):
    """Keep the notice after a settings save, then acknowledge it across a reload."""
    page, url = app_page

    def emulate_legacy_client(route):
        """Create a legacy installation using the backward-compatible real setup endpoint."""
        if route.request.method != "PUT":
            route.continue_()
            return
        body = route.request.post_data_json
        for key in ("connection_phases", "fuse_a"):
            body["installation"].pop(key, None)
        route.continue_(post_data=json.dumps(body))

    discover(page, url)
    page.route("**/v1/setup", emulate_legacy_client)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    page.unroute("**/v1/setup", emulate_legacy_client)
    page.reload()
    connect(page)
    installation_area(page, 0, edit=True)
    page.get_by_label("Grid connection type", exact=True).select_option("3")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Installation saved.")
    assert read_settings(page, url)["installation"]["connection_phases"] == 3
    page.reload()
    connect(page)
    link = page.get_by_role("button", name="Notifications: 1 active")
    expect(page.locator(".notification-toggle")).to_be_visible()
    if link.is_visible():
        link.click()
    else:
        page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    expect(popup.get_by_text("New grid connection setting", exact=True)).to_be_visible()
    expect(popup).not_to_contain_text("undefined min")
    expect(
        popup.get_by_role("img", name="Information. Dismiss with Seen.", exact=True)
    ).to_be_visible()
    popup.get_by_role("button", name="Seen", exact=True).click()
    expect(popup.get_by_text("New grid connection setting", exact=True)).to_have_count(0)
    page.reload()
    connect(page)
    response = page.request.get(
        url + "/v1/notifications", headers={"Authorization": "Bearer " + TOKEN}
    )
    assert response.ok
    assert all(
        notice["code"] != "grid_phase_settings" for notice in response.json()["notifications"]
    )


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 820, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_effective_phases_update_and_the_curve_stays_with_the_vehicle(app_page):
    """Show an unsaved L2 phase change and keep the efficiency curve in the vehicle editor."""
    page, url = app_page
    headers, current = configure_ev(page, url)
    config = settings()
    config["vehicles"][0]["charging_phases"] = 3
    config["points"][0]["phase"] = "3"
    response = page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={"expected_version": current["configuration_version"], "configuration": config},
    )
    assert response.ok, response.text()
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    selector = page.locator("#ev-device-select")
    selector.select_option(CAR)
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "profile")
    capability = page.locator("#vehicles > section:visible").get_by_label(
        "AC charging phases", exact=True
    )
    expect(capability.locator("option")).to_have_text(
        ["Not set (total limit only)", "Single-phase", "Three-phase"]
    )
    expect(page.get_by_label("Stage 3 AC power (kW)", exact=True)).to_have_value("11")
    page.get_by_role("button", name="Cancel", exact=True).click()
    selector.select_option(POINT)
    page.get_by_role("button", name="Edit settings", exact=True).click()
    connection = page.get_by_role("group", name="Physical connection", exact=True)
    expect(connection.get_by_text("Vehicle connected", exact=True)).to_be_visible()
    page.get_by_label("Charge point phase", exact=True).select_option("L2")
    preview = page.locator(".ev-phase-preview:visible")
    expect(preview.get_by_text("Car A", exact=True)).to_be_visible()
    expect(preview.get_by_text("Single-phase", exact=True)).to_be_visible()
    expect(preview).not_to_contain_text("3.68 kW")
    allowed = page.get_by_role("group", name="Allowed vehicles", exact=True)
    car = allowed.get_by_role("checkbox", name="Car A", exact=True)
    car.uncheck()
    expect(preview.get_by_text("Car A", exact=True)).to_have_count(0)
    car.check()
    expect(preview.get_by_text("Car A", exact=True)).to_be_visible()
    assert page.request.get(url + "/v1/ev", headers=headers).json()["points"][0]["phase"] == "3"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(
        path=f"results/ci/phase-ev-edit-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert saved["points"][0]["phase"] == "L2"
    assert saved["vehicles"][0]["charging_phases"] == 3
    selector.select_option(CAR)
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "profile")
    vehicle = page.locator("#vehicles > section:visible")
    expect(vehicle.get_by_label("Stage 3 AC power (kW)", exact=True)).to_have_count(0)
    expect(vehicle.get_by_text("3.68 kW", exact=True)).to_be_visible()
    expect(vehicle.get_by_text("85.0%", exact=True)).to_be_visible()
    expect(
        vehicle.get_by_text(
            "The connection or charge point limits this vehicle to single-phase charging. The single-phase charging curve applies.",
            exact=True,
        )
    ).to_be_visible()
    page.screenshot(
        path=f"results/ci/phase-ev-vehicle-{page.viewport_size['width']}.png", full_page=True
    )
