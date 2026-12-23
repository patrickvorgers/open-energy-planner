"""Integration-first vehicle selection with explicit ambiguity and independent saved identities."""

import pytest
from playwright.sync_api import expect

from tests.app.ev.support.devices import CAR, settings
from tests.frontend.browser.ev_request_fixture import configure_ev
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


def vehicle_source(
    entity_id, device_id, *, entry="account-a", name="Battery level", kind="battery"
):
    """Use synthetic account/device metadata with a public integration name independent of the account title."""
    return {
        "entity_id": entity_id,
        "device_id": device_id,
        "device_name": "Zeekr GT" if device_id == "synthetic-zeekr" else "Synthetic second car",
        "name": name,
        "unit": "%",
        "device_class": kind,
        "state_class": "measurement",
        "integration_id": entry,
        "integration_name": "Synthetic account A"
        if entry == "account-a"
        else "Synthetic account B",
        "integration_domain": "zeekr_ev",
        "integration_display_name": "Zeekr EV API Integration",
    }


def prepare_vehicle(page, url, *, extra=()):
    """Install only independently generated source metadata, then open a fresh unsaved vehicle."""
    body = discover(page, url)
    service = vehicle_source(
        "sensor.synthetic_api_health", "synthetic-api", name="API health", kind=""
    )
    service.update(device_name="Zeekr API", device_entry_type="service")
    body["entities"].extend(
        [
            vehicle_source("sensor.synthetic_zeekr_soc", "synthetic-zeekr"),
            vehicle_source(
                "sensor.synthetic_zeekr_humidity",
                "synthetic-zeekr",
                name="Humidity",
                kind="humidity",
            ),
            service,
            *extra,
        ]
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    response = page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body)
    assert response.ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ha/source-choices/ev")
        )
    ) as pending:
        add_ev_appliance(page, "vehicle")
    nonce = pending.value.json()["id"]
    accepted = page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "ev", "id": nonce, "page": body},
    )
    assert accepted.ok and accepted.json()["accepted"]
    expect(
        page.get_by_role("button", name="Refresh Home Assistant sources", exact=True)
    ).to_be_enabled()
    return headers


def test_integration_type_precedes_device_and_unique_soc_is_selected(app_page):
    """The picker shows the public integration name and binds its sole eligible device and SoC."""
    page, url = app_page
    headers = prepare_vehicle(page, url)
    expect(page.get_by_label("Home Assistant integration", exact=True)).to_have_count(0)
    expect(page.get_by_label("Home Assistant device", exact=True)).to_have_count(0)
    soc = expect_sensor(page, "Vehicle state of charge", "")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    assert choice_labels(dialog, "integration") == [
        "Other Home Assistant sources",
        "Zeekr EV API Integration",
    ]
    use = dialog.get_by_role("button", name="Use sensor", exact=True)
    expect(use).to_be_disabled()
    click_choice(dialog, "integration", "Zeekr EV API Integration")
    assert choice_labels(dialog, "device") == ["Zeekr GT"]
    assert sensor_labels(dialog) == [["Battery level", "sensor.synthetic_zeekr_soc"]]
    expect(use).to_be_enabled()
    choose_sensor_in_dialog(dialog, "sensor.synthetic_zeekr_soc")
    expect(soc).to_have_attribute("data-value", "sensor.synthetic_zeekr_soc")
    expect(page.locator("#ev-device-select option:checked")).to_have_text("Zeekr GT: Vehicle")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("75")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/ev-integration-hierarchy-{page.viewport_size['width']}.png",
        full_page=True,
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["name"] == "Zeekr GT"
    assert saved["soc_entity"] == "sensor.synthetic_zeekr_soc"


