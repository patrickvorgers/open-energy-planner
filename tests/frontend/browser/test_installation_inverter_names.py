"""Validate display-only inverter names through the authenticated setup route."""

from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    assert_installation_columns,
    connect,
    installation_area,
    read_settings,
)
from tests.frontend.browser.test_documentation_examples import (
    _fill_documented_battery_relationships,
    _save_documented_installation,
    _start_documented_installation,
)
from tests.frontend.browser.test_installation import (
    _configure_summary_capacities,
    _view_cross_area_diagram_draft,
)


def test_inverter_display_names_do_not_change_physical_revisions(app_page):
    """Persist a rename by stable ID and reject a stale rename without replaying physical settings."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=True)
    before = read_settings(page, url)
    body = {
        key: {**before[key], "expected_version": before[key]["version"]}
        for key in ("installation", "solar", "demand")
    }
    for key in ("installation", "solar", "demand"):
        del body[key]["version"]
    body["inverter_names"] = {
        "expected_version": before["inverter_names"]["version"],
        "names": {"summary-converter": "Garage hybrid"},
    }
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = page.request.put(url + "/v1/setup", headers=headers, data=body)
    assert response.ok, f"Inverter name update failed with HTTP {response.status}"
    after = read_settings(page, url)
    assert after["inverter_names"]["names"] == {"summary-converter": "Garage hybrid"}
    assert tuple(after[key] for key in ("installation", "solar", "demand")) == tuple(
        before[key] for key in ("installation", "solar", "demand")
    )
    body["inverter_names"]["names"]["summary-converter"] = "Outdated edit"
    assert page.request.put(url + "/v1/setup", headers=headers, data=body).status == 409
    body["inverter_names"]["expected_version"] = after["inverter_names"]["version"]
    for blank_name in ("", "   "):
        body["inverter_names"]["names"]["summary-converter"] = blank_name
        assert page.request.put(url + "/v1/setup", headers=headers, data=body).status == 400
    assert read_settings(page, url)["inverter_names"] == after["inverter_names"]


def rename_inverter(page, name, *, save=True):
    """Apply a display name through the normal edit popup."""
    page.get_by_role("button", name="Rename inverter", exact=True).click()
    dialog = page.get_by_role("dialog", name="Rename inverter", exact=True)
    dialog.get_by_label("Display name", exact=True).fill(name)
    dialog.get_by_role("button", name="Apply name", exact=True).click()
    if save:
        page.get_by_role("button", name="Save installation", exact=True).click()
        expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")


def test_rename_solar_inverter_updates_linked_battery_label(app_page):
    """Apply one name through Solar and see it in Batteries and the live diagram."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=True)
    installation_area(page, 1, edit=True)
    rename_inverter(page, "Garage hybrid")
    installation_area(page, 2)
    page.get_by_role("tab", name="Inverter", exact=True).click()
    expect(page.get_by_role("tabpanel", name="Inverter", exact=True)).to_contain_text(
        "Garage hybrid"
    )
    after = read_settings(page, url)
    assert after["installation"]["batteries"][0]["inverter_id"] == "summary-converter"
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram", exact=True).click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram", exact=True)
    expect(diagram.get_by_text("Garage hybrid", exact=True)).to_be_visible()


def test_generated_solar_name_leaves_later_saved_alias_available(app_page):
    """Reserve a later source's explicit alias when filling an older partial name map."""
    page, url = app_page
    _save_documented_installation(page, url)
    before = read_settings(page, url)
    other_inverter = before["solar"]["sources"][1]["inverter_id"]
    body = {}
    for key in ("installation", "solar", "demand"):
        body[key] = dict(before[key])
        body[key]["expected_version"] = body[key].pop("version")
    body["inverter_names"] = {
        "expected_version": before["inverter_names"]["version"],
        "names": {other_inverter: "South  roof inverter"},
    }
    response = page.request.put(
        url + "/v1/setup", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    )
    assert response.ok, f"Inverter name update failed with HTTP {response.status}"
    page.reload()
    connect(page)
    installation_area(page, 1, edit=True)
    picker = page.locator("#solar-rows > fieldset").first.get_by_label("Connected inverter")
    expect(picker.locator("option")).to_have_text(
        ["South roof inverter 2", "South roof inverter", "Use a separate inverter"]
    )


