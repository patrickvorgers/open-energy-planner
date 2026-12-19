"""Select charge points from authoritative Energy meters without device or integration prerequisites."""

from copy import deepcopy
from pathlib import Path

from playwright.sync_api import expect

from tests.app.ev.support.devices import catalogue, settings
from tests.frontend.browser.ev_settings_fixture import add_ev_appliance
from tests.frontend.browser.helpers import TOKEN, discover
from tests.frontend.browser.sensor_picker import (
    expect_sensor,
    open_sensor_picker,
    pick_sensor,
)


def prepare_charge_point(page, url):
    """Register synthetic Energy membership and saved cars, leaving the point to the real editor."""
    body = discover(page, url)
    sources = catalogue()
    for source in sources["entities"]:
        source.update(device_id="", state_class="")
    sources["entities"][2]["energy_name"] = "Garage charging"
    sources["suggestions"]["consumers"][0]["power_entity"] = "sensor.charger_power"
    body["entities"].extend(sources["entities"])
    body["suggestions"]["consumers"] = sources["suggestions"]["consumers"]
    body["entities"].extend(
        [
            {
                "entity_id": entity,
                "name": name,
                "device_id": "" if entity == "sensor.second_meter" else "unrelated-device",
                "unit": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
            }
            for entity, name in (
                ("sensor.second_meter", "Second charging meter"),
                ("sensor.not_in_energy", "Unregistered meter"),
            )
        ]
    )
    body["suggestions"]["consumers"].append({"entity_id": "sensor.second_meter", "upstream": None})
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    current = page.request.get(url + "/v1/ev", headers=headers).json()
    configuration = settings()
    configuration["points"] = []
    assert page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={"configuration": configuration, "expected_version": current["configuration_version"]},
    ).ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    return body, headers


def publish_choices(page, url, headers, body, action, scope="ev"):
    """Complete one actual chooser request without replacing authoritative Energy preferences."""
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/ha/source-choices/" + scope)
        )
    ) as pending:
        action()
    nonce = pending.value.json()["id"]
    assert page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": scope, "id": nonce, "page": body},
    ).json()["accepted"]
    expect(page.locator("#status")).to_contain_text("sources refreshed")


