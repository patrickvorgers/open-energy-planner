"""Verify the battery efficiency editor on desktop and mobile against the app API."""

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


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1440, "height": 950}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_manual_battery_efficiencies_retained(app_page):
    """Save both manual battery efficiencies and preserve their precision on a later edit."""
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
    _assert_battery_editor_order(editor)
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
    _enter_power_settings(page, editor)
    finish(page)
    installation = read_settings(page, url)["installation"]
    _assert_saved_battery_power_contract(installation)
    page.reload()
    connect(page)
    installation_area(page, 2)
    limits = page.get_by_role("table", name="Power limits by state of charge")
    expect(limits.get_by_role("row").nth(1).get_by_role("cell")).to_have_text(
        ["0–10%", "2.00", "0.25"]
    )
    expect(limits.get_by_role("row").nth(4).get_by_role("cell")).to_have_text(
        ["90–98%", "1.50", "2.00"]
    )
    expect(limits.get_by_role("row").nth(5).get_by_role("cell")).to_have_text(
        ["98–100%", "1.00", "2.00"]
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    _capture_power_editor(page, limits, "saved-soc-limits")
    installation_area(page, 2, edit=True)
    expect(discharge).to_have_value("0.00015")
    _assert_saved_power_settings(editor)
    discharge.focus()
    expect(discharge).to_have_value("0.00015")
    _lower_discharge_limit(page, url, editor, installation)


def _lower_discharge_limit(page, url, editor, installation):
    """Keep battery factors and the charge curve when shortening only discharge."""
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("1.8")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    updated = read_settings(page, url)["installation"]
    assert updated["inverters"][0]["charge_stages"] == installation["inverters"][0]["charge_stages"]
    updated_endpoint = updated["inverters"][0]["discharge_stages"][-1]
    expected_dc = 1 / 0.88 + 0.8 * (2 / 0.95 - 1 / 0.88)
    assert updated_endpoint["power_w"] == 1800
    assert updated_endpoint["efficiency"] == pytest.approx(1.8 / expected_dc)
    for field in ("charge_efficiency", "discharge_efficiency"):
        assert updated["batteries"][0][field] == installation["batteries"][0][field]


@pytest.mark.parametrize("app_site", ["legacy_battery_limits"], indirect=True)
def test_legacy_battery_summary_shows_saved_limits(app_page):
    """Match saved settings by device identity when the Energy meter was never saved."""
    page, url = app_page
    battery = read_settings(page, url)["installation"]["batteries"][0]
    assert battery.get("energy_entity") is None
    assert [point["soc_percent"] for point in battery["charge_soc_limits"]] == [90.01, 90.04]
    _discovered_installation_devices(page, url, "battery", 1)
    connect(page)
    installation_area(page, 2)
    limits = page.get_by_role("table", name="Power limits by state of charge")
    expect(limits.get_by_role("row").nth(2).get_by_role("cell")).to_have_text(
        ["Near 90%", "1.50", "4.00"]
    )
    expect(limits.get_by_role("row").nth(3).get_by_role("cell")).to_have_text(
        ["90–100%", "1.00", "4.00"]
    )
    page.get_by_role("tab", name="Inverter", exact=True).click()
    expect(page.get_by_role("table", name="AC → DC", exact=True)).to_be_visible()
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.get_by_role("button", name="Edit SoC limits", exact=True).click()
    editor = page.get_by_role("dialog", name="Power limits by state of charge")
    for row in (1, 2):
        expect(
            editor.get_by_role("button", name=f"Remove SoC boundary 90%, row {row}", exact=True)
        ).to_be_visible()


def test_conversion_entry_uses_whole_percentages_and_two_kw_decimals(app_page):
    """Keep legacy coefficients while enforcing whole percentages and hundredths of a kW."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    physical = read_settings(page, url)["installation"]
    physical["expected_version"] = physical.pop("version")
    inverter = physical["inverters"][0]
    legacy_point = {"power_w": 1000, "efficiency": 0.9604}
    inverter["charge_stages"] = [
        legacy_point,
        {"power_w": inverter["ac_limit_w"], "efficiency": 0.9604000000000001},
    ]
    assert page.request.put(
        url + "/v1/installation", headers={"Authorization": f"Bearer {TOKEN}"}, data=physical
    ).ok
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    old_efficiency = charging.get_by_label("Efficiency (%), row 1", exact=True)
    old_efficiency.focus()
    expect(old_efficiency).to_have_value("96")
    charging.get_by_role("button", name="Add power point", exact=True).click()
    power = charging.get_by_label("AC input (kW), row 2", exact=True)
    power.fill("1.001")
    power.blur()
    expect(charging.get_by_text("Enter kW with up to two decimal places.")).to_be_visible()
    power.fill("1")
    power.blur()
    expect(charging.get_by_text("AC and DC power must increase in every row.")).to_be_visible()
    power.fill("")
    power.press_sequentially("1,01")
    expect(power).to_have_value("1,01")
    power.blur()
    suggestion = charging.get_by_label("Efficiency (%), row 2", exact=True)
    suggestion.focus()
    expect(suggestion).to_have_value("96")
    suggestion.fill("96.04")
    expect(charging.get_by_text("Enter a whole efficiency percentage.")).to_be_visible()
    suggestion.fill("100")
    expect(charging.locator("input:invalid")).to_have_count(0)
    stages.get_by_role("button", name="Done", exact=True).click()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    curve = read_settings(page, url)["installation"]["inverters"][0]["charge_stages"]
    assert curve[0] == legacy_point
    assert curve[1] == {"power_w": 1010, "efficiency": 1}
    assert curve[2] == inverter["charge_stages"][-1]


def test_maximum_battery_state_of_charge_is_editable_and_saved(app_page):
    """Show the 100.0% default, save a lower charge ceiling and keep it after reload."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    maximum = editor.get_by_label("Maximum state of charge (%)", exact=True)
    expect(maximum).to_have_value("100.0")
    expect(maximum).to_have_attribute("max", "100")
    maximum.fill("80")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]["batteries"][0]
    assert saved["maximum_soc"] == 80
    assert saved["minimum_soc"] == 10
    page.reload()
    connect(page)
    installation_area(page, 2)
    expect(
        page.locator("#installation-summary dt", has_text="Maximum state of charge").locator("..")
    ).to_contain_text("80.0%")
    installation_area(page, 2, edit=True)
    expect(
        page.locator("#battery-rows > fieldset").first.get_by_label(
            "Maximum state of charge (%)", exact=True
        )
    ).to_have_value("80.0")


