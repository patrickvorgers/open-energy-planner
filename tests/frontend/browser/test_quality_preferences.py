"""Optional Forecast Quality preferences must never block evidence selection."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize(
    ("preferences_available", "restored_subject"), [(True, "Devices"), (False, "Household")]
)
def test_forecast_quality_selection_uses_optional_browser_preferences(
    app_page, width, preferences_available, restored_subject
):
    """Retain the subject on reload when storage works, and keep it usable when blocked."""
    page, url = app_page
    page.set_viewport_size({"width": width, "height": 900})
    if not preferences_available:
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
    day = "2026-10-26"
    page.route("**/v1/models", lambda route: route.fulfill(json={"models": [], "issue": None}))
    page.route(
        "**/v1/forecast-quality/days",
        lambda route: route.fulfill(json={"days": [day], "next_before": None, "timezone": "UTC"}),
    )
    page.route(
        f"**/v1/forecast-quality/days/{day}",
        lambda route: route.fulfill(
            json={
                "day": day,
                "timezone": "UTC",
                "as_of": "2026-10-27T01:00:00+00:00",
                "end": "2026-10-27T00:00:00+00:00",
                "captured_at": None,
                "issues": [],
                "series": [],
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
    status = page.locator("#quality-status")
    expect(status).to_contain_text("Midnight forecast: Unavailable")
    models = page.locator("#quality-models")
    expect(models).to_contain_text("Weekday profile")
    page.get_by_role("button", name="Devices", exact=True).click()
    expect(models.get_by_role("heading", name="Boiler", exact=True)).to_be_visible()
    expect(models).to_contain_text("Waiting for usable historical evidence")
    page.reload()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(status).to_contain_text("Midnight forecast: Unavailable")
    expect(page.get_by_role("button", name=restored_subject, exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    page.get_by_role("button", name="Household", exact=True).click()
    expect(models).to_contain_text("Weekday profile")
