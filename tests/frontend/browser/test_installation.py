"""Responsive app-owned setup against real authenticated API/storage, without physical devices."""

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    assert_floating_save_bar,
    connect,
    discover,
    edit_strategy,
    finish,
    grid,
    installation_area,
    physical_plan,
    read_settings,
    set_solar_inverter_id,
    sign_in,
    wait_for_product_reads,
)
from tests.frontend.browser.sensor_picker import choose_sensor_in_dialog, open_sensor_picker


def _discovered_installation_devices(page, url, kind, count, *, publish=True):
    """Provide distinct Energy-owned meters and complete battery metadata without physical hardware."""
    body = discover(page, url, publish=False)
    hints = body["suggestions"]

    def entity(identity, unit, device_class):
        """Add independently named synthetic metadata using the actual catalogue wire shape."""
        body["entities"].append(
            {
                "entity_id": identity,
                "name": identity,
                "device_id": "",
                "unit": unit,
                "device_class": device_class,
                "state_class": "total_increasing" if device_class == "energy" else "measurement",
            }
        )

    entity("sensor.outgoing", "kWh", "energy")
    hints["grid_export"] = "sensor.outgoing"
    hints["terms"].append({"entity_id": "sensor.outgoing", "sign": -1})
    for index in range(count):
        if kind == "solar":
            identity = f"sensor.solar_{index:02}"
            entity(identity, "kWh", "energy")
            hints["solar_sources"].append(identity)
            hints["terms"].append({"entity_id": identity, "sign": 1})
            hints["solar_configurations"].append(
                {
                    "entity_id": identity,
                    "providers": [],
                    "issue": "solar_configuration_not_available",
                }
            )
            hints["solar"] = True
        else:
            battery = {"capacity_kwh": 10}
            for field, unit, device_class in (
                ("energy_entity", "kWh", "energy"),
                ("charge_energy_entity", "kWh", "energy"),
                ("soc_entity", "%", "battery"),
                ("power_entity", "W", "power"),
            ):
                identity = f"sensor.battery_{index:02}_{field}"
                entity(identity, unit, device_class)
                battery[field] = identity
            hints["batteries"].append(battery)
            hints["soc"].append(battery["soc_entity"])
            hints["terms"].extend(
                {"entity_id": battery[field], "sign": sign}
                for field, sign in (("energy_entity", 1), ("charge_energy_entity", -1))
            )
    if publish:
        _publish_installation_catalogue(page, url, body)
    return body


def _publish_installation_catalogue(page, url, body):
    """Publish a synthetic catalogue to the real setup service."""
    response = page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": "Bearer " + TOKEN}, data=body
    )
    assert response.ok, f"Synthetic catalogue request failed (HTTP {response.status})"


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_saved_home_assistant_actions_keep_preferences_in_the_area_selector(app_page):
    """Saving removes wizard shortcuts while refresh and both preference areas remain usable on desktop/mobile and ingress."""
    page, url = app_page
    page.clock.install()
    discover(page, url)
    ingress = "/api/hassio_ingress/" in url
    if ingress:
        page.reload()
        page.get_by_role("button", name="Continue", exact=True).click()
    else:
        connect(page)
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    expect(page.get_by_role("button", name="Planning strategy", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Price sources", exact=True)).to_be_visible()
    page.get_by_role("button", name="Continue", exact=True).click()
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    original = read_settings(page, url)

    for reloaded in (False, True):
        if reloaded:
            page.reload()
            if ingress:
                expect(page.locator("#installation-shell")).to_be_visible()
            else:
                connect(page)
        installation_area(page, -1)
        expect(page.get_by_role("button", name="Planning strategy", exact=True)).to_be_hidden()
        expect(page.get_by_role("button", name="Price sources", exact=True)).to_be_hidden()
        refresh = page.get_by_role("button", name="Refresh Home Assistant data", exact=True)
        expect(refresh).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith("/v1/setup?refresh=1")):
            refresh.click()
        # The initial refresh installs the poll after the response has been processed.
        expect(page.locator("#status")).to_contain_text("Refreshing Home Assistant configuration")
        discover(page, url)
        page.clock.fast_forward(5100)
        expect(page.locator("#ha-installation-state")).to_have_text("Connected")
        installation_area(page, -1)
        summary = page.locator("#ha-installation-summary")
        expect(summary).to_contain_text(
            "Separately modeled appliance consumption is excluded from household background demand to prevent double counting."
        )
        expect(summary).not_to_contain_text("Devices removed from Energy")
        expect(refresh).to_be_enabled()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if not reloaded:
            screenshots = Path("results/ci")
            screenshots.mkdir(parents=True, exist_ok=True)
            context = "ingress" if ingress else "standalone"
            page.locator('[data-step="-1"]').screenshot(
                path=str(
                    screenshots
                    / f"home-assistant-actions-{context}-{page.viewport_size['width']}.png"
                ),
            )
        installation_area(page, 4)
        expect(page.get_by_role("heading", name="Planning strategy", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_enabled()
        installation_area(page, 5)
        expect(page.locator("#price-sources")).to_be_visible()
        assert read_settings(page, url)["installation"] == original["installation"]


def _configure_summary_capacities(page, url, battery_count, shared_converter):
    """Save the detected solar and battery ratings that the Installation summary will display."""
    metadata = _discovered_installation_devices(page, url, "battery", battery_count)
    metadata["suggestions"]["solar"] = True
    metadata["suggestions"]["solar_sources"] = ["sensor.roof"]
    metadata["suggestions"]["solar_configurations"] = [
        {"entity_id": "sensor.roof", "providers": [], "issue": "solar_configuration_not_available"}
    ]
    metadata["suggestions"]["terms"].append({"entity_id": "sensor.roof", "sign": 1})
    metadata["suggestions"]["batteries"][0]["capacity_kwh"] = 32
    if battery_count == 2:
        metadata["suggestions"]["batteries"][1]["capacity_kwh"] = 8
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": "Bearer " + TOKEN}, data=metadata
    ).ok
    if urlsplit(url).path:
        page.reload()
        page.get_by_role("button", name="Continue", exact=True).click()
    else:
        connect(page)
    grid(page)
    solar = page.locator("#solar-rows > fieldset").first
    solar.get_by_label("Panel capacity (kWp)", exact=True).fill("16.5")
    solar.get_by_label("Inverter AC rating (kW)", exact=True).fill("6")
    if shared_converter:
        set_solar_inverter_id(solar, "summary-converter")
        solar.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Continue", exact=True).click()
    ratings = [("6", "8", "6", "10"), ("4", "2", "4", "25")]
    for index, (charge, discharge, inverter, reserve) in enumerate(ratings[:battery_count]):
        page.locator("#installation-battery").select_option(str(index))
        editor = page.locator("#battery-rows > fieldset").nth(index)
        editor.get_by_label("Maximum charge power (kW)", exact=True).fill(charge)
        editor.get_by_label("Maximum discharge power (kW)", exact=True).fill(discharge)
        if shared_converter:
            editor.get_by_label("Solar connection", exact=True).select_option("summary-converter")
        else:
            editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill(inverter)
        editor.get_by_label("Minimum state of charge (%)", exact=True).fill(reserve)
    finish(page)


def _capture_installation_summary(page, summary, battery_count, state):
    """Capture the actual capacity card with room for its sticky toolbar."""
    if battery_count != 1:
        return
    screenshots = Path("results/ci/installation-summary")
    screenshots.mkdir(parents=True, exist_ok=True)
    viewport = page.viewport_size
    page.set_viewport_size({"width": viewport["width"], "height": 2000})
    try:
        summary.locator("..").screenshot(path=str(screenshots / f"{state}-{viewport['width']}.png"))
    finally:
        page.set_viewport_size(viewport)


def _assert_unsaved_battery_capacity(page, url, battery_count, reserve, power, saved):
    """Check precise, empty and invalid draft fields without accepting a settings write."""
    installation_area(page, 2, edit=True)
    page.locator("#installation-battery").select_option("0")
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Minimum state of charge (%)", exact=True).fill("10.03")
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("0")
    expect(power.locator("dd").first).to_have_text("0 kW" if battery_count == 1 else "4 kW")
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("")
    expect(power.locator("dd").first).to_have_text("Not configured")
    expect(reserve.locator(".capacity-detail")).to_have_text(
        "3.21 kWh reserved" if battery_count == 1 else "5.21 kWh reserved"
    )
    editor.get_by_label("Minimum state of charge (%)", exact=True).fill("0")
    expect(reserve.locator("strong")).to_have_text("0.0%" if battery_count == 1 else "Per battery")
    expect(reserve.locator(".capacity-detail")).to_have_text(
        "0 kWh reserved" if battery_count == 1 else "2 kWh reserved"
    )
    expect(page.locator("#installation-capacity-note")).to_contain_text(
        "Unsaved configuration values"
    )
    editor.get_by_label("Minimum state of charge (%)", exact=True).fill("101")
    expect(reserve.locator("strong")).to_have_text("Not configured")
    expect(reserve.locator(".capacity-detail")).to_have_text("Reserved energy not configured")
    assert read_settings(page, url)["installation"] == saved["installation"]
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(power.locator("dd")).to_have_text(
        ["6 kW", "8 kW"] if battery_count == 1 else ["10 kW", "10 kW"]
    )


@pytest.mark.parametrize("battery_count,shared_converter", [(1, False), (2, False), (2, True)])
@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 768, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_installation_summary_totals_reserves_power_and_goal_without_saving_drafts(
    app_page, battery_count, shared_converter
):
    """The summary separates battery limits, exact reserve energy and draft goals while save/cancel/reload preserve actual settings."""
    page, url = app_page
    _configure_summary_capacities(page, url, battery_count, shared_converter)
    summary = page.locator("#installation-capacities")
    reserve = summary.get_by_role("group", name="Planning reserve summary", exact=True)
    power = summary.get_by_role("group", name="Battery power summary", exact=True)
    goal = summary.get_by_role("group", name="Optimization goal summary", exact=True)
    expect(reserve.locator("strong")).to_have_text("10.0%" if battery_count == 1 else "Per battery")
    expect(reserve.locator(".capacity-detail")).to_have_text(
        "3.2 kWh reserved" if battery_count == 1 else "5.2 kWh reserved"
    )
    expect(power.locator("dd")).to_have_text(
        ["6 kW", "8 kW"] if battery_count == 1 else ["10 kW", "10 kW"]
    )
    expect(goal.locator("strong")).to_have_text("Minimize cost")
    expect(page.locator("#installation-capacity-note")).to_contain_text(
        "Battery power totals are before converter limits"
    )
    assert power.locator("dt").evaluate_all("""terms => terms.every(term => {
        const range = document.createRange(); range.selectNodeContents(term);
        const label = range.getBoundingClientRect();
        range.selectNodeContents(term.nextElementSibling);
        const value = range.getBoundingClientRect();
        return label.right <= value.left + 1 || label.bottom <= value.top + 1 || value.bottom <= label.top + 1;
    })""")
    last_metric = power.bounding_box()
    goal_bounds = goal.bounding_box()
    connection = summary.get_by_role("group", name="Grid connection summary", exact=True)
    assert goal_bounds["width"] == pytest.approx(connection.bounding_box()["width"], abs=1)
    assert goal_bounds["y"] == pytest.approx(last_metric["y"], abs=1)
    assert goal_bounds["x"] >= last_metric["x"] + last_metric["width"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    _capture_installation_summary(page, summary, battery_count, "saved")
    saved = read_settings(page, url)
    _assert_unsaved_battery_capacity(page, url, battery_count, reserve, power, saved)
    installation_area(page, 4, edit=True)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    expect(goal.locator("strong")).to_have_text("Minimize consumption")
    expect(page.locator("#installation-capacity-note")).to_contain_text(
        "Unsaved configuration values"
    )
    _capture_installation_summary(page, summary, battery_count, "draft")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(goal.locator("strong")).to_have_text("Minimize cost")
    installation_area(page, 4, edit=True)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Planning strategy saved")
    page.reload()
    connect(page)
    expect(goal.locator("strong")).to_have_text("Minimize consumption")
    assert read_settings(page, url)["installation"] == saved["installation"]


def test_installation_summary_keeps_unknown_goal_and_configuration_unavailable(app_page):
    """Missing HA configuration and a failed strategy read never invent zero capacities or a selected goal."""
    page, url = app_page
    page.clock.install()
    page.route("**/v1/strategy", lambda route: route.fulfill(status=503))
    page.goto(url + "/setup")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#installation-shell")).to_be_visible()
    summary = page.locator("#installation-capacities")
    expect(summary.locator("strong")).to_have_text(["Unavailable"] * 5)
    expect(summary.get_by_role("group", name="Battery power summary", exact=True)).to_have_count(0)
    expect(summary.get_by_role("group", name="Planning reserve summary", exact=True)).to_have_count(
        0
    )


def test_shared_solar_inverter_keeps_its_phase_after_the_first_source_leaves(app_page):
    """Edit a shared converter phase and save it from the remaining source."""
    page, url = app_page
    _discovered_installation_devices(page, url, "solar", 2)
    connect(page)
    page.get_by_label("Grid connection type", exact=True).select_option("3")
    grid(page)
    selector = page.locator("#installation-solar")
    rows = page.locator("#solar-rows > fieldset")
    first, second = rows.nth(0), rows.nth(1)
    first.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
    first.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
    first.get_by_label("Inverter phase", exact=True).select_option("L2")
    shared_id = first.locator("[data-inverter-connection]").input_value()
    selector.select_option("1")
    second.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
    second.locator("[data-inverter-connection]").select_option(shared_id)
    selector.select_option("0")
    first.get_by_label("Inverter phase", exact=True).select_option("L3")
    first.locator("[data-inverter-connection]").select_option(label="Use a separate inverter")
    first.get_by_label("Inverter phase", exact=True).select_option("L1")
    selector.select_option("1")
    expect(second.get_by_label("Inverter phase", exact=True)).to_have_value("L3")

    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["solar"]["inverters"]
    assert {row["inverter_id"]: row["phase"] for row in saved}[shared_id] == "L3"


def test_solar_inverter_phase_is_saved_and_revalidated(app_page):
    """Persist real inverter wiring across a reload and a subsequent edit."""
    page, url = app_page
    _discovered_installation_devices(page, url, "solar", 1)
    connect(page)
    page.get_by_label("Grid connection type", exact=True).select_option("3")
    grid(page)
    page.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
    page.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
    page.get_by_label("Inverter phase", exact=True).select_option("L2")
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)
    assert saved["solar"]["inverters"][0]["phase"] == "L2"
    incompatible = {**saved["installation"], "connection_phases": 1}
    response = page.request.post(
        url + "/v1/installation/preview",
        headers={"Authorization": f"Bearer {TOKEN}"},
        data=incompatible,
    )
    assert response.status == 400
    assert read_settings(page, url)["installation"]["connection_phases"] == 3

    page.reload()
    connect(page)
    installation_area(page, 1, edit=True)
    phase = page.get_by_label("Inverter phase", exact=True)
    expect(phase).to_have_value("L2")
    expect(phase.locator("option")).to_have_text(
        [
            "Not set (total limit only)",
            "Three-phase",
            "Single-phase on L1",
            "Single-phase on L2",
            "Single-phase on L3",
        ]
    )
    page.evaluate("window.scrollTo(0, 0)")
    width = page.viewport_size["width"]
    page.screenshot(path=f"results/ci/phase-inverter-l2-{width}.png", full_page=True)
    phase.select_option("3")
    page.screenshot(path=f"results/ci/phase-inverter-three-{width}.png", full_page=True)
    phase.select_option("L3")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Installation saved.")
    assert read_settings(page, url)["solar"]["inverters"][0]["phase"] == "L3"


def test_installation_summary_rejects_partial_solar_total_after_last_panel_removal(app_page):
    """A meter with no remaining panel group makes both totals unknown and cannot change saved geometry."""
    page, url = app_page
    _discovered_installation_devices(page, url, "solar", 2)
    connect(page)
    grid(page)
    for index, capacity in enumerate(("3", "5")):
        page.locator("#installation-solar").select_option(str(index))
        source = page.locator("#solar-rows > fieldset").nth(index)
        source.get_by_label("Panel capacity (kWp)", exact=True).fill(capacity)
        source.get_by_label("Inverter AC rating (kW)", exact=True).fill(capacity)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    original = read_settings(page, url)
    capacity = (
        page.locator("#installation-capacities")
        .get_by_role("group", name="Panel capacity summary", exact=True)
        .locator("strong")
    )
    expect(capacity).to_have_text("8 kWp")
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("1")
    source = page.locator("#solar-rows > fieldset").nth(1)
    source.get_by_role("button", name="Remove panel group", exact=True).click()
    expect(source.locator(".solar-panel")).to_have_count(0)
    complete_source = page.locator("#solar-rows > fieldset").first
    expect(complete_source.get_by_label("Panel capacity (kWp)", exact=True)).to_have_value("3")
    assert (capacity.inner_text(), page.locator("#review-solar").inner_text()) == (
        "Not configured",
        "2 sources: Not configured",
    )
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#status")).to_contain_text(
        "Add at least one panel group for this production meter"
    )
    assert read_settings(page, url)["solar"] == original["solar"]
    assert read_settings(page, url)["installation"] == original["installation"]
    source.get_by_role("button", name="Add panel group", exact=True).click()
    source.get_by_label("Panel capacity (kWp)", exact=True).fill("5")
    source.get_by_label("Tilt (°)", exact=True).fill("35")
    source.get_by_label("Azimuth (° clockwise from north)", exact=True).fill("180")
    expect(capacity).to_have_text("8 kWp")
    expect(page.locator("#review-solar")).to_have_text("2 sources: 8 kWp")
    page.get_by_role("button", name="Cancel", exact=True).click()
    panel_summary = page.locator("#installation-summary .solar-panel-summary")
    expect(panel_summary.get_by_role("heading", name="Panel group 1", exact=True)).to_be_visible()
    capacity_fact = panel_summary.locator("div").filter(has_text="Panel capacity (kWp)")
    expect(capacity_fact.get_by_role("definition")).to_have_text("5")
    assert read_settings(page, url)["solar"] == original["solar"]
    assert read_settings(page, url)["installation"] == original["installation"]


def test_grid_feed_in_permission_uses_the_persisted_export_limit(app_page):
    """Desktop/mobile save zero export, restore it on reload and require a confirmed limit when enabling again."""
    page, url = app_page
    discover(page, url)
    connect(page)
    page.get_by_label("Grid connection type", exact=True).select_option("1")
    permission = page.get_by_label("Allow grid feed-in", exact=True)
    export = page.get_by_label("Maximum grid export (kW)", exact=True)
    expect(permission).to_be_checked()
    expect(export).to_be_enabled()
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("5")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    export.fill("5")
    permission.uncheck()
    expect(export).to_be_disabled()
    expect(export).to_have_value("0")
    expect(page.locator("#feed-in-warning")).to_be_visible()
    expect(page.locator("#feed-in-warning")).to_contain_text("no feasible plan")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    screenshots = Path("results/ci/installation-export")
    screenshots.mkdir(parents=True, exist_ok=True)

    def capture(name, selector):
        """Capture the actual settings card without a scrolled mobile header covering its controls."""
        page.evaluate("window.scrollTo(0, 0)")
        page.screenshot(
            path=str(screenshots / f"{name}-{page.viewport_size['width']}.png"),
            full_page=True,
            clip=page.locator(selector).bounding_box(),
        )

    capture("disabled", '[data-step="0"]')
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    assert read_settings(page, url)["installation"]["export_limit_w"] == 0
    expect(page.locator("#installation-capacities")).to_contain_text("0 kW")
    page.get_by_role("tab", name="Connection and household settings", exact=True).click()
    expect(page.locator("#installation-summary-content")).to_contain_text("Allow grid feed-inOff")
    expect(page.locator("#installation-summary-content").get_by_role("note")).to_contain_text(
        "no feasible plan"
    )
    capture("saved", "#installation-summary")
    page.reload()
    connect(page)
    installation_area(page, 0, edit=True)
    expect(permission).not_to_be_checked()
    expect(export).to_be_disabled()
    permission.check()
    expect(export).to_be_enabled()
    expect(export).to_have_value("")
    assert export.evaluate("element => element.validity.valueMissing")
    before = read_settings(page, url)
    writes = []

    def record_configuration_write(request):
        """Observe real preview and configuration requests without replacing the API."""
        if request.method in ("POST", "PUT") and urlsplit(request.url).path in (
            "/v1/setup/preview",
            "/v1/installation",
            "/v1/solar",
            "/v1/demand",
        ):
            writes.append(request.url)

    page.on("request", record_configuration_write)
    save = page.get_by_role("button", name="Save installation", exact=True)
    expect(save).to_be_enabled()
    save.click()
    page.evaluate("() => window.__oepProductReadsIdle()")
    assert writes == []
    after = read_settings(page, url)
    for section in ("installation", "solar", "demand"):
        assert after[section] == before[section]
    expect(permission).to_be_checked()
    expect(export).to_be_enabled()
    expect(export).to_have_value("")
    assert export.evaluate("element => element.validity.valueMissing")
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Complete the highlighted fields"
    )
    export.fill("2.5")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert read_settings(page, url)["installation"]["export_limit_w"] == 2500
    installation_area(page, 0, edit=True)
    permission.uncheck()
    permission.check()
    expect(export).to_have_value("2.5")
    permission.uncheck()
    page.get_by_role("button", name="Cancel", exact=True).click()
    installation_area(page, 0, edit=True)
    expect(permission).to_be_checked()
    expect(export).to_have_value("2.5")
    capture("enabled", '[data-step="0"]')