def test_charge_point_energy_picker_locks_meter_and_power_and_preserves_cancel(app_page):
    """Energy owns the locked sensor pair while connection and charging drafts retain Save and Cancel."""
    page, url = app_page
    body, headers = prepare_charge_point(page, url)
    publish_choices(
        page, url, headers, body, lambda: add_ev_appliance(page, "point", "sensor.charger_energy")
    )
    card = page.locator("#points > section:visible")
    assert card.locator("select").first.get_attribute("data-field") == "energy_entity"
    expect(card.get_by_label("Home Assistant device", exact=True)).to_have_count(0)
    expect(card.get_by_label("Home Assistant integration", exact=True)).to_have_count(0)
    meter = page.get_by_label("Charging consumption meter", exact=True)
    assert meter.locator("option").evaluate_all(
        "options => options.map(option => option.value)"
    ) == [
        "",
        "sensor.charger_energy",
    ]
    expect(meter).to_have_value("sensor.charger_energy")
    expect(meter).to_be_disabled()
    expect(page.locator("#ev-title")).to_have_text("Garage charging")
    power = page.get_by_label("Measured AC charging power", exact=True)
    expect(power).to_have_value("sensor.charger_power")
    expect(power).to_be_disabled()
    expect_sensor(page, "Vehicle connected", "")
    pick_sensor(
        page,
        "Vehicle connected",
        "binary_sensor.charger_connected",
        search="charger_connected",
    )
    page.get_by_label("Control capability", exact=True).select_option("variable")
    page.get_by_label("Minimum active charging power (kW)", exact=True).fill("1.4")
    page.get_by_label("Maximum charging power (kW)", exact=True).fill("11")
    page.get_by_role("checkbox", name="Car A", exact=True).check()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.evaluate("scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/charge-point-energy-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["points"]
    assert len(saved) == 1
    assert saved[0]["energy_entity"] == "sensor.charger_energy"
    assert saved[0]["power_entity"] == "sensor.charger_power"
    assert saved[0]["connected_entity"] == "binary_sensor.charger_connected"
    publish_choices(
        page,
        url,
        headers,
        body,
        lambda: page.get_by_role("button", name="Edit settings", exact=True).click(),
    )
    expect(meter).to_be_disabled()
    expect(power).to_be_disabled()
    page.get_by_label("Maximum charging power (kW)", exact=True).fill("7.4")
    expect(power).to_have_value("sensor.charger_power")
    expect_sensor(page, "Vehicle connected", "binary_sensor.charger_connected")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["points"] == saved


def test_charge_point_refresh_updates_energy_membership_without_replacing_draft(app_page):
    """Refreshed active Energy meters replace the list while a removed choice and numeric edits remain explicit."""
    page, url = app_page
    body, headers = prepare_charge_point(page, url)
    publish_choices(
        page, url, headers, body, lambda: add_ev_appliance(page, "point", "sensor.charger_energy")
    )
    meter = page.get_by_label("Charging consumption meter", exact=True)
    expect(meter).to_be_disabled()
    maximum = page.get_by_label("Maximum charging power (kW)", exact=True)
    maximum.fill("7.4")
    active = deepcopy(body)
    active["suggestions"]["consumers"] = [{"entity_id": "sensor.second_meter", "upstream": None}]
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=active).ok
    candidates = deepcopy(body)
    candidates["suggestions"]["consumers"].append(
        {"entity_id": "sensor.not_in_energy", "upstream": None}
    )
    publish_choices(
        page,
        url,
        headers,
        candidates,
        lambda: page.get_by_role(
            "button", name="Refresh Home Assistant sources", exact=True
        ).click(),
    )
    expect(meter).to_have_value("sensor.charger_energy")
    expect(meter.locator('option[value="sensor.charger_energy"]')).to_contain_text("unavailable")
    expect(meter.locator('option[value="sensor.not_in_energy"]')).to_have_count(0)
    expect(maximum).to_have_value("7.4")
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_be_disabled()
    pick_sensor(
        page,
        "Vehicle connected",
        "binary_sensor.charger_connected",
        search="charger_connected",
    )
    page.get_by_label("Control capability", exact=True).select_option("variable")
    page.get_by_label("Minimum active charging power (kW)", exact=True).fill("1.4")
    page.get_by_role("checkbox", name="Car A", exact=True).check()
    with page.expect_response(url + "/v1/ev/configuration") as rejected:
        page.get_by_role("button", name="Save settings", exact=True).click()
    assert rejected.value.status == 400
    expect(page.locator("#status")).to_contain_text("Settings were rejected")
    expect(meter).to_have_value("sensor.charger_energy")
    expect(meter).to_be_disabled()
    expect(maximum).to_have_value("7.4")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["points"] == []


def test_charge_point_without_energy_devices_explains_where_to_add_meter(app_page):
    """An empty Energy list gives actionable advice instead of substituting an arbitrary HA sensor."""
    page, url = app_page
    body, headers = prepare_charge_point(page, url)
    body["suggestions"]["consumers"] = []
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    page.get_by_role("button", name="Add vehicle or charge point", exact=True).click()
    kind = page.get_by_role("dialog", name="Add vehicle or charge point", exact=True)
    kind.get_by_role("radio", name="Charge point", exact=False).check()
    kind.get_by_role("button", name="Continue", exact=True).click()
    chooser = page.get_by_role("dialog", name="Add charge point", exact=True)
    expect(chooser.get_by_text("No matching devices", exact=False)).to_be_visible()
    expect(chooser.get_by_text("Add its energy meter", exact=False)).to_be_visible()
    expect(chooser.locator("button.source-choice")).to_have_count(0)
    chooser.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["points"] == []


