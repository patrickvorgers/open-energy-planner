"""Verify the battery efficiency editor on desktop and mobile against the app API."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    connect,
    finish,
    grid,
    installation_area,
    read_settings,
)
from tests.frontend.browser.test_installation import _discovered_installation_devices


def _synthetic_battery_history():
    """Create two comparable DC cycles at 96% from independent counter values."""
    first = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=12)
    return [
        [int(first.timestamp()) + hour * 3600, [soc, soc], charged, discharged]
        for hour, (soc, charged, discharged) in enumerate(
            [
                (20, 10, 5),
                (20, 10, 5),
                (60, 15, 5),
                (20, 15, 9.8),
                (20, 15, 9.8),
                (60, 20, 9.8),
                (20, 20, 14.6),
                (20, 20, 14.6),
            ]
        )
    ]


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1440, "height": 950}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_efficiency_review_and_manual_override(app_page):
    """Recalculate without overwriting edits, then apply, override and save the proposed settings."""
    page, url = app_page
    body = _discovered_installation_devices(page, url, "battery", 1)
    header = {"Authorization": "Bearer " + TOKEN}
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
    expect(
        editor.get_by_text(
            "A new battery starts at 98.0% for charging and 97.0% for discharging.", exact=False
        )
    ).to_be_visible()
    charge.fill("97")

    def publish_history(route):
        """Publish the real catalogue payload when the simulated HA peer completes its refresh."""
        meter = body["suggestions"]["batteries"][0]["energy_entity"]
        body["battery_history"] = [{"meter": meter, "rows": _synthetic_battery_history()}]
        response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
        assert response.ok, f"Battery history catalogue upload failed (HTTP {response.status})"
        route.fulfill(json={"pending": False, "failed": False})

    page.route("**/v1/ha/catalogue/refresh", publish_history)
    editor.get_by_role("button", name="Recalculate from history").click()
    expect(editor.get_by_text("Estimated DC round trip: 96.0%.", exact=False)).to_be_visible()
    expect(charge).to_have_value("97.0")
    panel = editor.locator(".battery-efficiency")
    images = Path("results/ci/battery-efficiency")
    images.mkdir(parents=True, exist_ok=True)
    panel.evaluate("element => element.scrollIntoView({block: 'center'})")
    panel.screenshot(path=str(images / f"battery-efficiency-{page.viewport_size['width']}.png"))

    editor.get_by_role("button", name="Use DC estimate").click()
    expect(charge).to_have_value("98.0")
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
    assert saved["charge_efficiency"] == pytest.approx(0.98)
    assert saved["discharge_efficiency"] == pytest.approx(0.0000015)
    state = page.request.get(url + "/v1/setup", headers=header).json()
    assert "battery_history" not in state["catalogue"]["data"]
    estimate = state["battery_efficiencies"]
    assert estimate

    del body["battery_history"]
    body["entities"][0]["name"] = "Renamed synthetic meter"
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Battery metadata refresh failed (HTTP {response.status})"
    assert (
        page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"]
        == estimate
    )

    body["battery_history"] = []
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Empty battery evidence refresh failed (HTTP {response.status})"
    assert page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == {}

    meter = body["suggestions"]["batteries"][0]["energy_entity"]
    body["battery_history"] = [{"meter": meter, "rows": _synthetic_battery_history()}]
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Battery evidence reseed failed (HTTP {response.status})"
    before = page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"]
    assert before

    ready = body["suggestions"]
    body["suggestions"] = {**ready, "energy_status": "incomplete", "terms": []}
    body["battery_history"][0]["meter"] = "sensor.unknown_battery"
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.status == 400
    assert (
        page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == before
    )

    body["battery_history"][0]["meter"] = meter
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Incomplete Energy refresh failed (HTTP {response.status})"
    assert page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == {}
    del body["battery_history"]
    body["suggestions"] = ready
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Restored Energy refresh failed (HTTP {response.status})"
    assert page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == {}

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


def test_refresh_updates_the_estimate_on_the_other_battery(app_page):
    """Adopt both summaries from one refresh without overwriting either draft."""
    page, url = app_page
    body = _discovered_installation_devices(page, url, "battery", 2)
    page.evaluate(
        """() => {
            const home = document.createElement('home-assistant');
            home.hass = {locale: {language: 'ja-JP'}};
            document.body.append(home);
        }"""
    )
    header = {"Authorization": "Bearer " + TOKEN}
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    editors = page.locator("#battery-rows > fieldset")
    selector = page.locator("#installation-battery")
    first = editors.nth(0)
    second = editors.nth(1)
    first.get_by_label("Charge efficiency (%)", exact=True).fill("97.3")
    selector.select_option("1")
    second.get_by_label("Charge efficiency (%)", exact=True).fill("96.4")
    expect(second.get_by_role("button", name="Use DC estimate")).to_be_hidden()

    def publish_history(route):
        """Publish evidence only for the battery whose own button was not clicked."""
        body["battery_history"] = [
            {
                "meter": body["suggestions"]["batteries"][1]["energy_entity"],
                "rows": _synthetic_battery_history(),
            }
        ]
        response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
        assert response.ok, f"Battery history catalogue upload failed (HTTP {response.status})"
        route.fulfill(json={"pending": False, "failed": False})

    page.route("**/v1/ha/catalogue/refresh", publish_history)
    selector.select_option("0")
    first.get_by_role("button", name="Recalculate from history").click()
    expect(first.get_by_text("Home Assistant sources refreshed.", exact=False)).to_be_visible()
    expect(first.get_by_role("button", name="Use DC estimate")).to_be_hidden()
    expect(first.get_by_label("Charge efficiency (%)", exact=True)).to_have_value("97.3")
    selector.select_option("1")
    expect(second.get_by_role("button", name="Use DC estimate")).to_be_visible()
    expect(second.locator(".battery-efficiency")).to_contain_text("年")
    expect(second.get_by_label("Charge efficiency (%)", exact=True)).to_have_value("96.4")

    # Changing another battery or reordering suggestions retains the proven meter.
    del body["battery_history"]
    batteries = body["suggestions"]["batteries"]
    meter = batteries[1]["energy_entity"]
    batteries[0]["capacity_kwh"] = 12
    batteries.reverse()
    body["suggestions"]["terms"].reverse()
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Battery reorder refresh failed (HTTP {response.status})"
    retained = page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"]
    assert set(retained) == {meter}
    batteries[0]["capacity_kwh"] = 12
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Battery capacity refresh failed (HTTP {response.status})"
    assert page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == {}

    body["battery_history"] = [{"meter": meter, "rows": _synthetic_battery_history()}]
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Battery evidence reseed failed (HTTP {response.status})"
    before = page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"]
    assert before

    batteries[1]["charge_energy_entity"] = batteries[0]["charge_energy_entity"]
    body["battery_history"][0]["rows"][0][2] = "invalid"
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.status == 400
    assert (
        page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == before
    )

    del body["battery_history"]
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Shared-meter metadata update failed (HTTP {response.status})"
    assert page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == {}
    body["battery_history"] = [{"meter": meter, "rows": _synthetic_battery_history()}]
    response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
    assert response.ok, f"Shared-meter history update failed (HTTP {response.status})"
    assert page.request.get(url + "/v1/setup", headers=header).json()["battery_efficiencies"] == {}
