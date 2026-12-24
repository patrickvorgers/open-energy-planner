"""Render the real thermal settings modules on desktop and mobile with controlled HTTP responses."""

import re
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.frontend.browser import thermal_fixture
from tests.frontend.browser.control_layout import assert_field_actions_aligned
from tests.frontend.browser.helpers import add_thermal_appliance
from tests.frontend.browser.sensor_picker import open_sensor_picker, pick_sensor

ASSETS = Path(__file__).resolve().parents[3] / "src/open_energy_planner/web"


def _serve_thermal_asset(route, path):
    """Serve the real monitor or Settings page with its existing static assets."""
    if path in ("/thermal", "/appliance-settings/thermal"):
        filename = "thermal.html" if path == "/thermal" else "appliance-settings/thermal.html"
        html = (
            (ASSETS / "pages" / filename).read_text(encoding="utf-8").replace("__OEP_BASE__", "/")
        )
        html = html.replace(
            "<!-- OEP_NAVIGATION -->",
            '<aside class="sidebar"><nav><a href="/thermal">Thermal storage</a></nav></aside>',
        )
        html = html.replace(
            "<!-- OEP_APPLIANCE_SETTINGS -->",
            (ASSETS / "partials/appliance-settings-navigation.html").read_text(encoding="utf-8"),
        )
        route.fulfill(body=html, content_type="text/html")
    elif path.startswith("/setup/"):
        asset = ASSETS / "public" / path.removeprefix("/setup/")
        content_type = (
            "text/javascript"
            if asset.suffix == ".js"
            else "text/css"
            if asset.suffix == ".css"
            else "image/svg+xml"
            if asset.suffix == ".svg"
            else "font/ttf"
        )
        route.fulfill(path=asset, content_type=content_type)
    else:
        route.abort()


@pytest.fixture(
    params=[
        {"width": 1440, "height": 1000},
        {"width": 768, "height": 1024},
        {"width": 390, "height": 844},
    ]
)
def thermal_page(browser, request):
    """Serve actual HTML/CSS/JS and Chart.js while exposing controlled versioned API writes."""
    context = browser.new_context(
        viewport=request.param, timezone_id="America/New_York", locale="en-US"
    )
    page = context.new_page()
    state = {"document": thermal_fixture.document(), "posts": [], "intents": [], "reject": False}
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def read_consumers(route):
        """Return selectable meters independently of the current application settings."""
        options = state["document"]["energy_consumers"] + [
            {
                "entity_id": "sensor.spare_boiler_energy",
                "name": "Spare boiler",
                "upstream": None,
            }
        ]
        meters = [row["energy_entity"] for row in state["document"]["configuration"]["stores"]]
        route.fulfill(
            json={
                "options": options,
                "selected": [],
                "charging_meters": [],
                "thermal_meters": meters,
            }
        )

    def save_configuration(route):
        """Model the version guard while retaining the exact requested configuration."""
        body = route.request.post_data_json
        state["posts"].append(body)
        if (
            state["reject"]
            or body["expected_version"] != state["document"]["configuration_version"]
        ):
            route.fulfill(status=400, body="Thermal settings changed. Refresh before saving")
            return
        state["document"]["configuration"] = deepcopy(body["configuration"])
        state["document"]["configuration_version"] = "c" * 64
        route.fulfill(json=state["document"])

    def apply_intent(route):
        """Apply a valid request to its selected boiler and both visible representations."""
        body = route.request.post_data_json
        state["intents"].append(body)
        assert set(body) == {"device_id", "field", "value"}
        assert body["device_id"] in {row["id"] for row in state["document"]["devices"]}
        assert body["field"] in ("minimum_c", "enabled")
        if state["reject"]:
            route.fulfill(status=400, body="Thermal request rejected")
            return
        for rows in (
            state["document"]["configuration"]["stores"],
            state["document"]["devices"],
        ):
            row = next(row for row in rows if row["id"] == body["device_id"])
            row[body["field"]] = body["value"]
        route.fulfill(json=state["document"])

    def serve(route):
        """Pass read, write and asset requests to their independent fixture owners."""
        path = urlsplit(route.request.url).path
        if path == "/setup/session":
            route.fulfill(json={"ingress": True, "timezone": "Europe/Amsterdam"})
        elif path == "/v1/consumers":
            read_consumers(route)
        elif path == "/v1/thermal":
            route.fulfill(json=state["document"])
        elif path == "/v1/ha/source-choices/thermal":
            route.fulfill(json={"pending": False, "catalogue": state["document"]["catalogue"]})
        elif path == "/v1/thermal/configuration":
            save_configuration(route)
        elif path == "/v1/thermal/intent":
            apply_intent(route)
        else:
            _serve_thermal_asset(route, path)

    page.route("http://thermal.test/**", serve)
    page.goto("http://thermal.test/appliance-settings/thermal")
    expect(page.locator("#thermal-title")).to_have_text("Utility boiler")
    try:
        yield page, state
        assert not errors
    finally:
        context.close()


@pytest.fixture
def thermal_monitor_page(thermal_page):
    """Use the operational route with the same independent measured and planned evidence."""
    page, state = thermal_page
    page.goto("http://thermal.test/thermal")
    expect(page.locator("#thermal-title")).to_have_text("Utility boiler")
    return page, state


def test_add_application_lists_all_thermal_types_and_cancel_keeps_the_current_boiler(thermal_page):
    """Offer one toolbar entry and return to it without editing when the type dialog is cancelled."""
    page, state = thermal_page
    add = page.get_by_role("button", name="Add application", exact=True)
    expect(page.get_by_role("button", name="Add electric boiler", exact=True)).to_have_count(0)
    add.click()
    dialog = page.get_by_role("dialog", name="Add thermal application", exact=True)
    kind = dialog.get_by_label("Application type", exact=True)
    expect(kind.locator("option")).to_have_text(
        ["Space heating", "Domestic hot water", "Electric boiler", "Space heating buffer (Beta)"]
    )
    kind.select_option(label="Electric boiler")
    evidence = Path("results/ci")
    evidence.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(evidence / f"thermal-add-application-{page.viewport_size['width']}.png")
    )
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(add).to_be_focused()
    expect(page.locator("#thermal-title")).to_have_text("Utility boiler")
    assert state["posts"] == []


