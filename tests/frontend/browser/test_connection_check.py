"""Exercise the actual Installation and Planning pages with synthetic command evidence."""

from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import pytest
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


def _capture(page, filename, locator=None):
    """Capture only the authentic application rendered with synthetic inputs."""
    directory = Path("results/ci/connection-check")
    directory.mkdir(parents=True, exist_ok=True)
    path = str(directory / f"{filename}-{page.viewport_size['width']}.png")
    if locator is None:
        page.evaluate("window.scrollTo(0, 0)")
        fit_desktop_sidebar_for_capture(page)
        page.screenshot(path=path, full_page=True)
    else:
        locator.screenshot(
            path=path,
            style=".settings-mobilebar, #installation-toolbar { position: static !important; }",
        )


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


@pytest.mark.parametrize("app_site", ["documentation"], indirect=True)
def test_planning_displays_current_battery_intent_and_separate_receipt(app_page):
    """The displayed original must match the evidence before current execution badges appear."""
    page, url = app_page
    response = page.request.get(url + "/v1/plans", headers={"Authorization": "Bearer " + TOKEN})
    original = response.json()["plans"][0]
    identity = original["plan_id"]
    evidence = _evidence(identity, response="matches", acknowledged=True)
    page.route("**/v1/connection-check", lambda route: route.fulfill(json=evidence))
    page.clock.set_fixed_time(START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    panel = page.get_by_role("region", name="Current battery decisions")
    expect(panel.get_by_role("heading", name="Charging the battery")).to_be_visible()
    expect(panel.get_by_text("Plan received by Home Assistant")).to_be_visible()
    expect(panel.get_by_text("Battery follows target")).to_be_visible()
    panel.get_by_text("View plan details", exact=True).click()
    expect(panel.get_by_text("Fixed DC target: 2.00 kW charge")).to_be_visible()
    panel.get_by_text("View plan details", exact=True).click()
    expect(page.get_by_role("heading", name="Optimizer", exact=True)).to_be_visible()
    _capture(page, "planning-chart", page.locator(".optimizer-scenario"))
    _capture(page, "battery-explanation", panel)
    batteries = evidence["connection"]["batteries"]
    batteries.append({**deepcopy(batteries[0]), "id": "second-battery"})
    refresh = page.get_by_role("button", name="Refresh overview")
    refresh.click()
    cards = panel.get_by_role("article")
    expect(cards).to_have_count(2)
    second_details = cards.nth(1).locator("details")
    second_details.get_by_text("View plan details", exact=True).click()
    batteries[0]["readings"]["power"]["value"] = -1750
    refresh.click()
    expect(cards.first.locator("details")).to_contain_text("1.75 kW")
    expect(second_details.locator("p").first).to_be_visible()
    expect(page.locator("#overview-status")).to_contain_text("Connected")

    next_id = "next-plan"
    next_plan = page.request.get(
        url + f"/v1/plans/{identity}/comparison?view=plan",
        headers={"Authorization": "Bearer " + TOKEN},
    ).json()
    next_plan["plan"]["plan_id"] = next_id
    page.route(
        "**/v1/plans?limit=1",
        lambda route: route.fulfill(json={"plans": [{**original, "plan_id": next_id}]}),
    )
    page.route(
        f"**/v1/plans/{next_id}/comparison?view=plan",
        lambda route: route.fulfill(json=next_plan),
    )
    page.unroute("**/v1/connection-check")
    pending = []
    page.route("**/v1/connection-check", lambda route: pending.append(route))
    page.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
    expect(page.locator("#plan-version")).to_have_value(next_id)
    expect(page.locator("#overview-status")).to_contain_text("Plan loaded.")
    assert pending
    assert panel.is_hidden()
