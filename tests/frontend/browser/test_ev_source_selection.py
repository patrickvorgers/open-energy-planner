"""Choose actual HA integration sources without guessing vehicle or connection semantics."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.ev_settings_fixture import (
    add_ev_appliance,
    complete_ev_source_refresh,
    open_vehicle_section,
)
from tests.frontend.browser.helpers import TOKEN, discover
from tests.frontend.browser.sensor_picker import (
    choice_labels,
    choose_sensor_in_dialog,
    click_choice,
    expect_sensor,
    open_sensor_picker,
    pick_sensor,
    sensor_labels,
)


def test_vehicle_recognition_sources_are_scoped_and_saved_as_optional_fields(app_page):
    """Unique sources prefill a draft for this car and survive save without collecting location."""
    page, url = app_page
    body = discover(page, url)
    for entity_id, kind, unit in (
        ("sensor.synthetic_family_soc", "battery", "%"),
        ("binary_sensor.synthetic_family_plug", "plug", ""),
        ("binary_sensor.synthetic_family_charging", "battery_charging", ""),
        ("device_tracker.synthetic_family_location", "", ""),
    ):
        body["entities"].append(
            {
                "entity_id": entity_id,
                "device_id": "family-car",
                "device_name": "Family car",
                "name": kind or "Vehicle location",
                "unit": unit,
                "device_class": kind,
                "state_class": "",
                "integration_id": "family-account",
                "integration_name": "Family account",
            }
        )
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_family_soc",
        integration="Family account",
        device="Family car",
    )
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    open_vehicle_section(page, "recognition")
    expect_sensor(page, "Vehicle plugged in", "binary_sensor.synthetic_family_plug")
    expect_sensor(page, "Vehicle charging", "binary_sensor.synthetic_family_charging")
    expect_sensor(page, "Vehicle location", "device_tracker.synthetic_family_location")
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(
        path=f"results/ci/ev-recognition-settings-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["connected_entity"] == "binary_sensor.synthetic_family_plug"
    assert saved["charging_entity"] == "binary_sensor.synthetic_family_charging"
    assert saved["location_entity"] == "device_tracker.synthetic_family_location"


def test_reopening_picker_retains_current_soc_source_and_saves(app_page):
    """A selected sensor stays explicit when the chooser reopens and Cancel keeps it unchanged."""
    page, url = app_page
    body = discover(page, url)
    body["entities"].append(
        {
            "entity_id": "sensor.synthetic_family_soc",
            "device_id": "family-car",
            "device_name": "Family car",
            "name": "Battery level",
            "unit": "%",
            "device_class": "battery",
            "state_class": "measurement",
            "integration_id": "car-account",
            "integration_name": "Car account",
        }
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_family_soc",
        integration="Car account",
        device="Family car",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_family_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("75")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["name"] == "Family car"
    assert saved["soc_entity"] == "sensor.synthetic_family_soc"
    with complete_ev_source_refresh(app_page, body):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_family_soc")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    selected = dialog.locator('button[data-sensor="sensor.synthetic_family_soc"]')
    expect(selected).to_have_attribute("aria-pressed", "true")
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_be_hidden()
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_family_soc")


def _publish_vehicle_choice_catalogue(page, url):
    """Register distinct integration, device and manual SoC sources through app HTTP."""
    body = discover(page, url)
    for entity_id, device_id, device_name, entry_id, unit, kind in (
        ("sensor.synthetic_zeekr_soc", "zeekr", "Zeekr GT", "account", "%", "battery"),
        ("sensor.synthetic_other_car_soc", "other-car", "Other car", "account", "%", "battery"),
        ("sensor.synthetic_zeekr_humidity", "zeekr", "Zeekr GT", "account", "%", "humidity"),
        ("sensor.synthetic_multi_soc", "multi", "Multi-source car", "first", "%", "battery"),
        (
            "sensor.synthetic_multi_other_soc",
            "multi",
            "Multi-source car",
            "second",
            "%",
            "battery",
        ),
        ("sensor.synthetic_template_soc", "", "", "template", "%", ""),
        ("sensor.synthetic_no_soc", "no-soc", "Car without SoC", "no-soc", "km", "distance"),
    ):
        body["entities"].append(
            {
                "entity_id": entity_id,
                "device_id": device_id,
                "device_name": device_name,
                "name": "Synthetic battery" if kind != "humidity" else "Humidity",
                "unit": unit,
                "device_class": kind,
                "state_class": "measurement",
                "integration_id": entry_id,
                "integration_name": "Account entry" if entry_id == "account" else entry_id,
            }
        )
    headers = {"Authorization": "Bearer " + TOKEN}
    body["entities"].append(
        {
            "entity_id": "sensor.synthetic_manual_soc",
            "device_id": "manual",
            "device_name": "Car without an entry",
            "name": "Battery",
            "unit": "%",
            "device_class": "battery",
            "state_class": "measurement",
        }
    )
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    return headers


def test_integration_first_selects_unique_devices_and_keeps_template_sources(app_page):
    """The picker navigates integration, device and sensor and preserves explicit drafts on Cancel."""
    page, url = app_page
    headers = _publish_vehicle_choice_catalogue(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page):
        add_ev_appliance(page, "vehicle")
    soc = page.get_by_role("button", name="Vehicle state of charge", exact=True)
    expect(soc).to_have_attribute("data-value", "")
    expect(soc).to_be_enabled()
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_zeekr_soc",
        integration="Account entry",
        device="Zeekr GT",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("75")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/ev-integration-first-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["name"] == "Zeekr GT"
    assert saved["soc_entity"] == "sensor.synthetic_zeekr_soc"
    with complete_ev_source_refresh(app_page):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_other_car_soc",
        integration="Account entry",
        device="Other car",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_other_car_soc")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_multi_soc",
        integration="first",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_multi_soc")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_multi_other_soc",
        integration="second",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_multi_other_soc")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_template_soc",
        integration="template",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_template_soc")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    assert "no-soc" not in choice_labels(dialog, "integration")
    click_choice(dialog, "integration", "Other Home Assistant sources")
    click_choice(dialog, "device", "Car without an entry")
    choose_sensor_in_dialog(dialog, "sensor.synthetic_manual_soc")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_manual_soc")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0] == saved


def test_unowned_soc_source_does_not_adopt_unrelated_recognition_sources(app_page):
    """Missing device and integration identity never means two unrelated sources share a car."""
    page, url = app_page
    body = discover(page, url)
    for entity_id, unit, kind in (
        ("sensor.synthetic_unowned_soc", "%", "battery"),
        ("binary_sensor.synthetic_unrelated_plug", "", "plug"),
        ("binary_sensor.synthetic_unrelated_charging", "", "battery_charging"),
        ("device_tracker.synthetic_unrelated_location", "", ""),
    ):
        body["entities"].append(
            {
                "entity_id": entity_id,
                "name": "Unowned test source",
                "device_id": "",
                "unit": unit,
                "device_class": kind,
                "state_class": "",
            }
        )
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_unowned_soc",
        integration="Other Home Assistant sources",
        device="Sources without a Home Assistant device",
    )
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    open_vehicle_section(page, "recognition")
    for label in ("Vehicle plugged in", "Vehicle charging", "Vehicle location"):
        expect_sensor(page, label, "")
        _, dialog = open_sensor_picker(page, label)
        expect(
            dialog.get_by_text("No matching sensors. Adjust your search.", exact=True)
        ).to_be_visible()
        expect(dialog.locator("button[data-sensor]")).to_have_count(0)
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(dialog).to_be_hidden()
    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(
        path=f"results/ci/ev-unowned-sources-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    vehicle = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert vehicle["connected_entity"] is None
    assert vehicle["charging_entity"] is None
    assert vehicle["location_entity"] is None


def test_large_catalogue_tail_vehicle_is_selectable_and_saved(app_page):
    """A vehicle beyond 2,000 ordinary sources remains selectable on desktop and mobile."""
    import json

    page, url = app_page
    body = discover(page, url)
    body["entities"].extend(
        {
            "entity_id": f"sensor.synthetic_meter_{index:04}",
            "name": f"Independent synthetic meter {index}",
            "device_name": f"Synthetic meter {index}",
            "unit": "W",
            "device_class": "power",
            "state_class": "measurement",
            "device_id": "",
        }
        for index in range(2000)
    )
    body["entities"].append(
        {
            "entity_id": "sensor.zzz_family_vehicle_soc",
            "name": "Vehicle battery level",
            "device_name": "Family EV",
            "unit": "%",
            "device_class": "battery",
            "state_class": "measurement",
            "device_id": "synthetic-family-ev",
            "integration_id": "synthetic-car-entry",
            "integration_name": "Family EV",
        }
    )
    assert 196608 < len(json.dumps(body).encode()) < 1048576
    headers = {"Authorization": "Bearer " + TOKEN}
    response = page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body)
    assert response.ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.zzz_family_vehicle_soc",
        search="zzz_family_vehicle_soc",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.zzz_family_vehicle_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.evaluate("() => window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/large-catalogue-vehicle-{page.viewport_size['width']}.png", full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert saved["vehicles"][0]["name"] == "Family EV"
    assert saved["vehicles"][0]["soc_entity"] == "sensor.zzz_family_vehicle_soc"


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
@pytest.mark.parametrize(
    "app_page",
    [{"width": 1440, "height": 900}, {"width": 768, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_ev_integration_selection_filters_sources_and_saves_ha_vehicle_name(app_page, request):
    """Desktop/tablet/mobile filter real sources, align controls and preserve independent Energy ownership."""
    page, url = app_page
    site = request.node.callspec.params["app_site"] or "standalone"
    body = _publish_vehicle_and_charger_choices(app_page)
    page.goto(url + "/appliance-settings/ev")
    if site == "standalone":
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
    saved_vehicle = _save_selected_vehicle_source(app_page, body)
    _assert_vehicle_source_change_is_a_draft(app_page, saved_vehicle, body)
    _choose_energy_owned_charge_point(app_page, body)
    _capture_charge_point_source_alignment(page, site)
    _assert_charge_point_save_and_cancel(app_page)
    _change_charge_point_connection_source(app_page, body)


def _publish_vehicle_and_charger_choices(app_page):
    """Discover exact HA providers, misleading sources and the Energy-owned power link."""
    page, url = app_page
    body = discover(page, url)
    for entity_id, name, unit, kind, integration_id, integration_name in (
        ("sensor.car_charge", "Battery level", "%", "", "car", "Family car"),
        ("sensor.car_humidity", "Humidity", "%", "humidity", "car", "Family car"),
        ("binary_sensor.car_door", "Door", "", "door", "car", "Family car"),
        ("sensor.second_car", "Battery level", "%", "battery", "car2", "Second car"),
        ("sensor.charge_meter", "Charging energy", "kWh", "energy", "meter", "Energy meter"),
        ("sensor.charge_power", "Charging power", "W", "power", "charger", "Garage charger"),
        ("binary_sensor.charge_plug", "Cable plugged in", "", "plug", "charger", "Garage charger"),
        ("binary_sensor.charge_fault", "Fault", "", "problem", "charger", "Garage charger"),
        ("sensor.empty_power", "Power", "W", "power", "empty", "No connection sensor"),
        (
            "binary_sensor.helper_plug",
            "Cable connected helper",
            "",
            "plug",
            "helper",
            "Connection helper",
        ),
    ):
        body["entities"].append(
            {
                "entity_id": entity_id,
                "name": name,
                "unit": unit,
                "device_class": kind,
                "state_class": "total_increasing" if kind == "energy" else "",
                "device_id": integration_id,
                "integration_id": integration_id,
                "integration_name": integration_name,
            }
        )
    body["suggestions"]["consumers"] = [
        {
            "entity_id": "sensor.charge_meter",
            "power_entity": "sensor.charge_power",
            "upstream": None,
        }
    ]
    headers = {"Authorization": "Bearer " + TOKEN}
    response = page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body)
    assert response.ok, "Home Assistant catalogue request failed"
    return body


def _save_selected_vehicle_source(app_page, catalogue):
    """Keep the exact selected SoC source and use the owning integration's name."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    with complete_ev_source_refresh(app_page, catalogue):
        add_ev_appliance(page, "vehicle")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    integrations = choice_labels(dialog, "integration")
    assert "Family car" in integrations and "Second car" in integrations
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_be_hidden()
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.car_charge",
        integration="Family car",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.car_charge")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    expect(dialog.locator('button[data-sensor="sensor.car_charge"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect_sensor(page, "Vehicle state of charge", "sensor.car_charge")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.second_car",
        integration="Second car",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.second_car")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.car_charge",
        integration="Family car",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.car_charge")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    expect(page.locator("#ev-title")).to_have_text("Family car")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert saved["vehicles"][0]["name"] == "Family car"
    assert saved["vehicles"][0]["soc_entity"] == "sensor.car_charge"
    return saved["vehicles"]


