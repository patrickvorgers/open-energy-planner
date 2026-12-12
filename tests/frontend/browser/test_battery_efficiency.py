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
from tests.frontend.browser.test_installation import (
    _configure_summary_capacities,
    _discovered_installation_devices,
)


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
    meters = body["suggestions"]["batteries"][0]
    for key, name in (
        ("energy_entity", "Battery discharge total"),
        ("charge_energy_entity", "Battery charge total"),
    ):
        entity = next(record for record in body["entities"] if record["entity_id"] == meters[key])
        entity.update(energy_name="Home battery bank", name=name)
    assert page.request.post(url + "/v1/ha/catalogue", headers=header, data=body).ok
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    editor = page.locator("#battery-rows > fieldset").first
    _assert_battery_meter_labels(page, editor)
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
    _enter_power_settings(page, editor)
    finish(page)
    installation = read_settings(page, url)["installation"]
    _assert_saved_battery_power_contract(installation)
    _assert_history_survives_metadata_refresh(page, url, header, body)

    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    expect(discharge).to_have_value("0.00015")
    _assert_saved_power_settings(editor)
    discharge.focus()
    expect(discharge).to_have_value("0.00015")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("1.8")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert read_settings(page, url)["installation"]["inverters"] == installation["inverters"]


def _assert_battery_meter_labels(page, editor):
    """Distinguish the HA display name from the separate energy meter names."""
    expect(page.locator("#installation-battery option").first).to_have_text("Home battery bank")
    expect(
        editor.get_by_label("Energy charged into the battery").locator("option")
    ).to_contain_text("Battery charge total")
    expect(
        editor.get_by_label("Energy discharged from the battery").locator("option")
    ).to_contain_text("Battery discharge total")


def _assert_saved_battery_power_contract(installation):
    """Check exact API values for both inverter curves and battery limits."""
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


def _assert_history_survives_metadata_refresh(page, url, header, body):
    """Distinguish metadata refresh from missing or invalid battery history."""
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


def _add_stage(panel, columns, index, values):
    """Populate one newly added power point through its labelled editor cells."""
    panel.get_by_role("button", name="Add row", exact=True).click()
    for label, value in zip(columns, values, strict=True):
        panel.get_by_label(f"{label}, row {index}", exact=True).fill(value)


def _enter_power_settings(page, editor):
    """Enter two directional curves and two SoC limits while checking the live editor bounds."""
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    expect(charging.get_by_label("AC input (kW), row 1")).to_have_value("3")
    expect(charging.get_by_label("Efficiency (%), row 1")).to_have_value("96")
    _add_stage(charging, ("AC input (kW)", "Efficiency (%)"), 1, ("1", "50.004000000000004"))
    charging.get_by_label("Efficiency (%), row 2", exact=True).fill("96")
    _capture_power_editor(page, stages, "ac-dc")
    stages.get_by_role("tab", name="DC → AC").click()
    discharging = stages.get_by_role("tabpanel", name="DC → AC")
    _add_stage(discharging, ("AC output (kW)", "Efficiency (%)"), 1, ("1", "88"))
    discharging.get_by_label("Efficiency (%), row 2", exact=True).fill("95")
    expect(discharging.get_by_text("3.158", exact=True)).to_be_visible()
    _capture_power_editor(page, stages, "dc-ac")
    stages.get_by_role("button", name="Done", exact=True).click()

    editor.get_by_role("button", name="Edit SoC limits", exact=True).click()
    limits = editor.get_by_role("dialog", name="Power limits by state of charge")
    charge = limits.get_by_role("tabpanel", name="Charge", exact=True)
    columns = ("State of charge (%)", "Maximum power (kW)")
    _add_stage(charge, columns, 1, ("90", "2.1"))
    power = charge.get_by_label("Maximum power (kW), row 1", exact=True)
    expect(power).to_have_attribute("max", "2")
    expect(charge.get_by_text("Use a power within the configured maximum.")).to_be_visible()
    power.fill("1.5")
    _add_stage(charge, columns, 2, ("98", "1"))
    _capture_power_editor(page, limits, "soc-charge")
    limits.get_by_role("tab", name="Discharge").click()
    discharge = limits.get_by_role("tabpanel", name="Discharge", exact=True)
    _add_stage(discharge, columns, 1, ("10", "0.25"))
    _add_stage(discharge, columns, 2, ("15", "0.5"))
    _capture_power_editor(page, limits, "soc-discharge")
    limits.get_by_role("button", name="Done", exact=True).click()


def _assert_saved_power_settings(editor):
    """Verify the saved curve and SoC values through both tab pairs after reload."""
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    expect(charging.get_by_label("Efficiency (%), row 1", exact=True)).to_have_value("50.004")
    stages.get_by_role("tab", name="DC → AC").click()
    discharge = stages.get_by_role("tabpanel", name="DC → AC")
    expect(discharge.get_by_label("Efficiency (%), row 2", exact=True)).to_have_value("95")
    stages.get_by_role("button", name="Done", exact=True).click()
    editor.get_by_role("button", name="Edit SoC limits", exact=True).click()
    limits = editor.get_by_role("dialog", name="Power limits by state of charge")
    charge = limits.get_by_role("tabpanel", name="Charge", exact=True)
    expect(charge.get_by_label("State of charge (%), row 2", exact=True)).to_have_value("98")
    expect(charge.get_by_label("Maximum power (kW), row 1", exact=True)).to_have_value("1.5")
    limits.get_by_role("tab", name="Discharge").click()
    discharge = limits.get_by_role("tabpanel", name="Discharge", exact=True)
    expect(discharge.get_by_label("Maximum power (kW), row 1", exact=True)).to_have_value("0.25")
    limits.get_by_role("button", name="Done", exact=True).click()