def _assert_battery_meter_labels(page, editor):
    """Distinguish the HA display name from the separate energy meter names."""
    expect(page.locator("#installation-battery option").first).to_have_text("Home battery bank")
    expect(
        editor.get_by_label("Energy charged into the battery").locator("option")
    ).to_contain_text("Battery charge total")
    expect(
        editor.get_by_label("Energy discharged from the battery").locator("option")
    ).to_contain_text("Battery discharge total")


def _assert_battery_editor_order(editor):
    """Keep the SoC and calibration controls above the actual Inverter heading."""
    label = editor.get_by_text("Power limits by state of charge", exact=True).first
    heading = editor.get_by_role("heading", name="Inverter", exact=True)
    calibration = editor.get_by_label("Periodic battery calibration", exact=True)
    expect(label).to_have_css("font-weight", "400")
    assert label.bounding_box()["y"] < calibration.bounding_box()["y"] < heading.bounding_box()["y"]


def _assert_saved_battery_power_contract(installation):
    """Check exact API values for both inverter curves and battery limits."""
    saved = installation["batteries"][0]
    inverter = next(
        item for item in installation["inverters"] if item["inverter_id"] == saved["inverter_id"]
    )
    assert inverter["charge_stages"] == [
        {"power_w": 1000, "efficiency": 0.51},
        {"power_w": 2000, "efficiency": 0.96},
    ]
    assert inverter["discharge_stages"] == [
        {"power_w": 1000, "efficiency": 0.88},
        {"power_w": 2000, "efficiency": 0.95},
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


def _add_stage(panel, columns, index, values):
    """Populate one newly added power point through its labelled editor cells."""
    panel.get_by_role("button", name="Add power point", exact=True).click()
    power_label, efficiency_label = columns
    power, efficiency = values
    power_input = panel.get_by_label(f"{power_label}, row {index}", exact=True)
    power_input.fill(power)
    power_input.blur()
    efficiency_input = panel.get_by_label(f"{efficiency_label}, row {index}", exact=True)
    efficiency_input.fill(efficiency)
    expect(efficiency_input).to_have_value(efficiency)


def _add_soc_boundary(dialog, percent):
    """Split the band containing the entered state of charge."""
    dialog.get_by_label("New SoC boundary (%)", exact=True).fill(percent)
    dialog.get_by_role("button", name="Add SoC boundary", exact=True).click()


def _enter_power_settings(page, editor):
    """Enter two directional curves and two SoC limits while checking the live editor bounds."""
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    expect(charging.get_by_label("AC input (kW), row 1")).to_have_value("2")
    expect(charging.get_by_label("Efficiency (%), row 1")).to_have_value("96")
    _add_stage(charging, ("AC input (kW)", "Efficiency (%)"), 1, ("1", "51"))
    charging.get_by_label("Efficiency (%), row 2", exact=True).fill("96")
    charging.get_by_role("button", name="Add power point", exact=True).click()
    inserted = charging.get_by_label("AC input (kW), row 2", exact=True)
    inserted.fill("0")
    inserted.blur()
    inserted.fill("1.5")
    inserted.blur()
    expect(charging.get_by_label("Efficiency (%), row 2", exact=True)).to_have_value("81")
    _capture_power_editor(page, stages, "suggested-efficiency")
    charging.get_by_role("button", name="Remove row 2", exact=True).click()
    _capture_power_editor(page, stages, "ac-dc")
    stages.get_by_role("tab", name="DC → AC").click()
    discharging = stages.get_by_role("tabpanel", name="DC → AC")
    _add_stage(discharging, ("AC output (kW)", "Efficiency (%)"), 1, ("1", "88"))
    discharging.get_by_label("Efficiency (%), row 2", exact=True).fill("95")
    expect(discharging.get_by_text("2.105", exact=True)).to_be_visible()
    _capture_power_editor(page, stages, "dc-ac")
    stages.get_by_role("button", name="Done", exact=True).click()

    editor.get_by_role("button", name="Edit SoC limits", exact=True).click()
    limits = editor.get_by_role("dialog", name="Power limits by state of charge")
    expect(limits.get_by_label("Upper SoC (%), row 1", exact=True)).to_have_value("100")
    expect(limits.get_by_label("Max. charge (kW), row 1", exact=True)).to_have_attribute(
        "placeholder", "Maximum"
    )
    limits.get_by_label("Max. charge (kW), row 1", exact=True).fill("1.8")
    _add_soc_boundary(limits, "50")
    for index in (1, 2):
        limits.get_by_label(f"Max. charge (kW), row {index}", exact=True).fill("1.5")
    expect(limits.locator("input:invalid")).to_have_count(0)
    limits.get_by_role("button", name="Restore default", exact=True).click()
    expect(limits.get_by_label("Upper SoC (%), row 1", exact=True)).to_have_value("100")
    expect(limits.get_by_label("Max. charge (kW), row 1", exact=True)).to_have_value("")
    expect(limits.get_by_label("Max. discharge (kW), row 1", exact=True)).to_have_value("")
    for boundary in ("90", "98", "10", "15"):
        _add_soc_boundary(limits, boundary)
    power = limits.get_by_label("Max. charge (kW), row 4", exact=True)
    power.fill("2.1")
    expect(power).to_have_attribute("max", "2")
    expect(
        limits.get_by_text("Keep each direction within its configured maximum.", exact=False)
    ).to_be_visible()
    power.fill("1.5")
    limits.get_by_label("Max. charge (kW), row 5", exact=True).fill("1")
    limits.get_by_label("Max. discharge (kW), row 1", exact=True).fill("0.25")
    limits.get_by_label("Max. discharge (kW), row 2", exact=True).fill("0.5")
    _add_soc_boundary(limits, "95")
    expect(limits.get_by_label("Upper SoC (%), row 4", exact=True)).to_have_value("95")
    expect(limits.get_by_label("Max. charge (kW), row 4", exact=True)).to_have_value("1.5")
    expect(limits.get_by_label("Max. charge (kW), row 5", exact=True)).to_have_value("1.5")
    limits.get_by_role("button", name="Remove SoC boundary 95%", exact=True).click()
    _capture_power_editor(page, limits, "soc-limits")
    limits.get_by_role("button", name="Done", exact=True).click()


def _assert_saved_power_settings(editor):
    """Verify the saved curve and SoC values through both tab pairs after reload."""
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = editor.get_by_role("dialog", name="AC/DC conversion stages")
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    expect(charging.get_by_label("Efficiency (%), row 1", exact=True)).to_have_value("51")
    stages.get_by_role("tab", name="DC → AC").click()
    discharge = stages.get_by_role("tabpanel", name="DC → AC")
    expect(discharge.get_by_label("Efficiency (%), row 2", exact=True)).to_have_value("95")
    stages.get_by_role("button", name="Done", exact=True).click()
    editor.get_by_role("button", name="Edit SoC limits", exact=True).click()
    limits = editor.get_by_role("dialog", name="Power limits by state of charge")
    expect(limits.get_by_label("Upper SoC (%), row 4", exact=True)).to_have_value("98")
    expect(limits.get_by_label("Max. charge (kW), row 4", exact=True)).to_have_value("1.5")
    expect(limits.get_by_label("Max. discharge (kW), row 1", exact=True)).to_have_value("0.25")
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
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("12")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("12")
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
    physical["batteries"][0]["discharge_limit_w"] = 2001
    saved_cap = {"soc_percent": 80, "power_w": 2000.9999999999998}
    physical["batteries"][0]["discharge_soc_limits"] = [saved_cap]
    physical["batteries"][0]["charge_soc_limits"] = [{"soc_percent": 90.04, "power_w": 2006.9}]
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
    boundary = soc.get_by_label("New SoC boundary (%)", exact=True)
    for invalid in ("0", "100", "90.5", "80"):
        _add_soc_boundary(soc, invalid)
        expect(boundary).to_have_js_property(
            "validationMessage", "Enter a new whole SoC percentage between 0% and 100%."
        )
    _add_soc_boundary(soc, "95")
    cap = soc.get_by_label("Max. charge (kW), row 4", exact=True)
    expect(cap).to_have_value("2.0069")
    cap.fill("2.007")
    expect(cap).to_have_js_property("validationMessage", "Enter kW with up to two decimal places.")
    remove = soc.get_by_role("button", name="Remove SoC boundary 95%", exact=True)
    remove.click()
    expect(remove).to_be_visible()
    _add_soc_boundary(soc, "97")
    expect(soc.get_by_role("button", name="Remove SoC boundary 97%", exact=True)).to_have_count(0)
    cap.fill("2.0069")
    remove.click()
    expect(remove).to_have_count(0)
    expect(soc.locator(".installation-stage-error")).to_be_hidden()
    soc.get_by_role("button", name="Remove SoC boundary 80%", exact=True).click()
    soc.get_by_role("button", name="Done", exact=True).click()
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    installation = read_settings(page, url)["installation"]
    inverter = installation["inverters"][0]
    battery = installation["batteries"][0]
    assert inverter["charge_stages"][0]["power_w"] == inverter["ac_limit_w"] == 1001
    assert battery["charge_soc_limits"] == [{"soc_percent": 90.04, "power_w": 2006.9}]
    assert battery["charge_limit_w"] == 2007
    assert battery["discharge_soc_limits"] == [{**saved_cap, "soc_percent": 90.04}]


def _capture_battery_editor(page, group):
    """Capture battery settings using a synthetic installation."""
    images = Path("results/ci/battery-efficiency")
    images.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.activeElement?.blur()")
    group.evaluate("element => element.scrollIntoView({block: 'center'})")
    page.screenshot(
        path=str(images / f"manual-battery-efficiency-{page.viewport_size['width']}.png")
    )


@pytest.mark.parametrize(
    ("app_page", "scope", "charge_limit", "discharge_limit", "charge_stages", "discharge_stages"),
    [
        (
            {"width": 1440, "height": 950},
            "own",
            "2.2",
            "1.7",
            [{"power_w": 2200, "efficiency": 0.96}],
            [{"power_w": 1700, "efficiency": 0.96}],
        ),
        (
            {"width": 390, "height": 844},
            "own",
            "2.2",
            "1.7",
            [{"power_w": 2200, "efficiency": 0.96}],
            [{"power_w": 1700, "efficiency": 0.96}],
        ),
        ({"width": 390, "height": 844}, "hybrid", "6", "6", [], []),
    ],
    indirect=["app_page"],
    ids=["own-desktop", "own-mobile", "hybrid-mobile"],
)
def test_converter_endpoints_follow_the_connection(
    app_page, scope, charge_limit, discharge_limit, charge_stages, discharge_stages
):
    """Use 2.2/1.7 kW on a dedicated inverter and retain the shared 6 kW hybrid rating."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=scope == "hybrid")
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("2.2")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("1.7")
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    charge = dialog.get_by_role("tabpanel", name="AC → DC")
    expect(charge.get_by_label("AC input (kW), row 1", exact=True)).to_have_value(charge_limit)
    _capture_power_editor(page, dialog, f"directional-{scope}-charge")
    dialog.get_by_role("tab", name="DC → AC").click()
    discharge = dialog.get_by_role("tabpanel", name="DC → AC")
    endpoint = discharge.get_by_label("AC output (kW), row 1", exact=True)
    expect(endpoint).to_have_value(discharge_limit)
    expect(endpoint).to_have_attribute("readonly", "")
    _capture_power_editor(page, dialog, f"directional-{scope}-discharge")
    dialog.get_by_role("button", name="Done", exact=True).click()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    physical = read_settings(page, url)["installation"]
    battery = physical["batteries"][0]
    inverter = next(
        item for item in physical["inverters"] if item["inverter_id"] == battery["inverter_id"]
    )
    assert battery["charge_limit_w"] == 2200
    assert battery["discharge_limit_w"] == 1700
    assert inverter["ac_limit_w"] == 6000
    assert inverter.get("charge_stages", []) == charge_stages
    assert inverter.get("discharge_stages", []) == discharge_stages


def test_legacy_converter_curve_is_interpolated_at_the_new_endpoint(app_page):
    """Keep the original discharge curve below 1.7 kW when its old last point was 6 kW."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    physical = read_settings(page, url)["installation"]
    physical["expected_version"] = physical.pop("version")
    battery = physical["batteries"][0]
    battery["discharge_limit_w"] = 1700
    inverter = next(
        item for item in physical["inverters"] if item["inverter_id"] == battery["inverter_id"]
    )
    inverter["discharge_stages"] = [
        {"power_w": 1000, "efficiency": 0.8},
        {"power_w": 1800, "efficiency": 0.9},
        {"power_w": 6000, "efficiency": 0.96},
    ]
    assert page.request.put(
        url + "/v1/installation", headers={"Authorization": f"Bearer {TOKEN}"}, data=physical
    ).ok
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    dialog.get_by_role("tab", name="DC → AC").click()
    discharge = dialog.get_by_role("tabpanel", name="DC → AC")
    expect(discharge.get_by_label("AC output (kW), row 2", exact=True)).to_have_value("1.7")
    expect(discharge.get_by_role("row")).to_have_count(3)
    dialog.get_by_role("button", name="Done", exact=True).click()
    editor.get_by_label("Minimum state of charge (%)", exact=True).fill("12")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]
    curve = next(
        item for item in saved["inverters"] if item["inverter_id"] == battery["inverter_id"]
    )["discharge_stages"]
    assert curve[0] == {"power_w": 1000, "efficiency": 0.8}
    assert curve[1]["power_w"] == 1700
    assert curve[1]["efficiency"] == pytest.approx(1700 / 1906.25)