def test_explicit_zero_export_explains_effective_no_feed_in(app_page):
    """A manually entered zero warns immediately and in the saved summary, then reloads as feed-in off."""
    page, url = app_page
    discover(page, url)
    connect(page)
    page.get_by_label("Grid connection type", exact=True).select_option("1")
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("5")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    export = page.get_by_label("Maximum grid export (kW)", exact=True)
    expect(export).to_have_value("")
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_role("heading", name="Connection and household", exact=True)).to_be_visible()
    assert export.evaluate("element => element.validity.valueMissing")
    export.fill("5")
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    installation_area(page, 0, edit=True)
    permission = page.get_by_label("Allow grid feed-in", exact=True)
    expect(permission).to_be_checked()
    export.fill("0")
    expect(permission).to_be_checked()
    expect(page.locator("#feed-in-warning")).to_be_visible()
    expect(page.locator("#feed-in-warning")).to_contain_text("no feasible plan")
    screenshots = Path("results/ci/installation-export")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=str(screenshots / f"manual-zero-{page.viewport_size['width']}.png"),
        full_page=True,
        clip=page.locator('[data-step="0"]').bounding_box(),
    )
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert read_settings(page, url)["installation"]["export_limit_w"] == 0
    expect(page.locator("#installation-summary-content")).to_contain_text("Allow grid feed-inOff")
    expect(page.locator("#installation-summary-content").get_by_role("note")).to_contain_text(
        "no feasible plan"
    )
    page.reload()
    connect(page)
    installation_area(page, 0, edit=True)
    expect(permission).not_to_be_checked()
    expect(export).to_be_disabled()
    expect(export).to_have_value("0")


def _stage_zero_export_write_outcome(page, outcome):
    """Fail the selected save stage and optionally commit the write before dropping its acknowledgement."""
    if outcome == "strategy-failed":
        page.locator("#strategy").select_option("minimize consumption")
        page.route("**/v1/strategy", lambda route: route.fulfill(status=503))
    elif outcome in ("rejected", "uncertain"):

        def fail_installation_response(route):
            """Optionally commit the real write before losing its acknowledgement."""
            if route.request.method != "PUT":
                return route.continue_()
            if outcome == "uncertain":
                assert route.fetch().ok
            route.fulfill(status=503)

        page.route("**/v1/setup", fail_installation_response)


def _assert_zero_export_can_be_replaced(page, url, export, saved):
    """Prove an empty required export limit sends no write before a valid replacement is saved."""
    writes = []
    page.on(
        "request",
        lambda request: writes.append(request.url) if request.method in ("POST", "PUT") else None,
    )
    page.get_by_role("button", name="Save installation", exact=True).click()
    page.evaluate("() => window.__oepProductReadsIdle()")
    assert writes == []
    assert read_settings(page, url)["installation"] == saved["installation"]
    export.fill("2.5")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Installation saved.")
    assert read_settings(page, url)["installation"]["export_limit_w"] == 2500


@pytest.mark.parametrize("outcome", ["success", "rejected", "uncertain", "strategy-failed"])
def test_saved_zero_export_ends_the_unsaved_limit_cache(app_page, outcome):
    """Only a confirmed zero Installation write ends draft restoration, even if the later strategy write fails."""
    page, url = app_page
    discover(page, url)
    connect(page)
    page.get_by_label("Grid connection type", exact=True).select_option("1")
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("5")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    export = page.get_by_label("Maximum grid export (kW)", exact=True)
    permission = page.get_by_label("Allow grid feed-in", exact=True)
    export.fill("5")
    permission.uncheck()
    for _ in range(3):
        page.get_by_role("button", name="Continue", exact=True).click()
    _stage_zero_export_write_outcome(page, outcome)
    page.get_by_role("button", name="Save installation", exact=True).click()
    confirmed = outcome in ("success", "strategy-failed")
    if outcome == "success":
        expect(page.locator("#installation-save-state")).to_contain_text("Installation saved.")
        installation_area(page, 0, edit=True)
    else:
        expect(page.locator("#installation-save-state")).to_contain_text("Your edits are retained")
        page.get_by_role("button", name="Connection", exact=True).click()
    saved = read_settings(page, url)
    if outcome == "rejected":
        assert saved["installation"] is None
    else:
        assert saved["installation"]["export_limit_w"] == 0
    permission.check()
    expect(export).to_have_value("" if confirmed else "5")
    expect(export).to_be_enabled()
    if confirmed:
        assert export.evaluate("element => element.validity.valueMissing")
        if outcome == "success":
            _assert_zero_export_can_be_replaced(page, url, export, saved)


def test_battery_calibration_is_opt_in_and_survives_explicit_save(app_page):
    """Desktop/mobile can enable defaults, save a different interval and discard an unsaved disable."""
    page, url = app_page
    _discovered_installation_devices(page, url, "battery", 1)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")
    toggle = editor.get_by_label("Periodic battery calibration", exact=True)
    window_note = editor.get_by_text("Planning starts 24 hours before the target", exact=False)
    expect(toggle).not_to_be_checked()
    expect(window_note).to_be_hidden()
    expect(editor.get_by_label("Calibration interval (days)", exact=True)).not_to_be_visible()
    expect(editor.get_by_label("Calibration interval (days)", exact=True)).to_be_disabled()
    toggle.check()
    expect(window_note).to_be_visible()
    expect(editor.get_by_label("Calibration interval (days)", exact=True)).to_have_value("14")
    expect(editor.get_by_label("Calibration interval (days)", exact=True)).to_be_enabled()
    expect(editor.get_by_label("Calibration hold (hours)", exact=True)).to_have_value("3")
    interval = editor.get_by_label("Calibration interval (days)", exact=True)
    interval.fill("181")
    assert interval.evaluate("element => element.validity.rangeOverflow")
    interval.fill("180")
    editor.get_by_label("Calibration hold (hours)", exact=True).fill("2.5")
    toggle.uncheck()
    toggle.check()
    expect(interval).to_have_value("180")
    expect(editor.get_by_label("Calibration hold (hours)", exact=True)).to_have_value("2.5")
    finish(page)
    saved = read_settings(page, url)["installation"]["batteries"][0]
    assert saved["calibration_enabled"] is True
    assert saved["calibration_interval_days"] == 180
    assert saved["calibration_hold_hours"] == 2.5
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    expect(toggle).to_be_checked()
    expect(editor.get_by_label("Calibration interval (days)", exact=True)).to_have_value("180")
    screenshots = Path("results/ci/battery-calibration")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(screenshots / f"installation-{page.viewport_size['width']}.png"), full_page=True
    )
    toggle.evaluate("element => element.closest('label').scrollIntoView({block: 'start'})")
    page.evaluate("window.scrollBy(0, -130)")
    page.screenshot(path=str(screenshots / f"calibration-{page.viewport_size['width']}.png"))
    toggle.uncheck()
    page.get_by_role("button", name="Cancel", exact=True).click()
    installation_area(page, 2, edit=True)
    expect(toggle).to_be_checked()
    toggle.uncheck()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Refreshing Home Assistant measurements before recalculating."
    )
    page.screenshot(path=str(screenshots / f"saved-refresh-{page.viewport_size['width']}.png"))
    disabled = read_settings(page, url)["installation"]["batteries"][0]
    assert disabled["calibration_enabled"] is False
    assert disabled["calibration_interval_days"] == 180
    assert disabled["calibration_hold_hours"] == 2.5


@pytest.mark.parametrize("app_site", ["calibration_overdue_hold"], indirect=True)
def test_calibration_shows_passed_target_and_active_hold(app_page):
    """Desktop/mobile retain both target and active-hold guidance from a real restored ledger."""
    page, url = app_page
    assert read_settings(page, url)["installation"]["batteries"][0]["calibration_enabled"] is True
    _discovered_installation_devices(page, url, "battery", 1)
    assert read_settings(page, url)["installation"]["batteries"][0]["calibration_enabled"] is True
    connect(page)
    installation_area(page, 2)
    status = page.locator(".calibration-status:visible")
    expect(status).to_contain_text("Target passed at")
    expect(status).to_contain_text("Holding until")
    expect(status).to_contain_text("valid measurements are still required")
    status.scroll_into_view_if_needed()
    screenshots = Path("results/ci/calibration-overdue-hold")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(screenshots / f"calibration-overdue-{page.viewport_size['width']}.png")
    )


@pytest.mark.parametrize(
    "calibration_field_label,invalid_draft",
    [("Calibration interval (days)", ""), ("Calibration hold (hours)", "25")],
)
def test_disabled_calibration_can_save_after_invalid_enabled_draft(
    app_page, calibration_field_label, invalid_draft
):
    """An invalid calibration draft must not block native Save after opting out, including after reload."""
    page, url = app_page
    _discovered_installation_devices(page, url, "battery", 1)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")
    editor.get_by_label("Periodic battery calibration", exact=True).check()
    finish(page)
    installation_area(page, 2, edit=True)
    toggle = editor.get_by_label("Periodic battery calibration", exact=True)
    toggle.check()
    invalid = editor.get_by_label(calibration_field_label, exact=True)
    invalid.fill(invalid_draft)
    assert not invalid.evaluate("element => element.checkValidity()")
    toggle.uncheck()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["installation"]["batteries"][0]
    assert saved.get("calibration_enabled", False) is False
    page.reload()
    connect(page)
    installation_area(page, 2, edit=True)
    expect(toggle).not_to_be_checked()
    toggle.check()
    expect(editor.get_by_label("Calibration interval (days)", exact=True)).to_have_value("14")
    expect(editor.get_by_label("Calibration hold (hours)", exact=True)).to_have_value("3")


def _fill_detected_solar_devices(page):
    """Populate each of the seventeen detected solar rows and validate source selection."""
    selector = page.locator("#installation-solar")
    expect(selector.locator("option")).to_have_count(17)
    for index in range(17):
        selector.select_option(str(index))
        source = page.locator("#solar-rows > fieldset").nth(index)
        source.get_by_label("Panel capacity (kWp)", exact=True).fill("1")
        source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")


def _fill_detected_batteries(page):
    """Populate each of the seventeen detected batteries with valid physical limits."""
    selector = page.locator("#installation-battery")
    expect(selector.locator("option")).to_have_count(17)
    for index in range(17):
        selector.select_option(str(index))
        battery = page.locator("#battery-rows > fieldset").nth(index)
        battery.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
        battery.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
        battery.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")


def _assert_final_device_edit(page, url, saved, kind):
    """Check the final device write leaves other configurations untouched."""
    from copy import deepcopy

    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    edited = read_settings(page, url)
    if kind == "solar":
        assert edited["solar"]["sources"] == saved["solar"]["sources"]
        expected = deepcopy(saved["solar"]["inverters"])
        identity = saved["solar"]["sources"][16]["inverter_id"]
        next(inverter for inverter in expected if inverter["inverter_id"] == identity)[
            "ac_limit_w"
        ] = 3500
        assert edited["solar"]["inverters"] == expected
    else:
        expected = deepcopy(saved["installation"]["batteries"])
        expected[16]["charge_limit_w"] = 2250
        assert edited["installation"]["batteries"] == expected


@pytest.mark.parametrize("kind", ["solar", "battery"])
def test_seventeen_installation_devices_can_be_saved_reloaded_and_edited(app_page, kind):
    """Every one of seventeen Energy sources survives setup and a later edit of the final device."""
    page, url = app_page
    _discovered_installation_devices(page, url, kind, 17)
    connect(page)
    grid(page)
    if kind == "solar":
        _fill_detected_solar_devices(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    if kind == "battery":
        _fill_detected_batteries(page)
    finish(page)
    saved = read_settings(page, url)
    assert (
        len(saved["solar"]["sources"] if kind == "solar" else saved["installation"]["batteries"])
        == 17
    )
    page.reload()
    connect(page)
    installation_area(page, 1 if kind == "solar" else 2, edit=True)
    selector = page.locator("#installation-solar" if kind == "solar" else "#installation-battery")
    expect(selector.locator("option")).to_have_count(17)
    selector.select_option("16")
    if kind == "solar":
        page.locator("#solar-rows > fieldset").nth(16).get_by_label(
            "Inverter AC rating (kW)", exact=True
        ).fill("3.5")
    else:
        page.locator("#battery-rows > fieldset").nth(16).get_by_label(
            "Maximum charge power (kW)", exact=True
        ).fill("2.25")
    _assert_final_device_edit(page, url, saved, kind)


def test_seventeenth_manual_panel_group_can_be_added_saved_and_reloaded(app_page):
    """Seventeen independently identified planes retain geometry after creation, reload and editing."""
    page, url = app_page
    _discovered_installation_devices(page, url, "solar", 1)
    connect(page)
    grid(page)
    source = page.locator("#solar-rows > fieldset").first
    source.get_by_label("Panel capacity (kWp)", exact=True).fill("0.1")
    source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
    for index in range(1, 17):
        source.get_by_role("button", name="Add panel group", exact=True).click()
        group = source.locator(".solar-panel").nth(index)
        group.locator('[data-key="panel_name"]').fill(f"Plane {index + 1}")
        group.locator('[data-key="panel_capacity"]').fill("0.1")
        group.locator('[data-key="panel_azimuth"]').fill("180")
        group.locator('[data-key="panel_tilt"]').fill("35")
    expect(source.locator(".solar-panel")).to_have_count(17)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["solar"]["sources"][0]["panels"]
    assert len(saved) == 17
    assert len({panel["panel_id"] for panel in saved}) == 17
    assert sum(panel["capacity_w"] for panel in saved) == 1700
    page.reload()
    connect(page)
    installation_area(page, 1, edit=True)
    expect(source.locator(".solar-panel")).to_have_count(17)
    source.locator(".solar-panel").nth(16).locator('[data-key="panel_tilt"]').fill("40")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    edited = read_settings(page, url)["solar"]["sources"][0]["panels"]
    assert edited[:16] == saved[:16]
    assert edited[16] == {**saved[16], "tilt": 40}


@pytest.mark.parametrize("available_days", [365, 180])
def test_installation_distinguishes_measured_year_from_extrapolation(app_page, available_days):
    """Desktop/mobile use the available seasonal balance and explain whether its annual total is measured."""
    page, url = app_page
    body = discover(page, url)
    end_day = int(datetime.now(UTC).timestamp()) // 86400
    cumulative_kwh = 100
    points = [[(end_day - available_days) * 86400, cumulative_kwh]]
    for day_index in range(available_days):
        cumulative_kwh += 20 if day_index >= available_days - 28 else 5
        points.append([(end_day - available_days + day_index + 1) * 86400, cumulative_kwh])
    body["history"] = [{"entity_id": "sensor.incoming", "points": [points[0], points[-1]]}]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok
    connect(page)
    expected_kwh = round(((available_days - 28) * 5 + 28 * 20) / available_days * 365, 1)
    expect(page.locator("#annual")).to_have_js_property("valueAsNumber", expected_kwh)
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    summary = page.locator("#ha-installation-facts")
    if available_days == 365:
        expect(summary).to_contain_text("Measured over 365 complete days")
        expect(summary).not_to_contain_text("Extrapolated")
    else:
        expect(summary).to_contain_text("Extrapolated from 180 complete days within the last year")
        expect(summary).to_contain_text("Seasonal differences may affect it")
    summary.scroll_into_view_if_needed()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    screenshots = Path("results/ci/annual-setup")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(screenshots / f"{available_days}-days-{page.viewport_size['width']}.png"),
        full_page=True,
    )


def test_energy_names_refresh_without_discarding_source_drafts(app_page):
    """Desktop/mobile receive Energy renames automatically while source selection and unsaved ratings remain intact."""
    page, url = app_page
    page.clock.install()
    metadata = discover(page, url, devices=True)
    for entry in metadata["entities"]:
        if entry["entity_id"] in ("sensor.roof", "sensor.shed"):
            entry.update(
                device_name="Shared inverter",
                energy_name="South roof" if entry["entity_id"] == "sensor.roof" else "Garden roof",
            )
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=metadata).ok
    connect(page)
    grid(page)
    selector = page.locator("#installation-solar")
    expect(selector.locator("option").first).to_contain_text("South roof")
    selector.select_option("1")
    draft = (
        page.locator("#solar-rows > fieldset")
        .nth(1)
        .get_by_label("Panel capacity (kWp)", exact=True)
    )
    draft.fill("4.25")
    original = read_settings(page, url)
    for entry in metadata["entities"]:
        if entry["entity_id"] == "sensor.shed":
            entry["energy_name"] = "Garden extension"
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=metadata).ok
    page.clock.fast_forward(31000)
    expect(selector.locator("option").nth(1)).to_contain_text("Garden extension")
    expect(selector).to_have_value("1")
    expect(draft).to_have_value("4.25")
    current = read_settings(page, url)
    assert current["installation"] == original["installation"]
    assert current["solar"] == original["solar"]
    assert [row["id"] for row in current["devices"]] == [row["id"] for row in original["devices"]]
    image = Path("results/ci") / f"energy-source-names-{page.viewport_size['width']}.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(image), full_page=True)


def test_hybrid_converter_name_refresh_keeps_battery_draft(app_page):
    """A solar Energy rename keeps the inverter identity, assigned name and draft battery ratings."""
    page, url = app_page
    page.clock.install()
    metadata = discover(page, url, devices=True)
    connect(page)
    grid(page)
    for index in range(2):
        page.locator("#installation-solar").select_option(str(index))
        source = page.locator("#solar-rows > fieldset").nth(index)
        source.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
        set_solar_inverter_id(source, f"converter{index}")
        source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
        if index == 0:
            source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Continue", exact=True).click()
    battery = page.locator("#battery-rows > fieldset").first
    connection = battery.get_by_label("Solar connection", exact=True)
    connection.select_option("converter0")
    initial_inverter_name = connection.locator("option:checked").inner_text()
    assert "sensor." not in initial_inverter_name
    battery.get_by_label("Maximum charge power (kW)", exact=True).fill("2.35")
    for row in metadata["entities"]:
        if row["entity_id"] == "sensor.roof":
            row["energy_name"] = "South extension"
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": "Bearer " + TOKEN}, data=metadata
    ).ok
    page.clock.fast_forward(31000)
    expect(connection.locator("option:checked")).to_have_text(initial_inverter_name)
    expect(connection).to_have_value("converter0")
    solar_connection = page.locator("#solar-rows > fieldset").first.locator(
        "[data-inverter-connection]"
    )
    expect(solar_connection.locator("option:checked")).to_have_text(initial_inverter_name)
    expect(solar_connection).to_have_value("converter0")
    assert connection.locator("option").evaluate_all(
        "options => options.map(option => option.value)"
    ) == [
        "standalone",
        "converter0",
    ]
    expect(battery.get_by_label("Maximum charge power (kW)", exact=True)).to_have_value("2.35")


@pytest.mark.parametrize("app_site", ["pairing"], indirect=True)
def test_rendering_pairing_candidate_only_writes_after_approval(app_page):
    """Render a pending peer from a GET and require an operator click before any write."""
    page, url = app_page
    discover(page, url)
    writes = []

    def record_pairing_write(request):
        """Observe outgoing pairing mutations without replacing the real API."""
        path = urlsplit(request.url).path
        if request.method == "POST" and path.startswith("/v1/pairing/"):
            writes.append(path)

    page.on("request", record_pairing_write)
    connect(page)
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    approve = page.get_by_role("button", name="Pair this Home Assistant", exact=True)
    expect(approve).to_be_visible()
    expect(
        page.get_by_text("Browser test Home Assistant. Verification code:", exact=False)
    ).to_be_visible()
    assert writes == []

    approve.click()
    expect(page.get_by_text("Connected to Browser test Home Assistant.", exact=True)).to_be_visible(
        timeout=10000
    )
    assert writes == ["/v1/pairing/approve"]


def test_unnamed_solar_model_sources_keep_distinct_fallback_labels(app_page):
    """The model selector distinguishes unnamed sources while preserving an explicit source named Solar."""
    page, _url = app_page
    labels = page.evaluate("""async () => {
        const {currentModelRows} = await import('/setup/quality-models.js');
        const solar = {configuration: {sources: [{source_id: 'one'}, {source_id: 'two'}]}};
        const selection = {models: [{scope: 'solar:one', label: 'Solar: old source one'}, {scope: 'solar:two', label: 'Solar: old source two'}]};
        const fallback = [...currentModelRows({solar}, selection).values()].map(row => row.label);
        solar.source_names = {one: 'Solar', two: 'South roof'};
        return {fallback, explicit: [...currentModelRows({solar}, selection).values()].map(row => row.label)};
    }""")
    assert labels == {"fallback": ["Solar 1", "Solar 2"], "explicit": ["Solar", "South roof"]}