def _capture_power_editor(page, editor, name):
    """Capture a live editor panel using the synthetic battery configuration."""
    images = Path("results/ci/power-editors")
    images.mkdir(parents=True, exist_ok=True)
    editor.evaluate("""element => {
        document.activeElement.blur();
        element.scrollIntoView({block: 'center'});
    }""")
    editor.screenshot(path=str(images / f"{name}-{page.viewport_size['width']}.png"))


def test_conversion_editor_reveals_invalid_direction_and_restores_default(app_page):
    """Stop saving an invalid point in another tab and reset only the selected direction."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill("12")
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    charging.get_by_label("Efficiency (%), row 1", exact=True).fill("97")
    discharge_tab = stages.get_by_role("tab", name="DC → AC")
    discharge_tab.click()
    discharging = stages.get_by_role("tabpanel", name="DC → AC")
    expect(discharging.get_by_label("AC output (kW), row 1", exact=True)).to_have_value("12")
    expect(discharging.get_by_text("12.5", exact=True)).to_be_visible()
    _add_stage(discharging, ("AC output (kW)", "Efficiency (%)"), 1, ("13", "93"))
    power = discharging.get_by_label("AC output (kW), row 1", exact=True)
    expect(power).to_have_attribute("max", "12")
    stages.get_by_role("tab", name="AC → DC").click()
    save = page.get_by_role("button", name="Save installation", exact=True)
    stages.get_by_role("button", name="Done", exact=True).click()
    save.click()
    expect(discharge_tab).to_have_attribute("aria-selected", "true")
    expect(
        discharging.get_by_text("Use the displayed power and efficiency limits.")
    ).to_be_visible()
    power.fill("3")
    _capture_power_editor(page, stages, "dc-ac-12kw")
    discharging.get_by_role("button", name="Restore default", exact=True).click()
    expect(discharging.get_by_label("AC output (kW), row 1", exact=True)).to_have_value("12")
    expect(discharging.get_by_label("Efficiency (%), row 1", exact=True)).to_have_value("96")
    expect(discharging.get_by_role("row")).to_have_count(2)
    stages.get_by_role("tab", name="AC → DC").click()
    expect(charging.get_by_label("Efficiency (%), row 1", exact=True)).to_have_value("97")
    _capture_power_editor(page, stages, "ac-dc-12kw")
    stages.get_by_role("button", name="Done", exact=True).click()
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    inverter = read_settings(page, url)["installation"]["inverters"][0]
    assert inverter["charge_stages"] == [{"power_w": 12000, "efficiency": 0.97}]
    assert not inverter.get("discharge_stages")

    installation_area(page, 2, edit=True)
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    charging.get_by_role("button", name="Restore default", exact=True).click()
    stages.get_by_role("button", name="Done", exact=True).click()
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    inverter = read_settings(page, url)["installation"]["inverters"][0]
    assert not inverter.get("charge_stages")
    assert inverter["efficiency"] == 0.96


def test_power_editors_snap_to_exact_saved_watt_limits(app_page):
    """A fixed inverter endpoint and a SoC band must match the saved watt limits exactly."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    physical = read_settings(page, url)["installation"]
    physical["expected_version"] = physical.pop("version")
    physical["inverters"][0]["ac_limit_w"] = 1001
    physical["batteries"][0]["charge_limit_w"] = 2007
    response = page.request.put(
        url + "/v1/installation", headers={"Authorization": f"Bearer {TOKEN}"}, data=physical
    )
    assert response.ok, f"Installation update failed with HTTP {response.status}"
    page.reload()
    connect(page)
    save = page.get_by_role("button", name="Save installation", exact=True)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    converter = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charge = converter.get_by_role("tabpanel", name="AC → DC")
    charge.get_by_label("Efficiency (%), row 1", exact=True).fill("95")
    converter.get_by_role("button", name="Done", exact=True).click()
    editor.get_by_role("button", name="Edit SoC limits", exact=True).click()
    soc = editor.get_by_role("dialog", name="Power limits by state of charge")
    _add_stage(
        soc.get_by_role("tabpanel", name="Charge", exact=True),
        ("State of charge (%)", "Maximum power (kW)"),
        1,
        ("90", "2.007"),
    )
    soc.get_by_role("button", name="Done", exact=True).click()
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    installation = read_settings(page, url)["installation"]
    inverter = installation["inverters"][0]
    battery = installation["batteries"][0]
    assert inverter["charge_stages"][0]["power_w"] == inverter["ac_limit_w"] == 1001
    assert battery["charge_soc_limits"][0]["power_w"] == battery["charge_limit_w"] == 2007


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