def _add_room_catalogue(document):
    """Populate real chooser categories, including meters held by EV and appliance cycles."""
    document["catalogue"]["areas"] = [
        {"id": "attic", "name": "Attic"},
        {"id": "living", "name": "Living room"},
        {"id": "hall", "name": "Hall"},
    ]
    for identity, label, area in (
        ("sensor.living_airco", "Living room air conditioner", "living"),
        ("sensor.attic_airco", "Attic air conditioner", "attic"),
        ("sensor.quatt", "Quatt", "hall"),
        ("sensor.reserved_ev", "EV electricity meter", "living"),
        ("sensor.reserved_cycle", "Shiftable appliance meter", "hall"),
        ("climate.central", "Central thermostat", "hall"),
        ("climate.living", "Local thermostat", "living"),
        ("climate.attic", "Attic thermostat", "attic"),
        ("climate.without_area", "Unassigned thermostat", None),
    ):
        document["catalogue"]["entities"].append(
            {"entity_id": identity, "name": label, "area_id": area}
        )
        if identity.startswith("sensor."):
            document["energy_consumers"].append({"entity_id": identity, "name": label})
    document["occupied_meters"] = ["sensor.reserved_ev", "sensor.reserved_cycle"]


def _select_shared_heat_source(page):
    """Check room-first filtering, include other rooms, and choose the shared meter."""
    page.get_by_label("Heating area", exact=True).select_option("living")
    climate = page.get_by_label("Temperature and target", exact=True)
    assert climate.locator("optgroup").evaluate_all(
        "groups => groups.map(group => group.label)"
    ) == ["In Living room", "In Attic", "In Hall", "No Home Assistant area"]
    climate.select_option("climate.central")
    page.get_by_role("button", name="Add heat source", exact=True).click()
    picker = page.get_by_role("dialog", name="Add heat source", exact=True)
    devices = picker.get_by_label("Home Assistant Energy device", exact=True)
    assert devices.locator("option").all_text_contents() == [
        "Choose an Energy device",
        "Living room air conditioner",
    ]
    picker.get_by_label("Show devices from all areas").check()
    assert not {"EV electricity meter", "Shiftable appliance meter"}.intersection(
        devices.locator("option").all_text_contents()
    )
    devices.select_option("sensor.quatt")
    picker.get_by_role("button", name="Add source", exact=True).click()


