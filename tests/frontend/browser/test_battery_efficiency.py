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
        [int(first.timestamp()) + hour * 3600, soc, charged, discharged]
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
    expect(charge).to_have_value("98")
    expect(discharge).to_have_value("98")
    expect(editor.get_by_text("No reliable history estimate yet.", exact=False)).to_be_visible()
    charge.fill("97")

    def publish_history(route):
        """Publish the real catalogue payload when the simulated HA peer completes its refresh."""
        meter = body["suggestions"]["batteries"][0]["energy_entity"]
        body["battery_history"] = [{"meter": meter, "rows": _synthetic_battery_history()}]
        response = page.request.post(url + "/v1/ha/catalogue", headers=header, data=body)
        assert response.ok, response.text()
        route.fulfill(json={"pending": False, "failed": False})

    page.route("**/v1/ha/catalogue/refresh", publish_history)
    editor.get_by_role("button", name="Recalculate from history").click()
    expect(editor.get_by_text("Estimated DC round trip: 96%.", exact=False)).to_be_visible()
    expect(charge).to_have_value("97")
    panel = editor.locator(".battery-efficiency")
    images = Path("results/ci/battery-efficiency")
    images.mkdir(parents=True, exist_ok=True)
    panel.evaluate("element => element.scrollIntoView({block: 'center'})")
    panel.screenshot(path=str(images / f"battery-efficiency-{page.viewport_size['width']}.png"))

    editor.get_by_role("button", name="Use DC estimate").click()
    expect(charge).to_have_value("98")
    discharge.fill("97.6")
    finish(page)
    saved = read_settings(page, url)["installation"]["batteries"][0]
    assert saved["charge_efficiency"] == pytest.approx(0.98)
    assert saved["discharge_efficiency"] == pytest.approx(0.976)
    assert (
        page.request.get(url + "/v1/setup", headers=header)
        .json()["catalogue"]["data"]
        .get("battery_history")
        is None
    )

    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    expect(discharge).to_have_value("97.6")
