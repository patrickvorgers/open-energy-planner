"""Optional Forecast Quality preferences must never block evidence selection."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN


@pytest.mark.parametrize("width", [1280, 390])
def test_forecast_quality_remains_usable_when_preferences_are_blocked(app_page, width):
    """The subject selector and current evidence remain usable without browser storage."""
    page, url = app_page
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(
        """{
            const getItem = Storage.prototype.getItem;
            const setItem = Storage.prototype.setItem;
            Storage.prototype.getItem = function(key) {
                if (key.startsWith("forecast-quality-selection:")) {
                    throw new DOMException("Preferences disabled", "SecurityError");
                }
                return getItem.call(this, key);
            };
            Storage.prototype.setItem = function(key, value) {
                if (key.startsWith("forecast-quality-selection:")) {
                    throw new DOMException("Preferences disabled", "SecurityError");
                }
                return setItem.call(this, key, value);
            };
        }"""
    )
    page.route("**/v1/models", lambda route: route.fulfill(json={"models": [], "issue": None}))
    page.route(
        "**/v1/forecast-quality/days",
        lambda route: route.fulfill(
            json={
                "days": [],
                "next_before": None,
                "current_models": {
                    "household": {"model": "Weekday profile", "status": "active"},
                    "consumers": {
                        "options": [{"entity_id": "sensor.boiler", "name": "Boiler"}],
                        "selected": [{"entity_id": "sensor.boiler"}],
                    },
                },
            },
        ),
    )
    page.goto(url + "/quality")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    models = page.locator("#quality-models")
    expect(models).to_contain_text("Weekday profile")
    page.get_by_role("button", name="Devices", exact=True).click()
    expect(models.get_by_role("heading", name="Boiler", exact=True)).to_be_visible()
    expect(models).to_contain_text("Waiting for usable historical evidence")
    page.get_by_role("button", name="Household", exact=True).click()
    expect(models).to_contain_text("Weekday profile")