def test_new_vehicle_requires_integration_choice_even_if_only_one_type_exists(app_page):
    """A lone group of percentage sources does not silently turn a household battery into a new vehicle."""
    page, url = app_page
    body = discover(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    expect_sensor(page, "Vehicle state of charge", "")
    expect(page.get_by_role("button", name="Save settings", exact=True)).to_be_disabled()
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    assert choice_labels(dialog, "integration") == ["Other Home Assistant sources"]
    use = dialog.get_by_role("button", name="Use sensor", exact=True)
    expect(use).to_be_disabled()
    expect(dialog.locator('button[data-sensor][aria-pressed="true"]')).to_have_count(0)
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_be_hidden()
    expect_sensor(page, "Vehicle state of charge", "")


def test_multiple_accounts_and_sensors_require_explicit_choices(app_page):
    """Two accounts stay distinct. Account B's single car is automatic, but its two compatible SoC sensors are not guessed."""
    page, url = app_page
    extra = [
        vehicle_source("sensor.synthetic_second_soc", "second", entry="account-b"),
        vehicle_source(
            "sensor.synthetic_second_alternative",
            "second",
            entry="account-b",
            name="Battery level",
        ),
    ]
    headers = prepare_vehicle(page, url, extra=extra)
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    assert choice_labels(dialog, "integration") == [
        "Other Home Assistant sources",
        "Zeekr EV API Integration",
    ]
    click_choice(dialog, "integration", "Zeekr EV API Integration")
    assert choice_labels(dialog, "device") == [
        "Synthetic second car (Synthetic account B)",
        "Zeekr GT (Synthetic account A)",
    ]
    use = dialog.get_by_role("button", name="Use sensor", exact=True)
    expect(use).to_be_disabled()
    click_choice(dialog, "device", "Synthetic second car (Synthetic account B)")
    sensors = sensor_labels(dialog)
    assert sorted(entity for _name, entity in sensors) == [
        "sensor.synthetic_second_alternative",
        "sensor.synthetic_second_soc",
    ]
    expect(use).to_be_disabled()
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/ev-integration-accounts-{page.viewport_size['width']}.png", full_page=True
    )
    choose_sensor_in_dialog(dialog, "sensor.synthetic_second_alternative")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_second_alternative")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("72.5")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["soc_entity"] == "sensor.synthetic_second_alternative"
    with complete_ev_source_refresh(app_page):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_second_alternative")
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_zeekr_soc",
        integration="Zeekr EV API Integration",
        device="Zeekr GT (Synthetic account A)",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")
    expect(page.get_by_label("Usable battery capacity (kWh)", exact=True)).to_have_value("72.5")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0] == saved


def test_two_devices_under_one_account_require_a_device_choice(app_page):
    """One account with two cars does not select either device or sensor, even when each car has one SoC source."""
    page, url = app_page
    prepare_vehicle(page, url, extra=[vehicle_source("sensor.synthetic_second_soc", "second")])
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    click_choice(dialog, "integration", "Zeekr EV API Integration")
    assert choice_labels(dialog, "device") == ["Synthetic second car", "Zeekr GT"]
    use = dialog.get_by_role("button", name="Use sensor", exact=True)
    expect(use).to_be_disabled()
    expect(dialog.locator('button[data-sensor][aria-pressed="true"]')).to_have_count(0)
    click_choice(dialog, "device", "Synthetic second car")
    expect(use).to_be_enabled()
    choose_sensor_in_dialog(dialog, "sensor.synthetic_second_soc")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_second_soc")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    click_choice(dialog, "device", "Zeekr GT")
    choose_sensor_in_dialog(dialog, "sensor.synthetic_zeekr_soc")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")


def test_selected_manual_sensor_survives_matching_device_and_refresh(app_page):
    """An explicit second sensor remains selected after refresh, with numeric drafts intact."""
    page, url = app_page
    headers = prepare_vehicle(
        page,
        url,
        extra=[
            vehicle_source(
                "sensor.synthetic_alternative_soc",
                "synthetic-zeekr",
                name="Alternative battery level",
            )
        ],
    )
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    click_choice(dialog, "integration", "Zeekr EV API Integration")
    assert choice_labels(dialog, "device") == ["Zeekr GT"]
    assert sorted(entity for _name, entity in sensor_labels(dialog)) == [
        "sensor.synthetic_alternative_soc",
        "sensor.synthetic_zeekr_soc",
    ]
    expect(dialog.get_by_role("button", name="Use sensor", exact=True)).to_be_disabled()
    choose_sensor_in_dialog(dialog, "sensor.synthetic_alternative_soc")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_alternative_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("78.5")
    candidates = page.request.get(url + "/v1/setup", headers=headers).json()["catalogue"]["data"]
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ha/source-choices/ev")
        )
    ) as pending:
        page.get_by_role("button", name="Refresh Home Assistant sources", exact=True).click()
    accepted = page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "ev", "id": pending.value.json()["id"], "page": candidates},
    )
    assert accepted.ok and accepted.json()["accepted"]
    expect(page.locator("#status")).to_contain_text("sources refreshed")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_alternative_soc")
    expect(page.get_by_label("Usable battery capacity (kWh)", exact=True)).to_have_value("78.5")