def test_source_name_watcher_retries_a_superseded_refresh(app_page):
    """A superseded refresh cannot consume the revision. The next poll retries once and retains a successful revision."""
    page, _url = app_page
    page.clock.install()
    page.evaluate("""async () => {
        const {watchSourceNames} = await import('/setup/display.js');
        window.nameRefreshes = 0;
        watchSourceNames(async () => ({source_names_revision: 'new'}), async () => {
            window.nameRefreshes++;
            return window.nameRefreshes > 1 ? true : undefined;
        }, 'old');
    }""")
    assert page.evaluate("window.nameRefreshes") == 0
    page.clock.fast_forward(31000)
    page.wait_for_function("window.nameRefreshes === 1")
    page.clock.fast_forward(31000)
    page.wait_for_function("window.nameRefreshes === 2")
    page.clock.fast_forward(31000)
    assert page.evaluate("window.nameRefreshes") == 2


def test_manual_strategy_choice_is_persistent_and_explains_stock_correction(app_page):
    """Desktop/mobile save a real strategy, reload it and see that replacement kWh are accounting rather than commands."""
    page, url = app_page
    page.clock.install()
    page.goto(url + "/setup")
    sign_in(page)
    edit_strategy(page)
    expect(page.get_by_label("Optimization goal", exact=True)).to_have_value("minimize cost")
    assert_floating_save_bar(page)
    page.get_by_text("Compare optimization goals", exact=True).click()
    expect(page.locator("#strategy-help")).to_contain_text("depleted starting battery stock")
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#strategy-status")).to_be_empty()
    edit_strategy(page)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize cost")
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == "GET"
    ):
        page.clock.fast_forward(31000)
    expect(page.get_by_label("Optimization goal", exact=True)).to_have_value("minimize cost")
    expect(page.locator("#strategy-status")).to_be_empty()
    page.reload()
    sign_in(page)
    edit_strategy(page)
    expect(page.get_by_label("Optimization goal", exact=True)).to_have_value("minimize consumption")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 768, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_strategy_summary_matches_saved_fields_and_retains_edit_save_cancel(app_page):
    """Saved goals use ordinary field rows while comparison, draft cancellation and persistence work at each viewport."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    reference = page.locator("#installation-summary dd").first.evaluate(
        "element => ({size: getComputedStyle(element).fontSize, weight: getComputedStyle(element).fontWeight})"
    )
    installation_area(page, 4)
    summary = page.locator("#installation-strategy-value")
    expect(summary.locator("dt")).to_have_text("Optimization goal")
    expect(summary.locator("dd")).to_have_text("Minimize cost")
    expect(page.get_by_label("Optimization goal", exact=True)).to_be_hidden()
    expect(page.locator("#strategy-explanation")).to_contain_text("lowest expected economic cost")
    assert (
        summary.locator("dd").evaluate(
            "element => ({size: getComputedStyle(element).fontSize, weight: getComputedStyle(element).fontWeight})"
        )
        == reference
    )
    label_bounds = summary.locator("dt").bounding_box()
    value_bounds = summary.locator("dd").bounding_box()
    assert value_bounds["x"] >= label_bounds["x"] + label_bounds["width"]
    assert (
        page.get_by_role("heading", name="Planning strategy", exact=True).bounding_box()["y"]
        < label_bounds["y"]
    )
    expect(page.locator("#strategy-help")).to_be_hidden()
    comparison = page.get_by_text("Compare optimization goals", exact=True)
    comparison.click()
    expect(page.locator("#strategy-help")).to_contain_text("Mandatory reserve recovery comes first")
    expect(page.locator("#strategy-help")).to_contain_text(
        "Minimize cost chooses the lowest expected economic cost"
    )
    expect(page.locator("#strategy-help")).to_contain_text("Export does not offset import")
    comparison.click()
    expect(page.locator("#strategy-help")).to_be_hidden()
    expect(page.get_by_role("status", name="Strategy status")).to_be_empty()
    screenshots = Path("results/ci")
    screenshots.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=str(screenshots / f"installation-strategy-saved-{width}.png"), full_page=True
    )
    edit_strategy(page)
    expect(summary).to_be_hidden()
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    expect(page.locator("#strategy-explanation")).to_have_text(
        "Reduce grid import plus the grid energy needed to replace depleted starting battery stock."
    )
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=str(screenshots / f"installation-strategy-edit-{width}.png"), full_page=True
    )
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(summary.locator("dd")).to_have_text("Minimize cost")
    expect(page.locator("#strategy-explanation")).to_contain_text("lowest expected economic cost")
    edit_strategy(page)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    page.route(
        "**/v1/strategy",
        lambda route: (
            route.fulfill(status=503, body="Strategy storage unavailable")
            if route.request.method == "PUT"
            else route.continue_()
        ),
    )
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    expect(summary).to_be_hidden()
    expect(page.get_by_label("Optimization goal", exact=True)).to_have_value("minimize consumption")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=str(screenshots / f"installation-strategy-error-{width}.png"), full_page=True
    )
    page.unroute("**/v1/strategy")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(summary.locator("dd")).to_have_text("Minimize consumption")
    page.reload()
    connect(page)
    installation_area(page, 4)
    expect(summary.locator("dd")).to_have_text("Minimize consumption")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_strategy_budget_conflict_cancel_reloads_only_the_strategy(app_page):
    """Cancel a stale budget against the latest saved baseline without reloading physical setup."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    physical_before = read_settings(page, url)["installation"]
    edit_strategy(page)
    advanced = page.locator("#strategy-advanced")
    advanced.locator("summary").click()
    budget = page.get_by_label("Solver budget (seconds)", exact=True)
    expect(budget).to_have_value("120")
    budget.fill("180")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.put(
        url + "/v1/strategy",
        headers=headers,
        data={
            "strategy": "minimize cost",
            "expected_strategy": "minimize cost",
            "solver_budget_s": 240,
            "expected_solver_budget_s": 120,
        },
    ).ok
    save = page.get_by_role("button", name="Save planning strategy", exact=True)
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Settings changed on the server"
    )
    expect(page.locator("#installation-save-state")).not_to_contain_text(
        "Planning preferences changed"
    )
    expect(budget).to_have_value("180")
    cancelled_requests = []
    page.on("request", lambda request: cancelled_requests.append(urlsplit(request.url).path))
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(advanced).to_contain_text("240 s")
    assert any(path.endswith("/v1/strategy") for path in cancelled_requests)
    assert not any(path.endswith("/v1/setup") for path in cancelled_requests)
    edit_strategy(page)
    expect(budget).to_have_value("240")
    budget.fill("180")
    save.click()
    expect(advanced).to_contain_text("180 s")
    assert page.request.get(url + "/v1/strategy", headers=headers).json()["solver_budget_s"] == 180
    assert read_settings(page, url)["installation"] == physical_before


def test_strategy_status_failure_does_not_block_setup_or_retry(app_page):
    """A temporary strategy read failure keeps Energy setup usable and recovers the save baseline on retry."""
    page, url = app_page
    page.clock.install()
    page.route(
        "**/v1/strategy",
        lambda route: route.fulfill(status=503, body="Archive temporarily unavailable"),
    )
    page.goto(url + "/setup")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Waiting for Home Assistant")
    expect(page.locator("#status")).to_contain_text("Home Assistant Marketplace")
    page.get_by_role("button", name="Planning strategy", exact=True).click()
    expect(page.get_by_role("status", name="Strategy status")).to_contain_text("unavailable")
    expect(page.locator("#save")).to_be_disabled()
    page.unroute("**/v1/strategy")
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == "GET"
    ):
        page.clock.fast_forward(31000)
    expect(page.locator("#save")).to_be_disabled()
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    expect(page.get_by_role("button", name="Save planning strategy", exact=True)).to_be_enabled()
    expect(page.get_by_role("status", name="Strategy status")).to_be_empty()


def test_missing_energy_capacity_directs_user_to_home_assistant(app_page):
    """An Energy battery without capacity cannot fall back to a manually editable OEP value."""
    page, url = app_page
    body = discover(page, url, devices=True)
    body["suggestions"]["batteries"][0]["capacity_kwh"] = None
    response = page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    )
    assert response.ok
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    help_panel = page.get_by_role("region", name="Complete your Energy settings")
    instruction = help_panel.locator("#energy-setup-fields > li")
    expect(instruction).to_contain_text("discharge0")
    expect(instruction).to_contain_text(
        "choose Enter manually and enter the total usable capacity in kWh"
    )
    expect(help_panel.get_by_role("link")).to_have_attribute(
        "href", "https://my.home-assistant.io/redirect/config_energy/"
    )
    expect(page.get_by_role("button", name="Continue", exact=True)).to_be_disabled()
    assert read_settings(page, url)["installation"] is None
    discover(page, url, devices=True)
    page.get_by_role("button", name="Refresh Home Assistant data").click()
    expect(page.locator("#status")).to_contain_text("Refreshing Home Assistant configuration")
    discover(page, url, devices=True)
    expect(page.get_by_role("button", name="Continue", exact=True)).to_be_enabled(timeout=10000)
    assert read_settings(page, url)["installation"] is None


@pytest.mark.parametrize("saved_before_failure", [False, True])
def test_installation_failed_save_retains_draft_and_retries(app_page, saved_before_failure):
    """A failed setup save retains the draft, locks editing in flight and retries safely."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    pending = []
    page.route(
        "**/v1/setup",
        lambda route: pending.append(route) if route.request.method == "PUT" else route.continue_(),
    )
    with page.expect_request(
        lambda request: request.url.endswith("/v1/setup") and request.method == "PUT"
    ):
        page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-bar")).to_have_attribute("data-save-state", "saving")
    expect(page.locator("#annual")).to_be_disabled()
    expect(page.locator("#discard-installation")).to_be_disabled()
    if saved_before_failure:
        assert pending[0].fetch().ok
        pending[0].abort()
    else:
        pending[0].fulfill(status=503, body="private-test-only-provider-detail")
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Open Installation in another tab to check the saved settings before retrying."
    )
    expect(page.locator("#installation-save-state")).not_to_contain_text(
        "private-test-only-provider-detail"
    )
    expect(page.locator("#installation-save-state")).to_contain_text("Your edits are retained")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    expect(page.locator("#annual")).to_have_value("3500")
    expect(page.locator("#annual")).to_be_enabled()
    persisted = read_settings(page, url)
    assert_floating_save_bar(page)
    if saved_before_failure:
        assert persisted["demand"]["annual_kwh"] == 3500
        assert persisted["installation"]["version"] and persisted["solar"]["version"]
        return
    assert all(persisted[name] is None for name in ("demand", "solar", "installation"))
    for identity in ("grid", "export-energy", "grid-invert"):
        expect(page.locator("#" + identity)).to_be_disabled()
    page.unroute("**/v1/setup")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)
    assert saved["demand"]["version"]
    assert saved["installation"]["version"] and saved["solar"]["version"]


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_wizard_preview_cannot_override_back_navigation(app_page, outcome):
    """A pending review reply cannot move the user away from the chosen earlier wizard stage."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    forward = page.get_by_role("button", name="Continue", exact=True)
    forward.click()
    expect(page.get_by_role("heading", name="Batteries", exact=True)).to_be_visible()

    preview_path = "**/v1/setup/preview"
    held = []

    def hold_preview(route):
        """Keep the real request pending while the user clicks Back."""
        held.append(route)

    page.route(preview_path, hold_preview)
    with page.expect_request(preview_path):
        forward.click()
    page.get_by_role("button", name="Back", exact=True).click()
    solar = page.locator('[data-step="1"]')
    expect(solar).to_be_visible()
    if outcome == "success":
        response = held[0].fetch()
        assert response.ok
        held[0].fulfill(response=response)
    else:
        held[0].fulfill(status=409, body="Outdated installation preview")
    wait_for_product_reads(page)
    expect(solar).to_be_visible()
    expect(page.locator("#status")).not_to_contain_text("Outdated installation preview")

    page.unroute(preview_path, hold_preview)
    forward.click()
    expect(page.get_by_role("heading", name="Batteries", exact=True)).to_be_visible()
    forward.click()
    expect(page.locator('[data-step="3"]')).to_be_visible()
    assert read_settings(page, url)["installation"] is None


def test_wizard_invalid_preview_explains_which_settings_to_check(app_page):
    """An invalid physical setup stays editable and gives safe, concrete recovery advice."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    forward = page.get_by_role("button", name="Continue", exact=True)
    forward.click()
    expect(page.get_by_role("heading", name="Batteries", exact=True)).to_be_visible()
    path = "**/v1/setup/preview"
    page.route(
        path, lambda route: route.fulfill(status=400, body="private-test-only-preview-detail")
    )
    forward.click()
    status = page.locator("#installation-blocker")
    expect(status).to_be_visible()
    expect(status).to_contain_text("Keep your edits and retry")
    expect(status).not_to_contain_text("private-test-only-preview-detail")
    expect(page.get_by_role("heading", name="Batteries", exact=True)).to_be_visible()
    page.unroute(path)
    forward.click()
    expect(page.locator('[data-step="3"]')).to_be_visible()


def test_wizard_finds_invalid_battery_and_allows_recovery(app_page):
    """The actual setup preview identifies a hidden battery and preserves its draft for correction."""
    page, url = app_page
    _discovered_installation_devices(page, url, "battery", 2)
    connect(page)
    grid(page)
    forward = page.get_by_role("button", name="Continue", exact=True)
    forward.click()
    selection = page.locator("#installation-battery")
    batteries = page.locator("#battery-rows > fieldset")
    for index in range(2):
        selection.select_option(str(index))
        battery = batteries.nth(index)
        battery.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
        battery.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")

    second = batteries.nth(1)
    maximum = second.get_by_label("Maximum state of charge (%)", exact=True)
    maximum.fill("5")
    selection.select_option("0")
    with page.expect_response(
        lambda response: response.url.endswith("/v1/setup/preview")
    ) as attempt:
        forward.click()
    assert attempt.value.status == 400
    alert = page.locator("#installation-blocker")
    expect(alert).to_contain_text("Check Battery 2.")
    expect(alert).to_contain_text("Maximum state of charge is below the minimum.")
    expect(alert).to_contain_text("Set the maximum to at least the minimum, or lower the minimum.")
    expect(selection).to_have_value("1")
    assert maximum.evaluate("input => input.valueAsNumber") == 5
    expect(page.locator("#installation-capacity-note")).to_contain_text(
        "Unsaved configuration values"
    )
    assert read_settings(page, url)["installation"] is None
    screenshots = Path("results/ci")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(screenshots / f"installation-blocker-{page.viewport_size['width']}.png")
    )

    maximum.fill("95")
    forward.click()
    expect(alert).to_be_hidden()
    expect(page.locator('[data-step="3"]')).to_be_visible()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_visible()
    assert read_settings(page, url)["installation"]["batteries"][1]["maximum_soc"] == 95


@pytest.mark.parametrize(
    "case", ["missing_classes", "wrong_grid_class", "wrong_battery_class", "wrong_battery_unit"]
)
def test_wizard_explains_energy_sensor_metadata(app_page, case):
    """Real preview accepts assigned classless sensors and directs users to precise metadata fixes."""
    page, url = app_page
    dutch = case == "wrong_battery_unit"
    if dutch:
        page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
        page.reload()
    body = _discovered_installation_devices(page, url, "battery", 2, publish=False)
    _set_wizard_sensor_metadata(body, case)
    _publish_installation_catalogue(page, url, body)
    _fill_sensor_metadata_wizard(page)
    with page.expect_response(
        lambda response: response.url.endswith("/v1/setup/preview")
    ) as attempt:
        page.locator("#next").click()
    if case == "missing_classes":
        assert attempt.value.ok
        expect(page.locator('[data-step="3"]')).to_be_visible()
        page.locator("#save").click()
        expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_visible()
        saved = read_settings(page, url)["installation"]
        assert saved["batteries"][1]["soc_entity"] == "sensor.battery_01_soc_entity"
        assert saved["batteries"][1]["power_entity"] == "sensor.battery_01_power_entity"
    else:
        assert attempt.value.status == 400
        _assert_sensor_metadata_blocker(page, dutch, case)
        assert read_settings(page, url)["installation"] is None


def _set_wizard_sensor_metadata(body, case):
    """Change only the relevant metadata on the otherwise valid Energy bindings."""
    entities = {entity["entity_id"]: entity for entity in body["entities"]}
    if case == "wrong_grid_class":
        grid_entity = body["suggestions"]["grid_power_entities"][0]
        entities[grid_entity]["device_class"] = "energy"
    elif case == "wrong_battery_class":
        entities["sensor.battery_01_power_entity"]["device_class"] = "battery"
    elif case == "wrong_battery_unit":
        entities["sensor.battery_01_power_entity"]["unit"] = "kWh"
    else:
        # HA Energy can mix a W sensor with a kW sensor on a separate battery.
        entities["sensor.battery_01_power_entity"]["unit"] = "kW"
        _omit_device_classes(
            body, {"sensor.battery_01_soc_entity", "sensor.battery_01_power_entity"}
        )


def _omit_device_classes(catalogue, identities):
    """Keep the supplied Energy bindings and remove only the chosen class labels."""
    for entity in catalogue["entities"]:
        if entity["entity_id"] in identities:
            entity["device_class"] = ""


def _fill_sensor_metadata_wizard(page):
    """Advance the localized wizard through both battery drafts using real form controls."""
    forward = page.locator("#next")
    page.locator("#token").fill(TOKEN)
    page.locator("#connect button").click()
    forward.click()
    page.locator("#connection-phases").select_option("1")
    page.locator("#import").fill("5")
    page.locator("#export").fill("5")
    if page.locator("#annual").is_visible():
        page.locator("#annual").fill("3500")
    forward.click()
    forward.click()
    for index in ("0", "1"):
        page.locator("#installation-battery").select_option(index)
        battery = page.locator("#battery-rows > fieldset:visible")
        battery.locator('[data-key="charge"]').fill("2")
        battery.locator('[data-key="discharge"]').fill("2")
    page.locator("#installation-battery").select_option("0")


def _assert_sensor_metadata_blocker(page, dutch, case):
    """Check localized, actionable details, focus and navigation back to the affected editor."""
    alert = page.locator("#installation-blocker")
    if case == "wrong_battery_class":
        expect(page.locator('[data-step="2"]')).to_be_visible()
        expect(page.locator("#installation-battery")).to_have_value("1")
        expect(alert).to_contain_text(
            "Actual battery power sensor uses sensor.battery_01_power_entity"
        )
        expect(alert).to_contain_text("Expected device_class to be power. Found battery.")
        expect(alert).to_contain_text(
            "If the reading is already correct for this role, fix the metadata"
        )
        expect(alert).to_contain_text("or use customize in YAML")
        expect(alert).to_contain_text("If the sensor measures something else")
        expect(alert).to_contain_text("Settings > Dashboards > Energy")
    elif dutch:
        expect(page.locator('[data-step="2"]')).to_be_visible()
        expect(page.locator("#installation-battery")).to_have_value("1")
        expect(alert).to_contain_text("sensor.battery_01_power_entity")
        expect(alert).to_contain_text("Verwacht voor unit_of_measurement: W of kW. Gevonden: kWh.")
        expect(alert).to_contain_text("Ontwikkelaarstools > Statussen")
        expect(alert).to_contain_text("Als de meetwaarde al klopt voor deze rol")
        expect(alert).to_contain_text("of gebruik customize in YAML")
        expect(alert).to_contain_text("Meet de sensor iets anders, kies dan een geschikte sensor")
    else:
        expect(page.locator('[data-step="0"]')).to_be_visible()
        expect(alert).to_contain_text("Grid power uses sensor.grid")
        expect(alert).to_contain_text("Expected device_class to be power. Found energy.")
        expect(alert).to_contain_text("Developer tools > States")
        expect(alert).to_contain_text("integration or template settings")
    expect(alert).to_be_focused()
    screenshots = Path("results/ci")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshots / f"energy-sensor-{case}-{page.viewport_size['width']}.png")


@pytest.mark.parametrize("failure", ["network", "catalogue"])
def test_wizard_preview_explains_retry_and_source_refresh(app_page, failure):
    """Connection failure and obsolete Energy discovery offer their own recovery actions."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    forward = page.get_by_role("button", name="Continue", exact=True)
    forward.click()
    path = "**/v1/setup/preview"
    if failure == "network":
        page.route(path, lambda route: route.abort())
    else:
        page.route(
            path,
            lambda route: route.fulfill(
                status=409,
                json={
                    "blocker": {
                        "code": "catalogue_stale",
                        "area": "home_assistant",
                        "reference": None,
                    }
                },
            ),
        )
    forward.click()
    alert = page.locator("#installation-blocker")
    if failure == "network":
        expect(alert).to_contain_text("Check the Home Assistant app connection")
        expect(page.locator('[data-step="2"]')).to_be_visible()
    else:
        expect(alert).to_contain_text("Refresh Home Assistant data")
        expect(page.locator('[data-step="-1"]')).to_be_visible()
    expect(alert).to_be_focused()