def test_space_heating_area_controls_source_filter_and_preserves_boiler(thermal_page):
    """Use real Settings controls to filter sources, cancel drafts and save alongside the boiler."""
    page, state = thermal_page
    document = state["document"]
    _add_room_catalogue(document)
    page.reload()
    saved_boiler = deepcopy(document["configuration"]["stores"])
    page.get_by_role("button", name="Add application", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.locator("#thermal-editor")).to_be_visible(timeout=4000)
    _select_shared_heat_source(page)
    power = page.get_by_label("Electrical input at full load (W)", exact=True)
    expect(power).to_have_count(0)
    page.get_by_label("Allow scheduling", exact=True).check()
    expect(page.get_by_label("Maximum preheating (°C)", exact=True)).to_be_visible()
    page.get_by_label("Maximum preheating (°C)", exact=True).fill("0.5")
    page.get_by_label("Maximum preheating (°C)", exact=True).blur()
    power.fill("1200.5")
    expect(page.get_by_role("button", name="Save settings", exact=True)).to_be_disabled()
    power.fill("1200")
    page.evaluate("window.scrollTo(0, 0)")
    evidence = Path("results/ci")
    evidence.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(evidence / f"thermal-space-edit-{page.viewport_size['width']}.png"), full_page=True
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.get_by_role("heading", name="Living room", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Quatt", exact=True)).to_be_visible()
    assert document["configuration"]["stores"] == saved_boiler
    assert document["configuration"]["applications"][0]["climate_entity"] == "climate.central"
    assert document["configuration"]["applications"][0]["sources"][0]["full_load_power_w"] == 1200
    room_id = document["configuration"]["applications"][0]["id"]
    document["applications"] = [
        {
            "id": room_id,
            "name": "Living room",
            "actual": {"target_c": 20},
            "preheat_limit_c": 20.5,
            "planning_status": "Forecast only",
        }
    ]
    page.get_by_label("More thermal actions").click()
    page.get_by_role("button", name="Reload saved settings", exact=True).click()
    summary = page.locator("#thermal-summary")
    expect(summary.get_by_text("20 °C", exact=True)).to_be_visible()
    expect(summary.get_by_text("20.5 °C", exact=True)).to_be_visible()
    expect(summary.get_by_text("Forecast only", exact=True)).to_be_visible()
    page.get_by_role("button", name="Add application", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    assert (
        "Living room" not in page.get_by_label("Heating area").locator("option").all_text_contents()
    )
    page.locator("#cancel-thermal").click()
    expect(page.get_by_role("heading", name="Living room", exact=True)).to_be_visible()
    assert len(state["posts"]) == 1


def test_shared_heat_source_shows_actual_attribution_window(thermal_page):
    """Prefer the saved mode name and disclose the actual period of shared-source attribution."""
    page, state = thermal_page
    document = state["document"]
    meter = "sensor.boiler_energy"
    document["configuration"]["applications"] = [
        {
            "id": identity,
            "kind": "hot_water",
            "name": name,
            "sources": [{"energy_entity": meter, "allow_scheduling": False}],
        }
        for identity, name in (("primary", "Primary tank"), ("utility", "Utility tank"))
    ]
    attribution = {"applications_kwh": {"primary": 4}, "unknown_kwh": 1}
    document["mode_attribution"] = {meter: attribution}
    document["source_modes"] = {meter: {"application_id": "utility"}}
    document["applications"] = [{"id": "utility", "name": "Saved utility tank"}]
    page.reload()
    page.locator("#thermal-store-select").select_option("primary")
    expect(page.get_by_text("Saved utility tank", exact=True)).to_be_visible()
    expect(page.get_by_text("Last 30 days", exact=True)).to_be_visible()

    document["applications"].clear()
    attribution["retained_from"] = "2026-11-25T08:00:00+00:00"
    page.reload()
    page.locator("#thermal-store-select").select_option("primary")
    source = page.locator("#thermal-summary .thermal-heat-source")
    expect(source.get_by_text("Utility tank", exact=True)).to_be_visible()
    expect(source.get_by_text("Attribution period", exact=True)).to_be_visible()
    expect(page.get_by_text(re.compile(r"^Since .*9:00"))).to_be_visible()
    expect(page.get_by_text("4 kWh", exact=True)).to_be_visible()
    expect(page.get_by_text("1 kWh", exact=True)).to_be_visible()
    evidence = Path("results/ci")
    evidence.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(evidence / f"thermal-attribution-{page.viewport_size['width']}.png"),
        full_page=True,
    )


def test_heat_source_actions_follow_source_rows_at_each_width(thermal_page):
    """Separate zone fields, source removal and list actions while preserving the draft on refresh."""
    page, state = thermal_page
    document = state["document"]
    document["catalogue"]["areas"] = [{"id": "living", "name": "Living room"}]
    document["catalogue"]["entities"].append(
        {"entity_id": "climate.living", "name": "Living room thermostat", "area_id": "living"}
    )
    document["energy_consumers"].extend(
        [
            {
                "entity_id": "sensor.heat_pump_energy",
                "name": "Heat pump meter",
                "power_entity": "sensor.heat_pump_power",
            },
            {
                "entity_id": "sensor.air_conditioner_energy",
                "name": "Living room air conditioner",
                "power_entity": "sensor.air_conditioner_power",
            },
        ]
    )
    document["configuration"]["applications"] = [
        {
            "id": "room",
            "kind": "space_heating",
            "name": "Living room",
            "area_id": "living",
            "climate_entity": "climate.living",
            "sources": [
                {"energy_entity": meter, "allow_scheduling": False}
                for meter in ("sensor.heat_pump_energy", "sensor.air_conditioner_energy")
            ],
        }
    ]
    page.reload()
    page.locator("#thermal-store-select").select_option("room")
    page.get_by_role("button", name="Edit settings", exact=True).click()
    add = page.get_by_role("button", name="Add heat source", exact=True)
    refresh = page.get_by_role("button", name="Refresh Home Assistant sources", exact=True)
    expect(refresh).to_be_enabled()
    expect(add).to_be_enabled()
    editor = page.locator("#thermal-editor")
    sources = editor.locator(".thermal-heat-source")
    expect(sources).to_have_count(2)
    remove = sources.last.get_by_role("button", name="Remove Living room air conditioner")
    assert remove.bounding_box()["y"] < add.bounding_box()["y"]
    assert (add.bounding_box()["y"] == refresh.bounding_box()["y"]) == (
        page.viewport_size["width"] > 520
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    expect(editor.locator(".thermal-heat-source-editor")).to_have_css("border-top-width", "1px")
    expect(add.locator("..")).to_have_css("border-top-width", "1px")
    page.evaluate("document.fonts.ready")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/thermal-heat-source-layout-{page.viewport_size['width']}.png",
        full_page=True,
    )

    remove.click()
    expect(sources).to_have_count(1)
    refresh.click()
    expect(refresh).to_be_enabled()
    expect(add).to_have_count(1)
    expect(sources).to_have_count(1)
    expect(sources.get_by_role("heading", name="Heat pump meter", exact=True)).to_be_visible()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(add).to_have_count(0)
    expect(refresh).to_be_visible()
    expect(page.locator("#thermal-summary .thermal-heat-source")).to_have_count(2)
    expect(
        page.get_by_role("heading", name="Living room air conditioner", exact=True)
    ).to_be_visible()


@pytest.mark.parametrize("remove_source", [False, True])
def test_invalid_preheating_margin_clears_with_last_scheduling_source(thermal_page, remove_source):
    """Persist a forecast-only draft after disabling or removing the last scheduling source."""
    page, state = thermal_page
    document = state["document"]
    document["catalogue"]["areas"] = [{"id": "living", "name": "Living room"}]
    document["catalogue"]["entities"].append(
        {"entity_id": "climate.living", "name": "Thermostat", "area_id": "living"}
    )
    document["configuration"]["applications"] = [
        {
            "id": "room",
            "kind": "space_heating",
            "name": "Living room",
            "area_id": "living",
            "climate_entity": "climate.living",
            "maximum_preheat_c": 0.5,
            "sources": [{"energy_entity": "sensor.boiler_energy", "allow_scheduling": True}],
        }
    ]
    page.reload()
    page.locator("#thermal-store-select").select_option("room")
    page.get_by_role("button", name="Edit settings", exact=True).click()
    scheduling = page.get_by_label("Allow scheduling", exact=True)
    margin = page.get_by_label("Maximum preheating (°C)", exact=True)
    scheduling.uncheck()
    expect(margin).to_have_count(0)
    scheduling.check()
    expect(margin).to_have_value("0.5")

    margin.fill("-1")
    save = page.get_by_role("button", name="Save settings", exact=True)
    expect(save).to_be_disabled()
    if remove_source:
        page.get_by_role("button", name="Remove Utility boiler").click()
    else:
        scheduling.uncheck()
    expect(margin).to_have_count(0)
    save.click()
    expect(page.get_by_text("All changes saved.", exact=True)).to_be_visible()
    saved = state["posts"][-1]["configuration"]["applications"][0]
    assert saved["maximum_preheat_c"] is None
    assert not any(source["allow_scheduling"] for source in saved["sources"])


def test_comfort_actions_align_with_field_on_desktop_tablet_and_mobile(thermal_monitor_page):
    """Comfort actions share a level row and wrap below the field on smaller screens."""
    page, _state = thermal_monitor_page
    page.evaluate("document.fonts.ready")
    assert_field_actions_aligned(page.locator("#comfort-request"), expected_buttons=2)
    page.screenshot(path=f"results/ci/thermal-controls-{page.viewport_size['width']}.png")


def test_monitor_panels_keep_one_gap_when_the_plan_is_hidden(thermal_monitor_page):
    """Populated panels and missing-plan panels share spacing without a phantom empty row."""
    page, state = thermal_monitor_page
    expected_gap = 16 if page.viewport_size["width"] <= 640 else 24
    for missing_plan in (False, True):
        if missing_plan:
            for device in state["document"]["devices"]:
                device["planned"] = []
            page.get_by_role("button", name="Refresh evidence", exact=True).click()
            expect(page.locator("#thermal-chart-card")).to_be_hidden()
        panels = page.locator("#thermal-monitor > .chart-card:visible")
        expect(panels).to_have_count(3 if missing_plan else 4)
        bounds = [panel.bounding_box() for panel in panels.all()]
        for previous, following in pairwise(bounds):
            assert following["y"] - previous["y"] - previous["height"] == pytest.approx(
                expected_gap
            )
        page.screenshot(
            path=f"results/ci/panel-spacing-thermal-{page.viewport_size['width']}-{missing_plan}.png",
            full_page=True,
        )


def test_thermal_edit_cancel_save_and_readonly_refresh_preserve_drafts(thermal_page):
    """Evidence refresh cannot replace a 2.5-kW draft. Cancel restores 2 kW and Save persists watts once."""
    page, state = thermal_page
    power = page.locator('[data-field="heater_w"]')
    expect(power).to_have_value("2")
    expect(power).to_be_disabled()
    page.locator("#edit-thermal").click()
    expect(page.locator("#cancel-thermal")).to_be_enabled()
    power.fill("2.5")
    page.locator("#refresh-thermal-evidence").click()
    expect(power).to_have_value("2.5")
    expect(page.locator("#thermal-save-state")).to_contain_text("Unsaved changes")
    page.get_by_role("navigation", name="Appliance settings", exact=True).get_by_role(
        "link", name="EV charging", exact=True
    ).click()
    expect(page).to_have_url("http://thermal.test/appliance-settings/thermal")
    expect(power).to_have_value("2.5")
    confirmation = page.get_by_role("alertdialog", name="Leave without saving?", exact=True)
    expect(confirmation).to_be_visible()
    expect(confirmation.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
    expect(confirmation.get_by_role("button", name="Discard and leave", exact=True)).to_be_visible()
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(confirmation).to_have_count(0)
    expect(page).to_have_url("http://thermal.test/appliance-settings/thermal")
    expect(power).to_have_value("2.5")
    assert state["posts"] == []
    page.locator("#cancel-thermal").click()
    expect(power).to_have_value("2")
    expect(power).to_be_disabled()
    page.locator("#edit-thermal").click()
    power.fill("2.5")
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    assert len(state["posts"]) == 1
    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(
        path=f"results/ci/boiler-settings-{page.viewport_size['width']}.png", full_page=True
    )
    assert state["posts"][0]["configuration"]["stores"][0]["heater_w"] == 2500
    expect(power).to_have_value("2.5")
    expect(power).to_be_disabled()


def test_thermal_conflict_and_failed_save_retain_all_input(thermal_page):
    """A rejected write retains edits, and a subsequent version conflict suppresses another save."""
    page, state = thermal_page
    page.locator("#edit-thermal").click()
    power = page.locator('[data-field="heater_w"]')
    power.fill("3")
    state["reject"] = True
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_contain_text("Refresh before saving")
    expect(power).to_have_value("3")
    expect(power).to_be_enabled()
    state["document"]["configuration_version"] = "d" * 64
    page.locator("#refresh-thermal-evidence").click()
    expect(page.locator("#thermal-save-state")).to_contain_text("changed elsewhere")
    expect(page.locator("#save-thermal")).to_be_disabled()
    expect(power).to_have_value("3")


def _multiple_boilers(state, count):
    """Seed distinct valid boiler identities and selectable synthetic HA sources."""
    template = deepcopy(state["document"]["configuration"]["stores"][0])
    device = deepcopy(state["document"]["devices"][0])
    stores, devices, consumers, entities = [], [], [], []
    for index in range(1, count + 1):
        store = {
            **deepcopy(template),
            "id": f"00000000-0000-4000-8000-{100 + index:012}",
            "energy_entity": f"sensor.boiler_{index}_energy",
            "temperature_entity": f"sensor.boiler_{index}_temperature",
            "power_entity": f"sensor.boiler_{index}_power",
        }
        stores.append(store)
        devices.append({**deepcopy(device), **store, "name": f"Boiler {index}"})
        consumers.append(
            {
                "entity_id": store["energy_entity"],
                "name": f"Boiler {index}",
                "power_entity": store["power_entity"],
                "upstream": None,
            }
        )
        entities.extend(
            {
                "entity_id": store[field],
                "name": name,
                "device_name": f"Boiler {index}",
                "device_class": kind,
                "unit": unit,
            }
            for field, name, kind, unit in (
                ("temperature_entity", "Water temperature", "temperature", "°C"),
                ("power_entity", "Heater power", "power", "W"),
            )
        )
    state["document"].update(
        configuration={"stores": stores}, devices=devices, energy_consumers=consumers
    )
    state["document"]["catalogue"]["entities"] = entities
    return stores


def test_fifth_boiler_can_be_cancelled_configured_saved_and_reloaded(thermal_page):
    """A fifth independent boiler retains physical validation, staged cancellation and all four neighbours."""
    page, state = thermal_page
    available = _multiple_boilers(state, 5)
    original = deepcopy(available[:4])
    state["document"]["configuration"]["stores"] = deepcopy(original)
    state["document"]["devices"] = state["document"]["devices"][:4]
    page.reload()
    expect(page.locator("#thermal-store-select option")).to_have_count(4)
    expect(page.get_by_role("button", name="Add application", exact=True)).to_be_enabled()
    add_thermal_appliance(page)
    expect(page.locator('[data-field="enabled"]')).not_to_be_checked()
    expect(page.locator("#save-thermal")).to_be_disabled()
    page.locator("#cancel-thermal").click()
    expect(page.locator("#thermal-store-select option")).to_have_count(4)
    assert state["posts"] == []
    add_thermal_appliance(page)
    editor = page.locator("#thermal-editor")
    expect(editor.locator('[data-field="energy-source"]')).to_have_text(
        available[4]["energy_entity"]
    )
    expect(editor.locator('[data-field="power-source"]')).to_have_text(available[4]["power_entity"])
    pick_sensor(
        page,
        "Measured water temperature",
        available[4]["temperature_entity"],
        search=available[4]["temperature_entity"],
    )
    for field, value in (
        ("volume_litres", "120"),
        ("minimum_c", "45"),
        ("maximum_c", "40"),
        ("ambient_c", "20"),
        ("loss_w_per_c", "1.2"),
        ("heater_w", "2"),
    ):
        page.locator(f'[data-field="{field}"]').fill(value)
    expect(page.locator("#save-thermal")).to_be_disabled()
    assert state["posts"] == []
    page.locator('[data-field="maximum_c"]').fill("65")
    expect(page.locator("#save-thermal")).to_be_enabled()
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    saved = state["posts"][-1]["configuration"]["stores"]
    assert saved[:4] == original
    assert len(saved) == 5
    assert saved[4] == {
        **available[4],
        "id": saved[4]["id"],
        "draw_profile_kwh": [0] * 24,
        "enabled": False,
    }
    page.reload()
    selector = page.locator("#thermal-store-select")
    expect(selector.locator("option")).to_have_count(5)
    selector.select_option(saved[4]["id"])
    expect(page.locator("#thermal-title")).to_have_text("Boiler 5")
    expect(page.locator("#thermal-summary")).to_contain_text("sensor.boiler_5_energy")
    page.evaluate("scrollTo(0, 0)")
    if page.viewport_size["width"] in (1440, 390):
        page.screenshot(
            path=f"results/ci/fifth-boiler-{page.viewport_size['width']}.png", full_page=True
        )


def test_existing_six_boilers_can_be_edited_without_losing_neighbours(thermal_page):
    """Saving one boiler in an existing six-store configuration preserves every other identity and value."""
    page, state = thermal_page
    original = deepcopy(_multiple_boilers(state, 6))
    page.reload()
    selector = page.locator("#thermal-store-select")
    expect(selector.locator("option")).to_have_count(6)
    selector.select_option(original[4]["id"])
    page.locator("#edit-thermal").click()
    page.locator('[data-field="heater_w"]').fill("3")
    expect(page.locator("#save-thermal")).to_be_enabled()
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    expected = deepcopy(original)
    expected[4]["heater_w"] = 3000
    assert state["posts"][-1]["configuration"]["stores"] == expected
    page.reload()
    expect(selector.locator("option")).to_have_count(6)
    selector.select_option(original[4]["id"])
    page.locator("#edit-thermal").click()
    expect(page.locator('[data-field="heater_w"]')).to_have_value("3")
    page.locator('[data-field="heater_w"]').fill("4")
    page.locator("#cancel-thermal").click()
    assert state["document"]["configuration"]["stores"] == expected
    assert len(state["posts"]) == 1


def test_selected_boiler_remove_cancel_and_save_preserve_other_identity_and_physics(thermal_page):
    """Removal is staged. Cancel restores the selected store, and Save preserves its neighbour exactly."""
    page, state = thermal_page
    first = deepcopy(state["document"]["configuration"]["stores"][0])
    second = {**deepcopy(first), "id": "00000000-0000-4000-8000-000000000102"}
    second["energy_entity"] = "sensor.second_boiler_energy"
    state["document"]["configuration"]["stores"].append(second)
    state["document"]["energy_consumers"].append(
        {
            "entity_id": second["energy_entity"],
            "name": "Second boiler",
            "power_entity": second["power_entity"],
            "upstream": None,
        }
    )
    page.reload()
    selector = page.locator("#thermal-store-select")
    expect(selector.locator("option")).to_have_count(2)
    selector.select_option(second["id"])
    expect(page.locator("#thermal-summary")).to_contain_text(second["energy_entity"])
    expect(page.locator("#thermal-editor")).to_be_hidden()

    def remove_selected():
        """Use the visible More action rather than bypassing the saved-state toolbar."""
        page.locator("#thermal-more summary").click()
        page.locator("#remove-thermal").click()
        page.get_by_role("alertdialog", name="Remove electric boiler?", exact=True).get_by_role(
            "button", name="Remove boiler", exact=True
        ).click()

    remove_selected()
    expect(selector).to_be_disabled()
    assert state["posts"] == []
    page.locator("#cancel-thermal").click()
    expect(selector).to_have_value(second["id"])
    expect(selector.locator("option")).to_have_count(2)
    assert state["posts"] == []
    remove_selected()
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    assert state["posts"][-1]["configuration"]["stores"] == [first]
    expect(selector).to_have_value(first["id"])
    remove_selected()
    expect(page.locator("#thermal-empty")).to_be_visible()
    page.locator("#cancel-thermal").click()
    expect(selector).to_have_value(first["id"])
    remove_selected()
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    assert state["posts"][-1]["configuration"]["stores"] == []
    expect(page.get_by_role("button", name="Add application", exact=True)).to_be_enabled()


def test_heater_kw_input_saves_whole_watts_without_accepting_fractional_watts(thermal_page):
    """2.002 kW saves exactly 2002 W, while 2.0021 kW fails native step validation without a write."""
    page, state = thermal_page
    page.locator("#edit-thermal").click()
    power = page.locator('[data-field="heater_w"]')
    expect(power).to_have_attribute("step", "0.001")
    power.fill("2.0021")
    assert power.evaluate("input => input.validity.stepMismatch")
    expect(page.locator("#save-thermal")).to_be_disabled()
    assert state["posts"] == []
    power.fill("2.002")
    assert power.evaluate("input => input.validity.valid")
    page.locator("#save-thermal").click()
    expect(page.locator("#thermal-save-state")).to_have_text("All changes saved.")
    assert state["posts"][0]["configuration"]["stores"][0]["heater_w"] == 2002
    expect(power).to_have_value("2.002")


@pytest.mark.parametrize(
    "unmet_draw,display", [(0.35, "0.350"), (0, "0.000"), (None, "Unavailable")]
)
def test_unserved_hot_water_is_distinct_from_comfort_and_ending_stock(
    thermal_monitor_page, unmet_draw, display
):
    """Physical unserved demand has its own value. Missing evidence does not become zero or a comfort deficit."""
    page, state = thermal_monitor_page
    state["document"]["devices"][0]["unmet_draw_kwh"] = unmet_draw
    state["document"]["devices"][0]["ending_stock_shortfall_kwh"] = 0.125
    page.locator("#refresh-thermal-evidence").click()
    evidence = page.locator("#thermal-evidence")
    expect(evidence).to_contain_text(f"Unserved hot-water heat demand: {display} thermal kWh")
    expect(evidence).to_contain_text("Largest predicted comfort deficit: 0.000 thermal kWh")
    expect(evidence).to_contain_text("Predicted ending stock deficit: 0.125 thermal kWh")
    expect(page.locator("#thermal-plan-summary")).to_have_text(
        "Utility boiler: 3 planned intervals: Comfort target: 45.0 °C: Maximum planning temperature: 65.0 °C"
    )


def test_new_boiler_has_no_invented_physics_or_enabled_permission(thermal_page):
    """Adding a store creates a disabled draft with empty physics and an explicitly assumed draw profile."""
    page, state = thermal_page
    add_thermal_appliance(page)
    expect(page.locator('[data-field="enabled"]')).not_to_be_checked()
    for field in (
        "minimum_c",
        "maximum_c",
        "volume_litres",
        "heater_w",
        "loss_w_per_c",
        "ambient_c",
    ):
        expect(page.locator(f'[data-field="{field}"]')).to_have_value("")
    expect(page.locator("#save-thermal")).to_be_disabled()
    page.locator("#thermal-demand-profile summary").click()
    expect(page.locator("#thermal-demand-profile")).to_contain_text("assumptions, not measured")
    expect(page.locator('[data-hour="7"]')).to_have_value("0")
    _, dialog = open_sensor_picker(page, "Measured water temperature")
    dialog.locator("#sensor-picker-search").fill("boiler")
    expect(dialog.locator('button[data-sensor="water_heater.boiler"]')).to_have_count(1)
    expect(
        dialog.locator('button[data-sensor="sensor.unsupported_kelvin_temperature"]')
    ).to_have_count(0)
    dialog.locator("#sensor-picker-cancel").click()
    expect(dialog).to_be_hidden()
    page.locator("#cancel-thermal").click()
    expect(page.locator("#thermal-store-select option")).to_have_count(1)
    assert state["posts"] == []


def test_thermal_chart_and_measured_request_separation_are_responsive(thermal_monitor_page):
    """Interactive power bars retain 15-minute times and a separate one-decimal temperature axis."""
    page, _state = thermal_monitor_page
    expect(page.locator("#thermal-evidence")).to_contain_text("Measured temperature: 49.3 °C")
    expect(page.locator("#thermal-evidence")).to_contain_text("Measured heater power: 0.00 kW")
    expect(page.locator("#thermal-evidence")).to_contain_text("Planned heating request: On")
    canvas = page.locator("#thermal-plan-chart")
    expect(canvas).to_be_visible()
    evidence = canvas.evaluate(
        "canvas => { const chart = Chart.getChart(canvas); return {bars: chart.data.datasets[0].data.map(point => point.y), temperatures: chart.data.datasets[1].data.map(point => point.y), ticks: chart.scales.x.ticks.map(tick => tick.value), minimum: chart.scales.y.min, width: canvas.getBoundingClientRect().width}; }"
    )
    assert evidence["bars"] == [2, 0, 2]
    assert evidence["temperatures"] == [52.5, 52.1, 55.2]
    assert evidence["minimum"] == 0
    assert all(tick % 900000 == 0 for tick in evidence["ticks"])
    assert evidence["width"] <= page.viewport_size["width"]
    edges = canvas.evaluate("""canvas => {
        const chart = Chart.getChart(canvas), x = chart.scales.x;
        return [x.getPixelForValue(x.min) - chart.chartArea.left,
                x.getPixelForValue(x.max) - chart.chartArea.right];
    }""")
    assert edges == pytest.approx([0, 0])
    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(
        path=f"results/ci/boiler-controls-{page.viewport_size['width']}.png", full_page=True
    )
    canvas.evaluate("canvas => { const chart = Chart.getChart(canvas); chart.hide(0); }")
    assert canvas.evaluate("canvas => !Chart.getChart(canvas).isDatasetVisible(0)")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_thermal_axes_and_tooltips_omit_timezone_names_during_wintertime(thermal_monitor_page):
    """Repeated 02:30 times retain separate points without timezone names in axes or tooltips on desktop, tablet and mobile."""
    page, state = thermal_monitor_page
    state["document"]["devices"][0]["planned"] = [
        {
            "start": f"2026-10-25T0{hour}:30:00Z",
            "end": f"2026-10-25T0{hour}:45:00Z",
            "power_w": 2000,
            "end_c": 52.5,
            "shortfall_kwh": 0,
        }
        for hour in (0, 1)
    ]
    page.locator("#refresh-thermal-evidence").click()
    canvas = page.locator("#thermal-plan-chart")
    expect(page.locator("#thermal-plan-summary")).to_contain_text("2 planned intervals")
    axis_labels = canvas.evaluate(
        "canvas=>Chart.getChart(canvas).scales.x.ticks.map(tick=>tick.label)"
    )
    assert axis_labels
    assert all(re.fullmatch(r"\d{2}:\d{2}", label) for label in axis_labels)
    for index in range(2):
        point = canvas.evaluate(
            "(canvas,index)=>Chart.getChart(canvas).getDatasetMeta(0).data[index].getCenterPoint()",
            index,
        )
        canvas.hover(position={"x": point["x"], "y": point["y"]})
        assert canvas.evaluate("canvas=>Chart.getChart(canvas).tooltip.title") == [
            "10/25/2026, 2:30 AM to 02:45 AM"
        ]


def test_category_navigation_retains_unsaved_boiler_configuration(thermal_page):
    """Cancelling navigation to another type retains the boiler draft without saving it."""
    page, state = thermal_page
    page.locator("#edit-thermal").click()
    page.locator('[data-field="heater_w"]').fill("2.5")
    page.get_by_role("navigation", name="Appliance settings", exact=True).get_by_role(
        "link", name="EV charging", exact=True
    ).click()
    expect(page).to_have_url("http://thermal.test/appliance-settings/thermal")
    expect(page.locator('[data-field="heater_w"]')).to_have_value("2.5")
    confirmation = page.get_by_role("alertdialog", name="Leave without saving?", exact=True)
    expect(confirmation).to_be_visible()
    expect(confirmation.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
    expect(confirmation.get_by_role("button", name="Discard and leave", exact=True)).to_be_visible()
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(confirmation).to_have_count(0)
    expect(page).to_have_url("http://thermal.test/appliance-settings/thermal")
    expect(page.locator('[data-field="heater_w"]')).to_have_value("2.5")
    assert state["posts"] == []


def test_energy_boiler_intents_do_not_replace_configuration(thermal_monitor_page):
    """Daily comfort and pause actions use individual intents while all model bindings remain intact."""
    page, state = thermal_monitor_page
    original = deepcopy(state["document"]["configuration"])
    expect(page.get_by_role("button", name="Add application", exact=True)).to_have_count(0)
    expect(page.locator('[data-field="volume_litres"]')).to_have_count(0)
    expect(
        page.get_by_role("link", name="Configure thermal applications in Appliances settings")
    ).to_have_attribute("href", "/appliance-settings/thermal")
    target = page.get_by_label("Comfort target (°C)", exact=True)
    target.fill("47.125")
    page.locator("#refresh-thermal-evidence").click()
    target.focus()
    expect(target).to_have_value("47.125")
    page.get_by_role("button", name="Pause thermal planning", exact=True).click()
    expect(page.get_by_role("button", name="Enable thermal planning", exact=True)).to_be_visible()
    target.focus()
    expect(target).to_have_value("47.125")
    page.get_by_role("button", name="Apply comfort target", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Request saved")
    assert state["intents"] == [
        {"device_id": thermal_fixture.STORE, "field": "enabled", "value": False},
        {"device_id": thermal_fixture.STORE, "field": "minimum_c", "value": 47.125},
    ]
    original["stores"][0].update(enabled=False, minimum_c=47.125)
    assert state["document"]["configuration"] == original
    assert state["posts"] == []


def test_rejected_operational_boiler_request_retains_input(thermal_monitor_page):
    """A rejected daily request shows its error and leaves actual configuration unchanged."""
    page, state = thermal_monitor_page
    state["reject"] = True
    page.get_by_label("Comfort target (°C)", exact=True).fill("49.125")
    page.get_by_role("button", name="Apply comfort target", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Thermal request rejected")
    target = page.get_by_label("Comfort target (°C)", exact=True)
    target.focus()
    expect(target).to_have_value("49.125")
    assert state["document"]["configuration"]["stores"][0]["minimum_c"] == 45
    assert state["posts"] == []


def test_late_thermal_evidence_cannot_undo_committed_intent(thermal_monitor_page):
    """A GET started before a successful pause must not restore the obsolete enabled state."""
    page, state = thermal_monitor_page
    delayed = []
    obsolete = deepcopy(state["document"])

    def hold(route):
        """Hold exactly one pre-intent response while later reads use current evidence."""
        if not delayed:
            delayed.append(route)
        else:
            route.fallback()

    page.route("http://thermal.test/v1/thermal", hold)
    page.get_by_role("button", name="Refresh evidence", exact=True).click()
    expect(page.get_by_role("button", name="Pause thermal planning", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Pause thermal planning", exact=True).click()
    expect(page.get_by_role("button", name="Enable thermal planning", exact=True)).to_be_visible()
    delayed[0].fulfill(json=obsolete)
    # Drain the obsolete fetch and its promise continuations before reading the DOM.
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    expect(page.get_by_role("button", name="Enable thermal planning", exact=True)).to_be_visible()
    assert state["document"]["devices"][0]["enabled"] is False


def _add_loft_boiler(document):
    """Expose a separate archived plan, readings and configuration for a second boiler."""
    second_id = "00000000-0000-4000-8000-000000000102"
    second = deepcopy(document["devices"][0])
    second.update(
        id=second_id,
        name="Loft boiler",
        energy_entity="sensor.loft_boiler_energy",
        temperature_entity="sensor.loft_boiler_temperature",
        power_entity="sensor.loft_boiler_power",
        heater_w=3000,
        minimum_c=52.125,
        enabled=False,
    )
    second["actual"].update(temperature_c=61.75, power_w=3000)
    for interval in second["planned"]:
        interval.update(power_w=3000, end_c=63.5)
    configuration = deepcopy(document["configuration"]["stores"][0])
    configuration.update(
        id=second_id,
        energy_entity="sensor.loft_boiler_energy",
        temperature_entity="sensor.loft_boiler_temperature",
        power_entity="sensor.loft_boiler_power",
        heater_w=3000,
        minimum_c=52.125,
        enabled=False,
    )
    document["energy_consumers"].append(
        {
            "entity_id": "sensor.loft_boiler_energy",
            "name": "Loft boiler",
            "power_entity": "sensor.loft_boiler_power",
            "upstream": None,
        }
    )
    for entity_id, device_class, unit in (
        ("sensor.loft_boiler_temperature", "temperature", "°C"),
        ("sensor.loft_boiler_power", "power", "W"),
    ):
        document["catalogue"]["entities"].append(
            {
                "entity_id": entity_id,
                "name": device_class.capitalize(),
                "device_name": "Loft boiler",
                "device_class": device_class,
                "unit": unit,
            }
        )
    document["devices"].append(second)
    document["configuration"]["stores"].append(configuration)
    return second_id


@pytest.mark.parametrize("failed_refresh", [False, True])
def test_selecting_boiler_aligns_controls_evidence_and_intents_before_refresh(
    thermal_monitor_page, failed_refresh
):
    """Two distinct boiler snapshots must switch synchronously even when refreshing is delayed or fails."""
    page, state = thermal_monitor_page
    second_id = _add_loft_boiler(state["document"])
    page.get_by_role("button", name="Refresh evidence", exact=True).click()
    expect(page.locator("#thermal-store-select option")).to_have_count(2)
    requests = []
    delayed_document = deepcopy(state["document"])

    def refresh(route):
        """Delay or reject only the selection read. Subsequent intent evidence uses current state."""
        if not requests:
            requests.append(route)
            if failed_refresh:
                route.fulfill(status=503, body="Thermal refresh unavailable")
        else:
            route.fallback()

    page.route("http://thermal.test/v1/thermal", refresh)
    page.get_by_label("Comfort target (°C)", exact=True).fill("49.625")
    page.locator("#thermal-store-select").focus()
    page.locator("#thermal-store-select").select_option(second_id)
    expect(page.locator("#thermal-title")).to_have_text("Loft boiler")
    expect(page.get_by_label("Comfort target (°C)", exact=True)).to_have_value("52.1")
    expect(page.get_by_role("button", name="Enable thermal planning", exact=True)).to_be_enabled()
    expect(page.locator("#thermal-evidence")).to_contain_text("Measured temperature: 61.8 °C")
    expect(page.locator("#thermal-evidence")).to_contain_text("Measured heater power: 3.00 kW")
    assert page.locator("#thermal-plan-chart").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets[0].data.map(point => point.y)"
    ) == [3, 3, 3]
    if failed_refresh:
        expect(page.locator("#status")).to_have_text("Thermal refresh unavailable")
    page.get_by_role("button", name="Apply comfort target", exact=True).click()
    expect(page.get_by_role("button", name="Enable thermal planning", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Enable thermal planning", exact=True).click()
    expect(page.get_by_role("button", name="Pause thermal planning", exact=True)).to_be_enabled()
    assert state["intents"] == [
        {"device_id": second_id, "field": "minimum_c", "value": 52.125},
        {"device_id": second_id, "field": "enabled", "value": True},
    ]
    assert state["document"]["configuration"]["stores"][0]["minimum_c"] == 45
    assert state["document"]["devices"][0]["enabled"] is True
    if not failed_refresh:
        with page.expect_response(
            lambda response: response.url == "http://thermal.test/v1/thermal"
        ):
            requests[0].fulfill(json=delayed_document)
        page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        expect(
            page.get_by_role("button", name="Pause thermal planning", exact=True)
        ).to_be_enabled()
    expect(page.locator("#thermal-title")).to_have_text("Loft boiler")


def test_comfort_reset_restores_cached_target_when_refresh_fails(thermal_monitor_page):
    """Reset restores the saved comfort value immediately. A failed read cannot leave a hidden draft ready to submit."""
    page, state = thermal_monitor_page
    target = page.get_by_label("Comfort target (°C)", exact=True)
    target.fill("49.125")
    page.route(
        "http://thermal.test/v1/thermal",
        lambda route: route.fulfill(status=503, body="Thermal refresh unavailable"),
    )
    page.get_by_role("button", name="Use current target", exact=True).click()
    expect(target).to_have_value("45.0")
    expect(page.locator("#status")).to_have_text("Thermal refresh unavailable")
    page.unroute("http://thermal.test/v1/thermal")
    page.get_by_role("button", name="Apply comfort target", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Request saved")
    assert state["intents"] == [
        {"device_id": thermal_fixture.STORE, "field": "minimum_c", "value": 45}
    ]


def test_add_buffer_selects_cop_sensors_and_preserves_fixed_fallbacks(thermal_page):
    """Add a linked buffer through Settings and save both Home Assistant COP choices."""
    page, state = thermal_page
    document = state["document"]
    _add_room_catalogue(document)
    application_id = "00000000-0000-4000-8000-000000000500"
    document["configuration"]["applications"] = [
        {
            "id": application_id,
            "kind": "space_heating",
            "name": "Living room",
            "area_id": "living",
            "climate_entity": "climate.living",
            "maximum_preheat_c": 0.5,
            "sources": [
                {
                    "energy_entity": "sensor.living_airco",
                    "allow_scheduling": True,
                    "full_load_power_w": 1200,
                }
            ],
        }
    ]
    document["catalogue"]["entities"].extend(
        [
            {
                "entity_id": "sensor.buffer_water",
                "name": "Buffer water",
                "device_class": "temperature",
                "unit": "°C",
            },
            {"entity_id": "sensor.direct_cop", "name": "Direct heating average"},
            {"entity_id": "sensor.charge_cop", "name": "Buffer charging average"},
        ]
    )
    page.reload()
    page.get_by_role("button", name="Add application", exact=True).click()
    page.get_by_label("Application type", exact=True).select_option(
        label="Space heating buffer (Beta)"
    )
    page.locator("#thermal-buffer-owner").select_option(application_id)
    page.get_by_role("button", name="Continue", exact=True).click()
    pick_sensor(
        page,
        "Buffer water temperature",
        "sensor.buffer_water",
        search="buffer_water",
    )
    for field, value in {
        "volume_litres": "500",
        "minimum_c": "35",
        "maximum_c": "55",
        "delivery_w": "3000",
        "direct_cop": "3.5",
        "charge_cop": "2.5",
    }.items():
        page.locator(f'[data-field="buffer-{field}"]').fill(value)
    for label in ("Direct heating COP sensor", "Buffer charging COP sensor"):
        _, dialog = open_sensor_picker(page, label)
        with page.expect_response(
            lambda response: (
                urlsplit(response.url).path == "/v1/ha/source-choices/thermal"
                and response.request.method == "POST"
            )
        ) as refresh:
            dialog.get_by_role("button", name="Refresh", exact=True).click()
        assert refresh.value.ok
        expect(dialog).to_be_hidden()
        expect(page.locator('[data-field="buffer-volume_litres"]')).to_have_value("500")
    pick_sensor(page, "Direct heating COP sensor", "sensor.direct_cop", search="direct_cop")
    pick_sensor(page, "Buffer charging COP sensor", "sensor.charge_cop", search="charge_cop")
    page.get_by_label("Allow buffer scheduling", exact=True).check()
    room_scheduling = page.get_by_label("Allow scheduling", exact=True)
    room_scheduling.uncheck()
    expect(page.get_by_label("Electrical input at full load (W)", exact=True)).to_have_count(0)
    expect(page.locator('[data-field="buffer-volume_litres"]')).to_have_value("500")
    expect(page.locator('[data-field="buffer-minimum_c"]')).to_have_value("35")
    room_scheduling.check()
    expect(page.get_by_label("Electrical input at full load (W)", exact=True)).to_have_value("1200")
    evidence = Path("results/ci")
    evidence.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(evidence / f"thermal-buffer-edit-{page.viewport_size['width']}.png"),
        full_page=True,
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#thermal-type")).to_have_text("Space heating buffer (Beta)")
    saved = document["configuration"]["applications"][0]["buffer"]
    assert saved["enabled"] is True
    assert (saved["direct_cop_entity"], saved["charge_cop_entity"]) == (
        "sensor.direct_cop",
        "sensor.charge_cop",
    )
    assert (saved["direct_cop"], saved["charge_cop"]) == (3.5, 2.5)


def test_buffer_monitor_preserves_plan_disclosure_when_refreshed(thermal_monitor_page):
    """Show retained mode evidence separately from measured water temperature."""
    page, state = thermal_monitor_page
    state["document"]["applications"] = [
        {
            "id": "test-buffer",
            "name": "Living room",
            "buffer": {"enabled": True},
            "actual": {"buffer_temperature_c": 48},
            "buffer_plan": [
                {"start": "2026-10-25T00:15:00Z", "mode": "charge_buffer", "end_c": 49},
                {"start": "2026-10-25T01:15:00Z", "mode": "use_buffer", "end_c": 47.5},
                {"start": "2026-10-25T01:30:00Z", "mode": "direct_heating", "end_c": 47.4},
            ],
        }
    ]
    refresh = page.get_by_role("button", name="Refresh evidence", exact=True)
    refresh.click()
    card = page.locator("#space-heating-buffers article")
    expect(card.get_by_role("heading")).to_have_text("Living room: Space heating buffer (Beta)")
    expect(card.get_by_text("Measured buffer temperature: 48.0 °C")).to_be_visible()
    summary = card.get_by_text("Planned buffer operation")
    summary.focus()
    summary.press("Space")
    expect(card.get_by_text("Use buffer", exact=False)).to_be_visible()
    state["document"]["applications"][0]["actual"]["buffer_temperature_c"] = 47
    page.evaluate("document.getElementById('refresh-thermal-evidence').click()")
    expect(card.get_by_text("Measured buffer temperature: 47.0 °C")).to_be_visible()
    expect(card.get_by_text("Use buffer", exact=False)).to_be_visible()
    expect(summary).to_be_focused()
    expect(card.get_by_text("(1 of 2): Charge buffer", exact=False)).to_be_visible()
    expect(card.get_by_text("(2 of 2): Use buffer", exact=False)).to_be_visible()
    evidence = Path("results/ci")
    evidence.mkdir(parents=True, exist_ok=True)
    card.screenshot(
        path=str(evidence / f"thermal-buffer-monitor-{page.viewport_size['width']}.png")
    )