@pytest.mark.parametrize(
    ("area", "row", "new_limit", "limit_label"),
    [
        (2, "#battery-rows", "1.7", "Maximum discharge power (kW)"),
        (2, "#battery-rows", "4", "Own inverter AC rating (kW)"),
        (1, "#solar-rows", "4", "Inverter AC rating (kW)"),
    ],
    ids=["battery-limit", "own-inverter-rating", "hybrid-inverter-rating"],
)
def test_lowering_power_trims_conversion_draft(app_page, area, row, new_limit, limit_label):
    """Prune an out-of-range point, keep the low sample and save the new AC endpoint."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=area == 1)
    installation_area(page, area, edit=True)
    editor = page.locator(f"{row} > fieldset").first
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog.get_by_role("tab", name="DC → AC").click()
    discharge = dialog.get_by_role("tabpanel", name="DC → AC")
    _add_stage(discharge, ("AC output (kW)", "Efficiency (%)"), 1, ("1", "80"))
    _add_stage(discharge, ("AC output (kW)", "Efficiency (%)"), 2, ("5", "90"))
    dialog.get_by_role("button", name="Done", exact=True).click()
    limit = editor.get_by_label(limit_label, exact=True)
    limit.fill(new_limit)
    limit.blur()
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    expect(discharge.get_by_role("row")).to_have_count(3)
    expect(discharge.get_by_label("AC output (kW), row 1", exact=True)).to_have_value("1")
    expect(discharge.get_by_label("AC output (kW), row 2", exact=True)).to_have_value(new_limit)
    dialog.get_by_role("button", name="Done", exact=True).click()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]
    inverter_id = saved["batteries"][0]["inverter_id"]
    converter = next(item for item in saved["inverters"] if item["inverter_id"] == inverter_id)
    curve = converter["discharge_stages"]
    assert curve[0] == {"power_w": 1000, "efficiency": 0.8}
    assert [point["power_w"] for point in curve] == [1000, int(float(new_limit) * 1000)]
    expected_dc = 1 / 0.8 + (float(new_limit) - 1) / 4 * (5 / 0.9 - 1 / 0.8)
    assert curve[1]["efficiency"] == pytest.approx(float(new_limit) / expected_dc)


def test_conversion_editor_accepts_positive_subwatt_limits(app_page):
    """Restore the fixed factors at 0.5 and 0.25 W without blocking reserve edits."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("0.0005")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("0.00025")
    editor.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    for direction, power_label, limit in (
        ("AC → DC", "AC input (kW)", "0.0005"),
        ("DC → AC", "AC output (kW)", "0.00025"),
    ):
        dialog.get_by_role("tab", name=direction).click()
        panel = dialog.get_by_role("tabpanel", name=direction)
        panel.get_by_role("button", name="Restore default", exact=True).click()
        expect(panel.get_by_label(f"{power_label}, row 1", exact=True)).to_have_value(limit)
        expect(panel.get_by_text(f"Configured maximum: {limit} kW.", exact=True)).to_be_visible()
        expect(panel.locator("input:invalid")).to_have_count(0)
    dialog.get_by_role("button", name="Done", exact=True).click()
    editor.get_by_label("Minimum state of charge (%)", exact=True).fill("12")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]
    battery = saved["batteries"][0]
    inverter = next(
        item for item in saved["inverters"] if item["inverter_id"] == battery["inverter_id"]
    )
    assert battery["minimum_soc"] == 12
    assert inverter["charge_stages"] == [{"power_w": 0.5, "efficiency": 0.96}]
    assert inverter["discharge_stages"] == [{"power_w": 0.25, "efficiency": 0.96}]


