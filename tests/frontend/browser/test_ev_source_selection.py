"""Choose actual HA integration sources without guessing vehicle or connection semantics."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.ev_settings_fixture import add_ev_appliance, open_vehicle_section
from tests.frontend.browser.helpers import TOKEN, discover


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
    add_ev_appliance(page, "vehicle")
    choose_integration(page, "family-account")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    open_vehicle_section(page, "recognition")
    expect(page.get_by_label("Vehicle plugged in", exact=True)).to_have_value(
        "binary_sensor.synthetic_family_plug"
    )
    expect(page.get_by_label("Vehicle charging", exact=True)).to_have_value(
        "binary_sensor.synthetic_family_charging"
    )
    expect(page.get_by_label("Vehicle location", exact=True)).to_have_value(
        "device_tracker.synthetic_family_location"
    )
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


def test_selecting_matching_device_retains_current_soc_source_and_saves(app_page):
    """A sensor selected after rendering remains selected when its own device is chosen."""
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
    add_ev_appliance(page, "vehicle")
    choose_integration(page, "car-account")
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    soc.select_option("sensor.synthetic_family_soc")
    page.get_by_role("combobox", name="Home Assistant device", exact=True).select_option(
        "family-car"
    )
    expect(soc).to_have_value("sensor.synthetic_family_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("75")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["name"] == "Family car"
    assert saved["soc_entity"] == "sensor.synthetic_family_soc"


def _publish_vehicle_choice_catalogue(page, url):
    """Register distinct integration, device and manual SoC sources through app HTTP."""
    body = discover(page, url)
    for entity_id, device_id, device_name, entry_id, unit, kind in (
        ("sensor.synthetic_zeekr_soc", "zeekr", "Zeekr GT", "account", "%", "battery"),
        ("sensor.synthetic_other_car_soc", "other-car", "Other car", "account", "%", "battery"),
        ("sensor.synthetic_zeekr_humidity", "zeekr", "Zeekr GT", "account", "%", "humidity"),
        ("sensor.synthetic_multi_soc", "multi", "Multi-source car", "first", "%", "battery"),
        ("sensor.synthetic_multi_other_soc", "multi", "Multi-source car", "second", "%", "battery"),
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
    """Integration filters expose eligible devices, auto-select unique SoC and retain explicit template sources."""
    page, url = app_page
    headers = _publish_vehicle_choice_catalogue(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    add_ev_appliance(page, "vehicle")
    device = page.get_by_role("combobox", name="Home Assistant device", exact=True)
    integration = page.get_by_role("combobox", name="Home Assistant integration", exact=True)
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    integration.select_option("account")
    expect(device).to_have_value("")
    device.select_option("zeekr")
    expect(integration).to_have_value("account")
    expect(soc).to_have_value("sensor.synthetic_zeekr_soc")
    expect(soc.locator("option")).to_have_count(2)
    soc.select_option("sensor.synthetic_zeekr_soc")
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
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect(device).to_have_value("zeekr")
    device.select_option("other-car")
    expect(integration).to_have_value("account")
    expect(soc).to_have_value("sensor.synthetic_other_car_soc")
    expect(soc.locator("option")).to_have_count(2)
    integration.select_option("first")
    expect(device).to_have_value("multi")
    expect(soc).to_have_value("sensor.synthetic_multi_soc")
    integration.select_option("second")
    expect(soc.locator("option")).to_have_count(2)
    soc.select_option("sensor.synthetic_multi_other_soc")
    expect(integration.locator('option[value="no-soc"]')).to_have_count(0)
    choose_integration(page, "template")
    soc.select_option("sensor.synthetic_template_soc")
    integration.select_option("other")
    device.select_option("manual")
    expect(soc).to_have_value("sensor.synthetic_manual_soc")
    soc.select_option("sensor.synthetic_manual_soc")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0] == saved


def choose_integration(page, integration):
    """Use the integration fallback without a physical-device filter."""
    page.get_by_role("combobox", name="Home Assistant device", exact=True).select_option("")
    page.get_by_role("combobox", name="Home Assistant integration", exact=True).select_option(
        integration
    )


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
    add_ev_appliance(page, "vehicle")
    choose_integration(page, "other")
    page.get_by_label("Vehicle state of charge", exact=True).select_option(
        "sensor.synthetic_unowned_soc"
    )
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    open_vehicle_section(page, "recognition")
    for label in ("Vehicle plugged in", "Vehicle charging", "Vehicle location"):
        control = page.get_by_label(label, exact=True)
        expect(control).to_have_value("")
        expect(control.locator("option")).to_have_count(1)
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
    add_ev_appliance(page, "vehicle")
    choose_integration(page, "synthetic-car-entry")
    page.get_by_label("Vehicle state of charge", exact=True).select_option(
        "sensor.zzz_family_vehicle_soc"
    )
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
    saved_vehicle = _save_selected_vehicle_source(app_page)
    _assert_vehicle_source_change_is_a_draft(app_page, saved_vehicle)
    _choose_energy_owned_charge_point(page)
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


def _save_selected_vehicle_source(app_page):
    """Keep the exact selected SoC source and use the owning integration's name."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    add_ev_appliance(page, "vehicle")
    choose_integration(page, "car")
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    expect(soc.locator("option")).to_have_count(2)
    expect(soc).to_have_value("sensor.car_charge")
    assert soc.evaluate("control => control.required && control.validity.valid")
    soc.select_option("sensor.car_charge")
    choose_integration(page, "")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.car_charge"
    )
    choose_integration(page, "car2")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.second_car"
    )
    choose_integration(page, "car")
    page.get_by_label("Vehicle state of charge", exact=True).select_option("sensor.car_charge")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    expect(page.locator("#ev-title")).to_have_text("Family car")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert saved["vehicles"][0]["name"] == "Family car"
    assert saved["vehicles"][0]["soc_entity"] == "sensor.car_charge"
    return saved["vehicles"]