def _replacement_source(removed_level):
    """Provide one alternate source with only the intended hierarchy level different."""
    replacement = vehicle_source("sensor.synthetic_second_soc", "second", entry="account-b")
    if removed_level == "device":
        replacement.update(integration_id="account-a", integration_name="Synthetic account A")
    elif removed_level == "type":
        replacement.update(
            integration_domain="replacement_ev", integration_display_name="Replacement EV"
        )
    return replacement


def _choose_replacement_parent(page, removed_level):
    """Require the vanished selection to stay selected until an explicit replacement."""
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")
    expect(page.get_by_role("button", name="Vehicle state of charge", exact=True)).to_contain_text(
        "Current selection outside this list"
    )
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    assert "Current selection outside this list" in choice_labels(dialog, "integration")
    expect(dialog.locator('button[data-sensor="sensor.synthetic_zeekr_soc"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    integration = "Replacement EV" if removed_level == "type" else "Zeekr EV API Integration"
    click_choice(dialog, "integration", integration)
    assert choice_labels(dialog, "device") == ["Synthetic second car"]
    choose_sensor_in_dialog(dialog, "sensor.synthetic_second_soc")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_second_soc")


@pytest.mark.parametrize("removed_level", ["instance", "device", "type"])
def test_missing_parent_remains_visible_without_rebinding_after_refresh(app_page, removed_level):
    """A disappearing account, device or integration stays explicit until the user chooses a replacement."""
    page, url = app_page
    replacement = _replacement_source(removed_level)
    headers = prepare_vehicle(page, url, extra=[replacement])
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_zeekr_soc",
        integration="Zeekr EV API Integration",
        device="Zeekr GT (Synthetic account A)" if removed_level == "instance" else "Zeekr GT",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("78.5")
    catalogue = page.request.get(url + "/v1/setup", headers=headers).json()["catalogue"]["data"]
    catalogue["entities"] = [
        entity for entity in catalogue["entities"] if entity.get("device_id") != "synthetic-zeekr"
    ]
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=catalogue).ok
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ha/source-choices/ev")
        )
    ) as pending:
        page.get_by_role("button", name="Refresh Home Assistant sources", exact=True).click()
    accepted = page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "ev", "id": pending.value.json()["id"], "page": catalogue},
    )
    assert accepted.ok and accepted.json()["accepted"]
    expect(page.locator("#status")).to_contain_text("sources refreshed")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")
    expect(page.get_by_label("Usable battery capacity (kWh)", exact=True)).to_have_value("78.5")
    _choose_replacement_parent(page, removed_level)
    expect(page.get_by_label("Usable battery capacity (kWh)", exact=True)).to_have_value("78.5")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == []


def test_equal_device_names_keep_distinct_explicit_identities(app_page):
    """Duplicate car labels keep group-local numbers and explicit identities when an unrelated car disappears."""
    page, url = app_page
    second = vehicle_source("sensor.synthetic_second_soc", "second")
    second["device_name"] = "Zeekr GT"
    unrelated = vehicle_source("sensor.synthetic_alpha_soc", "alpha")
    unrelated["device_name"] = "Alpha"
    prepare_vehicle(page, url, extra=[second, unrelated])
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    click_choice(dialog, "integration", "Zeekr EV API Integration")
    assert choice_labels(dialog, "device") == ["Alpha", "Zeekr GT: 1", "Zeekr GT: 2"]
    click_choice(dialog, "device", "Zeekr GT: 2")
    choose_sensor_in_dialog(dialog, "sensor.synthetic_second_soc")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_second_soc")
    headers = {"Authorization": "Bearer " + TOKEN}
    catalogue = page.request.get(url + "/v1/setup", headers=headers).json()["catalogue"]["data"]
    catalogue["entities"] = [
        entity for entity in catalogue["entities"] if entity.get("device_id") != "alpha"
    ]
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=catalogue).ok
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ha/source-choices/ev")
        )
    ) as pending:
        page.get_by_role("button", name="Refresh Home Assistant sources", exact=True).click()
    accepted = page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "ev", "id": pending.value.json()["id"], "page": catalogue},
    )
    assert accepted.ok and accepted.json()["accepted"]
    expect(page.locator("#status")).to_contain_text("sources refreshed")
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_second_soc")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_visible()
    assert choice_labels(dialog, "device") == ["Zeekr GT: 1", "Zeekr GT: 2"]
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_zeekr_soc",
        integration="Zeekr EV API Integration",
        device="Zeekr GT: 1",
    )
    expect_sensor(page, "Vehicle state of charge", "sensor.synthetic_zeekr_soc")