def test_wizard_changed_energy_membership_explains_how_to_reload(app_page):
    """Use a real Energy membership change while a first-run draft is open."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    forward = page.get_by_role("button", name="Continue", exact=True)
    forward.click()
    expect(page.get_by_role("heading", name="Batteries", exact=True)).to_be_visible()

    discover(page, url, devices=True)
    with page.expect_response(
        lambda response: response.url.endswith("/v1/setup/preview")
    ) as attempt:
        forward.click()
    assert attempt.value.json()["blocker"]["code"] == "energy_membership"
    alert = page.locator("#installation-blocker")
    expect(alert).to_contain_text("Note your unsaved settings, reload Installation")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    assert read_settings(page, url)["installation"] is None


def test_grid_only_app_wizard_keeps_optional_devices_absent(app_page):
    """Saving Energy-configured/grid-only setup creates no PV/battery sources, is responsive and can be reopened without changing its version."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)
    assert saved["installation"]["batteries"] == []
    assert saved["solar"]["sources"] == []
    assert saved["demand"]["terms"] == [{"entity_id": "sensor.incoming", "sign": 1}]
    assert saved["demand"]["annual_kwh"] == 3500
    assert saved["demand"]["timezone"] == "Europe/Amsterdam"
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert (
        page.evaluate("Object.keys(localStorage).length + Object.keys(sessionStorage).length") == 0
    )
    page.reload()
    connect(page)
    for identity in ("grid", "export-energy", "grid-invert"):
        expect(page.locator("#" + identity)).to_be_disabled()
    assert read_settings(page, url)["installation"]["version"] == saved["installation"]["version"]
    page.goto(url + "/")
    planning = page.frame_locator("#workspace-content")
    heading = planning.get_by_role("heading", name="Planning", exact=True)
    version = planning.get_by_role("combobox", name="Plan version")
    expect(heading).to_be_visible()
    expect(version).to_be_visible()
    page.reload()
    expect(heading).to_be_visible()
    expect(version).to_be_visible()
    expect(planning.locator("#planning-view")).to_be_visible()
    expect(planning.locator("#savings-view")).to_be_hidden()
    overview_navigations = []
    page.on(
        "framenavigated",
        lambda frame: (
            overview_navigations.append(frame.url)
            if urlsplit(frame.url).path.endswith("/overview")
            else None
        ),
    )
    page.goto(url + "/#savings")
    expect(page.frame_locator("#workspace-content").locator("#savings-view")).to_be_visible()
    expect(page.locator('.sidebar [aria-current="page"]')).to_have_text("Savings")
    assert page.evaluate("new URL(location.href).searchParams.get('page')") == "/overview#savings"
    assert overview_navigations[0].endswith("#savings")
    page.goto(url + "/workspace?page=%2Foverview%23planning#savings")
    expect(page.frame_locator("#workspace-content").locator("#planning-view")).to_be_visible()
    expect(page.locator('.sidebar [aria-current="page"]')).to_have_text("Planning")


def _assert_first_workspace_overview(page, destination, initial_src, view):
    """Distinguish the parser's initial URL from what the deferred module later applies."""
    module = "**/workspace.js"
    held = []
    navigations = []

    def hold_workspace(route):
        """Keep the parent module pending while the browser parses the iframe element."""
        held.append(route)

    def record_overview(frame):
        """Keep the URL string at each navigation, independent of later hash updates."""
        if urlsplit(frame.url).path.endswith("/overview"):
            navigations.append(frame.url)

    page.on("framenavigated", record_overview)
    page.route(module, hold_workspace)
    try:
        try:
            with page.expect_request(module):
                page.goto(destination, wait_until="commit")
            frame = page.locator("#workspace-content")
            frame.wait_for(state="attached")
            assert frame.get_attribute("src") == initial_src
            content = page.frame_locator("#workspace-content")
            if initial_src is not None:
                expect(content.locator(f"#{view}-view")).to_be_visible()
        finally:
            for route in held:
                route.continue_()
            page.unroute(module, hold_workspace)
        expect(content.locator(f"#{view}-view")).to_be_visible()
        expect(page.locator('.sidebar [aria-current="page"]')).to_have_text(view.title())
        assert urlsplit(navigations[0]).fragment == view
    finally:
        page.remove_listener("framenavigated", record_overview)


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_workspace_selects_legacy_overview_fragment_before_loading(app_page):
    """Legacy deep links never start a fragmentless Overview; explicit starts stay eager."""
    page, url = app_page
    discover(page, url)
    prefix = urlsplit(url).path
    if prefix:
        page.reload()
        page.get_by_role("button", name="Continue", exact=True).click()
    else:
        connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)

    _assert_first_workspace_overview(page, url + "/#savings", None, "savings")
    _assert_first_workspace_overview(page, url + "/#planning", None, "planning")
    _assert_first_workspace_overview(
        page,
        url + "/workspace?page=%2Foverview%23planning#savings",
        prefix + "/overview?embedded=1#planning",
        "planning",
    )


def _finish_hybrid_wizard(page, url, wear_rate):
    """Save the detected roof, shed and two batteries through the first-run wizard."""
    body = discover(page, url, devices=True, publish=False)
    _omit_device_classes(body, {"sensor.soc0", "sensor.soc1", "sensor.battery1", "sensor.roof"})
    _publish_installation_catalogue(page, url, body)
    connect(page)
    grid(page)
    for index, (name, hybrid) in enumerate((("roof", True), ("shed", False))):
        page.locator("#installation-solar").select_option(str(index))
        item = page.locator("#solar-rows > fieldset").nth(index)
        expect(item.get_by_label("Production energy sensor", exact=True)).to_be_disabled()
        item.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
        set_solar_inverter_id(item, name)
        item.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
        if hybrid:
            item.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Continue", exact=True).click()
    for index in range(2):
        page.locator("#installation-battery").select_option(str(index))
        item = page.locator("#battery-rows > fieldset").nth(index)
        expect(item.get_by_label("State of charge sensor", exact=True)).to_be_hidden()
        options = (
            item.get_by_label("State of charge sensor", exact=True)
            .locator("option")
            .evaluate_all("items => items.map(i => i.value)")
        )
        assert f"sensor.soc{index}" in options
        assert f"sensor.soc{1 - index}" not in options
        assert "sensor.wrong_soc" not in options
        assert item.get_by_label("Usable capacity (kWh)").get_attribute("aria-describedby")
        expect(item.get_by_label("Actual battery power sensor", exact=True)).to_be_hidden()
        expect(item.get_by_label("Usable capacity (kWh)", exact=True)).to_be_disabled()
        expect(item.get_by_label("Usable capacity (kWh)", exact=True)).to_have_value("10")
        expect(item.get_by_label("Energy charged into the battery", exact=True)).to_be_disabled()
        item.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
        item.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
        if index == 0:
            item.get_by_label("Cost per kWh (optional)", exact=True).fill(wear_rate)
            item.get_by_label("Minimum state of charge (%)", exact=True).fill("10.03")
            item.get_by_label("Solar connection", exact=True).select_option("roof")
            item.get_by_label("Can follow zero grid target", exact=True).check()
            item.get_by_label("Restore minimum reserve immediately", exact=True).check()
            assert item.get_by_label(
                "Restore minimum reserve immediately", exact=True
            ).get_attribute("aria-describedby")
            expect(
                item.get_by_text(
                    "continue to 2.0 percentage points above the minimum, capped by the "
                    "configured maximum",
                    exact=False,
                )
            ).to_be_visible()
    finish(page)


def _reload_legacy_converter_order(page, url):
    """Persist exact watt values and legacy source order before opening the same settings again."""
    before = read_settings(page, url)
    # Legacy clients can save exact watt values and a different order from discovery.
    reversed_solar = {
        "sources": before["solar"]["sources"][::-1],
        "inverters": [
            {**inverter, "ac_limit_w": 1001} if inverter["inverter_id"] == "shed" else inverter
            for inverter in reversed(before["solar"]["inverters"])
        ],
        "expected_version": before["solar"]["version"],
    }
    response = page.request.put(
        url + "/v1/solar", headers={"Authorization": f"Bearer {TOKEN}"}, data=reversed_solar
    )
    assert response.ok, response.text()
    physical = {**before["installation"], "import_limit_w": 1001}
    physical["expected_version"] = physical.pop("version")
    response = page.request.put(
        url + "/v1/installation", headers={"Authorization": f"Bearer {TOKEN}"}, data=physical
    )
    assert response.ok, response.text()
    before = read_settings(page, url)
    assert before["solar"]["sources"] == reversed_solar["sources"]
    assert before["solar"]["inverters"] == reversed_solar["inverters"]
    page.reload()
    connect(page)
    return before


def _assert_persisted_battery_details(page, before, wear_rate):
    """Check both saved battery identities, capabilities and exact displayed wear cost."""
    assert len(before["installation"]["batteries"]) == 2
    assert before["installation"]["batteries"][0]["inverter_id"] == "roof"
    assert before["installation"]["batteries"][0]["recover_reserve"] is True
    assert before["installation"]["batteries"][1].get("recover_reserve", False) is False
    assert before["installation"]["batteries"][0]["can_follow_grid"] is True
    assert before["installation"]["batteries"][1].get("can_follow_grid", False) is False
    assert before["installation"]["batteries"][1]["inverter_id"] != "roof"
    assert before["installation"]["batteries"][0]["minimum_soc"] == 10.03
    assert before["installation"]["batteries"][0]["wear_cost_per_kwh"] == float(wear_rate)
    installation_area(page, 2)
    page.locator("#installation-battery").select_option("0")
    expect(
        page.locator("#installation-summary dt", has_text="Cost per kWh")
        .locator("..")
        .locator("dd")
    ).to_have_text(wear_rate)
    page.locator("#installation-summary").screenshot(
        path=f"results/ci/battery-wear-precision/saved-{wear_rate}-{page.viewport_size['width']}.png"
    )
    installation_area(page, 2)
    page.locator("#installation-battery").select_option("1")
    expect(page.locator("#installation-summary")).to_contain_text("sensor.discharge1")
    expect(
        page.locator("#installation-summary dt", has_text="Cost per kWh")
        .locator("..")
        .locator("dd")
    ).to_have_text("0.00")


def _save_precise_battery_reserve(page, url, before, wear_rate):
    """Update minimum charge through the editor and verify the single atomic settings write."""
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.locator("#installation-battery").select_option("0")
    minimum = page.get_by_label("Minimum state of charge (%)", exact=True).first
    expect(minimum).to_have_value("10.0")
    expect(page.get_by_label("Cost per kWh (optional)", exact=True).first).to_have_value(wear_rate)
    minimum.fill("10.04")
    minimum.press("Tab")
    expect(minimum).to_have_value("10.0")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    expect(page.get_by_role("button", name="Save installation", exact=True)).to_be_enabled()
    writes = []

    def record_settings_write(request):
        """Capture only the installation settings write path under test."""
        path = urlsplit(request.url).path
        if request.method in ("POST", "PUT") and path in {
            "/v1/setup",
            "/v1/setup/preview",
            "/v1/installation",
            "/v1/demand",
            "/v1/solar",
        }:
            writes.append((request.method, path))

    page.on("request", record_settings_write)
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_enabled()
    if wear_rate == "0.025":
        page.screenshot(
            path=f"results/ci/setup-save-confirmation-{page.viewport_size['width']}.png"
        )
    page.remove_listener("request", record_settings_write)
    assert writes == [("PUT", "/v1/setup")]
    after = read_settings(page, url)
    assert after["solar"] == before["solar"]
    assert after["demand"] == before["demand"]
    assert after["installation"]["import_limit_w"] == 1001
    before = after
    assert before["installation"]["batteries"][0]["minimum_soc"] == 10.04
    return before


def _assert_battery_cancel_keeps_settings(page, url, before):
    """Reject an empty reserve and cancel both battery drafts without changing saved settings."""
    installation_area(page, 2, edit=True)
    page.locator("#installation-battery").select_option("0")
    minimum = page.get_by_label("Minimum state of charge (%)", exact=True).first
    minimum.fill("")
    minimum.press("Tab")
    with page.expect_request(
        lambda request: request.url.endswith("/v1/setup") and request.method == "PUT"
    ) as preview:
        page.get_by_role("button", name="Save installation", exact=True).click()
    assert preview.value.post_data_json["installation"]["batteries"][0]["minimum_soc"] is None
    expect(page.locator("#installation-save-state")).to_contain_text("Your edits are retained")
    assert read_settings(page, url)["installation"]["batteries"][0]["minimum_soc"] == 10.04
    minimum.fill("10.04")
    minimum.press("Tab")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_visible()
    expect(page.locator("#installation-area")).to_have_value("2")
    page.locator("#installation-battery").select_option("1")
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.locator("#battery-rows > fieldset").nth(1).get_by_label(
        "Maximum charge power (kW)", exact=True
    ).fill("3")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_visible()
    expect(page.locator("#installation-battery")).to_have_value("1")
    assert read_settings(page, url)["installation"] == before["installation"]


def _change_shared_roof_rating(page, url, before):
    """Save a roof edit while retaining the shared converter and all battery settings."""
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    item = page.locator("#solar-rows > fieldset").first
    item.get_by_label("Panel capacity (kWp)", exact=True).fill("4")
    item.get_by_label("Allow proposed solar on/off commands", exact=True).check()
    rating = item.get_by_label("Inverter AC rating (kW)", exact=True)
    expect(rating).to_be_visible()
    rating.fill("3.5")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    after = read_settings(page, url)
    roof = next(
        source for source in after["solar"]["sources"] if source["entity_id"] == "sensor.roof"
    )
    original_roof = next(
        source for source in before["solar"]["sources"] if source["entity_id"] == "sensor.roof"
    )
    assert roof["source_id"] == original_roof["source_id"]
    assert roof["capacity_w"] == 4000
    assert roof["can_curtail"] is True
    assert after["installation"]["batteries"] == before["installation"]["batteries"]
    for name in ("installation", "solar"):
        assert (
            next(
                inverter["ac_limit_w"]
                for inverter in after[name]["inverters"]
                if inverter["inverter_id"] == "roof"
            )
            == 3500
        )
    return roof


def _remove_energy_devices(page, url, roof):
    """Retain the roof's stable identity while Home Assistant removes the other Energy devices."""
    # Energy membership changes are reflected without a second add/remove editor.
    reduced = discover(page, url, devices=True)
    reduced["suggestions"]["solar_sources"] = ["sensor.roof"]
    reduced["suggestions"]["solar_configurations"] = [
        reduced["suggestions"]["solar_configurations"][0]
    ]
    reduced["suggestions"]["batteries"] = reduced["suggestions"]["batteries"][:1]
    reduced["suggestions"]["terms"] = [
        energy_term
        for energy_term in reduced["suggestions"]["terms"]
        if energy_term["entity_id"] not in ("sensor.shed", "sensor.discharge1", "sensor.charge1")
    ]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=reduced
    ).ok
    page.reload()
    connect(page)
    installation_area(page, -1)
    summary = page.locator("#ha-installation-summary")
    expect(summary).to_contain_text(
        "Separately modeled appliance consumption is excluded from household background demand to prevent double counting."
    )
    expect(summary).not_to_contain_text("Devices removed from Energy")
    expect(page.get_by_role("button", name="Add solar source", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Add battery", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Remove solar source", exact=True)).to_have_count(0)
    installation_area(page, 1)
    expect(page.locator("#solar-rows > fieldset")).to_have_count(1)
    expect(page.get_by_label("Production energy sensor", exact=True)).to_be_disabled()
    installation_area(page, 2)
    expect(page.locator("#battery-rows > fieldset")).to_have_count(1)
    expect(page.get_by_label("Energy discharged from the battery", exact=True)).to_be_disabled()
    # Energy synchronization persists removals without a redundant manual save.
    expect(page.locator("#save")).to_be_disabled()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    retained = read_settings(page, url)
    assert len(retained["solar"]["sources"]) == 1
    assert len(retained["installation"]["batteries"]) == 1
    assert retained["solar"]["sources"][0]["source_id"] == roof["source_id"]
    return reduced


def _assert_strategy_keeps_unconfirmed_converter(page, url, reduced):
    """Keep a new standalone converter as a draft while saving only Planning strategy."""
    # A removed hybrid creates an unconfirmed converter draft. Saving strategy must not persist it.
    reduced["suggestions"]["solar_sources"] = []
    reduced["suggestions"]["solar_configurations"] = []
    reduced["suggestions"]["solar"] = False
    reduced["suggestions"]["terms"] = [
        energy_term
        for energy_term in reduced["suggestions"]["terms"]
        if energy_term["entity_id"] != "sensor.roof"
    ]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=reduced
    ).ok
    page.reload()
    connect(page)
    installation_area(page, 2)
    expect(page.get_by_label("Solar connection", exact=True)).to_have_value("standalone")
    stages = page.locator("#battery-rows [data-inverter-stages]")
    expect(stages).to_have_count(1)
    assert not stages.evaluate("editor => editor.hidden")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    before_strategy = read_settings(page, url)
    installation_area(page, 4, edit=True)
    expect(page.get_by_role("button", name="Save planning strategy", exact=True)).to_be_disabled()
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    put_request_paths = []
    page.on(
        "request",
        lambda request: (
            put_request_paths.append(urlsplit(request.url).path)
            if request.method == "PUT"
            else None
        ),
    )
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Planning strategy saved")
    assert put_request_paths == ["/v1/strategy"]
    after_strategy = read_settings(page, url)
    assert after_strategy["installation"] == before_strategy["installation"]
    assert after_strategy["demand"]["version"] == before_strategy["demand"]["version"]
    assert after_strategy["solar"]["version"] == before_strategy["solar"]["version"]
    installation_area(page, 2)
    expect(page.get_by_label("Solar connection", exact=True)).to_have_value("standalone")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")


@pytest.mark.parametrize("wear_rate", ["0.025", "0.004"])
def test_app_wizard_preserves_multiple_converters_and_hybrid_battery(app_page, wear_rate):
    """Converter identities, exact wear rates and SoC edits survive wizard steps. Clearing minimum SoC stays invalid and cannot replace saved 10.04 with zero."""
    page, url = app_page
    _finish_hybrid_wizard(page, url, wear_rate)
    before = _reload_legacy_converter_order(page, url)
    _assert_persisted_battery_details(page, before, wear_rate)
    before = _save_precise_battery_reserve(page, url, before, wear_rate)
    _assert_battery_cancel_keeps_settings(page, url, before)
    roof = _change_shared_roof_rating(page, url, before)
    reduced = _remove_energy_devices(page, url, roof)
    _assert_strategy_keeps_unconfirmed_converter(page, url, reduced)


@pytest.mark.parametrize("status", ["missing", "incomplete"])
def test_app_requires_complete_energy_dashboard_and_recovers(app_page, status):
    """Missing/incomplete Energy configuration blocks the wizard. Refreshing a corrected dashboard unblocks it without losing authentication."""
    page, url = app_page
    discover(page, url, status=status)
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    message = "Add grid import" if status == "missing" else "Check meter selections and units"
    help_panel = page.get_by_role("region", name="Complete your Energy settings")
    expect(help_panel).to_contain_text(message)
    expect(help_panel).to_contain_text("both a charge energy meter and a discharge energy meter")
    expect(help_panel.get_by_role("link")).to_have_attribute(
        "href", "https://my.home-assistant.io/redirect/config_energy/"
    )
    expect(page.get_by_role("button", name="Continue", exact=True)).to_be_disabled()
    discover(page, url)
    page.get_by_role("button", name="Refresh Home Assistant data").click()
    expect(page.locator("#status")).to_contain_text("Refreshing Home Assistant configuration")
    discover(page, url)  # The connected integration answers the explicit refresh request.
    expect(page.locator("#progress")).to_have_text("Stage 1 of 5", timeout=10000)
    expect(help_panel).to_be_hidden()