@pytest.mark.parametrize(
    ("direction", "power_label", "limit_label", "stage_key"),
    [
        ("AC → DC", "AC input (kW)", "Maximum charge power (kW)", "charge_stages"),
        ("DC → AC", "AC output (kW)", "Maximum discharge power (kW)", "discharge_stages"),
    ],
    ids=["charge", "discharge"],
)
def test_disabling_and_reenabling_a_direction_keeps_the_curve(
    app_page, direction, power_label, limit_label, stage_key
):
    """Persist a disabled direction and restore its unchanged 2.2 kW efficiency curve."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    limit = editor.get_by_label(limit_label, exact=True)
    limit.fill("2.2")
    launch = editor.get_by_role("button", name="Edit conversion stages", exact=True)
    launch.click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    dialog.get_by_role("tab", name=direction).click()
    panel = dialog.get_by_role("tabpanel", name=direction)
    _add_stage(panel, (power_label, "Efficiency (%)"), 1, ("1", "80"))
    panel.get_by_label("Efficiency (%), row 2", exact=True).fill("90")
    dialog.get_by_role("button", name="Done", exact=True).click()
    limit.fill("0")
    limit.blur()
    save = page.get_by_role("button", name="Save installation", exact=True)
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    expect(limit).to_have_value("0")
    limit.fill("2.2")
    launch.click()
    dialog.get_by_role("tab", name=direction).click()
    expect(panel.get_by_label(f"{power_label}, row 2", exact=True)).to_have_value("2.2")
    expect(panel.get_by_label("Efficiency (%), row 2", exact=True)).to_have_value("90")
    dialog.get_by_role("button", name="Done", exact=True).click()
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]
    inverter_id = saved["batteries"][0]["inverter_id"]
    converter = next(item for item in saved["inverters"] if item["inverter_id"] == inverter_id)
    assert converter[stage_key] == [
        {"power_w": 1000, "efficiency": 0.8},
        {"power_w": 2200, "efficiency": 0.9},
    ]


def test_conversion_cutoff_ignores_an_unfinished_sample(app_page):
    """Keep an unfinished row visible while interpolating the cutoff from valid points."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 2, edit=True)
    editor = page.locator("#battery-rows > fieldset").first
    limit = editor.get_by_label("Maximum discharge power (kW)", exact=True)
    launch = editor.get_by_role("button", name="Edit conversion stages", exact=True)
    launch.click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    dialog.get_by_role("tab", name="DC → AC").click()
    panel = dialog.get_by_role("tabpanel", name="DC → AC")
    _add_stage(panel, ("AC output (kW)", "Efficiency (%)"), 1, ("1", "80"))
    _add_stage(panel, ("AC output (kW)", "Efficiency (%)"), 2, ("5", "90"))
    panel.get_by_role("button", name="Add power point", exact=True).click()
    dialog.get_by_role("button", name="Done", exact=True).click()
    limit.fill("5.5")
    launch.click()
    expect(panel.get_by_label("AC output (kW), row 3", exact=True)).to_have_value("")
    expect(panel.get_by_label("AC output (kW), row 4", exact=True)).to_have_value("5.5")
    panel.get_by_role("button", name="Remove row 3", exact=True).click()
    dialog.get_by_role("button", name="Done", exact=True).click()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]
    inverter_id = saved["batteries"][0]["inverter_id"]
    converter = next(item for item in saved["inverters"] if item["inverter_id"] == inverter_id)
    endpoint = converter["discharge_stages"][-1]
    assert endpoint["power_w"] == 5500
    assert endpoint["efficiency"] == pytest.approx(5.5 / ((5 / 0.9 + 6 / 0.96) / 2))