def test_standalone_pv_card_shows_ac_output_without_another_ac_loss(app_page):
    """Keep the saved inverter alias in settings and the conversion on the branch."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 1, edit=True)
    rename_inverter(page, "Roof string inverter")
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram", exact=True).click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram", exact=True)
    card = diagram.locator('[data-connection="ac"]')
    expect(card.get_by_text("Roof string inverter", exact=True)).to_have_count(0)
    expect(card.get_by_text("Solar PV: AC output", exact=True)).to_be_visible()
    expect(card.get_by_text("AC meter", exact=False)).to_have_count(0)
    expect(diagram.locator(".installation-diagram-forecast-label")).to_have_text("DC to AC: 96.0%")
    diagram.get_by_role("combobox", name="Source", exact=True).select_option("solar-0")
    diagram.get_by_role("combobox", name="Destination", exact=True).select_option("home")
    expect(diagram.locator(".installation-route-efficiency strong")).to_have_text("100.0%")
    diagram.screenshot(path=f"results/ci/named-ac-pv-route-{page.viewport_size['width']}.png")


def test_diagram_previews_unsaved_inverter_names(app_page):
    """The setup wizard previews a rename without writing it to the installation."""
    page, url = app_page
    _start_documented_installation(page, url, hybrid_index=0)
    page.locator("#installation-solar").select_option("1")
    names_before = read_settings(page, url)["inverter_names"]
    rename_inverter(page, "Draft roof inverter", save=False)
    page.get_by_role("button", name="Continue", exact=True).click()
    _fill_documented_battery_relationships(page, hybrid_index=0)
    rename_inverter(page, "Draft detached inverter", save=False)
    for _ in range(2):
        page.get_by_role("button", name="Back", exact=True).click()
    page.get_by_role("tab", name="Installation diagram", exact=True).click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram", exact=True)
    card = diagram.locator('[data-connection="ac"]')
    expect(card.get_by_text("Solar PV: AC output", exact=True)).to_be_visible()
    expect(diagram.get_by_text("Draft detached inverter", exact=True)).to_be_visible()
    assert read_settings(page, url)["inverter_names"] == names_before


def test_rename_standalone_battery_inverter_preserves_its_link(app_page):
    """The battery can name its own inverter without creating or replacing it."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    before = read_settings(page, url)
    inverter_id = before["installation"]["batteries"][0]["inverter_id"]
    installation_area(page, 2, edit=True)
    battery = page.locator("#battery-rows > fieldset").first
    desktop = page.viewport_size["width"] > 700
    assert_installation_columns(
        battery.get_by_label("Solar connection", exact=True),
        battery.get_by_role("button", name="Rename inverter", exact=True),
        desktop=desktop,
    )
    for left, right in (
        ("charge_efficiency_percent", "discharge_efficiency_percent"),
        ("charge", "discharge"),
    ):
        assert_installation_columns(
            battery.locator(f'label:has([data-key="{left}"])'),
            battery.locator(f'label:has([data-key="{right}"])'),
            desktop=desktop,
        )
    capacity = battery.locator('[data-battery-section="capacity"]')
    for key in ("minimum_soc", "maximum_soc", "recover_reserve"):
        expect(capacity.locator(f'[data-key="{key}"]')).to_be_visible()
    maintenance = battery.locator('[data-battery-section="maintenance"]')
    expect(maintenance.locator('[data-key="wear_cost_per_kwh"]')).to_be_visible()
    expect(battery.get_by_role("button", name="Edit conversion stages", exact=True)).to_be_enabled()
    battery.locator(".battery-inverter-settings").screenshot(
        path=f"results/ci/inverter-columns-battery-{page.viewport_size['width']}.png"
    )
    rename_inverter(page, "Battery cupboard")
    after = read_settings(page, url)
    assert after["inverter_names"]["names"][inverter_id] == "Battery cupboard"
    assert after["installation"] == before["installation"]