def test_history_prefills_known_inputs_and_sensor_dropdowns_are_typed(app_page):
    """Seven complete 10 kWh days imply 3650 kWh/year. Detected values are prefilled, and dropdowns exclude incompatible device classes."""
    page, url = app_page
    discover(page, url, history=True)
    connect(page)
    expect(page.get_by_label("Annual whole-home consumption (kWh)")).to_have_value("3650")
    expect(page.get_by_label("Grid power sensor", exact=True)).to_be_disabled()
    expect(page.locator("#annual")).to_have_js_property("valueAsNumber", 3650)
    options = page.locator("#grid option").evaluate_all("items => items.map(i => i.value)")
    assert (
        "sensor.grid" in options
        and "sensor.temperature" not in options
        and "sensor.wrong_power" not in options
    )
    assert page.get_by_label("Maximum grid import (kW)").get_attribute("aria-describedby")
    grid(page)
    expect(page.get_by_role("button", name="Add solar source", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_role("button", name="Add battery", exact=True)).to_have_count(0)
    finish(page)
    assert read_settings(page, url)["demand"]["annual_kwh"] == 3650


def test_configured_grid_and_solar_remain_visible_without_measurements_or_history(app_page):
    """Dashboard-selected PV remains selected without live metadata/history. No absent battery is invented and annual scale stays a separate question."""
    page, url = app_page
    body = discover(page, url)
    body["suggestions"].update(solar=True, solar_sources=["sensor.roof"])
    body["suggestions"]["solar_configurations"] = [
        {"entity_id": "sensor.roof", "providers": [], "issue": "solar_configuration_not_available"}
    ]
    body["suggestions"]["terms"].append({"entity_id": "sensor.roof", "sign": 1})
    body["entities"] = [
        entity for entity in body["entities"] if entity["entity_id"] != "sensor.roof"
    ]
    response = page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    )
    assert response.ok
    connect(page)
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    expect(page.locator("#ha-installation-facts")).to_contain_text("sensor.roof")
    expect(page.locator("#ha-installation-facts")).to_contain_text("BatteriesNone configured")
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_label("Grid power sensor", exact=True)).to_be_disabled()
    expect(page.get_by_label("Annual whole-home consumption (kWh)", exact=True)).to_be_visible()
    grid(page)
    sensor = page.get_by_label("Production energy sensor", exact=True)
    expect(sensor).to_have_value("sensor.roof")
    expect(sensor.locator("option:checked")).to_contain_text("Missing or incompatible")
    expect(sensor).to_be_disabled()
    assert sensor.get_attribute("aria-describedby")
    expect(page.locator("#battery-rows > fieldset")).to_have_count(0)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_converter_gap_is_explained_without_hiding_complete_installation_balance(app_page):
    """Four DC kWh equal 1 load + 1.4 export + 1.6 charge, but the archived 2-kWh converter output is inconsistent."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    identity = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(url + f"/v1/plans/{identity}/comparison", headers=headers).json()
    fixture = physical_plan()
    problem = fixture["input_snapshot"]["problem"]
    problem["intervals"] = problem["intervals"][:1]
    problem["inverters"][0]["efficiency"] = 1
    problem["batteries"][0]["dc_efficiency"] = 1
    fixture["expected_flows"] = fixture["expected_flows"][:1]
    fixture["expected_flows"][0]["grid_export"] = 1.4
    fixture["expected_flows"][0]["inverters"][0]["export_kwh"] = 2
    body["plan"]["input_snapshot"]["problem"] = problem
    body["plan"]["expected_flows"] = fixture["expected_flows"]
    body["comparison"], body["scenarios"] = None, {}
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=body))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#plan-chart-legend .balance-warning")).to_have_count(0)
    assert page.evaluate(
        "Chart.getChart(document.getElementById('plan-chart')).data.datasets.filter(row => row.type === 'bar').every(row => Number.isFinite(row.data[0].y))"
    )
    page.get_by_text("Understand this plan", exact=True).click()
    page.get_by_text("Selected interval details", exact=True).click()
    inverter = page.locator("#inspect-values .evidence-inverter-group").filter(
        has=page.get_by_role("heading", name="Inverter 1", exact=True)
    )
    technical = inverter.get_by_role("heading", name="AC/DC flows and losses").locator("..")
    expect(technical.get_by_text("Physical evidence", exact=True)).to_be_visible()
    expect(technical.get_by_text("Not recorded", exact=True)).to_be_visible()
    expect(page.locator("[id^=converter-balance]")).to_have_count(0)


def test_shared_money_and_installation_timezone_ignore_browser_clock(app_page):
    """Desktop/mobile format all money to two decimals and resolve HA-local dates across DST independently of the browser."""
    page, url = app_page
    page.goto(url + "/contract")
    result = page.evaluate("""async () => {
        const display = await import('/setup/display.js');
        display.useHomeAssistantTimezone('Europe/Amsterdam');
        let gapRejected = false;
        try { display.localInstant('2026-03-29T02:30'); } catch { gapRejected = true; }
        return {money: [0, 1, -1.234, null].map(display.money),
            winter: display.localInstant('2026-01-01'), summer: display.localInstant('2026-07-01'),
            fold: display.localInstant('2026-10-25T02:30'), gapRejected,
            localEditors: [null, undefined, 0, '2026-01-01T00:12:34Z', '2026-06-30T22:30:00Z'].map(display.localDateTime),
            day: display.localDate('2026-06-30T22:30:00Z'),
            label: display.optionLabel('contract_anniversary'),
            minute: display.when('2026-10-25T12:34:56.789Z'),
            zone: display.when('2026-10-25T12:34:56.789Z', {timeZoneName: 'short'}),
            tick: display.when('2026-10-25T12:34:56.789Z', {hour: '2-digit', minute: '2-digit', hour12: false}),
            exact: display.localInstant('2026-10-25T13:34:56'),
            dateStyle: display.when('2026-10-25T12:34:56.789Z', {dateStyle: 'short'}),
            timeStyles: ['short', 'medium', 'long', 'full'].map(timeStyle => display.when('2026-10-25T12:34:56.789Z', {dateStyle: 'short', timeStyle})),
            timezoneOverride: display.when('2026-10-25T12:34:56.789Z', {hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'UTC'})};
    }""")
    assert result == {
        "money": ["0.00", "1.00", "-1.23", "-"],
        "winter": "2025-12-31T23:00:00.000Z",
        "summer": "2026-06-30T22:00:00.000Z",
        "fold": "2026-10-25T00:30:00.000Z",
        "gapRejected": True,
        "localEditors": ["", "", "1970-01-01T01:00", "2026-01-01T01:12", "2026-07-01T00:30"],
        "day": "2026-07-01",
        "label": "Contract anniversary",
        "minute": "10/25/2026, 1:34 PM",
        "zone": "10/25/2026, 1:34 PM GMT+1",
        "tick": "13:34",
        "exact": "2026-10-25T12:34:56.000Z",
        "dateStyle": "10/25/26",
        "timeStyles": ["10/25/26, 1:34 PM"] * 4,
        "timezoneOverride": "13:34",
    }


def test_failed_installation_refresh_keeps_existing_fields_editable(app_page):
    """A failed settings read leaves the rendered installation part of the editable save snapshot."""
    page, url = app_page
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    page.route(
        "**/v1/setup?refresh=1",
        lambda route: route.fulfill(status=503, body="private-test-only-refresh-detail"),
    )
    installation_area(page, -1)
    page.get_by_role("button", name="Refresh Home Assistant data", exact=True).click()
    status = page.locator("#installation-save-state")
    expect(status).to_contain_text("Could not refresh installation settings. Try again.")
    expect(status).not_to_contain_text("private-test-only-refresh-detail")
    installation_area(page, 0, edit=True)
    page.locator("#annual").fill("3600")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    expect(page.get_by_role("button", name="Save installation", exact=True)).to_be_enabled()


def test_wizard_step_buttons_advance_without_skipping_validation(app_page):
    """Step buttons open visited stages and advance through new stages in order."""
    page, url = app_page
    discover(page, url)
    sign_in(page)
    steps = page.get_by_role("list", name="Installation setup")
    current = steps.locator("[aria-current=step]")
    review = steps.get_by_role("button", name="Review", exact=True)
    expect(steps).to_have_attribute(
        "title", "Select a step or use Back and Continue at the bottom of the page."
    )

    review.click()
    expect(current).to_have_text("Connection")
    importing = page.get_by_label("Maximum grid import (kW)", exact=True)
    page.get_by_label("Grid connection type", exact=True).select_option("1")
    page.get_by_label("Maximum grid export (kW)", exact=True).fill("4")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    importing.fill("")
    review.click()
    expect(current).to_have_text("Connection")
    expect(importing).to_be_focused()

    importing.fill("5")
    review.press("Enter")
    expect(current).to_have_text("Solar")
    review.click()
    expect(current).to_have_text("Battery")
    with page.expect_response("**/v1/setup/preview") as preview:
        review.click()
    assert preview.value.ok
    expect(current).to_have_text("Review")

    steps.get_by_role("button", name="Connection", exact=True).click()
    importing.fill("")
    review.click()
    expect(current).to_have_text("Connection")
    importing.fill("5")
    preview_path = "**/v1/setup/preview"
    held = []
    page.route(preview_path, held.append)
    with page.expect_request(preview_path):
        review.click()
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("4500")
    previous = held[0].fetch()
    assert previous.ok
    held[0].fulfill(response=previous)
    wait_for_product_reads(page)
    expect(current).to_have_text("Connection")
    page.unroute(preview_path)

    with page.expect_response(preview_path) as preview:
        review.click()
    assert preview.value.ok
    expect(current).to_have_text("Review")
    expect(page.locator("#review")).to_contain_text("4500 kWh")
    expect(page.locator("#save")).to_be_enabled()
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=f"results/ci/wizard-step-navigation-{page.viewport_size['width']}.png")


def test_wizard_step_buttons_revisit_diagram_steps_and_confirm_changed_battery(app_page):
    """The diagram marks a stage visited and a changed hybrid connection needs confirmation."""
    page, url = app_page
    discover(page, url, devices=True)
    connect(page)
    grid(page)
    for index, name in enumerate(("roof", "shed")):
        _configure_shared_solar_inverter(page, index, name, index == 0, "3")
        source = page.locator("#solar-rows > fieldset").nth(index)
        source.get_by_label("Panel capacity (kWp)", exact=True).fill("3")

    steps = page.get_by_role("list", name="Installation setup")
    current = steps.locator("[aria-current=step]")
    connection = steps.get_by_role("button", name="Connection", exact=True)
    battery = steps.get_by_role("button", name="Battery", exact=True)
    review = steps.get_by_role("button", name="Review", exact=True)
    connection.click()
    page.get_by_role("tab", name="Installation diagram").click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    diagram.locator("""button[data-diagram-device^='["battery",0,']""").click()
    expect(current).to_have_text("Battery")
    connection.click()
    battery.click()
    expect(current).to_have_text("Battery")

    for index in range(2):
        page.locator("#installation-battery").select_option(str(index))
        editor = page.locator("#battery-rows > fieldset").nth(index)
        editor.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
        editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    page.locator("#installation-battery").select_option("0")
    link = page.get_by_role("group", name="Battery", exact=True).get_by_label("Solar connection")
    link.select_option("roof")
    review.click()
    expect(current).to_have_text("Review")

    steps.get_by_role("button", name="Solar", exact=True).click()
    page.locator("#installation-solar").select_option("0")
    page.get_by_role(
        "checkbox", name="Hybrid inverter with battery connection", exact=True
    ).uncheck()
    review.click()
    expect(current).to_have_text("Battery")
    expect(link).to_have_value("standalone")
    with page.expect_response("**/v1/setup/preview") as preview:
        review.click()
    assert preview.value.ok
    expect(current).to_have_text("Review")


def test_installation_design_first_run_review_and_readonly_maintenance(app_page):
    """A grid-only first run saves at review. Maintenance Edit/Cancel never persists an abandoned limit."""
    page, url = app_page
    discover(page, url)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(
        page.get_by_role("heading", name="Set up Open Energy Planner", exact=True)
    ).to_be_visible()
    expect(page.locator("#progress")).to_have_text("Stage 1 of 5")
    expect(page.locator("#installation-wizard-actions #installation-save-bar")).to_have_count(1)
    expect(page.locator("#save")).to_be_hidden()
    expect(page.locator("#installation-steps [aria-current=step]")).to_have_text("Home Assistant")
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_label("Grid connection type", exact=True).select_option("1")
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("5")
    page.get_by_label("Maximum grid export (kW)", exact=True).fill("4")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    for _ in range(3):
        page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_role("heading", name="Review your installation", exact=True)).to_be_visible()
    expect(page.locator("#installation-steps [aria-current=step]")).to_have_text("Review")
    expect(page.locator("#installation-wizard-actions #installation-save-bar")).to_have_count(1)
    expect(page.locator("#save")).to_be_enabled()
    expect(page.locator("#review-solar")).to_have_text("0 sources: Not configured")
    expect(page.locator("#review-batteries")).to_have_text("0 batteries: Not configured")
    expect(page.locator("#installation-capacities strong")).to_have_text(
        ["5 kW", "4 kW", "Single-phase", "Not configured", "Not configured", "Minimize cost"]
    )
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.get_by_role("heading", name="Installation settings", exact=True)).to_be_visible()
    expect(page.locator("#installation-toolbar #installation-save-bar")).to_have_count(1)
    expect(page.locator("#installation-summary")).to_contain_text("Maximum grid import")
    expect(page.locator("#installation-summary")).to_contain_text("3500")
    before = read_settings(page, url)
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("6")
    expect(page.locator("#installation-area")).to_be_disabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_visible()
    assert read_settings(page, url)["installation"] == before["installation"]
    expect(page.locator("#import")).to_have_value("5")
    expect(page.locator("#import")).to_be_disabled()
    if page.viewport_size["width"] > 700:
        page.set_viewport_size({"width": 1440, "height": 900})
    edit_button_bounds = page.get_by_role(
        "button", name="Edit installation", exact=True
    ).bounding_box()
    save_state_bounds = page.locator("#installation-save-state").bounding_box()
    assert save_state_bounds["y"] >= edit_button_bounds["y"] + edit_button_bounds["height"]
    if page.viewport_size["width"] > 700:
        toolbar = page.locator("#installation-toolbar").bounding_box()
        assert (
            toolbar["x"] + toolbar["width"] - edit_button_bounds["x"] - edit_button_bounds["width"]
            <= 32
        )
    page.get_by_role("combobox", name="Installation section", exact=True).select_option("5")
    expect(page.get_by_role("heading", name="Active price sources", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Forecast models", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_installation_design_reveals_invalid_unselected_source_before_advancing(app_page):
    """With two PV sources, Continue reveals the unconfigured second source and never persists a partial wizard."""
    page, url = app_page
    discover(page, url, devices=True)
    connect(page)
    grid(page)
    first = page.locator("#solar-rows > fieldset").first
    first.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
    first.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.locator("#installation-solar")).to_have_value("1")
    second = page.locator("#solar-rows > fieldset").nth(1)
    capacity = second.get_by_label("Panel capacity (kWp)", exact=True)
    expect(capacity).to_be_visible()
    expect(capacity).to_be_focused()
    assert read_settings(page, url)["installation"] is None
    expect(page.get_by_role("button", name="Save installation", exact=True)).to_be_hidden()
    second.get_by_label("Panel capacity (kWp)", exact=True).fill("2")
    second.get_by_label("Inverter AC rating (kW)", exact=True).fill("2")
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_role("heading", name="Batteries", exact=True)).to_be_visible()
    assert read_settings(page, url)["installation"] is None


def _discover_four_solar_sources_and_grid_meters(page, url, explicit_settlement):
    """Publish multiple PV and grid meters with explicit or inferred settlement membership."""
    body = discover(page, url, devices=True)
    for name, unit, kind in (
        ("terrace", "kWh", "energy"),
        ("carport", "kWh", "energy"),
        ("incoming2", "kWh", "energy"),
        ("outgoing2", "kWh", "energy"),
        ("grid2", "W", "power"),
    ):
        body["entities"].append(
            {
                "entity_id": "sensor." + name,
                "name": name,
                "unit": unit,
                "device_class": kind,
                "state_class": "total_increasing" if kind == "energy" else "measurement",
                "device_id": "",
            }
        )
    hints = body["suggestions"]
    hints["solar_sources"].extend(["sensor.terrace", "sensor.carport"])
    hints["solar_configurations"].extend(
        {"entity_id": entity, "providers": [], "issue": "solar_configuration_not_available"}
        for entity in ("sensor.terrace", "sensor.carport")
    )
    hints["grid_power_entities"].append("sensor.grid2")
    hints["terms"].extend(
        {"entity_id": "sensor." + name, "sign": sign}
        for name, sign in (("terrace", 1), ("carport", 1), ("incoming2", 1), ("outgoing2", -1))
    )
    settlement = {
        "imports": ["sensor.incoming", "sensor.incoming2"],
        "exports": ["sensor.outgoing", "sensor.outgoing2"],
    }
    if explicit_settlement:
        hints["settlement"] = settlement
    hints["grid_export"] = "sensor.outgoing"
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok
    return hints, settlement


@pytest.mark.parametrize("explicit_settlement", [False, True])
def test_installation_lists_four_solar_sources_and_all_grid_meters(app_page, explicit_settlement):
    """HA and connection summaries list every meter. Four independent PV drafts retain their values and IDs."""
    page, url = app_page
    hints, settlement = _discover_four_solar_sources_and_grid_meters(page, url, explicit_settlement)
    connect(page)
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    for title, expected in (
        ("Solar sources", hints["solar_sources"]),
        ("Grid power sensors", hints["grid_power_entities"]),
        ("Grid import energy meters", settlement["imports"]),
        ("Grid export energy meters", settlement["exports"]),
    ):
        row = page.locator("#ha-installation-facts > div").filter(
            has=page.locator("dt", has_text=title)
        )
        expect(row.locator("li")).to_have_count(len(expected))
        resolved = row.locator("li").all_text_contents()
        assert [label.rsplit("(", 1)[-1].removesuffix(")") for label in resolved] == expected
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.locator("#installation-grid-sources")).to_contain_text("sensor.incoming2")
    expect(page.locator("#installation-grid-sources")).to_contain_text("sensor.outgoing2")
    grid(page)
    expect(page.locator("#installation-solar option")).to_have_count(4)
    for index in range(4):
        page.locator("#installation-solar").select_option(str(index))
        source = page.locator("#solar-rows > fieldset").nth(index)
        expect(
            source.get_by_role("combobox", name="Connected inverter", exact=True)
        ).to_be_visible()
        source.get_by_label("Panel capacity (kWp)", exact=True).fill(str(index + 1))
        source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
    page.locator("#installation-solar").select_option("0")
    expect(
        page.locator("#solar-rows > fieldset").first.get_by_label(
            "Panel capacity (kWp)", exact=True
        )
    ).to_have_value("1")
    ids = page.locator('#solar-rows [data-key="inverter_id"]').evaluate_all(
        "items => items.map(input => input.value)"
    )
    assert len(set(ids)) == 4
    expect(page.locator("#installation-capacities")).to_contain_text("Grid export limit")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert read_settings(page, url)["installation"] is None


def test_installation_is_usable_before_strategy_preference_arrives(app_page):
    """A held preference response cannot block setup. Its eventual arrival preserves physical drafts."""
    page, url = app_page
    discover(page, url)
    pending = []
    page.route("**/v1/strategy", lambda route: pending.append(route))
    connect(page)
    expect(page.get_by_label("Maximum grid import (kW)", exact=True)).to_be_visible()
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("7")
    assert pending
    expect(page.locator("#strategy")).to_have_value("")
    expect(page.locator("#strategy")).to_be_disabled()
    for route in pending:
        route.fulfill(
            json={
                "requested": "minimize cost",
                "issue": None,
                "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
                "solver_budget_s": 120,
                "solver_budget_bounds_s": [120, 240],
            }
        )
    page.unroute("**/v1/strategy")
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    page.get_by_role("button", name="Planning strategy", exact=True).click()
    expect(page.get_by_label("Optimization goal", exact=True)).to_have_value("minimize cost")
    expect(page.locator("#strategy-status")).to_be_empty()
    expect(page.get_by_label("Maximum grid import (kW)", exact=True)).to_have_value("7")


def test_installation_duplicate_solar_names_keep_distinct_hybrid_choices(app_page):
    """Equal HA names have distinct meter and inverter labels without writing configuration."""
    page, url = app_page
    body = discover(page, url, devices=True)
    for entity in body["entities"]:
        if entity["entity_id"] in ("sensor.roof", "sensor.shed"):
            entity["name"] = "Solar"
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok
    connect(page)
    grid(page)
    expect(page.locator("#installation-solar option")).to_have_text(
        ["Solar (sensor.roof)", "Solar (sensor.shed)"]
    )
    for index in range(2):
        page.locator("#installation-solar").select_option(str(index))
        source = page.locator("#solar-rows > fieldset").nth(index)
        source.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
        source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
        source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    inverter = (
        page.locator("#solar-rows > fieldset")
        .nth(1)
        .locator('[data-key="inverter_id"]')
        .input_value()
    )
    page.get_by_role("button", name="Continue", exact=True).click()
    connection = page.locator("#battery-rows > fieldset").first.get_by_label(
        "Solar connection", exact=True
    )
    expect(connection.locator("option")).to_have_text(
        ["Own inverter", "Solar inverter", "Solar inverter 2"]
    )
    connection.select_option(label="Solar inverter 2")
    expect(connection).to_have_value(inverter)
    assert read_settings(page, url)["installation"] is None


def _assert_recovered_strategy_baseline(page, url, headers, physical_before):
    """Recover the confirmed strategy, keep a local draft through polling and verify its next compare-and-set."""
    page.unroute("**/v1/strategy")
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == "GET"
    ):
        page.clock.fast_forward(31000)
    expect(page.locator("#strategy-status")).to_be_empty()
    expect(page.locator("#strategy")).to_have_value("minimize consumption")
    edit_strategy(page)
    expect(page.locator("#strategy")).to_be_enabled()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    page.locator("#strategy").select_option("minimize cost")
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == "GET"
    ):
        page.clock.fast_forward(31000)
    expect(page.locator("#strategy")).to_have_value("minimize cost")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    with page.expect_request(
        lambda request: request.url.endswith("/v1/strategy") and request.method == "PUT"
    ) as saved_request:
        page.get_by_role("button", name="Save planning strategy", exact=True).click()
    assert saved_request.value.post_data_json == {
        "strategy": "minimize cost",
        "expected_strategy": "minimize consumption",
    }
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert (
        page.request.get(url + "/v1/strategy", headers=headers).json()["requested"]
        == "minimize cost"
    )
    assert read_settings(page, url)["installation"] == physical_before["installation"]


@pytest.mark.parametrize("action", ["cancel", "reload"])
def test_failed_explicit_strategy_reload_recovers_current_baseline(app_page, action):
    """An explicit read failure invalidates the old goal and polling recovers the real external CAS baseline."""
    page, url = app_page
    page.clock.install()
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    physical_before = read_settings(page, url)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if action == "cancel":
        installation_area(page, 0, edit=True)
        page.get_by_label("Maximum grid import (kW)", exact=True).fill("7")
    else:
        installation_area(page, -1)
    assert page.request.put(
        url + "/v1/strategy",
        headers=headers,
        data={"strategy": "minimize consumption", "expected_strategy": "minimize cost"},
    ).ok
    page.route("**/v1/strategy", lambda route: route.fulfill(status=503))
    page.route("**/v1/setup?refresh=1", lambda route: route.fulfill(json=physical_before))
    page.get_by_role(
        "button", name="Cancel" if action == "cancel" else "Refresh Home Assistant data", exact=True
    ).click()
    expect(page.locator("#installation-save-bar")).not_to_have_attribute(
        "data-save-state", "saving"
    )
    installation_area(page, 4)
    expect(page.locator("#strategy-status")).to_contain_text("unavailable")
    expect(page.locator("#strategy")).to_have_value("")
    expect(page.locator("#installation-strategy-value")).not_to_contain_text("Minimize cost")
    expect(page.locator("#strategy")).to_be_disabled()
    expect(page.get_by_role("button", name="Edit installation", exact=True)).to_be_hidden()
    _assert_recovered_strategy_baseline(page, url, headers, physical_before)


def test_slow_initial_preference_survives_repeated_discovery(app_page):
    """Successful preference reads slower than discovery still settle once instead of starving the editor."""
    page, url = app_page
    page.clock.install()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.put(
        url + "/v1/strategy",
        headers=headers,
        data={"strategy": "minimize consumption", "expected_strategy": "minimize cost"},
    ).ok
    saved = page.request.get(url + "/v1/strategy", headers=headers).json()
    pending = []

    def hold_preference(route):
        """Delay successful replies while the real discovery timer continues issuing setup reads."""
        pending.append(route)
        page.evaluate("window.preferenceReadHeld = true")

    page.route("**/v1/strategy", hold_preference)
    page.goto(url + "/setup")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.wait_for_function("() => window.preferenceReadHeld === true")
    expect(page.locator("#status")).to_contain_text("Waiting for Home Assistant")
    page.get_by_role("button", name="Planning strategy", exact=True).click()
    for _ in range(3):
        with page.expect_response(lambda response: response.url.endswith("/v1/setup")):
            page.clock.fast_forward(5100)
    assert len(pending) == 1
    pending[0].fulfill(json=saved)
    expect(page.locator("#strategy")).to_have_value("minimize consumption")
    expect(page.locator("#strategy-status")).to_be_empty()
    edit_strategy(page)
    expect(page.locator("#strategy")).to_be_enabled()


@pytest.mark.parametrize("action", ["save", "reload"])
def test_explicit_preference_response_supersedes_pending_background_read(app_page, action):
    """A held read cannot delay a save or reload or overwrite the confirmed baseline."""
    page, url = app_page
    page.clock.install()
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    original = page.request.get(url + "/v1/strategy", headers=headers).json()
    physical_before = read_settings(page, url)
    if action == "save":
        edit_strategy(page)
        page.locator("#strategy").select_option("minimize consumption")
    else:
        installation_area(page, -1)
        assert page.request.put(
            url + "/v1/strategy",
            headers=headers,
            data={"strategy": "minimize consumption", "expected_strategy": "minimize cost"},
        ).ok
    pending = []

    def hold_background_only(route):
        """Hold the older passive read and let real subsequent explicit requests reach storage."""
        if route.request.method == "GET" and not pending:
            pending.append(route)
            page.evaluate("window.backgroundPreferenceHeld = true")
        else:
            route.continue_()

    page.route("**/v1/strategy", hold_background_only)
    page.route("**/v1/setup?refresh=1", lambda route: route.fulfill(json=physical_before))
    page.clock.fast_forward(31000)
    page.wait_for_function("() => window.backgroundPreferenceHeld === true")
    method = "PUT" if action == "save" else "GET"
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == method
    ):
        page.get_by_role(
            "button",
            name="Save planning strategy" if action == "save" else "Refresh Home Assistant data",
            exact=True,
        ).click()
    expect(page.locator("#strategy")).to_have_value("minimize consumption")
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == "GET"
    ):
        pending[0].fulfill(json=original)
    expect(page.locator("#strategy")).to_have_value("minimize consumption")
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert (
        page.request.get(url + "/v1/strategy", headers=headers).json()["requested"]
        == "minimize consumption"
    )
    assert read_settings(page, url)["installation"] == physical_before["installation"]


def _verify_strategy_reload_overlapping_prices(page, prices, saved_goal, action):
    """Release the older price poll while explicit strategy reload owns the baseline."""
    price_pending = []

    def hold_price(route):
        """Expose completion of the browser route callback without a timing-based sleep."""
        price_pending.append(route)
        page.evaluate("window.heldPriceRequest = true")

    page.route("**/v1/prices", hold_price)
    page.clock.fast_forward(31000)
    page.wait_for_function("() => window.heldPriceRequest === true")
    assert len(price_pending) == 1
    strategy_pending = []

    def preference_response(route):
        """Hold the explicit read while allowing the older price poll's later read to finish."""
        if not strategy_pending:
            strategy_pending.append(route)
            page.evaluate("window.explicitPreferenceHeld = true")
        else:
            route.fulfill(
                json={
                    "requested": saved_goal,
                    "issue": None,
                    "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
                    "solver_budget_s": 120,
                    "solver_budget_bounds_s": [120, 240],
                }
            )

    page.route("**/v1/strategy", preference_response)
    with page.expect_request("**/v1/strategy"):
        page.get_by_role(
            "button",
            name="Cancel" if action == "cancel" else "Refresh Home Assistant data",
            exact=True,
        ).click()
    page.wait_for_function("() => window.explicitPreferenceHeld === true")
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Discarding changes" if action == "cancel" else "Refreshing settings"
    )
    expect(page.locator("#strategy")).to_be_disabled()
    price_pending[0].fulfill(json=prices)
    expect(page.locator("#price-market")).to_contain_text("overlap-test")
    expect(page.locator("#strategy")).to_be_disabled()
    strategy_pending[0].fulfill(
        json={
            "requested": saved_goal,
            "issue": None,
            "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
            "solver_budget_s": 120,
            "solver_budget_bounds_s": [120, 240],
        }
    )
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.locator("#strategy")).to_have_value(saved_goal)


