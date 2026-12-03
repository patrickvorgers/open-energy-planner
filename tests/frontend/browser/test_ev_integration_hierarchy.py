"""Integration-first vehicle selection with explicit ambiguity and independent saved identities."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.ev_settings_fixture import add_ev_appliance, open_vehicle_section
from tests.frontend.browser.helpers import TOKEN, discover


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
    """Choose the public integration name, then automatically bind its sole eligible physical car and SoC."""
    page, url = app_page
    headers = prepare_vehicle(page, url)
    integration = page.get_by_role("combobox", name="Home Assistant integration", exact=True)
    expect(integration.locator("option")).to_contain_text(
        ["Select a source", "Other Home Assistant sources", "Zeekr EV API Integration"]
    )
    integration.select_option("zeekr_ev")
    device = page.get_by_role("combobox", name="Home Assistant device", exact=True)
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    expect(device).to_have_value("synthetic-zeekr")
    expect(device.locator("option")).to_have_text(["Select a source", "Zeekr GT"])
    expect(soc).to_have_value("sensor.synthetic_zeekr_soc")
    expect(soc.locator("option:checked")).to_have_text("Battery level")
    expect(page.locator("#ev-device-select option:checked")).to_have_text("Zeekr GT: Vehicle")
    expect(
        page.get_by_role("combobox", name="Home Assistant integration instance", exact=True)
    ).to_have_count(0)
    order = page.locator("#vehicles select").evaluate_all(
        "controls=>controls.map(control=>control.getAttribute('aria-label'))"
    )
    assert order[:3] == [
        "Home Assistant integration",
        "Home Assistant device",
        "Vehicle state of charge",
    ]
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
    discover(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    add_ev_appliance(page, "vehicle")
    integration = page.get_by_label("Home Assistant integration", exact=True)
    expect(integration.locator("option")).to_have_count(2)
    expect(integration).to_have_value("")
    expect(page.get_by_label("Home Assistant device", exact=True)).to_have_value("")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value("")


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
    page.get_by_role("combobox", name="Home Assistant integration", exact=True).select_option(
        "zeekr_ev"
    )
    instance = page.get_by_role("combobox", name="Home Assistant integration instance", exact=True)
    expect(instance).to_have_value("")
    expect(page.get_by_label("Home Assistant device", exact=True)).to_have_value("")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value("")
    instance.select_option("account-b")
    expect(page.get_by_label("Home Assistant device", exact=True)).to_have_value("second")
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    expect(soc).to_have_value("")
    expect(soc.locator("option")).to_have_count(3)
    expect(soc.locator("option")).to_have_text(
        [
            "Select a source",
            "Battery level (sensor.synthetic_second_soc)",
            "Battery level (sensor.synthetic_second_alternative)",
        ]
    )
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/ev-integration-accounts-{page.viewport_size['width']}.png", full_page=True
    )
    soc.select_option("sensor.synthetic_second_alternative")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("72.5")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    saved = page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]
    assert saved["soc_entity"] == "sensor.synthetic_second_alternative"
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    expect(soc).to_have_value("sensor.synthetic_second_alternative")
    page.get_by_role(
        "combobox", name="Home Assistant integration instance", exact=True
    ).select_option("account-a")
    expect(soc).to_have_value("sensor.synthetic_zeekr_soc")
    expect(page.get_by_label("Usable battery capacity (kWh)", exact=True)).to_have_value("72.5")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0] == saved


def test_two_devices_under_one_account_require_a_device_choice(app_page):
    """One account with two cars does not select either device or sensor, even when each car has one SoC source."""
    page, url = app_page
    prepare_vehicle(page, url, extra=[vehicle_source("sensor.synthetic_second_soc", "second")])
    page.get_by_label("Home Assistant integration", exact=True).select_option("zeekr_ev")
    device = page.get_by_label("Home Assistant device", exact=True)
    expect(device).to_have_value("")
    expect(device.locator("option")).to_have_text(
        ["Select a source", "Synthetic second car", "Zeekr GT"]
    )
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    expect(soc).to_have_value("")
    expect(soc.locator("option")).to_have_count(1)
    device.select_option("second")
    expect(soc).to_have_value("sensor.synthetic_second_soc")
    device.select_option("synthetic-zeekr")
    expect(soc).to_have_value("sensor.synthetic_zeekr_soc")


def test_selected_manual_sensor_survives_matching_device_and_refresh(app_page):
    """An explicit second sensor remains selected after matching-device selection and metadata refresh, with numeric drafts intact."""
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
    page.get_by_label("Home Assistant integration", exact=True).select_option("zeekr_ev")
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    expect(soc).to_have_value("")
    soc.select_option("sensor.synthetic_alternative_soc")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("78.5")
    page.get_by_label("Home Assistant device", exact=True).select_option("synthetic-zeekr")
    expect(soc).to_have_value("sensor.synthetic_alternative_soc")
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
    expect(soc).to_have_value("sensor.synthetic_alternative_soc")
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
    """Require the vanished parent to stay selected until an explicit replacement."""
    if removed_level == "instance":
        parent = page.get_by_label("Home Assistant integration instance", exact=True)
        expect(parent).to_have_value("account-a")
        expect(parent.locator("option:checked")).to_contain_text("unavailable")
        parent.select_option("account-b")
    elif removed_level == "device":
        parent = page.get_by_label("Home Assistant device", exact=True)
        expect(parent).to_have_value("synthetic-zeekr")
        expect(parent.locator("option:checked")).to_contain_text("unavailable")
        parent.select_option("second")
    else:
        parent = page.get_by_label("Home Assistant integration", exact=True)
        expect(parent).to_have_value("zeekr_ev")
        expect(parent.locator("option:checked")).to_contain_text("unavailable")
        parent.select_option("replacement_ev")


@pytest.mark.parametrize("removed_level", ["instance", "device", "type"])
def test_missing_parent_remains_visible_without_rebinding_after_refresh(app_page, removed_level):
    """A disappearing account, device or integration stays explicit until the user chooses a replacement."""
    page, url = app_page
    replacement = _replacement_source(removed_level)
    headers = prepare_vehicle(page, url, extra=[replacement])
    page.get_by_label("Home Assistant integration", exact=True).select_option("zeekr_ev")
    if removed_level == "instance":
        page.get_by_label("Home Assistant integration instance", exact=True).select_option(
            "account-a"
        )
    elif removed_level == "device":
        page.get_by_label("Home Assistant device", exact=True).select_option("synthetic-zeekr")
    soc = page.get_by_label("Vehicle state of charge", exact=True)
    expect(soc).to_have_value("sensor.synthetic_zeekr_soc")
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
    expect(soc).to_have_value("sensor.synthetic_zeekr_soc")
    expect(page.get_by_label("Usable battery capacity (kWh)", exact=True)).to_have_value("78.5")
    _choose_replacement_parent(page, removed_level)
    expect(soc).to_have_value("sensor.synthetic_second_soc")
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
    headers = prepare_vehicle(page, url, extra=[second, unrelated])
    page.get_by_label("Home Assistant integration", exact=True).select_option("zeekr_ev")
    device = page.get_by_label("Home Assistant device", exact=True)
    expect(device).to_have_value("")
    expect(device.locator("option")).to_have_text(
        ["Select a source", "Alpha", "Zeekr GT: 1", "Zeekr GT: 2"]
    )
    device.select_option("second")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.synthetic_second_soc"
    )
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
    expect(device.locator("option")).to_have_text(["Select a source", "Zeekr GT: 1", "Zeekr GT: 2"])
    expect(device).to_have_value("second")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.synthetic_second_soc"
    )
    device.select_option("synthetic-zeekr")
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.synthetic_zeekr_soc"
    )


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
    page.get_by_label("Home Assistant integration", exact=True).select_option("template")
    device = page.get_by_label("Home Assistant device", exact=True)
    expect(device).to_have_value("sources-without-device")
    expect(device.locator("option")).to_have_text(
        ["Select a source", "Sources without a Home Assistant device"]
    )
    expect(page.get_by_label("Vehicle state of charge", exact=True)).to_have_value(
        "sensor.synthetic_helper_soc"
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
    headers = prepare_vehicle(page, url)
    page.get_by_label("Home Assistant integration", exact=True).select_option("zeekr_ev")
    page.get_by_label("Usable battery capacity (kWh)", exact=True).fill("60")
    page.get_by_label("Maximum vehicle AC charging power (kW)", exact=True).fill("3.68")
    open_vehicle_section(page, "profile")
    phases = page.get_by_label("AC charging phases", exact=True)
    phases.select_option("3")
    expect(page.get_by_label("Stage 3 efficiency (%)", exact=True)).to_have_value("90.0")
    phases.select_option("1")
    expect(page.get_by_label("Stage 2 AC power (kW)", exact=True)).to_have_value("3.68")
    page.get_by_role("button", name="Remove stage 2", exact=True).click()
    expect(page.get_by_role("button", name="Remove stage 1", exact=True)).to_be_disabled()
    page.get_by_role("button", name="Add stage", exact=True).click()
    second_power = page.get_by_label("Stage 2 AC power (kW)", exact=True)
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
    page.get_by_label("Stage 2 efficiency (%)", exact=True).fill("84.5")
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
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "profile")
    expect(page.get_by_label("Stage 2 efficiency (%)", exact=True)).to_have_value("84.5")
    page.get_by_role("button", name="Restore defaults", exact=True).click()
    expect(page.get_by_label("Stage 2 efficiency (%)", exact=True)).to_have_value("85.0")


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
    page.get_by_label("Home Assistant integration", exact=True).select_option("zeekr_ev")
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