def test_helper_without_device_retains_its_own_integration_and_sensor(app_page):
    """An unregistered-device helper remains usable under Template without being confused with a physical vehicle."""
    page, url = app_page
    helper = vehicle_source("sensor.synthetic_helper_soc", "")
    helper.update(
        device_name="",
        integration_id="helper-entry",
        integration_name="Synthetic helper",
        integration_domain="template",
        integration_display_name="Template",
    )
    headers = prepare_vehicle(page, url, extra=[helper])
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.synthetic_helper_soc",
        integration="Template",
        device="Sources without a Home Assistant device",
    )
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("50")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("7.4")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["soc_entity"] == "sensor.synthetic_helper_soc"


def test_vehicle_charging_efficiency_can_be_customized_and_saved(app_page):
    """Select each phase preset, resize the stage list, and verify independent persistence."""
    page, url = app_page
    headers, current = configure_ev(page, url)
    config = settings()
    config["points"][0]["phase"] = "3"
    config["vehicles"][0]["maximum_w"] = 3680
    response = page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={"expected_version": current["configuration_version"], "configuration": config},
    )
    assert response.ok, response.text()
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.locator("#ev-device-select").select_option(CAR)
    with complete_ev_source_refresh(app_page):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    vehicle = page.locator("#vehicles > section:visible")
    open_vehicle_section(page, "profile")
    phases = vehicle.get_by_label("AC charging phases", exact=True)
    phases.select_option("3")
    expect(vehicle.get_by_label("Stage 3 efficiency (%)", exact=True)).to_have_value("90.0")
    phases.select_option("1")
    expect(vehicle.get_by_label("Stage 2 AC power (kW)", exact=True)).to_have_value("3.68")
    vehicle.get_by_role("button", name="Remove stage 2", exact=True).click()
    expect(vehicle.get_by_role("button", name="Remove stage 1", exact=True)).to_be_disabled()
    vehicle.get_by_role("button", name="Add stage", exact=True).click()
    second_power = vehicle.get_by_label("Stage 2 AC power (kW)", exact=True)
    expect(second_power).to_be_focused()
    second_power.fill("2")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ev/configuration")
        )
    ) as invalid:
        page.get_by_role("button", name="Save settings", exact=True).click()
    message = "Each stage must increase both AC and battery power"
    assert invalid.value.status == 400
    assert invalid.value.text() == message
    expect(page.locator("#dirty")).to_contain_text(message)
    expect(second_power).to_have_value("2")
    second_power.fill("3.68")
    vehicle.get_by_label("Stage 2 efficiency (%)", exact=True).fill("84.5")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/ev-charging-efficiency-{page.viewport_size['width']}.png",
        full_page=True,
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["charging_phases"] == 1
    assert saved["efficiency_stages"] == [
        {"power_w": 2300, "efficiency_percent": 82},
        {"power_w": 3680, "efficiency_percent": 84.5},
    ]
    expect(page.locator("#ev-summary")).to_contain_text("Single-phase")
    with complete_ev_source_refresh(app_page):
        page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "profile")
    expect(vehicle.get_by_label("Stage 2 efficiency (%)", exact=True)).to_have_value("84.5")
    vehicle.get_by_role("button", name="Restore defaults", exact=True).click()
    expect(vehicle.get_by_label("Stage 2 efficiency (%)", exact=True)).to_have_value("85.0")