def _assert_strategy_remains_saved_after_poll(page, url, headers, saved_goal):
    """Confirm the subsequent compare-and-set uses the external baseline and survives polling."""
    page.unroute("**/v1/strategy")
    page.unroute("**/v1/prices")
    page.unroute("**/v1/setup?refresh=1")
    edit_strategy(page)
    next_goal = "minimize consumption" if saved_goal == "minimize cost" else "minimize cost"
    page.get_by_label("Optimization goal", exact=True).select_option(next_goal)
    with page.expect_request(
        lambda request: request.url.endswith("/v1/strategy") and request.method == "PUT"
    ) as saved_request:
        page.get_by_role("button", name="Save planning strategy", exact=True).click()
    assert saved_request.value.post_data_json == {
        "strategy": next_goal,
        "expected_strategy": saved_goal,
    }
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert page.request.get(url + "/v1/strategy", headers=headers).json()["requested"] == next_goal
    with page.expect_response(
        lambda response: response.url.endswith("/v1/strategy") and response.request.method == "GET"
    ):
        page.clock.fast_forward(31000)
    expect(page.locator("#strategy")).to_have_value(next_goal)
    expect(page.locator("#strategy-status")).to_be_empty()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")


@pytest.mark.parametrize("action", ["cancel", "reload"])
def test_strategy_reload_owns_baseline_during_inflight_price_poll(app_page, action):
    """A delayed price poll cannot supersede explicit reload/discard or confirm a stale strategy baseline."""
    page, url = app_page
    page.clock.install()
    discover(page, url)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    physical_before = read_settings(page, url)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    saved_goal = "minimize consumption"
    if action == "cancel":
        installation_area(page, 0, edit=True)
        page.get_by_label("Maximum grid import (kW)", exact=True).fill("7")
        expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    else:
        installation_area(page, -1)
    assert page.request.put(
        url + "/v1/strategy",
        headers=headers,
        data={"strategy": saved_goal, "expected_strategy": "minimize cost"},
    ).ok
    prices = page.request.get(url + "/v1/prices", headers=headers).json()
    prices["market_area"] = "overlap-test"
    page.route("**/v1/setup?refresh=1", lambda route: route.fulfill(json=physical_before))
    _verify_strategy_reload_overlapping_prices(page, prices, saved_goal, action)
    assert read_settings(page, url)["installation"] == physical_before["installation"]
    assert page.request.get(url + "/v1/strategy", headers=headers).json()["requested"] == saved_goal
    _assert_strategy_remains_saved_after_poll(page, url, headers, saved_goal)


def test_pairing_reload_during_strategy_save_keeps_the_committed_choice(app_page):
    """The explicit reload after pairing must yield the preference baseline to the PUT."""
    page, url = app_page
    page.clock.install()
    page.route(
        "**/v1/pairing",
        lambda route: route.fulfill(
            json={
                "supervisor_managed": False,
                "paired": False,
                "pending": [
                    {"name": "Test Home Assistant", "verification": "123456", "request_id": "test"}
                ],
            }
        ),
    )
    approve = []
    page.route("**/v1/pairing/approve", lambda route: approve.append(route))
    page.goto(url + "/setup")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with page.expect_request("**/v1/pairing/approve"):
        page.get_by_role("button", name="Pair this Home Assistant", exact=True).click()
    edit_strategy(page)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    baseline = page.request.get(
        url + "/v1/strategy", headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()
    pending = []

    def preference(route):
        if route.request.method == "PUT":
            pending.append((route, route.fetch()))
        else:
            route.fulfill(json=baseline)

    page.route("**/v1/strategy", preference)
    page.route("**/v1/setup?refresh=1", lambda route: route.fulfill(json=read_settings(page, url)))
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Saving changes")
    with page.expect_request(lambda request: request.url.endswith("/v1/prices")):
        approve[0].fulfill(json={})
    route, response = pending[0]
    assert response.ok
    route.fulfill(response=response)
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.locator("#strategy")).to_have_value("minimize consumption")


def test_unreadable_saved_tolerances_can_be_replaced_with_displayed_values(app_page):
    """Require explicit replacement even when the displayed fallback values are kept."""
    page, url = app_page
    page.route(
        "**/v1/strategy",
        lambda route: (
            route.fulfill(
                json={
                    "requested": "minimize cost",
                    "issue": "strategy_configuration_unreadable",
                    "currency": "EUR",
                    "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
                    "solver_budget_s": 120,
                    "solver_budget_bounds_s": [120, 240],
                }
            )
            if route.request.method == "GET"
            else route.continue_()
        ),
    )
    page.goto(url + "/setup")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_strategy(page)
    expect(page.locator("#strategy-status")).to_contain_text("confirm the values under Advanced")
    page.get_by_text("Advanced", exact=True).click()
    expect(page.get_by_label("Absolute cost tolerance (€)", exact=True)).to_be_visible()
    confirmation = page.get_by_label("Replace saved advanced settings with these values")
    expect(confirmation).not_to_be_checked()
    confirmation.check()
    with page.expect_request(
        lambda request: request.url.endswith("/v1/strategy") and request.method == "PUT"
    ) as saved:
        page.get_by_role("button", name="Save planning strategy", exact=True).click()
    draft = saved.value.post_data_json
    assert draft["solver_budget_s"] == draft["expected_solver_budget_s"] == 120
    assert (
        draft["financial_tolerance"]
        == draft["expected_financial_tolerance"]
        == {
            "absolute": 0.25,
            "relative_percent": 0.5,
        }
    )
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.locator("#strategy-status")).to_be_empty()


def test_pending_discovery_cannot_supersede_saved_strategy_baseline(app_page):
    """An Energy-discovery retry during a real strategy save must preserve its confirmed baseline and next CAS write."""
    page, url = app_page
    page.clock.install()
    page.goto(url + "/setup")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_strategy(page)
    wait_for_product_reads(page)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    pending = []

    def hold_explicit_preference(route):
        """Commit the real PUT and hold delivery while discovery refreshes its own settings."""
        if route.request.method == "PUT":
            pending.append((route, route.fetch()))
            page.evaluate("window.savedPreferenceResponseHeld = true")
        else:
            route.abort()

    page.route("**/v1/strategy", hold_explicit_preference)
    with page.expect_request(
        lambda request: request.url.endswith("/v1/strategy") and request.method == "PUT"
    ):
        page.get_by_role("button", name="Save planning strategy", exact=True).click()
    page.wait_for_function("() => window.savedPreferenceResponseHeld === true")
    expect(page.locator("#installation-save-state")).to_contain_text("Saving changes")
    page.clock.fast_forward(5100)
    expect(page.locator("#status")).to_contain_text("Waiting for Home Assistant")
    expect(page.locator("#strategy")).to_be_disabled()
    route, response = pending[0]
    assert response.ok
    route.fulfill(response=response)
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    expect(page.locator("#strategy")).to_have_value("minimize consumption")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.get(url + "/v1/strategy", headers=headers).json() == {
        "requested": "minimize consumption",
        "issue": None,
        "financial_tolerance": {"absolute": 0.25, "relative_percent": 0.5},
        "solver_budget_s": 120,
        "solver_budget_bounds_s": [120, 240],
        "currency": None,
    }
    page.unroute("**/v1/strategy")
    edit_strategy(page)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize cost")
    with page.expect_request(
        lambda request: request.url.endswith("/v1/strategy") and request.method == "PUT"
    ) as saved_request:
        page.get_by_role("button", name="Save planning strategy", exact=True).click()
    assert saved_request.value.post_data_json == {
        "strategy": "minimize cost",
        "expected_strategy": "minimize consumption",
    }
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert (
        page.request.get(url + "/v1/strategy", headers=headers).json()["requested"]
        == "minimize cost"
    )
    assert read_settings(page, url)["installation"] is None
    page.clock.fast_forward(5100)
    expect(page.locator("#strategy")).to_have_value("minimize cost")
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")


def _assert_installation_diagram_tabs(page, settings, diagram):
    """Check diagram tabpanel visibility and keyboard tab switching."""
    expect(diagram).to_be_visible()
    diagram_tab = page.get_by_role("tab", name="Installation diagram", exact=True)
    diagram_tab.focus()
    diagram_tab.press("End")
    expect(settings).to_have_attribute("aria-selected", "true")
    settings.press("Home")
    expect(diagram).to_be_visible()


def _assert_installation_diagram_solar_geometry(diagram, shared_converter):
    """Check home/grid cards and solar wire geometry for the converter mode."""
    home_and_grid = diagram.locator(".installation-diagram-grid")
    expect(home_and_grid.locator("strong")).to_have_text("Home and grid")
    expect(home_and_grid.locator("small")).to_have_text("Shared AC bus")
    branches = diagram.locator(".installation-diagram-branch")
    expect(branches).to_have_count(1 if shared_converter else 2)
    roof = diagram.get_by_role("button", name="roof")
    expect(roof).to_be_visible()
    expect(roof).to_have_attribute("data-connection", "dc" if shared_converter else "ac")
    assert diagram.evaluate(
        """(panel, hybrid) => {
          const path = panel.querySelector(".installation-diagram-solar-wire");
          const endpoint = path.getPointAtLength(path.getTotalLength());
          const origin = path.ownerSVGElement.getBoundingClientRect();
          const ac = panel.querySelector(".installation-diagram-grid").getBoundingClientRect();
          const dc = panel.querySelector(".installation-diagram-converter").getBoundingClientRect();
          const y = endpoint.y + origin.top;
          if (hybrid) {
            const start = path.getPointAtLength(0);
            const exit = path.getPointAtLength(17);
            const approach = path.getPointAtLength(path.getTotalLength() - 12);
            const acLines = [...panel.querySelectorAll(".installation-diagram-ac-wire")];
            const acJoin = new DOMPoint((ac.left + ac.right) / 2 + 5 - origin.left, ac.bottom + 14 - origin.top);
            return Math.abs(exit.y - start.y - 14) < 0.1 && acLines.some(line => line.isPointInStroke(acJoin)) &&
              Math.abs(y - (dc.top + dc.bottom) / 2) < 0.1 &&
              Math.abs(endpoint.y - approach.y) < 0.1 && Math.abs(endpoint.x - approach.x) > 11.9;
          }
          const source = panel.querySelector(".installation-diagram-solar button").getBoundingClientRect();
          const start = path.getPointAtLength(0);
          const straight = Math.abs(path.getTotalLength() - (endpoint.y - start.y)) < 0.1;
          const centered = Math.abs(start.x + origin.left - (source.left + source.right) / 2) < 1;
          return straight && centered && Math.abs(y - ac.top) <= 2;
        }""",
        shared_converter,
    )


def _assert_installation_diagram_battery_geometry(page, diagram):
    """Check battery wire alignment, charge text and horizontal overflow."""
    expect(diagram.locator(".installation-diagram-battery")).to_have_count(2)
    assert diagram.evaluate("""panel => {
      const paths = [...panel.querySelectorAll(".installation-diagram-ac-wire")];
      const unique = new Set(paths.map(path => path.getAttribute("d")));
      const edges = [...panel.querySelectorAll(".installation-diagram-battery .installation-diagram-edge")];
      const directionLines = [...panel.querySelectorAll(".installation-diagram-direction-wire")];
      const aligned = edges.every(edge => {
        const arrow = getComputedStyle(edge, "::after");
        const bounds = edge.getBoundingClientRect();
        return directionLines.filter(line => {
          const origin = line.ownerSVGElement.getBoundingClientRect();
          const start = line.getPointAtLength(0);
          const length = line.getTotalLength();
          const end = line.getPointAtLength(length);
          const arrowX = bounds.left + parseFloat(arrow.left) - origin.left;
          return Math.abs(start.x - arrowX) < 0.1 && Math.abs(end.x - arrowX) < 0.1 &&
            Math.abs(end.y - start.y - length) < 0.1 && start.y + origin.top <= bounds.top + 0.1 &&
            Math.abs(end.y + origin.top - bounds.bottom) < 0.1;
        }).length === 1;
      });
      const dc = panel.querySelector(".installation-diagram-dc-wire");
      const ports = edges.map(edge => edge.getBoundingClientRect());
      if (dc && ports.every(port => port.top === ports[0].top)) {
        const origin = dc.ownerSVGElement.getBoundingClientRect();
        const inverter = panel.querySelector(".installation-diagram-converter").getBoundingClientRect();
        const centers = [...ports, inverter].map(port => (port.left + port.right) / 2 - origin.left);
        const y = ports[0].top - origin.top - 10;
        const left = Math.min(...centers);
        const right = Math.max(...centers);
        if (Math.abs(y + origin.top - inverter.bottom - 14) > 0.1 ||
            !dc.isPointInStroke(new DOMPoint(left + 2, y)) ||
            !dc.isPointInStroke(new DOMPoint(right - 2, y)) ||
            dc.isPointInStroke(new DOMPoint(left - 2, y)) ||
            dc.isPointInStroke(new DOMPoint(right + 2, y))) return false;
      }
      return paths.length > 0 && paths.length === unique.size && aligned;
    }""")
    expect(diagram.locator(".installation-diagram-battery").first).to_contain_text("98.0% Charge")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def _assert_installation_diagram_default_routes(page, diagram, shared_converter):
    """Check default route values, capture evidence and solar route selection."""
    source = diagram.get_by_role("combobox", name="Source", exact=True)
    target = diagram.get_by_role("combobox", name="Destination", exact=True)
    result = diagram.get_by_role("list", name="Power at each step")
    expect(source).to_have_value("solar-0")
    expect(target).to_have_value("battery-0" if shared_converter else "home")
    expect(result).to_contain_text("980 W" if shared_converter else "1,000 W")
    expect(diagram.locator(".installation-diagram-solar-wire.is-active")).to_have_count(1)
    captures = Path("results/ci/installation-diagram")
    captures.mkdir(parents=True, exist_ok=True)
    viewport = page.viewport_size
    if shared_converter:
        page.set_viewport_size({"width": viewport["width"], "height": 2100})
        page.evaluate("window.scrollTo(0, 0)")
        diagram.screenshot(path=str(captures / f"default-route-{viewport['width']}.png"))
        page.set_viewport_size(viewport)
    source.select_option(label="No route selected")
    expect(diagram.get_by_role("spinbutton", name="Source power (W)")).to_be_disabled()
    target.select_option("battery-1")
    expect(result).to_have_count(0)
    source.select_option("solar-0")
    expect(result).to_contain_text("980 W" if shared_converter else "940.8 W")
    expect(diagram.locator(".installation-diagram-solar-wire.is-active")).to_have_count(1)
    if shared_converter:
        expect(diagram.locator(".installation-diagram-grid.is-on-route")).to_have_count(0)
        expect(diagram.locator(".installation-diagram-converter.is-on-route")).to_have_count(1)