def test_missing_energy_power_link_is_locked_until_corrected_in_energy(app_page):
    """An absent Energy link gives recovery advice and a refreshed configured link fills the locked field."""
    page, url = app_page
    body, headers = prepare_charge_point(page, url)
    publish_choices(
        page,
        url,
        headers,
        body,
        lambda: add_ev_appliance(page, "point", "sensor.second_meter"),
    )
    power = page.get_by_label("Measured AC charging power", exact=True)
    expect(power).to_have_value("")
    expect(power).to_be_disabled()
    expect(power.locator('option[value="sensor.grid"]')).to_have_count(0)
    expect(page.get_by_text("Configure device power consumption", exact=False)).to_be_visible()
    maximum = page.get_by_label("Maximum charging power (kW)", exact=True)
    maximum.fill("11")
    body["suggestions"]["consumers"][1]["power_entity"] = "sensor.charger_power"
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    publish_choices(
        page,
        url,
        headers,
        body,
        lambda: page.get_by_role(
            "button", name="Refresh Home Assistant sources", exact=True
        ).click(),
    )
    expect(power).to_have_value("sensor.charger_power")
    expect(power).to_be_disabled()
    expect(maximum).to_have_value("11")
    expect(page.get_by_label("Charging consumption meter", exact=True)).to_have_value(
        "sensor.second_meter"
    )
    page.get_by_role("button", name="Cancel", exact=True).click()
    assert page.request.get(url + "/v1/ev", headers=headers).json()["points"] == []


def test_discovered_plug_helper_survives_reload_and_fixed_point_needs_no_variable_minimum(app_page):
    """A no-device helper absent from active Energy metadata remains selectable after a page reload."""
    page, url = app_page
    body, headers = prepare_charge_point(page, url)
    active = deepcopy(body)
    active["entities"] = [
        source
        for source in active["entities"]
        if not source["entity_id"].startswith("binary_sensor.")
    ]
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=active).ok
    publish_choices(
        page, url, headers, body, lambda: add_ev_appliance(page, "point", "sensor.charger_energy")
    )
    pick_sensor(
        page,
        "Vehicle connected",
        "binary_sensor.charger_connected",
        search="binary_sensor.charger_connected",
    )
    page.get_by_label("Control capability", exact=True).select_option("variable")
    expect(page.get_by_label("Minimum active charging power (kW)", exact=True)).to_have_value("")
    page.get_by_label("Minimum active charging power (kW)", exact=True).fill("11")
    page.get_by_label("Control capability", exact=True).select_option("on_off")
    expect(page.get_by_label("Minimum active charging power (kW)", exact=True)).to_be_hidden()
    page.get_by_label("Maximum charging power (kW)", exact=True).fill("11")
    page.get_by_role("checkbox", name="Car A", exact=True).check()
    page.get_by_role("checkbox", name="Car B", exact=True).check()
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    page.reload()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert saved["points"][0]["minimum_w"] == 0
    assert saved["points"][0]["control"] == "on_off"
    assert saved["points"][0]["maximum_w"] == 11000
    assert "binary_sensor.charger_connected" in {
        source["entity_id"] for source in saved["catalogue"]["entities"]
    }
    page.get_by_role("combobox", name="Appliance", exact=True).select_option(
        saved["points"][0]["id"]
    )
    publish_choices(
        page,
        url,
        headers,
        body,
        lambda: page.get_by_role("button", name="Edit settings", exact=True).click(),
    )
    expect_sensor(page, "Vehicle connected", "binary_sensor.charger_connected")
    _, dialog = open_sensor_picker(page, "Vehicle connected")
    dialog.locator("#sensor-picker-search").fill("charger_connected")
    expect(
        dialog.locator('button[data-sensor="binary_sensor.charger_connected"]')
    ).to_have_attribute("aria-pressed", "true")
    dialog.locator("#sensor-picker-cancel").click()
    expect(page.get_by_role("button", name="Vehicle connected", exact=True)).not_to_contain_text(
        "outside this list"
    )
    expect(page.get_by_label("Charging consumption meter", exact=True)).to_be_disabled()
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_be_disabled()
    page.screenshot(
        path=f"results/ci/charge-point-fixed-{page.viewport_size['width']}.png", full_page=True
    )