def _assert_vehicle_source_change_is_a_draft(app_page, saved_vehicles):
    """Cancel a provider switch and save valid settings without a selection filter."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    choose_integration(page, "")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.car_charge"
    )
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles
    choose_integration(page, "car2")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.second_car"
    )
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    choose_integration(page, "")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("61")
    assert page.get_by_role("combobox", name="Home Assistant integration", exact=True).evaluate(
        "control => control.validity.valid"
    ), "Integration filter blocked saving a valid explicit SoC source"
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved_vehicle = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved_vehicle["soc_entity"] == "sensor.car_charge"
    assert saved_vehicle["capacity_kwh"] == 61


def _choose_energy_owned_charge_point(page):
    """Select physical connection independently of the fixed Energy meter and AC power."""
    add_ev_appliance(page, "point")
    point = page.locator("#points > section:visible")
    expect(point.get_by_label("Home Assistant integration", exact=True)).to_have_count(0)
    expect(point.get_by_label("Home Assistant device", exact=True)).to_have_count(0)
    expect(page.get_by_label("Charging consumption meter", exact=True)).to_be_disabled()
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_be_disabled()
    connected = page.get_by_label("Vehicle connected", exact=True)
    expect(connected).to_have_value("")
    expect(connected.locator("option")).to_have_count(5)
    page.get_by_label("Find connection sensor", exact=True).fill("no matching name")
    expect(page.get_by_text("No sensors match this search.", exact=True)).to_be_visible()
    page.get_by_label("Find connection sensor", exact=True).fill("plugged")
    expect(connected.locator("option")).to_have_count(2)
    connected.select_option("binary_sensor.charge_plug")
    page.get_by_label("Control capability", exact=True).select_option("variable")
    page.get_by_label("Minimum active charging power (kW)", exact=True).fill("1.4")
    page.get_by_label("Maximum charging power (kW)", exact=True).fill("11")
    page.get_by_role("checkbox", name="Family car", exact=True).check()


def _capture_charge_point_source_alignment(page, site):
    """Check responsive field alignment and capture the resulting editor."""
    if page.viewport_size["width"] >= 768:
        for left, right in (
            ("Charging consumption meter", "Measured AC charging power"),
            ("Find connection sensor", "Vehicle connected"),
            ("Minimum active charging power (kW)", "Maximum charging power (kW)"),
        ):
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
    page.get_by_role("button", name="Edit settings", exact=True).click()
    expect(page.get_by_label("Vehicle connected", exact=True)).to_have_value(
        "binary_sensor.charge_plug"
    )
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_have_value(
        "sensor.charge_power"
    )
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_be_disabled()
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
    page.get_by_role("button", name="Edit settings", exact=True).click()
    expect(page.get_by_label("Vehicle connected", exact=True)).to_have_value(
        "binary_sensor.charge_plug"
    )
    page.get_by_label("Find connection sensor", exact=True).fill("unrelated text")
    expect(page.get_by_label("Vehicle connected", exact=True)).to_have_value(
        "binary_sensor.charge_plug"
    )
    page.get_by_label("Find connection sensor", exact=True).fill("helper")
    page.get_by_label("Vehicle connected", exact=True).select_option("binary_sensor.helper_plug")
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_have_value(
        "sensor.charge_power"
    )
    expect(page.get_by_label("Measured AC charging power", exact=True)).to_be_disabled()
    expect(page.get_by_label("Vehicle connected", exact=True)).to_have_value(
        "binary_sensor.helper_plug"
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved_point = page.request.get(url + "/v1/ev", headers=headers).json()["points"][0]
    assert saved_point["power_entity"] == "sensor.charge_power"
    assert saved_point["connected_entity"] == "binary_sensor.helper_plug"
    assert saved_point["energy_entity"] == "sensor.charge_meter"
    page.get_by_role("button", name="Edit settings", exact=True).click()
    expect(page.get_by_label("Vehicle connected", exact=True)).to_have_value(
        "binary_sensor.helper_plug"
    )