def _assert_installation_diagram_grid_route(page, diagram, shared_converter):
    """Check the grid route, reset behavior and battery editor navigation."""
    source = diagram.get_by_role("combobox", name="Source", exact=True)
    target = diagram.get_by_role("combobox", name="Destination", exact=True)
    result = diagram.get_by_role("list", name="Power at each step")
    source.select_option("grid")
    expect(result).to_contain_text("940.8 W")
    expect(diagram.locator(".installation-route-efficiency strong")).to_have_text("94.08%")
    expect(diagram.locator(".installation-diagram-solar-wire.is-active")).to_have_count(0)
    expect(diagram.locator(".installation-diagram-direction-wire.is-active")).to_have_count(2)
    filled = diagram.locator(".installation-diagram-node.is-on-route")
    expect(filled).to_have_count(3)
    assert filled.evaluate_all(
        """cards => {
            const inactive = cards[0].closest(".installation-diagram-board")
                .querySelector(".installation-diagram-node:not(.is-on-route)");
            const inactiveBackground = getComputedStyle(inactive).backgroundColor;
            return cards.every(card => getComputedStyle(card).backgroundColor !== inactiveBackground);
        }"""
    )
    captures = Path("results/ci/installation-diagram")
    viewport = page.viewport_size
    page.set_viewport_size({"width": viewport["width"], "height": 2100})
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=str(captures / f"{shared_converter}-{viewport['width']}.png"), full_page=True
    )
    page.set_viewport_size(viewport)
    source.select_option(label="No route selected")
    expect(target).to_have_value("")
    expect(result).to_have_count(0)
    expect(diagram.locator(".installation-route-efficiency")).to_have_count(0)
    expect(diagram.locator(".is-on-route, .installation-diagram-board .is-active")).to_have_count(0)
    diagram.get_by_role("button", name="Battery 2 Battery storage").click()
    expect(page.locator("#installation-battery")).to_have_value("1")
    expect(diagram).to_be_hidden()
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram", exact=True).click()
    expect(source).to_have_value("")
    expect(target).to_have_value("")
    expect(result).to_have_count(0)


@pytest.mark.parametrize("shared_converter", [True, False], ids=["shared", "separate"])
def test_installation_diagram_follows_saved_converter_connections(app_page, shared_converter):
    """Show the saved converter links and let a user open a specific battery editor."""
    page, url = app_page
    _configure_summary_capacities(page, url, 2, shared_converter)
    installation_area(page, 0)
    settings = page.get_by_role("tab", name="Connection and household settings", exact=True)
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    _assert_installation_diagram_tabs(page, settings, diagram)
    _assert_installation_diagram_solar_geometry(diagram, shared_converter)
    _assert_installation_diagram_battery_geometry(page, diagram)
    _assert_installation_diagram_default_routes(page, diagram, shared_converter)
    _assert_installation_diagram_grid_route(page, diagram, shared_converter)


def test_installation_diagram_defaults_to_charging_without_solar(app_page):
    """Cap the default grid route at the dedicated inverter's configured AC input limit."""
    page, url = app_page
    _discovered_installation_devices(page, url, "battery", 1)
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    battery = page.locator("#battery-rows > fieldset").first
    battery.get_by_label("Maximum charge power (kW)", exact=True).fill("0.24")
    battery.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    battery.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")
    finish(page)
    installation_area(page, 0)
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    expect(diagram.get_by_role("combobox", name="Source")).to_have_value("grid")
    expect(diagram.get_by_role("combobox", name="Destination")).to_have_value("battery-0")
    power = diagram.get_by_role("spinbutton", name="Source power (W)")
    expect(power).to_have_value("240")

    installation_area(page, 2, edit=True)
    battery.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    installation_area(page, 0)
    expect(power).to_have_value("1000")
    expect(diagram.get_by_role("list", name="Power at each step")).to_contain_text("940.8 W")


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_installation_diagram_animates_positive_energy_route_flow(app_page):
    """Animate only powered lines and follow the selected direction and source power."""
    page, url = app_page
    _configure_summary_capacities(page, url, 2, shared_converter=True)
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram").click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    source = diagram.get_by_role("combobox", name="Source", exact=True)
    target = diagram.get_by_role("combobox", name="Destination", exact=True)
    watts = diagram.get_by_role("spinbutton", name="Source power (W)")
    traces = diagram.locator(".is-flowing + .installation-diagram-flow-wire")
    tracks = diagram.locator(".installation-diagram-flow-track:has(+ .is-flowing)")
    active_lines = diagram.locator("svg .is-active")
    board = diagram.locator(".installation-diagram-board")

    expect(traces).to_have_count(2)
    source.select_option(label="No route selected")
    expect(traces).to_have_count(0)
    source.select_option("grid")
    target.select_option("battery-1")
    watts.fill("0")
    expect(active_lines).to_have_count(2)
    expect(traces).to_have_count(0)

    watts.fill("1000")
    board.scroll_into_view_if_needed()
    _assert_contrasting_flow_tracks(tracks, traces)
    slow = _trace_animation_durations(traces)
    assert slow[0] == slow[1] > 0
    for trace in traces.all():
        expect(trace).to_have_css("animation-direction", "normal")
    _assert_traces_move_along_route_wires(page, traces)

    watts.fill("4000")
    board.scroll_into_view_if_needed()
    fast = _trace_animation_durations(traces)
    assert 0 < fast[0] == fast[1] < slow[0]
    if not urlsplit(url).path:
        _capture_installation_flow(page, diagram, traces.first)

    watts.fill("7000")
    expect(watts).to_have_attribute("max", "4166.6")
    expect(watts).to_have_value("4166.6")
    expect(active_lines).to_have_count(2)
    expect(traces).to_have_count(2)
    watts.fill("0")
    expect(active_lines).to_have_count(2)
    expect(traces).to_have_count(0)

    source.select_option("battery-1")
    target.select_option("home")
    watts.fill("1000")
    board.scroll_into_view_if_needed()
    expect(traces).to_have_count(2)
    for trace in traces.all():
        expect(trace).to_have_css("animation-direction", "reverse")

    source.select_option("solar-0")
    target.select_option("battery-1")
    board.scroll_into_view_if_needed()
    _assert_solar_trace_animates(diagram)

    source.select_option("battery-0")
    target.select_option("battery-1")
    _assert_traces_join_at_battery_bus(page)
    source.select_option(label="No route selected")
    expect(active_lines).to_have_count(0)
    expect(traces).to_have_count(0)


def _assert_contrasting_flow_tracks(tracks, traces):
    """Keep the continuous contrast track under both powered segments."""
    expect(traces).to_have_count(2)
    expect(tracks).to_have_count(2)
    for track, trace in zip(tracks.all(), traces.all(), strict=True):
        expect(track).to_have_css("stroke-width", "2px")
        expect(track).to_have_attribute("d", trace.get_attribute("d"))


def _assert_solar_trace_animates(diagram):
    """Keep the original solar line animated with the same contrast treatment."""
    trace = diagram.locator(".installation-diagram-solar-wire.is-flowing + path")
    track = diagram.locator(
        ".installation-diagram-flow-track:has(+ .installation-diagram-solar-wire.is-flowing)"
    )
    expect(trace).to_have_css("animation-name", "installation-wire-flow")
    expect(trace).to_have_css("animation-direction", "normal")
    expect(track).to_have_attribute("d", trace.get_attribute("d"))


def _assert_traces_join_at_battery_bus(page):
    """Observe both traces in one rendered frame while the box can be redrawn."""
    page.wait_for_function(
        """() => {
            const paths = [...document.querySelectorAll(".is-flowing + .installation-diagram-flow-wire")];
            if (paths.length !== 2 || !paths[0].ownerSVGElement) return false;
            const [a, b] = paths.map(path => path.getPointAtLength(0));
            const svg = paths[0].ownerSVGElement;
            const inverter = svg.parentElement.querySelector(".installation-diagram-converter")
                .getBoundingClientRect();
            const origin = svg.getBoundingClientRect();
            return Math.abs(a.x - b.x) < 0.1 && Math.abs(a.y - b.y) < 0.1 &&
                origin.top + a.y > inverter.bottom + 5;
        }"""
    )


def _trace_animation_durations(traces):
    """Wait for the route animation and read the actual duration of each trace."""
    expect(traces.first).to_have_css("animation-name", "installation-wire-flow")
    return traces.evaluate_all(
        "paths => paths.map(path => parseFloat(getComputedStyle(path).animationDuration))"
    )


def _assert_traces_move_along_route_wires(page, traces):
    """Verify that the visible marks move on the existing wire geometry."""
    assert traces.evaluate_all(
        """paths => paths.every(path => {
            const port = path.previousElementSibling;
            const tip = path.getPointAtLength(path.getTotalLength());
            const portTip = port.getPointAtLength(port.getTotalLength());
            return path.getTotalLength() > port.getTotalLength() + 10 &&
                Math.hypot(tip.x - portTip.x, tip.y - portTip.y) < 0.1;
        })"""
    )
    initial_offset = traces.first.evaluate("path => getComputedStyle(path).strokeDashoffset")
    page.wait_for_function(
        """offset => {
            const trace = document.querySelector(".is-flowing + .installation-diagram-flow-wire");
            return trace && getComputedStyle(trace).strokeDashoffset !== offset;
        }""",
        arg=initial_offset,
    )


def _capture_installation_flow(page, diagram, trace, filename="flow"):
    """Keep the sticky controls outside the screenshot of the running route."""
    captures = Path("results/ci/installation-diagram")
    captures.mkdir(parents=True, exist_ok=True)
    viewport = page.viewport_size
    page.set_viewport_size({"width": viewport["width"], "height": 2100})
    try:
        page.evaluate("window.scrollTo(0, 0)")
        expect(trace).to_have_css("animation-name", "installation-wire-flow")
        diagram.screenshot(path=str(captures / f"{filename}-{viewport['width']}.png"))
    finally:
        page.set_viewport_size(viewport)


def test_installation_diagram_uses_exact_efficiencies_and_saved_reassignment(app_page):
    """Update a hybrid battery route in the running page without rounding or stale links."""
    page, url = app_page
    _configure_summary_capacities(page, url, 2, shared_converter=True)
    installation_area(page, 2, edit=True)
    page.locator("#installation-battery").select_option("0")
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Charge efficiency (%)", exact=True).fill("98.451")
    editor.get_by_label("Discharge efficiency (%)", exact=True).fill("98.451")
    editor.get_by_label("Solar connection", exact=True).select_option("standalone")
    editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill("6")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram").click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    branches = diagram.locator(".installation-diagram-branch")
    expect(branches).to_have_count(2)
    expect(branches.filter(has_text="Battery inverter")).to_contain_text("Battery 1")
    expect(branches.filter(has_text="Hybrid inverter")).to_contain_text("Battery 2")
    diagram.get_by_role("combobox", name="Source", exact=True).select_option("battery-0")
    diagram.get_by_role("combobox", name="Destination", exact=True).select_option("home")
    expect(diagram.get_by_role("list", name="Power at each step")).to_contain_text("945.1 W")


def _open_shared_conversion_from_battery(page):
    """Expose the single hybrid curve on the battery that uses it."""
    page.get_by_role("button", name="Cancel", exact=True).click()
    installation_area(page, 2, edit=True)
    battery = page.locator("#battery-rows > fieldset").first
    expect(battery.get_by_label("Solar connection", exact=True)).to_have_value("summary-converter")
    expect(battery.get_by_label("Own inverter AC rating (kW)", exact=True)).to_be_hidden()
    expect(battery.locator(".battery-inverter-settings > [data-inverter-stages]")).to_be_hidden()
    battery.get_by_role("button", name="Edit conversion stages", exact=True).click()
    return page.get_by_role("dialog", name="AC/DC conversion stages")


def test_installation_diagram_applies_draft_conversion_curve_at_source_power(app_page):
    """Interpolate the AC charge curve and skip it for direct hybrid DC charging."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=True)
    solar = _edit_diagram_solar_inverter(page)
    settings = solar.locator(".solar-inverter-settings")
    expect(settings.get_by_role("heading", name="Shared inverter settings")).to_be_visible()
    expect(settings.get_by_role("combobox", name="Connected inverter", exact=True)).to_be_visible()
    evidence = Path("results/ci/power-editors")
    evidence.mkdir(parents=True, exist_ok=True)
    settings.evaluate("element => element.scrollIntoView({block: 'end'})")
    settings.screenshot(
        path=str(evidence / f"solar-inverter-settings-{page.viewport_size['width']}.png")
    )
    solar.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    field = dialog.get_by_role("tabpanel", name="AC → DC").get_by_label(
        "Efficiency (%), row 1", exact=True
    )
    field.fill("97")
    field.fill("96")
    dialog.get_by_role("button", name="Done", exact=True).click()
    expect(page.get_by_role("button", name="Save installation", exact=True)).to_be_disabled()
    stages = _open_shared_conversion_from_battery(page)
    stages.get_by_role("tab", name="AC → DC").click()
    charging = stages.get_by_role("tabpanel", name="AC → DC")
    charging.get_by_role("button", name="Add power point").click()
    ac_input = charging.get_by_label("AC input (kW), row 1", exact=True)
    ac_input.fill("1")
    ac_input.blur()
    charging.get_by_label("Efficiency (%), row 1", exact=True).fill("90")
    stages.get_by_role("button", name="Done", exact=True).click()
    _view_cross_area_diagram_draft(page)
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    source = panel.get_by_role("combobox", name="Source", exact=True)
    source.select_option("grid")
    panel.get_by_role("combobox", name="Destination", exact=True).select_option("battery-0")
    power = panel.get_by_role("spinbutton", name="Source power (W)")
    result = panel.get_by_role("list", name="Power at each step").get_by_role("listitem")
    active_inverter = panel.locator(
        ".installation-diagram-branch > .installation-diagram-edges .is-active"
    )
    expect(active_inverter).to_have_text("90.0% AC to DC")
    total = panel.locator(".installation-route-efficiency strong")
    expect(total).to_have_text("88.2%")
    power.fill("2000")
    expect(active_inverter).to_have_text("93.6% AC to DC")
    expect(result.nth(1)).to_contain_text("1,872 W")
    expect(result.last).to_contain_text("1,834.6 W")
    expect(total).to_have_text("91.73%")
    source.select_option("solar-0")
    expect(power).to_have_accessible_name("Source power (W): Inverter DC bus")
    expect(result).to_have_count(2)
    expect(result.last).to_contain_text("1,960 W")
    expect(total).to_have_text("98.0%")
    expect(
        panel.locator(".installation-diagram-branch > .installation-diagram-edges .is-active")
    ).to_have_count(0)
    source.select_option("grid")
    power.fill("6100")
    expect(power).to_have_attribute("max", "5000")
    expect(power).to_have_value("5000")
    expect(total).to_have_text("93.84%")
    power.fill("0")
    expect(total).to_have_text("Unavailable")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)
    expected_curve = [{"power_w": 1000, "efficiency": 0.9}, {"power_w": 6000, "efficiency": 0.96}]
    assert saved["installation"]["inverters"][0]["charge_stages"] == expected_curve
    assert saved["solar"]["inverters"][0]["charge_stages"] == expected_curve
    solar = _edit_diagram_solar_inverter(page)
    solar.get_by_role("button", name="Edit conversion stages", exact=True).click()
    stages = page.get_by_role("dialog", name="AC/DC conversion stages")
    charge = stages.get_by_role("tabpanel", name="AC → DC")
    expect(charge.get_by_label("Efficiency (%), row 1", exact=True)).to_have_value("90")
    stages.get_by_role("button", name="Done", exact=True).click()


def test_route_maximum_requires_a_configured_terminal_efficiency(app_page):
    """Preserve the entered source power if a battery step has no known efficiency."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 2, edit=True)
    page.get_by_label("Discharge efficiency (%)", exact=True).fill("")
    _view_cross_area_diagram_draft(page)
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    panel.get_by_role("combobox", name="Source", exact=True).select_option("battery-0")
    panel.get_by_role("combobox", name="Destination", exact=True).select_option("home")
    power = panel.get_by_role("spinbutton", name="Source power (W)")
    power.fill("6100")
    expect(power).to_have_value("6100")
    expect(panel.locator("#installation-route-limit")).to_contain_text(
        "Maximum source power unavailable"
    )


def test_installation_diagram_keeps_power_when_conversion_is_unavailable(app_page):
    """Do not impose a numerical cap when an invalid draft crosses AC/DC."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=True)
    solar = _edit_diagram_solar_inverter(page)
    expect(solar.get_by_role("button", name="Edit conversion stages", exact=True)).to_be_visible()
    stages = _open_shared_conversion_from_battery(page)
    for direction, label in (("AC → DC", "AC input (kW)"), ("DC → AC", "AC output (kW)")):
        stages.get_by_role("tab", name=direction).click()
        pane = stages.get_by_role("tabpanel", name=direction)
        pane.get_by_role("button", name="Add power point").click()
        pane.get_by_label(f"{label}, row 1", exact=True).fill("6")
    stages.get_by_role("button", name="Done", exact=True).click()
    _view_cross_area_diagram_draft(page)
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    source = panel.get_by_role("combobox", name="Source", exact=True)
    target = panel.get_by_role("combobox", name="Destination", exact=True)
    power = panel.get_by_role("spinbutton", name="Source power (W)")
    note = panel.locator("#installation-route-limit")
    for start, end in (("grid", "battery-0"), ("battery-0", "home")):
        source.select_option(start)
        target.select_option(end)
        power.fill("6100")
        expect(power).to_have_value("6100")
        assert power.get_attribute("max") is None
        expect(note).to_contain_text("Maximum source power unavailable")
        expect(panel.locator(".installation-route-efficiency strong")).to_have_text("Unavailable")
    source.select_option("solar-0")
    target.select_option("battery-0")
    expect(note).to_contain_text("Maximum source power:")


def test_installation_diagram_connects_wrapped_batteries_to_the_same_dc_bus(app_page):
    """Connect both parallel batteries on a narrow board without chaining their cards."""
    page, url = app_page
    page.set_viewport_size({"width": 320, "height": 850})
    _configure_summary_capacities(page, url, 2, shared_converter=True)
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram").click()
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    expect(panel.locator(".installation-diagram-dc-wire")).to_have_count(1)
    assert panel.evaluate("""panel => {
      const line = panel.querySelector(".installation-diagram-dc-wire");
      const origin = line.ownerSVGElement.getBoundingClientRect();
      const inverter = panel.querySelector(".installation-diagram-converter").getBoundingClientRect();
      const ports = [...panel.querySelectorAll(".installation-diagram-battery .installation-diagram-edge")]
          .map(port => port.getBoundingClientRect());
      const directionLines = [...panel.querySelectorAll(".installation-diagram-direction-wire")];
      const unrouted = ports.some(port => {
          const center = (port.left + port.right) / 2 - origin.left;
        const junction = new DOMPoint(center, port.top - origin.top - 10);
        const vertical = new DOMPoint(center, port.top - origin.top - 5);
        return !line.isPointInStroke(junction) ||
          !directionLines.some(path => path.isPointInStroke(vertical));
      });
      return ports[2].top > ports[0].top && !unrouted &&
          line.isPointInStroke(new DOMPoint(
              (inverter.left + inverter.right) / 2 - origin.left, inverter.bottom - origin.top + 1
          ));
    }""")


def _view_cross_area_diagram_draft(page):
    """Render a simulated cross-area draft while maintenance locks normal area navigation."""
    area = page.get_by_role("combobox", name="Installation section", exact=True)
    expect(area).to_be_disabled()
    area.evaluate("""select => {
        select.value = "0";
        select.dispatchEvent(new Event("change", {bubbles: true}));
    }""")
    page.get_by_role("tab", name="Installation diagram").click()


def _edit_diagram_solar_inverter(page):
    """Open the solar converter settings and return the source editor."""
    installation_area(page, 1, edit=True)
    solar = page.locator("#solar-rows > fieldset").first
    expect(solar.get_by_role("combobox", name="Connected inverter", exact=True)).to_be_visible()
    return solar


@pytest.mark.parametrize("renamed", [True, False], ids=["unresolved", "whitespace"])
def test_installation_diagram_resolves_normalized_draft_converter_links(app_page, renamed):
    """Keep links when only whitespace changes and exclude truly unresolved converter links."""
    page, url = app_page
    _configure_summary_capacities(page, url, 2, shared_converter=True)
    solar = _edit_diagram_solar_inverter(page)
    set_solar_inverter_id(solar, "renamed-hybrid" if renamed else "  summary-converter  ")
    _view_cross_area_diagram_draft(page)
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    expect(panel.locator(".installation-diagram-battery")).to_have_count(0 if renamed else 2)
    if renamed:
        expect(
            panel.get_by_role("button", name="Battery 1 Inverter connection unresolved")
        ).to_be_visible()
        expect(
            panel.get_by_role("button", name="Battery 2 Inverter connection unresolved")
        ).to_be_visible()
    options = panel.get_by_role("combobox", name="Destination", exact=True).locator("option")
    expect(options.filter(has_text="Battery")).to_have_count(0 if renamed else 2)


def test_installation_diagram_keeps_standalone_battery_separate_on_id_collision(app_page):
    """A conflicting draft solar ID must never let a dedicated battery charge via hybrid DC."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    saved_id = read_settings(page, url)["installation"]["batteries"][0]["inverter_id"]
    solar = _edit_diagram_solar_inverter(page)
    solar.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    set_solar_inverter_id(solar, saved_id)
    _view_cross_area_diagram_draft(page)
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    branches = panel.locator(".installation-diagram-branch")
    expect(branches).to_have_count(2)
    expect(branches.filter(has_text="Battery inverter")).to_contain_text("Battery 1")
    panel.get_by_role("combobox", name="Source", exact=True).select_option("solar-0")
    panel.get_by_role("combobox", name="Destination", exact=True).select_option("battery-0")
    expect(
        panel.get_by_role("list", name="Power at each step").get_by_role("listitem")
    ).to_have_count(4)


