"""Verify the battery efficiency editor on desktop and mobile against the app API."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    connect,
    finish,
    grid,
    installation_area,
    read_settings,
)
from tests.frontend.browser.test_installation import _discovered_installation_devices


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1440, "height": 950}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_manual_battery_efficiencies_retained(app_page):
    """Save both manual battery efficiencies and preserve their precision on a later edit."""
    page, url = app_page
    _discovered_installation_devices(page, url, "battery", 1)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")
    charge = editor.get_by_label("Charge efficiency (%)", exact=True)
    discharge = editor.get_by_label("Discharge efficiency (%)", exact=True)
    expect(charge).to_have_value("98.0")
    expect(discharge).to_have_value("97.0")
    expect(editor.get_by_role("button", name="Recalculate from history")).to_have_count(0)
    expect(editor.get_by_role("button", name="Use DC estimate")).to_have_count(0)
    _capture_battery_editor(page, editor.get_by_role("group", name="Battery efficiency"))
    charge.fill("97")
    discharge.fill("0.00015")
    stages = editor.locator("details").filter(has_text="AC conversion stages")
    limits = editor.locator("details").filter(has_text="Power limits by state of charge")
    stages.locator("summary").click()
    stages.get_by_label("Charge", exact=True).fill("1000: 50.004000000000004\n3000: 96")
    stages.get_by_label("Discharge", exact=True).fill("1000: 88\n3000: 95")
    limits.locator("summary").click()
    limits.get_by_label("Charge", exact=True).fill("90: 1500\n98: 1000")
    limits.get_by_label("Discharge", exact=True).fill("10: 250\n15: 500")
    finish(page)
    installation = read_settings(page, url)["installation"]
    saved = installation["batteries"][0]
    inverter = next(
        item for item in installation["inverters"] if item["inverter_id"] == saved["inverter_id"]
    )
    assert inverter["charge_stages"] == [
        {"power_w": 1000, "efficiency": 0.50004},
        {"power_w": 3000, "efficiency": 0.96},
    ]
    assert inverter["discharge_stages"] == [
        {"power_w": 1000, "efficiency": 0.88},
        {"power_w": 3000, "efficiency": 0.95},
    ]
    assert saved["charge_soc_limits"] == [
        {"soc_percent": 90, "power_w": 1500},
        {"soc_percent": 98, "power_w": 1000},
    ]
    assert saved["discharge_soc_limits"] == [
        {"soc_percent": 10, "power_w": 250},
        {"soc_percent": 15, "power_w": 500},
    ]
    assert saved["charge_efficiency"] == pytest.approx(0.97)
    assert saved["discharge_efficiency"] == pytest.approx(0.0000015)
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    expect(discharge).to_have_value("0.00015")
    stages.locator("summary").click()
    limits.locator("summary").click()
    expect(stages.get_by_label("Charge", exact=True)).to_have_value("1000: 50.004\n3000: 96")
    expect(stages.get_by_label("Discharge", exact=True)).to_have_value("1000: 88\n3000: 95")
    expect(limits.get_by_label("Charge", exact=True)).to_have_value("90: 1500\n98: 1000")
    expect(limits.get_by_label("Discharge", exact=True)).to_have_value("10: 250\n15: 500")
    discharge.focus()
    expect(discharge).to_have_value("0.00015")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("1.8")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert read_settings(page, url)["installation"]["inverters"] == installation["inverters"]


def _capture_battery_editor(page, group):
    """Capture battery settings using a synthetic installation."""
    images = Path("results/ci/battery-efficiency")
    images.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.activeElement?.blur()")
    group.evaluate("element => element.scrollIntoView({block: 'center'})")
    page.screenshot(
        path=str(images / f"manual-battery-efficiency-{page.viewport_size['width']}.png")
    )
