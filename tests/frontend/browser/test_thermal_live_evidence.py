"""Exercise Thermal monitor and Settings against the same versioned app evidence."""

from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, discover_boiler_sources
from tests.frontend.browser.thermal_fixture import document


def _open_thermal(page, url, path):
    """Authenticate in page memory before reading the real Thermal projection."""
    page.goto(url + path)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()


def _configure_boiler(page, url):
    """Publish synthetic Energy definitions and commit one enabled boiler through HTTP."""
    discover_boiler_sources(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    endpoint = url + "/v1/thermal"
    version = page.request.get(endpoint, headers=headers).json()["configuration_version"]
    configuration = document()["configuration"]
    store = configuration["stores"][0]
    store.update(
        energy_entity="sensor.synthetic_boiler_energy",
        temperature_entity="sensor.temperature",
        power_entity="sensor.synthetic_boiler_power",
    )
    response = page.request.post(
        endpoint + "/configuration",
        headers=headers,
        data={"configuration": configuration, "expected_version": version},
    )
    assert response.ok, response.text()
    return headers, endpoint, store, response.json()["configuration_version"]


def _accept_current_observation(page, endpoint, headers, identity, version):
    """Supply measured temperatures and power for this exact configuration revision."""
    now = datetime.now(UTC).isoformat()
    report = {
        "configuration_version": version,
        "at": now,
        "readings": [
            {"id": identity, "temperature_c": 49.25, "power_w": 0, "observed_at": now},
        ],
    }
    response = page.request.post(endpoint + "/observations", headers=headers, data=report)
    assert response.ok, response.text()


def _capture(page, suffix):
    """Retain the real synthetic page for desktop and mobile PR evidence."""
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    width = page.viewport_size["width"]
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(directory / f"thermal-live-{suffix}-{width}.png"), full_page=True)


def test_saved_thermal_revision_retires_old_measurement_from_monitor(app_page):
    """A saved comfort change invalidates prior measurement without inventing a new value."""
    page, url = app_page
    headers, endpoint, store, version = _configure_boiler(page, url)
    _accept_current_observation(page, endpoint, headers, store["id"], version)

    _open_thermal(page, url, "/thermal")
    evidence = page.locator("#thermal-evidence")
    expect(evidence).to_contain_text("Measured temperature: 49.3 °C")
    expect(evidence).to_contain_text("Measured heater power: 0.00 kW")
    _capture(page, "measured")

    _open_thermal(page, url, "/appliance-settings/thermal")
    page.get_by_role("button", name="Edit settings", exact=True).click()
    page.locator('[data-field="minimum_c"]').fill("46")
    expect(page.locator("#save-thermal")).to_be_enabled()
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    _capture(page, "saved")
    saved = page.request.get(endpoint, headers=headers).json()
    assert saved["configuration_version"] != version
    assert saved["configuration"]["stores"][0]["minimum_c"] == 46
    assert saved["devices"][0]["actual"] is None

    _open_thermal(page, url, "/thermal")
    expect(evidence).to_contain_text("No fresh measurement available.")
    expect(evidence).not_to_contain_text("49.3 °C")