def test_vehicle_basics_gate_and_collapsed_saved_overview(app_page):
    """Guide a new car through required basics and show its saved groups in the requested order."""
    page, url = app_page
    headers = prepare_vehicle(page, url)
    vehicle = page.locator("#vehicles > section:visible")
    groups = vehicle.locator(":scope > details")
    expect(groups.locator(":scope > summary strong")).to_have_text(
        [
            "Vehicle basics",
            "Automatic vehicle recognition",
            "Charging profile",
            "Charging preferences",
        ]
    )
    expect(groups.first).to_have_attribute("open", "")
    expect(groups.nth(1)).to_be_hidden()
    save = page.get_by_role("button", name="Save settings", exact=True)
    expect(save).to_be_disabled()
    expect(page.get_by_role("heading", name="Home Assistant remains in control")).to_have_count(0)
    width = page.viewport_size["width"]
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=f"results/ci/ev-overview-new-{width}.png", full_page=True)
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.soc0",
        integration="Other Home Assistant sources",
        device="Sources without a Home Assistant device",
    )
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    power = page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True)
    power.fill("0")
    expect(groups.nth(1)).to_be_hidden()
    expect(save).to_be_disabled()
    power.fill("3.68")
    expect(save).to_be_enabled()
    expect(groups.nth(1)).to_be_visible()
    save.click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert (
        saved["capacity_kwh"],
        saved["maximum_w"],
        saved["target_soc"],
        saved["departure_time"],
    ) == (60, 3680, 80, "07:00")
    overview = page.locator("#ev-summary")
    expect(overview.locator("details.ev-group")).to_have_count(4)
    expect(overview.locator("details.ev-group[open]")).to_have_count(0)
    expect(overview.locator("summary").first).to_contain_text("60 kWh")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=f"results/ci/ev-overview-saved-{width}.png", full_page=True)
    _assert_new_vehicle_refresh_preserves_basics_gate(app_page)
    _assert_hidden_vehicle_sections_open_for_invalid_inputs(page)


def _assert_new_vehicle_refresh_preserves_basics_gate(app_page):
    """The refreshed catalogue must not turn a second incomplete car into a savable draft."""
    page, url = app_page
    headers = {"Authorization": f"Bearer {TOKEN}"}
    vehicle = page.locator("#vehicles > section:visible")
    groups = vehicle.locator(":scope > details")
    save = page.get_by_role("button", name="Save settings", exact=True)
    overview = page.locator("#ev-summary")
    catalogue = page.request.get(url + "/v1/setup", headers=headers).json()["catalogue"]["data"]
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ha/source-choices/ev")
        )
    ) as pending:
        add_ev_appliance(page, "vehicle")
    accepted = page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "ev", "id": pending.value.json()["id"], "page": catalogue},
    )
    assert accepted.ok and accepted.json()["accepted"]
    expect(groups.first).to_have_attribute("open", "")
    expect(groups.nth(1)).to_be_hidden()
    expect(save).to_be_disabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(overview.locator("summary").first).to_contain_text("60 kWh")


def _assert_hidden_vehicle_sections_open_for_invalid_inputs(page):
    """Keyboard selection and native validation open the exact hidden group and field."""
    overview = page.locator("#ev-summary")
    vehicle = page.locator("#vehicles > section:visible")
    groups = vehicle.locator(":scope > details")
    save = page.get_by_role("button", name="Save settings", exact=True)
    for section in ("recognition", "profile"):
        summary = overview.locator(f'details[data-ev-section="{section}"] > summary')
        summary.focus()
        summary.press("Enter")
        expect(overview.locator("details.ev-group[open]")).to_have_attribute(
            "data-ev-section", section
        )
    page.get_by_role("button", name="Edit settings", exact=True).click()
    expect(vehicle.locator("details.ev-group[open]")).to_have_count(0)
    open_vehicle_section(page, "preferences")
    departure = page.get_by_label("Default departure time", exact=True)
    departure.fill("")
    open_vehicle_section(page, "basics")
    capacity = page.get_by_label("Usable battery capacity (kWh)", exact=True)
    capacity.fill("")
    save.click()
    expect(capacity).to_be_focused()
    expect(groups.first).to_have_attribute("open", "")
    capacity.fill("60")
    save.click()
    expect(departure).to_be_focused()
    expect(groups.nth(3)).to_have_attribute("open", "")
    expect(page.locator("#dirty")).to_contain_text("Complete the highlighted fields")
