"""Exercise the Installation connection check with synthetic command evidence."""

from datetime import timedelta
from pathlib import Path

from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.helpers import (
    TOKEN,
    connect,
    finish,
    fit_desktop_sidebar_for_capture,
    grid,
    installation_area,
    read_settings,
)
from tests.frontend.browser.test_installation import _discovered_installation_devices


def _evidence(plan_id, *, response, acknowledged, interval_start=START):
    """Keep simulated normalized readings and receipt independent at the API boundary."""
    now = interval_start + timedelta(minutes=5)
    return {
        "connection": {
            "plan_id": plan_id,
            "acknowledged": acknowledged,
            "checked_at": now.isoformat(),
            "interval": {
                "start": interval_start.isoformat(),
                "end": (interval_start + timedelta(minutes=15)).isoformat(),
            },
            "grid": [
                {
                    "entity": "sensor.grid",
                    "value": 480,
                    "unit": "W",
                    "at": now.isoformat(),
                    "status": "available",
                }
            ],
            "solar": [],
            "batteries": [
                {
                    "id": "battery",
                    "command": {"mode": "fixed_power", "power_w": -2000},
                    "response": response,
                    "readings": {
                        "power": {
                            "entity": "sensor.battery_power",
                            "value": -1990,
                            "unit": "W",
                            "at": now.isoformat(),
                            "status": "available",
                        },
                        "soc": {
                            "entity": "sensor.battery_soc",
                            "value": 54,
                            "unit": "%",
                            "at": now.isoformat(),
                            "status": "available",
                        },
                    },
                }
            ],
        }
    }


def _capture(page, filename):
    """Capture only the authentic application rendered with synthetic inputs."""
    directory = Path("results/ci/connection-check")
    directory.mkdir(parents=True, exist_ok=True)
    path = str(directory / f"{filename}-{page.viewport_size['width']}.png")
    page.evaluate("window.scrollTo(0, 0)")
    fit_desktop_sidebar_for_capture(page)
    page.screenshot(path=path, full_page=True)


def test_installation_keeps_home_assistant_facts_above_connection_check(app_page):
    """A read-only check shows acknowledgement without claiming physical execution."""
    page, url = app_page
    page.route("**/v1/notifications", lambda route: route.fulfill(json={"notifications": []}))
    catalogue = _discovered_installation_devices(page, url, "battery", 1)
    suggestions = catalogue["suggestions"]
    suggestions["solar"] = True
    suggestions["solar_sources"] = ["sensor.roof"]
    suggestions["solar_configurations"] = [
        {"entity_id": "sensor.roof", "providers": [], "issue": "solar_configuration_not_available"}
    ]
    suggestions["terms"].append({"entity_id": "sensor.roof", "sign": 1})
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": "Bearer " + TOKEN}, data=catalogue
    ).ok
    connect(page)
    grid(page)
    solar = page.locator("#solar-rows > fieldset").first
    solar.get_by_label("Panel capacity (kWp)", exact=True).fill("5")
    solar.get_by_label("Inverter AC rating (kW)", exact=True).fill("4")
    page.get_by_role("button", name="Continue", exact=True).click()
    battery = page.locator("#battery-rows > fieldset").first
    battery.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
    battery.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    battery.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")
    finish(page)
    settings = read_settings(page, url)["installation"]["batteries"][0]
    daylight = START + timedelta(hours=12)
    evidence = _evidence(
        "active", response="unverified", acknowledged=True, interval_start=daylight
    )
    evidence["connection"]["solar"] = [
        {"entity": "sensor.roof", "reading": {"value": 2.4, "at": daylight.isoformat()}}
    ]
    battery_evidence = evidence["connection"]["batteries"][0]
    battery_evidence["id"] = settings["device_id"]
    battery_evidence["readings"]["soc"]["entity"] = settings["soc_entity"]
    fresh_power = {
        **battery_evidence["readings"]["power"],
        "entity": settings["power_entity"],
    }
    battery_evidence["readings"]["power"] = {
        **fresh_power,
        "value": None,
        "status": "stale",
        "at": (daylight - timedelta(minutes=7)).isoformat(),
    }
    page.route("**/v1/connection-check", lambda route: route.fulfill(json=evidence))
    installation_area(page, -1)
    check = page.get_by_role("region", name="Home Assistant connection check")
    expect(page.get_by_text("Energy configuration", exact=True)).to_be_visible()
    expect(check.get_by_text("2.40 kWh", exact=True)).to_be_visible()
    expect(check.get_by_text("Plan received by Home Assistant", exact=True)).to_be_visible()
    expect(check.get_by_text("Execution unverified", exact=True)).to_be_visible()
    _capture(page, "installation")
    battery_evidence["response"] = "matches"
    battery_evidence["readings"]["power"] = fresh_power
    check.get_by_role("button", name="Run connection check").click()
    expect(check.get_by_text("Battery follows target", exact=True)).to_be_visible()