def test_installation_diagram_caps_export_and_inverter_at_source_boundary(app_page):
    """Express AC export and inverter limits as internal battery source power."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=True)
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram").click()
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    panel.get_by_role("combobox", name="Source", exact=True).select_option("battery-0")
    destination = panel.get_by_role("combobox", name="Destination", exact=True)
    power = panel.get_by_role("spinbutton", name="Source power (W)")
    destination.select_option("grid")
    power.fill("9000")
    expect(power).to_have_value("5369.4")
    expect(power).to_have_attribute("max", "5369.4")
    destination.select_option("home")
    power.fill("9000")
    expect(power).to_have_value("6443.2")
    expect(power).to_have_attribute("max", "6443.2")


@pytest.mark.parametrize("control", ["source", "destination", "power", "solar", "battery"])
def test_installation_diagram_retains_route_focus_during_price_refresh(app_page, control):
    """Keep keyboard focus on the same diagram control after a real background update."""
    page, url = app_page
    page.clock.install()
    _configure_summary_capacities(page, url, 2, shared_converter=True)
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram").click()
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    source = panel.get_by_role("combobox", name="Source", exact=True)
    destination = panel.get_by_role("combobox", name="Destination", exact=True)
    power = panel.get_by_role("spinbutton", name="Source power (W)")
    source.select_option("solar-0")
    destination.select_option("battery-1")
    power.fill("870")
    target = {
        "source": source,
        "destination": destination,
        "power": power,
        "solar": panel.locator(".installation-diagram-solar button").first,
        "battery": panel.locator(".installation-diagram-battery button").nth(1),
    }[control]
    target.focus()
    previous = target.element_handle()
    with page.expect_response(lambda response: response.url.endswith("/v1/prices")):
        page.clock.fast_forward(31_000)
    page.wait_for_function("(oldControl) => !oldControl.isConnected", arg=previous)
    expect(target).to_be_focused()
    expect(source).to_have_value("solar-0")
    expect(destination).to_have_value("battery-1")
    expect(power).to_have_value("870")


def test_installation_diagram_reveals_invalid_connection_settings_before_save(app_page):
    """Expose the invalid field and keep the draft, then save a valid value from the diagram."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    installation_area(page, 0, edit=True)
    grid_import = page.get_by_label("Maximum grid import (kW)", exact=True)
    grid_import.fill("")
    diagram = page.get_by_role("tab", name="Installation diagram")
    settings = page.get_by_role("tab", name="Connection and household settings", exact=True)
    save = page.get_by_role("button", name="Save installation", exact=True)
    diagram.click()
    expect(grid_import).to_be_hidden()
    save.click()
    expect(settings).to_have_attribute("aria-selected", "true")
    expect(grid_import).to_be_visible()
    expect(grid_import).to_have_value("")
    grid_import.fill("7")
    diagram.click()
    save.click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert read_settings(page, url)["installation"]["import_limit_w"] == 7000


def _configure_shared_solar_inverter(page, index, converter_id, hybrid, rating):
    """Edit a solar converter through its own first-run wizard controls."""
    page.locator("#installation-solar").select_option(str(index))
    editor = page.locator("#solar-rows > fieldset").nth(index)
    set_solar_inverter_id(editor, converter_id)
    editor.get_by_label("Hybrid inverter with battery connection", exact=True).set_checked(hybrid)
    editor.get_by_label("Inverter AC rating (kW)", exact=True).fill(rating)


@pytest.mark.parametrize(
    ("hybrid", "rating", "wires"),
    [(False, "3", 0), (True, "4", 0), (True, "3", 2)],
    ids=["hybrid-mismatch", "rating-mismatch", "matching-settings"],
)
def test_installation_diagram_reports_conflicting_solar_inverter_drafts(
    app_page, hybrid, rating, wires
):
    """Match Setup's shared inverter validation in the normal first-run wizard."""
    page, url = app_page
    _discovered_installation_devices(page, url, "solar", 3)
    connect(page)
    grid(page)
    _configure_shared_solar_inverter(page, 0, "shared", True, "3")
    _configure_shared_solar_inverter(page, 1, " shared ", hybrid, rating)
    _configure_shared_solar_inverter(page, 2, "independent", False, "3")
    page.get_by_role("button", name="Connection", exact=True).click()
    page.get_by_role("tab", name="Installation diagram").click()
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    expect(panel.get_by_text("Conflicting inverter settings", exact=True)).to_have_count(2 - wires)
    expect(panel.locator(".installation-diagram-converter")).to_have_count(wires // 2)
    paths = panel.locator(".installation-diagram-solar-wire")
    expect(paths).to_have_count(wires + 1)
    roof = panel.locator(".installation-diagram-solar .installation-diagram-node").nth(2)
    assert paths.last.evaluate(
        """(path, card) => {
        const origin = path.ownerSVGElement.getBoundingClientRect();
        const source = card.getBoundingClientRect();
        const start = path.getPointAtLength(0);
        return Math.abs(origin.left + start.x - (source.left + source.right) / 2) < 1;
    }""",
        roof.element_handle(),
    )


@pytest.mark.parametrize("hybrid_first", [True, False])
def test_installation_diagram_keeps_wrapped_ac_and_dc_solar_wires_distinct(app_page, hybrid_first):
    """Keep the AC and DC routes distinguishable past unresolved cards on the second row."""
    page, url = app_page
    page.set_viewport_size({"width": 390, "height": 844})
    _discovered_installation_devices(page, url, "solar", 4)
    connect(page)
    grid(page)
    _configure_shared_solar_inverter(page, 0, "first", hybrid_first, "3")
    _configure_shared_solar_inverter(page, 1, "second", not hybrid_first, "3")
    _configure_shared_solar_inverter(page, 2, "conflict", True, "3")
    _configure_shared_solar_inverter(page, 3, "conflict", False, "3")
    page.get_by_role("button", name="Connection", exact=True).click()
    page.get_by_role("tab", name="Installation diagram").click()
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    expect(panel.get_by_text("Conflicting inverter settings", exact=True)).to_have_count(2)
    paths = panel.locator(".installation-diagram-solar-wire")
    expect(paths).to_have_count(2)

    assert _solar_wires_are_distinct(paths)
    ac = paths.nth(int(hybrid_first))
    assert ac.evaluate(
        """path => {
            const length = path.getTotalLength();
            const tip = path.getPointAtLength(length);
            const approach = path.getPointAtLength(length - 22);
            return Math.abs(tip.x - approach.x) < 0.25 && tip.y - approach.y > 21;
        }"""
    )

    source = panel.get_by_role("combobox", name="Source", exact=True)
    source.select_option(f"solar-{int(hybrid_first)}")
    panel.get_by_role("combobox", name="Destination", exact=True).select_option("home")
    power = panel.get_by_role("spinbutton", name="Source power (W)")
    power.fill("4000")
    expect(power).to_have_value("3000")
    expect(panel.locator(".installation-route-efficiency strong")).to_have_text("100.0%")
    expect(
        panel.locator('[data-connection="ac"]').get_by_text("Solar PV: AC output", exact=True)
    ).to_be_visible()
    expect(panel.locator(".installation-diagram-forecast-label")).to_have_text("DC to AC: 96.0%")
    expect(
        panel.locator('[data-connection="dc"]').get_by_text("Hybrid PV: DC output", exact=True)
    ).to_be_visible()
    assert ac.evaluate(
        """path => {
            const first = path.getPointAtLength(0);
            const approach = path.getPointAtLength(22);
            return Math.abs(first.x - approach.x) < 0.25 && approach.y - first.y > 21;
        }"""
    )
    expect(panel.locator(".installation-diagram-direction-wire.is-active")).to_have_count(0)
    if hybrid_first:
        trace = panel.locator(".installation-diagram-solar-wire.is-flowing + path")
        _capture_installation_flow(page, panel, trace, "flow-solar")


def _solar_wires_are_distinct(paths):
    """Compare the orthogonal SVG segments from independently wired solar cards."""
    return paths.evaluate_all(
        """paths => {
            const segments = path => {
                const [start, ...commands] = path.getAttribute("d").split(" ");
                let [x, y] = start.slice(1).split(",").map(Number);
                return commands.map(command => {
                    const axis = command[0];
                    const next = Number(command.slice(1));
                    const segment = axis === "H" ? [axis, y, x, next] : [axis, x, y, next];
                    if (axis === "H") x = next;
                    else y = next;
                    return segment;
                });
            };
            const routes = paths.map(segments);
            return routes.every((route, index) => !route.some(([axis, fixed, start, end]) =>
                routes.slice(index + 1).flat().some(([otherAxis, otherFixed, otherStart, otherEnd]) =>
                    axis === otherAxis && Math.abs(fixed - otherFixed) < 0.5 &&
                    Math.min(Math.max(start, end), Math.max(otherStart, otherEnd)) -
                        Math.max(Math.min(start, end), Math.min(otherStart, otherEnd)) > 1
                )
            ));
        }"""
    )


def test_installation_diagram_keeps_distinct_hybrid_inverter_rails(app_page):
    """Keep distinct DC buses separate when several hybrid inverters share a side."""
    page, url = app_page
    _discovered_installation_devices(page, url, "solar", 5)
    connect(page)
    grid(page)
    for index in range(5):
        _configure_shared_solar_inverter(page, index, f"inverter-{index}", index < 4, "3")
    page.get_by_role("button", name="Connection", exact=True).click()
    page.get_by_role("tab", name="Installation diagram").click()
    panel = page.get_by_role("tabpanel", name="Installation diagram")
    expect(panel.locator(".installation-diagram-converter")).to_have_count(4)
    paths = panel.locator(".installation-diagram-solar-wire")
    expect(paths).to_have_count(5)
    assert _solar_wires_are_distinct(paths)
    assert paths.evaluate_all(
        """paths => paths.slice(0, 4).every(path => {
            const length = path.getTotalLength();
            const tip = path.getPointAtLength(length);
            const approach = path.getPointAtLength(length - 12);
            return Math.abs(tip.y - approach.y) < 0.1 && Math.abs(tip.x - approach.x) > 11.9;
        })"""
    )


def test_standalone_session_survives_reload_and_other_pages(app_page):
    """Connect once and let the browser session authenticate setup reloads and navigation."""
    page, url = app_page
    if "/api/hassio_ingress/" in url:
        pytest.skip("Standalone browser session only")
    discover(page, url)
    connect(page)
    expect(page.get_by_role("heading", name="Connection and household", exact=True)).to_be_visible()
    page.reload()
    expect(page.locator("#connect")).to_be_hidden()
    expect(page.locator("#installation-shell")).to_be_visible()
    expect(page.get_by_role("heading", name="Home Assistant", exact=True)).to_be_visible()
    page.goto(url + "/contract")
    expect(page.locator("#contract-connect")).to_be_hidden()
    assert (
        page.evaluate("Object.keys(localStorage).length + Object.keys(sessionStorage).length") == 0
    )


def test_installation_diagram_shows_standalone_dc_meter_conversion(app_page):
    """A standalone DC-metered roof route highlights its converter before home receives 960 W."""
    page, url = app_page
    _configure_summary_capacities(page, url, 1, shared_converter=False)
    solar = read_settings(page, url)["solar"]
    response = page.request.put(
        url + "/v1/solar",
        headers={"Authorization": f"Bearer {TOKEN}"},
        data={
            "sources": [{**source, "measurement_boundary": "dc"} for source in solar["sources"]],
            "inverters": solar["inverters"],
            "expected_version": solar["version"],
        },
    )
    assert response.ok
    page.reload()
    connect(page)
    installation_area(page, 0)
    page.get_by_role("tab", name="Installation diagram").click()
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    dc_card = diagram.locator('.installation-diagram-solar [data-connection="dc"]')
    expect(dc_card.get_by_text("Solar PV: DC output", exact=True)).to_be_visible()
    converter = diagram.locator(".installation-diagram-branch").filter(has_text="Solar inverter")
    expect(converter).to_have_count(1)
    diagram.get_by_role("combobox", name="Source", exact=True).select_option("solar-0")
    diagram.get_by_role("combobox", name="Destination", exact=True).select_option("home")
    expect(converter.locator(".installation-diagram-converter.is-on-route")).to_have_count(1)
    expect(converter.locator(".installation-diagram-edge.is-active")).to_have_text("96.0% DC to AC")
    expect(diagram.get_by_role("list", name="Power at each step")).to_contain_text("960 W")


def test_battery_power_schedule_sections_and_saved_limits(app_page):
    """Edit a midnight window in ordinary sections and reopen its exact saved values."""
    page, url = app_page
    page.clock.install()
    catalogue = _discovered_installation_devices(page, url, "battery", 1)
    catalogue["entities"].append(
        {
            "entity_id": "binary_sensor.normal_power_requested",
            "name": "Inverter island mode",
            "unit": "",
            "device_class": "",
            "state_class": "",
            "device_id": "",
        }
    )
    _publish_installation_catalogue(page, url, catalogue)
    connect(page)
    _choose_island_sensor_for_battery_test(page, url, catalogue)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    editor = page.locator("#battery-rows > fieldset").first
    editor.get_by_label("Maximum charge power (kW)", exact=True).fill("2.01")
    editor.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
    editor.get_by_label("Own inverter AC rating (kW)", exact=True).fill("3")
    toggle = editor.get_by_label("Limit battery power at set times")
    night_charge = editor.get_by_label("Scheduled charge limit (kW)", exact=True)
    expect(editor.get_by_role("heading", name="Measurements", exact=True)).to_be_visible()
    meter = editor.get_by_label("Energy discharged from the battery", exact=True)
    expect(meter).to_be_disabled()
    expect(meter).to_be_hidden()
    expect(
        editor.get_by_text("Energy discharged from the battery:", exact=False).last
    ).to_be_visible()
    expect(night_charge).to_be_hidden()
    toggle.check()
    night_charge.fill("2.02")
    assert night_charge.evaluate("element => element.validity.rangeOverflow")
    night_charge.fill("2.01")
    editor.get_by_label("Scheduled discharge limit (kW)", exact=True).fill("0.8")
    entity = _choose_battery_power_override(page, url, catalogue)
    finish(page)
    _publish_installation_catalogue(page, url, catalogue)
    battery = read_settings(page, url)["installation"]["batteries"][0]
    assert battery["power_schedule"] == {
        "start_minute": 1320,
        "end_minute": 420,
        "charge_limit_w": 2010,
        "discharge_limit_w": 800,
        "override_entity": entity,
    }
    installation_area(page, 2)
    _assert_battery_override_status(page, url)
    installation_area(page, 2, edit=True)
    expect(toggle).to_be_checked()
    expect(night_charge).to_have_value("2.01")
    images = Path("results/ci/battery-time-limits")
    images.mkdir(parents=True, exist_ok=True)
    layout = editor.locator('[data-battery-section="power"]')
    _capture_battery_time_limits(page, layout, images, "installation-editor")
    replacement = _choose_battery_power_override(
        page, url, catalogue, entity="switch.battery_quiet_override"
    )
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert (
        read_settings(page, url)["installation"]["batteries"][0]["power_schedule"][
            "override_entity"
        ]
        == replacement
    )
    summary = page.locator("#installation-summary-content")
    expect(summary).to_contain_text(replacement)
    expect(
        summary.get_by_text("Time window applies: Home Assistant entity unavailable", exact=True)
    ).to_be_visible()
    installation_area(page, 2, edit=True)
    toggle.uncheck()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    assert "power_schedule" not in read_settings(page, url)["installation"]["batteries"][0]


def _choose_island_sensor_for_battery_test(page, url, catalogue):
    """Select an island sensor that the battery override picker must exclude."""
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/ha/source-choices/island")
        )
    ) as pending:
        _, dialog = open_sensor_picker(page, "Island mode sensor")
    assert page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "island", "id": pending.value.json()["id"], "page": catalogue},
    ).ok
    page.clock.fast_forward(1000)
    dialog.get_by_role("searchbox").fill("Inverter island mode")
    choose_sensor_in_dialog(dialog, "binary_sensor.normal_power_requested")


def _choose_battery_power_override(
    page, url, catalogue, *, entity="input_boolean.skip_battery_limits"
):
    """Offer the helper only in the real on-demand chooser response."""
    candidates = [
        {
            "entity_id": identity,
            "name": label,
            "unit": "",
            "device_class": "",
            "state_class": "",
            "device_id": "",
        }
        for identity, label in (
            ("input_boolean.skip_battery_limits", "Skip battery limits"),
            ("switch.battery_quiet_override", "Battery quiet override"),
            ("binary_sensor.normal_power_requested", "Normal power requested"),
        )
    ]
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/ha/source-choices/battery_override")
        )
    ) as pending:
        _, dialog = open_sensor_picker(page, "Skip time-based limits when active (optional)")
    assert page.request.post(
        url + "/v1/ha/source-choices",
        headers={"Authorization": f"Bearer {TOKEN}"},
        data={
            "scope": "battery_override",
            "id": pending.value.json()["id"],
            "page": {**catalogue, "entities": candidates},
        },
    ).ok
    page.clock.fast_forward(1000)
    expect(dialog.get_by_text("2 sensors", exact=True).first).to_be_visible()
    search = dialog.get_by_role("searchbox")
    search.fill("binary_sensor.normal_power_requested")
    expect(dialog.get_by_text("No matching sensors. Adjust your search.")).to_be_visible()
    search.fill(entity)
    choose_sensor_in_dialog(dialog, entity)
    if not any(row["entity_id"] == entity for row in catalogue["entities"]):
        catalogue["entities"].append(next(row for row in candidates if row["entity_id"] == entity))
    return entity


def _assert_battery_override_status(page, url):
    """Feed all three states through the app and check the refreshed saved summary."""
    headers = {"Authorization": f"Bearer {TOKEN}"}
    config = page.request.get(url + "/v1/snapshot", headers=headers).json()["measurement_config"]
    summary = page.locator("#installation-summary-content")
    expect(summary).to_contain_text("22:00–07:00")
    for value, label in (
        (1, "Time window skipped"),
        (0, "Time window applies"),
        (None, "Time window applies: Home Assistant entity unavailable"),
        (1, "Time window skipped"),
    ):
        _post_battery_override(page, url, headers, config, value)
        wait_for_product_reads(page)
        with page.expect_response(lambda response: response.url.endswith("/v1/setup")):
            page.clock.fast_forward(31000)
        expect(
            summary.get_by_text(
                "Skip battery limits (input_boolean.skip_battery_limits)", exact=True
            )
        ).to_be_visible()
        expect(summary.get_by_text(label, exact=True)).to_be_visible()
        if value == 1:
            images = Path("results/ci/battery-time-limits")
            images.mkdir(parents=True, exist_ok=True)
            _capture_battery_time_limits(
                page,
                summary.locator('[data-battery-section="power"]'),
                images,
                "installation-active",
            )


def _capture_battery_time_limits(page, section, directory, name):
    """Keep the sticky Installation toolbar above the captured section."""
    viewport = page.viewport_size
    page.set_viewport_size({**viewport, "height": 2000})
    try:
        section.evaluate("(node) => node.scrollIntoView({block: 'center', behavior: 'instant'})")
        section.screenshot(path=str(directory / f"{name}-{viewport['width']}.png"))
    finally:
        page.set_viewport_size(viewport)


def _post_battery_override(page, url, headers, config, value):
    """Send complete matching HA evidence, including an issue for an unavailable helper."""
    now = datetime.now(UTC).isoformat()
    readings, issues = [], []
    for binding in config["bindings"]:
        key, entity = binding["key"], binding["entity_id"]
        quantity = binding["quantity"]
        role_value = 0 if key == "grid.island_mode" else value
        if quantity == "binary" and role_value is None:
            issues.append({"key": key, "entity_id": entity, "reason": "unavailable"})
            continue
        readings.append(
            {
                "key": key,
                "entity_id": entity,
                "value": {"binary": role_value, "soc": 50, "power": 0, "energy": 0}[quantity],
                "unit": {"binary": "binary", "soc": "%", "power": "W", "energy": "kWh"}[quantity],
                "observed_at": now,
                "reported_at": now,
                "timestamp_kind": "ha_report",
            }
        )
    response = page.request.post(
        url + "/v1/observations",
        headers=headers,
        data={
            "config_revision": config["revision"],
            "captured_at": now,
            "readings": readings,
            "issues": issues,
            "location": {"latitude": 52, "longitude": 6, "timezone": "Europe/Amsterdam"},
        },
    )
    assert response.ok, response.text()