def test_detaching_battery_keeps_dedicated_branches_separate(app_page):
    """An existing inverter can have the same ID as another battery's draft dedicated inverter."""
    page, url = app_page
    _save_documented_installation(page, url)
    setup = read_settings(page, url)
    payload = {
        key: {**setup[key], "expected_version": setup[key]["version"]}
        for key in ("installation", "solar", "demand")
    }
    for definition in payload.values():
        del definition["version"]
    hybrid, own = payload["installation"]["batteries"]
    colliding_id = f"inv_{hybrid['device_id']}"
    old_id = own["inverter_id"]
    own["inverter_id"] = colliding_id
    for inverter in payload["installation"]["inverters"]:
        if inverter["inverter_id"] == old_id:
            inverter["inverter_id"] = colliding_id
    payload["inverter_names"] = {
        "expected_version": setup["inverter_names"]["version"],
        "names": {colliding_id: "Existing garage inverter"},
    }
    assert page.request.put(
        url + "/v1/setup", headers={"Authorization": f"Bearer {TOKEN}"}, data=payload
    ).ok
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    page.locator("#installation-battery").select_option("0")
    battery = page.locator("#battery-rows > fieldset").first
    battery.get_by_label("Solar connection", exact=True).select_option("standalone")
    rename_inverter(page, "New detached inverter", save=False)
    _view_cross_area_diagram_draft(page)
    diagram = page.get_by_role("tabpanel", name="Installation diagram", exact=True)
    batteries = diagram.locator(".installation-diagram-branch").filter(
        has=page.locator(".installation-diagram-battery")
    )
    expect(batteries).to_have_count(2)
    expect(batteries.nth(0).locator(".installation-diagram-battery")).to_have_count(1)
    expect(batteries.nth(1).locator(".installation-diagram-battery")).to_have_count(1)
    expect(diagram.get_by_text("Existing garage inverter", exact=True)).to_have_count(1)
    expect(diagram.get_by_text("New detached inverter", exact=True)).to_have_count(1)
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)
    new_id, existing_id = (item["inverter_id"] for item in saved["installation"]["batteries"])
    assert new_id != colliding_id == existing_id
    names = saved["inverter_names"]["names"]
    assert names[colliding_id] == "Existing garage inverter"
    assert names[new_id] == "New detached inverter"


def test_dedicated_inverter_id_reserves_room_for_collision_suffixes(app_page):
    """Check the real editor's allocator at the persisted ID length boundary."""
    page, url = app_page

    def expose_allocator(route):
        response = route.fetch()
        route.fulfill(
            response=response,
            body=response.text()
            + """
window.__testDedicatedInverterId = () => {
    const device = "x".repeat(124);
    const occupied = "inv_" + device;
    const savedConfig = config;
    config = {installation: {inverters: [
        {inverter_id: occupied}, {inverter_id: occupied.slice(0, -2) + "-2"}
    ]}};
    try {
        return standaloneBatteryInverter({device_id: device}, {});
    } finally {
        config = savedConfig;
    }
};
""",
        )

    page.route("**/setup.js", expose_allocator)
    page.goto(url + "/setup")
    page.wait_for_function("typeof window.__testDedicatedInverterId === 'function'")
    allocated = page.evaluate("window.__testDedicatedInverterId()")
    assert allocated == "inv_" + "x" * 122 + "-3"