def _assert_vehicle_source_change_is_a_draft(app_page, saved_vehicles, catalogue):
    """Cancel a provider switch and save valid settings without a selection filter."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    with complete_ev_source_refresh(app_page, catalogue):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect_sensor(page, "Vehicle state of charge", "sensor.car_charge")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.second_car",
        integration="Second car",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.second_car")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles
    with complete_ev_source_refresh(app_page, catalogue):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect_sensor(page, "Vehicle state of charge", "sensor.car_charge")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("61")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved_vehicle = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved_vehicle["soc_entity"] == "sensor.car_charge"
    assert saved_vehicle["capacity_kwh"] == 61


def _choose_energy_owned_charge_point(app_page, catalogue):
    """Select physical connection independently of the fixed Energy meter and AC power."""
    page, _ = app_page
    with complete_ev_source_refresh(app_page, catalogue):
        add_ev_appliance(page, "point")
    point = page.locator("#points > section:visible")
    expect(point.get_by_label("Home Assistant integration", exact=True)).to_have_count(0)
    expect(point.get_by_label("Home Assistant device", exact=True)).to_have_count(0)
    expect(point.locator('[data-field="energy-source"]')).to_have_text("sensor.charge_meter")
    expect(point.locator('[data-field="power-source"]')).to_have_text("sensor.charge_power")

    expect_sensor(page, "Vehicle connected", "")
    _, dialog = open_sensor_picker(page, "Vehicle connected", container=point)
    dialog.locator("#sensor-picker-search").fill("no matching name")
    expect(
        dialog.get_by_text("No matching sensors. Adjust your search.", exact=True)
    ).to_be_visible()
    dialog.locator("#sensor-picker-search").fill("plugged")
    assert sensor_labels(dialog) == [["Cable plugged in", "binary_sensor.charge_plug"]]
    choose_sensor_in_dialog(dialog, "binary_sensor.charge_plug")
    expect_sensor(page, "Vehicle connected", "binary_sensor.charge_plug")
    page.get_by_label("Control capability", exact=True).select_option("variable")
    page.get_by_label("Minimum active charging power (kW)", exact=True).fill("1.4")
    page.get_by_label("Maximum charging power (kW)", exact=True).fill("11")
    page.get_by_role("checkbox", name="Family car", exact=True).check()


def _capture_charge_point_source_alignment(page, site):
    """Check responsive field alignment and capture the resulting editor."""
    if page.viewport_size["width"] >= 768:
        for left, right in (("Minimum active charging power (kW)", "Maximum charging power (kW)"),):
            first = page.get_by_label(left, exact=True).bounding_box()
            second = page.get_by_label(right, exact=True).bounding_box()
            assert abs(first["y"] - second["y"]) < 1
            assert abs(first["height"] - second["height"]) < 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    page.evaluate("scrollTo(0, 0)")
    page.screenshot(
        path=str(directory / f"ev-source-selection-{page.viewport_size['width']}-{site}.png"),
        full_page=True,
    )


def _assert_charge_point_save_and_cancel(app_page):
    """Verify the committed source identities and restore the saved draft after editing."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert saved["points"][0]["connected_entity"] == "binary_sensor.charge_plug"
    assert saved["points"][0]["energy_entity"] == "sensor.charge_meter"
    with complete_ev_source_refresh(app_page):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    expect_sensor(page, "Vehicle connected", "binary_sensor.charge_plug")
    expect(page.locator('#points > section:visible [data-field="power-source"]')).to_have_text(
        "sensor.charge_power"
    )

    page.get_by_label("Maximum charging power (kW)", exact=True).fill("7.4")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["points"] == saved["points"]