def test_new_solar_source_keeps_its_catalogue_label_in_the_review_message(app_page):
    """Report a newly detected PV meter while keeping the existing installation editable."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    detected = read_settings(page, url)["catalogue"]["data"]
    suggestions = detected["suggestions"]
    entity = next(item for item in detected["entities"] if item["entity_id"] == "sensor.roof")
    new_entity = "sensor.new_roof"
    detected["entities"].append({**entity, "entity_id": new_entity, "energy_name": "New roof"})
    suggestions["solar_sources"].append(new_entity)
    suggestions["solar_configurations"].append(
        {"entity_id": new_entity, "providers": [], "issue": "solar_configuration_not_available"}
    )
    suggestions["terms"].append({"entity_id": new_entity, "sign": 1})
    response = page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=detected
    )
    assert response.ok, f"Catalogue update failed with HTTP {response.status}"
    page.reload()
    connect(page)
    expect(page.locator("#status")).to_contain_text(
        "Review and save new Home Assistant solar sources: New roof."
    )


def _exercise_default_name_reassignment(page):
    """Select the other PV inverter and reload the unchanged installation from the server."""
    first = page.locator("#solar-rows > fieldset").first
    picker = first.get_by_role("combobox", name="Connected inverter", exact=True)
    expect(picker.locator("option:checked")).to_have_text("South roof inverter")
    picker.select_option(label="Garden roof inverter")
    expect(picker.locator("option:checked")).to_have_text("Garden roof inverter")
    page.reload()
    connect(page)
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")


def test_solar_inverter_picker_shares_existing_rating_and_curve(app_page):
    """Reconnect another PV meter using the named inverter and save only one physical device."""
    page, url = app_page
    _save_documented_installation(page, url)
    original_setup = read_settings(page, url)
    original = original_setup["solar"]
    target = next(item for item in original["inverters"] if item["hybrid"])
    assert sorted(original_setup["inverter_names"]["generated"]) == sorted(
        inverter["inverter_id"] for inverter in original["inverters"]
    )
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    _exercise_default_name_reassignment(page)
    rename_inverter(page, "Garage hybrid")
    names = read_settings(page, url)["inverter_names"]
    assert names["names"][target["inverter_id"]] == "Garage hybrid"
    assert target["inverter_id"] not in names["generated"]
    assert len(names["generated"]) == 1
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.locator("#installation-solar").select_option("1")
    source = page.locator("#solar-rows > fieldset").nth(1)
    assert_installation_columns(
        source.get_by_label("Connected inverter", exact=True),
        source.get_by_role("button", name="Rename inverter", exact=True),
        desktop=page.viewport_size["width"] > 700,
    )
    expect(source.get_by_text("Inverter ID details", exact=True)).to_have_count(0)
    expect(source.locator('[data-key="inverter_id"]')).to_have_attribute("type", "hidden")
    source.get_by_label("Inverter AC rating (kW)", exact=True).fill("2")
    picker = source.get_by_role("combobox", name="Connected inverter", exact=True)
    picker.select_option(label="Garage hybrid")
    expect(picker.locator("option:checked")).to_have_text("Garage hybrid")
    expect(source.get_by_label("Inverter AC rating (kW)", exact=True)).to_have_value("3")
    expect(
        source.get_by_label("Hybrid inverter with battery connection", exact=True)
    ).to_be_checked()
    picker.select_option(label="Use a separate inverter")
    separate_id = picker.input_value()
    assert separate_id and separate_id != target["inverter_id"]
    page.locator("#installation-solar").select_option("0")
    other_picker = page.locator("#solar-rows > fieldset").first.get_by_role(
        "combobox", name="Connected inverter", exact=True
    )
    expect(other_picker).to_have_value(target["inverter_id"])
    expect(other_picker.locator(f'option[value="{separate_id}"]')).to_have_count(1)
    page.locator("#installation-solar").select_option("1")
    picker.select_option(label="Garage hybrid")
    expect(other_picker.locator(f'option[value="{separate_id}"]')).to_have_count(0)
    assert read_settings(page, url)["solar"] == original
    with page.expect_response(
        lambda response: response.request.method == "PUT" and response.url.endswith("/v1/setup")
    ) as saved_setup:
        page.get_by_role("button", name="Save installation", exact=True).click()
    assert saved_setup.value.ok
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["solar"]
    assert saved["inverters"] == [target]
    assert {item["inverter_id"] for item in saved["sources"]} == {target["inverter_id"]}