def _change_charge_point_connection_source(app_page, body):
    """Keep the same Energy sources when replacing the physical connection helper."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    for entity in body["entities"]:
        if entity["entity_id"] == "binary_sensor.charge_plug":
            entity.update(integration_id="car", integration_name="Family car")
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    page.get_by_role("button", name="Check saved settings", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    expect_sensor(page, "Vehicle connected", "binary_sensor.charge_plug")
    _, dialog = open_sensor_picker(page, "Vehicle connected")
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect_sensor(page, "Vehicle connected", "binary_sensor.charge_plug")
    pick_sensor(
        page,
        "Vehicle connected",
        "binary_sensor.helper_plug",
        search="helper",
    )
    expect(page.locator('#points > section:visible [data-field="power-source"]')).to_have_text(
        "sensor.charge_power"
    )

    expect_sensor(page, "Vehicle connected", "binary_sensor.helper_plug")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved_point = page.request.get(url + "/v1/ev", headers=headers).json()["points"][0]
    assert saved_point["power_entity"] == "sensor.charge_power"
    assert saved_point["connected_entity"] == "binary_sensor.helper_plug"
    assert saved_point["energy_entity"] == "sensor.charge_meter"
    with complete_ev_source_refresh(app_page, body):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    expect_sensor(page, "Vehicle connected", "binary_sensor.helper_plug")
