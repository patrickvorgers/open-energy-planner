"""Capture useful guide figures from real pages with explicitly synthetic example data."""

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START, quality_document
from tests.frontend.browser.helpers import (
    TOKEN,
    add_price_rule,
    connect,
    discover,
    edit_price_rule,
    finish,
    fit_desktop_sidebar_for_capture,
    installation_area,
    read_settings,
    set_solar_inverter_id,
)


def authenticate(page, url, route):
    """Open a real page and authenticate with only the isolated fixture credential."""
    page.goto(url + route)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()


def capture(page, name, selector=None):
    """Retain safe synthetic captures in CI output without changing maintained assets."""
    destination = Path("results/ci/documentation-examples")
    destination.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.fonts.ready")
    page.evaluate("window.scrollTo(0, 0)")
    path = str(destination / f"{name}-{page.viewport_size['width']}.png")
    if selector:
        # A cropped component has no navigation. Keep sticky chrome outside the capture.
        mobile_bar = page.query_selector(".settings-mobilebar")
        if mobile_bar:
            visibility = mobile_bar.evaluate("""bar => {
                const previous = bar.style.visibility;
                bar.style.visibility = "hidden";
                return previous;
            }""")
        try:
            page.locator(selector).screenshot(path=path)
        finally:
            if mobile_bar:
                mobile_bar.evaluate(
                    "(bar, previous) => bar.style.visibility = previous", visibility
                )
    else:
        fit_desktop_sidebar_for_capture(page)
        page.screenshot(path=path, full_page=True)


@pytest.mark.parametrize("app_site", ["documentation"], indirect=True)
def test_documentation_plan_contains_real_solar_storage_and_daily_variation(app_page):
    """Show a solved and validated 48-hour plan with nonzero supply, use and both battery directions."""
    page, url = app_page
    page.clock.install(time=START)
    authenticate(page, url, "/overview")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.locator('[data-hours="0"]').click()
    groups = page.locator("#plan-chart").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets.map(series => ({name:series.label, values:series.data.map(point => point.y)}))"
    )
    for label in (
        "Solar production: DC",
        "Grid import: AC",
        "Battery charge: DC",
        "Battery discharge: DC",
    ):
        values = next(series["values"] for series in groups if series["name"] == label)
        assert any(value is not None and abs(value) > 0.01 for value in values), label
    expect(page.locator("#ems-costs > dl dd").first).not_to_have_text("- EUR")
    expect(page.locator(".grid-mode-block:visible").first).to_be_visible()
    capture(page, "planning-example", ".optimizer-scenario")
    capture(page, "planning-scenarios", ".scenario-card:has(#self-consumption-chart)")


@pytest.mark.parametrize("app_site", ["documentation_connected_vehicle"], indirect=True)
def test_connected_vehicle_keeps_the_same_soc_series_without_charging_commands(app_page):
    """Read the stored plan through the real Planning API and render the ordinary SoC series."""
    page, url = app_page
    page.clock.install(time=START)
    authenticate(page, url, "/overview")
    legend = page.locator("#plan-chart-legend")
    expect(legend).to_contain_text("Example EV: SoC")
    expect(legend).to_contain_text("Garage charger: Vehicle not identified")
    chart = page.locator("#plan-chart")
    data = chart.evaluate("""canvas => Chart.getChart(canvas).data.datasets
        .filter(series => series.label.includes("Example EV") || series.label.includes("Garage charger"))
        .map(series => ({label:series.label, axis:series.yAxisID,
            values:series.data.map(point => point.y)}))""")
    assert [row["label"] for row in data] == [
        "Example EV: SoC",
        "Garage charger: Vehicle not identified",
    ]
    assert [row["axis"] for row in data] == ["soc", "soc"]
    assert len(data[0]["values"]) >= 96
    assert set(data[0]["values"]) == {100}
    assert data[1]["values"] == []
    capture(page, "planning-ev-without-commands", ".optimizer-scenario")

    picker = page.get_by_label("Plan version")
    newest = picker.input_value()
    picker.select_option(index=1)
    expect(legend).to_contain_text("Example home battery: SoC")
    expect(legend).not_to_contain_text("Example EV")
    picker.select_option(newest)
    expect(legend).to_contain_text("Example EV: SoC")


def inspect_optimizer_quarter(page, chart, hour):
    """Point to the middle of a synthetic quarter using the rendered chart coordinates."""
    chart.scroll_into_view_if_needed()
    position = chart.evaluate(
        """(canvas, hour) => {
            const chart = Chart.getChart(canvas);
            return {
                x: chart.scales.x.getPixelForValue(Date.UTC(2026, 10, 4, hour, 7)),
                y: (chart.chartArea.top + chart.chartArea.bottom) / 2,
            };
        }""",
        hour,
    )
    if page.viewport_size["width"] == 390:
        chart.tap(position=position)
    else:
        chart.hover(position=position)
    return page.locator("#plan-chart-tooltip")


@pytest.mark.parametrize("app_site", ["documentation_with_plan_history"], indirect=True)
def test_optimizer_grid_strip_matches_selected_plan_and_chart_window(app_page):
    """Exercise actual plan reads, aligned clipping, full period labels and responsive inspection."""
    page, url = app_page
    page.clock.install(time=START)
    authenticate(page, url, "/overview")
    chart = page.locator("#plan-chart")
    legend = page.locator("#plan-chart-legend")
    expect(legend.get_by_text("Zero on the meter", exact=True)).to_have_count(1)
    blocks = page.locator(".grid-mode-block:visible")
    first = blocks.first
    expect(first).to_be_visible()
    assert blocks.count() > 1
    assert (
        blocks.nth(1).bounding_box()["x"]
        > first.bounding_box()["x"] + first.bounding_box()["width"]
    )
    full_range_width = page.wait_for_function("""() => {
        const canvas = document.querySelector("#plan-chart");
        const chart = Chart.getChart(canvas);
        const block = document.querySelector(".grid-mode-block");
        const plot = canvas.getBoundingClientRect();
        const interval = block.getBoundingClientRect();
        const {x} = chart.scales;
        const left = plot.x + x.getPixelForValue(Date.UTC(2026, 10, 4, 6));
        const right = plot.x + x.getPixelForValue(Date.UTC(2026, 10, 4, 9));
        const bottom = plot.y + chart.chartArea.bottom;
        const aligned = Math.abs(interval.left - left) <= 1
            && Math.abs(interval.right - right) <= 1 && Math.abs(interval.top - bottom) <= 1;
        return aligned ? interval.width : null;
    }""").json_value()

    page.clock.set_fixed_time(START.replace(hour=1, minute=30))
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    expect(blocks).to_have_count(1)
    assert first.bounding_box()["width"] == pytest.approx(full_range_width * 4, abs=2)
    assert first.bounding_box()["x"] + first.bounding_box()["width"] == pytest.approx(
        chart.evaluate(
            "canvas => canvas.getBoundingClientRect().x + Chart.getChart(canvas).chartArea.right"
        ),
        abs=1,
    )
    if page.viewport_size["width"] == 390:
        first.tap()
    else:
        first.scroll_into_view_if_needed()
        first.focus()
    tooltip = page.locator("#plan-chart-grid-mode-tooltip")
    expect(tooltip.locator("strong")).to_have_text("Zero on the meter")
    expect(tooltip.locator("span")).to_have_text("06:00–09:00")
    expect(tooltip).to_be_visible()
    expect(first).to_have_attribute("aria-describedby", "plan-chart-grid-mode-tooltip")
    page.evaluate("window.dispatchEvent(new Event('scroll'))")
    expect(tooltip).to_be_visible()
    page.keyboard.press("Escape")
    expect(tooltip).to_be_hidden()
    expect(first).not_to_have_attribute("aria-describedby", "plan-chart-grid-mode-tooltip")
    page.get_by_role("button", name="Next 24 hours", exact=True).click()
    assert blocks.count() > 1
    page.locator('[data-hours="0"]').click()
    assert blocks.count() > 1
    quarter = inspect_optimizer_quarter(page, chart, 7)
    expect(quarter.locator(".chart-tooltip-explanation")).to_have_text("Zero on the meter: Active")
    destination = Path("results/ci/documentation-examples")
    destination.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=destination / f"planning-zero-grid-tooltip-{page.viewport_size['width']}.png"
    )
    previous_tooltip = tooltip.element_handle()
    assert previous_tooltip is not None
    page.locator("#plan-version").select_option("documentation-inactive")
    expect(legend.get_by_text("Zero on the meter", exact=True)).to_have_count(1)
    expect(blocks).to_have_count(0)
    expect(tooltip).to_have_count(1)
    assert not previous_tooltip.evaluate("element => element.isConnected")
    quarter = inspect_optimizer_quarter(page, chart, 7)
    expect(quarter).to_contain_text("Zero on the meter: Inactive")


def _publish_named_installation_example(page, url):
    """Publish the actual Energy catalogue with the four independent teaching labels."""
    catalogue = discover(page, url, devices=True)
    names = {
        "sensor.roof": "South roof",
        "sensor.shed": "Garden roof",
        "sensor.discharge0": "Home battery",
        "sensor.discharge1": "Garage battery",
    }
    for entity in catalogue["entities"]:
        if entity["entity_id"] in names:
            entity["energy_name"] = names[entity["entity_id"]]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=catalogue
    ).ok


def _fill_documented_solar_relationships(page, hybrid_index):
    """Enter the two physical sources and mark only the battery's shared inverter."""
    for index in range(2):
        page.locator("#installation-solar").select_option(str(index))
        source = page.locator("#solar-rows > fieldset").nth(index)
        source.get_by_label("Panel capacity (kWp)", exact=True).fill("3")
        set_solar_inverter_id(source, f"example-inverter-{index}")
        source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
        if index == hybrid_index:
            source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
            _fill_documented_inverter_curve(page, source)


def _fill_documented_inverter_curve(page, source):
    """Use several illustrative power points on the same saved hybrid inverter."""
    source.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    for direction, power_label, percentages in (
        ("AC → DC", "AC input (kW)", ("82", "91", "94")),
        ("DC → AC", "AC output (kW)", ("78", "89", "93")),
    ):
        dialog.get_by_role("tab", name=direction).click()
        panel = dialog.get_by_role("tabpanel", name=direction)
        for index, (power, percent) in enumerate(
            zip(("0.35", "1", "2"), percentages, strict=True), 1
        ):
            panel.get_by_role("button", name="Add power point", exact=True).click()
            ac_power = panel.get_by_label(f"{power_label}, row {index}", exact=True)
            ac_power.fill(power)
            ac_power.blur()
            panel.get_by_label(f"Efficiency (%), row {index}", exact=True).fill(percent)
        expect(panel.locator("input:invalid")).to_have_count(0)
    dialog.get_by_role("button", name="Done", exact=True).click()


def _fill_documented_battery_relationships(page, hybrid_index):
    """Keep shared and separately rated batteries on their real wizard rows."""
    for index in range(2):
        page.locator("#installation-battery").select_option(str(index))
        battery = page.locator("#battery-rows > fieldset").nth(index)
        battery.get_by_label("Maximum charge power (kW)", exact=True).fill("2")
        battery.get_by_label("Maximum discharge power (kW)", exact=True).fill("2")
        battery.get_by_label("Minimum state of charge (%)", exact=True).fill("20")
        battery.get_by_label("Cost per kWh (optional)", exact=True).fill("0.02")
        if index == 0:
            battery.get_by_label("Solar connection", exact=True).select_option(
                f"example-inverter-{hybrid_index}"
            )
        else:
            battery.get_by_label("Own inverter AC rating (kW)", exact=True).fill("2")


def _start_documented_installation(page, url, hybrid_index):
    """Populate the household and PV steps of the documented installation."""
    _publish_named_installation_example(page, url)
    connect(page)
    page.get_by_label("Grid connection type", exact=True).select_option("1")
    page.get_by_label("Maximum grid import (kW)", exact=True).fill("5")
    page.get_by_label("Maximum grid export (kW)", exact=True).fill("8")
    page.get_by_label("Annual whole-home consumption (kWh)", exact=True).fill("3500")
    page.get_by_role("button", name="Continue", exact=True).click()
    _fill_documented_solar_relationships(page, hybrid_index)


def _save_documented_installation(page, url, hybrid_index=0):
    """Persist the normal wizard settings with one hybrid and one independent inverter."""
    _start_documented_installation(page, url, hybrid_index)
    page.get_by_role("button", name="Continue", exact=True).click()
    _fill_documented_battery_relationships(page, hybrid_index)
    finish(page)


def _capture_installation_overview(page):
    """Show AC and DC PV groups and two physical inverters with one battery each."""
    installation_area(page, 0)
    diagram = page.get_by_role("tabpanel", name="Installation diagram")
    expect(diagram.get_by_text("Hybrid PV: DC output", exact=True)).to_be_visible()
    expect(diagram.get_by_text("Solar PV: AC output", exact=True)).to_be_visible()
    branches = diagram.locator(".installation-diagram-branch").filter(
        has=page.locator(".installation-diagram-battery")
    )
    expect(branches).to_have_count(2)
    for branch in branches.all():
        expect(branch.locator(".installation-diagram-battery")).to_have_count(1)
    expect(diagram.get_by_role("combobox", name="Destination")).to_have_value("battery-0")
    capture(page, "installation-overview", "#installation-shell")


def test_documentation_installation_shows_saved_limits_and_real_source_relationships(app_page):
    """Save physical settings and verify the advanced preferences using a real EUR contract."""
    from tests.app.contract.support.settings import settings as contract_settings

    page, url = app_page
    _save_documented_installation(page, url)
    response = page.request.put(
        url + "/v1/contracts",
        headers={"Authorization": f"Bearer {TOKEN}"},
        data=contract_settings(),
    )
    assert response.ok
    page.reload()
    connect(page)
    settings = read_settings(page, url)
    assert len(settings["installation"]["batteries"]) == 2
    assert settings["installation"]["batteries"][0]["minimum_soc"] == 20
    _capture_installation_overview(page)
    page.get_by_role("tab", name="Connection and household settings", exact=True).click()
    expect(page.locator("#installation-summary")).to_contain_text("Maximum grid import")
    capture(page, "installation-connection", "#installation-shell")
    installation_area(page, 2)
    page.locator("#installation-battery").select_option("0")
    summary = page.locator("#installation-summary-content")
    expect(summary.get_by_text("Energy charged into the battery", exact=True)).to_be_visible()
    expect(summary.get_by_text("Energy discharged from the battery", exact=True)).to_be_visible()
    expect(summary.get_by_text("0.96", exact=True)).to_have_count(0)
    expect(summary.get_by_text("Efficiency (%), row 1", exact=True)).to_have_count(0)
    capture(page, "installation-battery", "#installation-shell")
    _capture_installation_inverter(page, "battery")
    installation_area(page, 1)
    page.locator("#installation-solar").select_option("0")
    expect(summary.get_by_role("tab", name="Solar", exact=True)).to_have_attribute(
        "aria-selected", "true"
    )
    capture(page, "installation-solar", "#installation-shell")
    _capture_installation_inverter(page, "solar")
    installation_area(page, 4)
    expect(page.locator("#installation-strategy-value dd")).to_have_text("Minimize cost")
    capture(page, "optimization-goal", "#installation-shell")
    advanced = page.locator("#strategy-advanced")
    advanced.locator("summary").click()
    expect(advanced).to_contain_text("stops its cost search")
    expect(advanced).to_contain_text("120 s")
    expect(page.locator("#strategy-tolerance-values dd")).to_have_text(["120 s", "€0.25", "0.5%"])
    expect(advanced.locator("small")).to_contain_text("€0.50 on a plan costing €100.00")
    expect(advanced).to_contain_text("0.5%")
    capture(page, "financial-tolerances", "#installation-shell")
    page.get_by_role("button", name="Edit installation", exact=True).click()
    absolute = page.get_by_label("Absolute cost tolerance (€)", exact=True)
    budget = page.get_by_label("Solver budget (seconds)")
    expect(budget).to_have_value("120")
    budget.fill("241")
    assert budget.evaluate("(input) => input.validity.rangeOverflow")
    budget.fill("180")
    relative = page.get_by_label("Relative cost tolerance (%)")
    absolute.fill("-1")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(absolute).to_be_focused()
    assert not absolute.evaluate("(input) => input.validity.valid")
    absolute.fill("0.4")
    relative.fill("1.2")
    capture(page, "financial-tolerances-edit", "#installation-shell")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#strategy-tolerance-values dd")).to_have_text(["180 s", "€0.40", "1.2%"])
    page.reload()
    connect(page)
    installation_area(page, 4)
    if not advanced.evaluate("(details) => details.open"):
        advanced.locator("summary").click()
    expect(page.locator("#strategy-tolerance-values dd")).to_have_text(["180 s", "€0.40", "1.2%"])
    page.get_by_role("button", name="Edit installation", exact=True).click()
    relative.fill("1")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#strategy-tolerance-values dd")).to_have_text(["180 s", "€0.40", "1.0%"])
    page.get_by_role("button", name="Edit installation", exact=True).click()
    expect(relative).to_have_value("1.0")
    relative.focus()
    expect(relative).to_have_value("1")
    absolute.fill("0.004")
    relative.fill("0.04")
    page.get_by_role("button", name="Save planning strategy", exact=True).click()
    expect(page.locator("#strategy-tolerance-values dd")).to_have_text(
        ["180 s", "Less than €0.01", "Less than 0.1%"]
    )
    page.get_by_role("button", name="Edit installation", exact=True).click()
    expect(absolute).to_have_value("0.004")
    expect(relative).to_have_value("0.0")
    relative.focus()
    expect(relative).to_have_value("0.04")
    expect(page.get_by_role("button", name="Save planning strategy", exact=True)).to_be_disabled()


def test_linking_earlier_pv_source_preserves_the_existing_inverter_curve(app_page):
    """Keep the saved curve when an earlier source joins and the previous owner then leaves."""
    page, url = app_page
    _save_documented_installation(page, url, hybrid_index=1)
    original = read_settings(page, url)
    target = next(item for item in original["solar"]["inverters"] if item["hybrid"])
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    set_solar_inverter_id(source, target["inverter_id"])
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)
    assert saved["solar"]["inverters"] == [target]
    assert {item["inverter_id"] for item in saved["solar"]["sources"]} == {target["inverter_id"]}
    assert target in saved["installation"]["inverters"]
    page.get_by_role("button", name="Edit installation", exact=True).click()
    page.locator("#installation-solar").select_option("1")
    previous_owner = page.locator("#solar-rows > fieldset").nth(1)
    set_solar_inverter_id(previous_owner, "new-hybrid")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    after = read_settings(page, url)
    assert target in after["solar"]["inverters"]
    assert target in after["installation"]["inverters"]


def test_linked_battery_edits_the_curve_owned_by_the_later_solar_source(app_page):
    """Open and save the same curve from the battery while the PV link is still a draft."""
    page, url = app_page
    _start_documented_installation(page, url, hybrid_index=1)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    set_solar_inverter_id(source, "example-inverter-1")
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Continue", exact=True).click()
    _fill_documented_battery_relationships(page, hybrid_index=1)
    page.locator("#installation-battery").select_option("0")
    page.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    dialog.get_by_role("tab", name="AC → DC", exact=True).click()
    charge = dialog.get_by_role("tabpanel", name="AC → DC", exact=True)
    efficiency = charge.get_by_label("Efficiency (%), row 1", exact=True)
    expect(efficiency).to_have_value("82")
    efficiency.fill("83")
    dialog.get_by_role("button", name="Done", exact=True).click()
    finish(page)
    saved = read_settings(page, url)
    (inverter,) = saved["solar"]["inverters"]
    assert inverter["charge_stages"][0] == {"power_w": 350, "efficiency": 0.83}
    assert inverter in saved["installation"]["inverters"]


def test_solar_curve_charge_controls_follow_hybrid_toggle(app_page):
    """Keep availability independent of the installation editor's read-only lock."""
    page, url = app_page
    _save_documented_installation(page, url, hybrid_index=1)
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    hybrid = source.get_by_label("Hybrid inverter with battery connection", exact=True)
    editor = source.get_by_role("button", name="Edit conversion stages", exact=True)
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    charge = dialog.get_by_role("tab", name="AC → DC", exact=True)
    done = dialog.get_by_role("button", name="Done", exact=True)

    picker = source.get_by_role("combobox", name="Connected inverter", exact=True)
    hybrid.check()
    editor.click()
    charge.click()
    efficiency = dialog.get_by_role("tabpanel", name="AC → DC").get_by_label(
        "Efficiency (%), row 1", exact=True
    )
    expect(efficiency).to_be_enabled()
    efficiency.fill("95")
    done.click()

    hybrid.uncheck()
    editor.click()
    expect(charge).to_have_count(0)
    inactive = dialog.locator(".installation-stage-panel").first
    expect(inactive.get_by_label("Efficiency (%), row 1", exact=True)).to_be_disabled()
    done.click()

    picker.select_option("example-inverter-1")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Save or restore the edited inverter curve"
    )
    picker.select_option(label="Use a separate inverter")
    editor.click()
    charge.click()
    expect(efficiency).to_be_enabled()
    expect(efficiency).to_have_value("95")
    done.click()


def test_reverting_solar_curve_allows_reassignment(app_page):
    """A curve restored to the saved points can safely be replaced by a shared one."""
    page, url = app_page
    _save_documented_installation(page, url, hybrid_index=1)
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    source.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    expect(dialog.get_by_role("tab", name="AC → DC", exact=True)).to_have_count(0)
    discharge_tab = dialog.get_by_role("tab", name="DC → AC", exact=True)
    discharge_tab.press("Home")
    discharge_tab.press("ArrowLeft")
    expect(discharge_tab).to_be_focused()
    expect(discharge_tab).to_have_attribute("aria-selected", "true")
    discharge = dialog.get_by_role("tabpanel", name="DC → AC", exact=True)
    efficiency = discharge.get_by_label("Efficiency (%), row 1", exact=True)
    initial = efficiency.input_value()
    efficiency.fill("95")
    efficiency.fill(initial)
    dialog.get_by_role("button", name="Done", exact=True).click()
    set_solar_inverter_id(source, "example-inverter-1")
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    (inverter,) = read_settings(page, url)["solar"]["inverters"]
    assert inverter["charge_stages"][0] == {"power_w": 350, "efficiency": 0.82}


def test_restoring_inverter_id_cannot_discard_edited_curve(app_page):
    """Keep an edited curve visible when another PV has taken ownership of its inverter."""
    page, url = app_page
    _start_documented_installation(page, url, hybrid_index=0)
    page.locator("#installation-solar").select_option("1")
    other = page.locator("#solar-rows > fieldset").nth(1)
    set_solar_inverter_id(other, "example-inverter-0")
    other.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Continue", exact=True).click()
    _fill_documented_battery_relationships(page, hybrid_index=0)
    finish(page)
    original = read_settings(page, url)["solar"]
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    source.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    dialog.get_by_role("tab", name="AC → DC", exact=True).click()
    charge = dialog.get_by_role("tabpanel", name="AC → DC", exact=True)
    charge.get_by_label("Efficiency (%), row 1", exact=True).fill("83")
    dialog.get_by_role("button", name="Done", exact=True).click()
    set_solar_inverter_id(source, "temporary-inverter")
    set_solar_inverter_id(source, "example-inverter-0")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Save or restore the edited inverter curve"
    )
    assert read_settings(page, url)["solar"] == original


def test_saving_solar_curve_resets_its_reassignment_baseline(app_page):
    """A committed edit stops blocking later reassignment without a page reload."""
    page, url = app_page
    _start_documented_installation(page, url, hybrid_index=0)
    page.locator("#installation-solar").select_option("1")
    source = page.locator("#solar-rows > fieldset").nth(1)
    set_solar_inverter_id(source, "example-inverter-0")
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Continue", exact=True).click()
    _fill_documented_battery_relationships(page, hybrid_index=0)
    finish(page)
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    owner = page.locator("#solar-rows > fieldset").first
    owner.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    dialog.get_by_role("tab", name="AC → DC", exact=True).click()
    charge = dialog.get_by_role("tabpanel", name="AC → DC", exact=True)
    charge.get_by_label("Efficiency (%), row 1", exact=True).fill("83")
    dialog.get_by_role("button", name="Done", exact=True).click()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    page.get_by_role("button", name="Edit installation", exact=True).click()
    set_solar_inverter_id(owner, "new-hybrid")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    remaining = read_settings(page, url)["solar"]["inverters"]
    assert {inverter["inverter_id"] for inverter in remaining} == {
        "example-inverter-0",
        "new-hybrid",
    }
    assert all(inverter["charge_stages"][0]["efficiency"] == 0.83 for inverter in remaining)


def test_owner_can_leave_while_another_pv_joins_in_the_same_save(app_page):
    """Preserve the committed curve across a move that changes both PV relationships."""
    page, url = app_page
    _save_documented_installation(page, url, hybrid_index=1)
    original = read_settings(page, url)["solar"]
    target = next(item for item in original["inverters"] if item["hybrid"])
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    set_solar_inverter_id(source, target["inverter_id"])
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.locator("#installation-solar").select_option("1")
    previous_owner = page.locator("#solar-rows > fieldset").nth(1)
    set_solar_inverter_id(previous_owner, "new-hybrid")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)
    assert target in saved["solar"]["inverters"]
    assert target in saved["installation"]["inverters"]


def test_reset_to_fixed_efficiency_counts_as_a_curve_edit(app_page):
    """Keep the difference between a one-point curve and an identical fixed efficiency."""
    page, url = app_page
    _save_documented_installation(page, url, hybrid_index=1)
    installation_area(page, 1)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    for percent in ("95", "96"):
        page.get_by_role("button", name="Edit installation", exact=True).click()
        source.get_by_role("button", name="Edit conversion stages", exact=True).click()
        dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
        discharge = dialog.get_by_role("tabpanel", name="DC → AC", exact=True)
        discharge.get_by_label("Efficiency (%), row 1", exact=True).fill(percent)
        dialog.get_by_role("button", name="Done", exact=True).click()
        page.get_by_role("button", name="Save installation", exact=True).click()
        expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    original = read_settings(page, url)["solar"]
    own = next(item for item in original["inverters"] if not item["hybrid"])
    assert own["discharge_stages"] == [{"power_w": 3000, "efficiency": 0.96}]
    page.get_by_role("button", name="Edit installation", exact=True).click()
    source.get_by_role("button", name="Edit conversion stages", exact=True).click()
    dialog = page.get_by_role("dialog", name="AC/DC conversion stages")
    discharge = dialog.get_by_role("tabpanel", name="DC → AC", exact=True)
    discharge.get_by_role("button", name="Restore default", exact=True).click()
    dialog.get_by_role("button", name="Done", exact=True).click()
    set_solar_inverter_id(source, "example-inverter-1")
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text(
        "Save or restore the edited inverter curve"
    )
    assert read_settings(page, url)["solar"] == original


def test_solar_editor_stays_locked_during_the_rest_of_a_combined_save(app_page):
    """Keep the original PV controls locked until both independent requests settle."""
    page, url = app_page
    _save_documented_installation(page, url)
    installation_area(page, 4, edit=True)
    page.get_by_label("Optimization goal", exact=True).select_option("minimize consumption")
    # Carry the pending strategy through the installation area's shared save handler.
    page.locator("#installation-area").evaluate("""select => {
        select.value = '1';
        select.dispatchEvent(new Event('change', {bubbles:true}));
    }""")
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    capacity = source.get_by_label("Panel capacity (kWp)", exact=True)
    capacity.fill("3.5")
    paused = []

    def hold_strategy(route):
        """Hold the strategy write after the physical setup has already been saved."""
        if route.request.method != "PUT":
            route.continue_()
            return
        paused.append(route)
        page.evaluate("window.strategyWriteHeld = true")

    page.route("**/v1/strategy", hold_strategy)
    page.get_by_role("button", name="Save installation", exact=True).click()
    page.wait_for_function("() => window.strategyWriteHeld === true")
    expect(capacity).to_be_disabled()
    paused[0].continue_()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")


def test_adding_a_new_inverter_keeps_its_original_curve(app_page):
    """Opening a new link through the chooser restores the source's original curve."""
    page, url = app_page
    _save_documented_installation(page, url, hybrid_index=1)
    original_inverters = read_settings(page, url)["solar"]["inverters"]
    target = next(inverter for inverter in original_inverters if inverter["hybrid"])
    standalone = next(inverter for inverter in original_inverters if not inverter["hybrid"])
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    source.get_by_label("Hybrid inverter with battery connection", exact=True).check()
    connection = source.get_by_role("combobox", name="Connected inverter", exact=True)
    connection.select_option(target["inverter_id"])
    connection.select_option(label="Use a separate inverter")
    new_identity = connection.input_value()
    assert new_identity not in {target["inverter_id"], standalone["inverter_id"], ""}
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["solar"]["inverters"]
    assert target in saved
    assert {**standalone, "hybrid": True, "inverter_id": new_identity} in saved


def test_identical_battery_names_remain_selectable_and_keep_tab_focus(app_page):
    """Keep the saved device name and keyboard focus across a passive Energy rename."""
    page, url = app_page
    page.clock.install()
    _save_documented_installation(page, url)
    installation_area(page, 2)
    inverter = page.get_by_role("tab", name="Inverter", exact=True)
    inverter.click()
    catalogue = read_settings(page, url)["catalogue"]["data"]
    for entry in catalogue["entities"]:
        if entry["entity_id"] == "sensor.discharge1":
            entry["energy_name"] = "Home battery"
    response = page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=catalogue
    )
    assert response.ok, f"Catalogue update failed with HTTP {response.status}"
    page.clock.fast_forward(31_000)
    choices = page.locator("#installation-battery option")
    expect(choices).to_have_text(
        ["Home battery (sensor.discharge0)", "Home battery (sensor.discharge1)"]
    )
    expect(inverter).to_have_attribute("aria-selected", "true")
    expect(inverter).to_be_focused()
    inverter.press("ArrowLeft")
    expect(page.get_by_role("tab", name="Battery", exact=True)).to_be_focused()


def _capture_installation_inverter(page, area):
    """Show the same read-only directional table layout from Solar and Batteries."""
    page.get_by_role("tab", name="Inverter", exact=True).click()
    panel = page.get_by_role("tabpanel", name="Inverter", exact=True)
    charge = panel.get_by_role("table", name="AC → DC", exact=True)
    expect(charge.get_by_role("row").nth(1).get_by_role("cell")).to_have_text(["0.35", "82"])
    discharge = panel.get_by_role("table", name="DC → AC", exact=True)
    expect(discharge.get_by_role("row")).to_have_count(5)
    expect(discharge.get_by_role("row").nth(1).get_by_role("cell")).to_have_text(["0.35", "78"])
    expect(panel.get_by_text("Hybrid", exact=True)).to_be_visible()
    if area == "solar":
        expect(
            panel.get_by_text("Allow proposed solar on/off commands", exact=True)
        ).to_be_visible()
    capture(page, f"installation-inverter-{area}", "#installation-shell")


def _save_documented_supplier_base_tariff(page, url):
    """Save the documented base formula before editing the separate export bonus."""
    discover(page, url)
    authenticate(page, url, "/contract")
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-06-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-06-01")
    page.get_by_label("Import formula", exact=True).fill("(market + 0.10) * 1.21")
    page.get_by_label("Export formula", exact=True).fill("market")
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")


def _fill_documented_export_bonus(page):
    """Enter the independent monthly paid hours and battery protection."""
    add_price_rule(page)
    rule = page.locator("#contract-periods > details:not([hidden])")
    rule.get_by_label("Price rule starts", exact=True).fill("2027-01-01")
    rule.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    rule.get_by_label("Extra export rate", exact=True).fill("0.30 * min(max(market, 0), 0.20)")
    rule.get_by_label("Annual export cap (kWh)", exact=True).fill("5000")
    rule.get_by_label("Annual reset", exact=True).select_option("contract_anniversary")
    rule.get_by_label("Paid window", exact=True).select_option("monthly_schedule")
    rule.get_by_text("Monthly hours", exact=True).click()
    monthly_hours = (
        ("January", "09:00", "17:00"),
        ("February", "08:00", "18:00"),
        ("March", "07:00", "19:00"),
        ("April", "07:00", "21:00"),
        ("May", "06:00", "21:00"),
        ("June", "05:00", "22:00"),
        ("July", "06:00", "22:00"),
        ("August", "06:00", "21:00"),
        ("September", "07:00", "20:00"),
        ("October", "08:00", "19:00"),
        ("November", "08:00", "17:00"),
        ("December", "09:00", "17:00"),
    )
    for month, start, end in monthly_hours:
        rule.get_by_label(f"{month} start", exact=True).fill(start)
        rule.get_by_label(f"{month} end", exact=True).fill(end)
    rule.get_by_role(
        "checkbox", name="Prevent battery export during paid window", exact=True
    ).check()
    return monthly_hours


def _documented_supplier_example(heading):
    """Use the maintained contract fragment for a named supplier."""
    catalogue = (
        Path(__file__).resolve().parents[3] / "docs/development/CONTRACT-EXAMPLES-NL.md"
    ).read_text(encoding="utf-8")
    section = catalogue.split(f"## {heading}\n", 1)[1]
    return json.loads(section.split("```json\n", 1)[1].split("```", 1)[0])


def _assert_saved_budget_example_matches_documentation(page, url, monthly_hours):
    """Read the real saved export bonus and compare its fields to the maintained example."""
    saved = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert len(saved["periods"]) == 2
    assert saved["periods"][1]["export_formula"] == "market"
    bonus = next(rule for rule in saved["bonuses"] if rule["rate_formula"] != "0")
    assert bonus["rate_formula"] == "0.30 * min(max(market, 0), 0.20)"
    assert bonus["cap_kwh"] == 5000
    assert (bonus["reset_month"], bonus["reset_day"]) == (6, 1)
    assert bonus["prevent_battery_export"] is True
    assert bonus["window"] == "monthly_schedule"
    assert bonus["monthly_schedule"] == [
        {"start_time": start, "end_time": end} for _, start, end in monthly_hours
    ]
    fragment = _documented_supplier_example("Budget Energie ZonneBonus")
    assert fragment["export_formula"] == saved["periods"][1]["export_formula"]
    for field, value in fragment["bonuses"][0].items():
        if field not in {"rule_id", "effective_from"}:
            assert bonus[field] == value, field
    return saved, bonus


def _assert_documented_budget_example_rate_preview(saved, bonus):
    """Verify all returned preview samples against the independent published formula."""
    preview = next(item for item in saved["bonus_preview"] if item["rule_id"] == bonus["rule_id"])
    for sample in preview["samples"]:
        market = sample["market"]
        assert sample["extra_rate"] == pytest.approx(0 if market <= 0 else min(market * 0.30, 0.06))


def test_documentation_contract_explains_actual_formula_preview(app_page):
    """Save the Budget bonus example with separate rates, monthly hours and battery protection."""
    page, url = app_page
    _save_documented_supplier_base_tariff(page, url)
    monthly_hours = _fill_documented_export_bonus(page)
    expect(page.locator("#contract-preview")).to_contain_text("0.24")
    expect(page.locator("#contract-preview")).to_contain_text("0.03")
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved, bonus = _assert_saved_budget_example_matches_documentation(page, url, monthly_hours)
    _assert_documented_budget_example_rate_preview(saved, bonus)
    summary = page.locator("#contract-summary")
    for expected in (
        "0.30 * min(max(market, 0), 0.20)",
        "5,000.00 kWh",
        "Contract anniversary",
        "Monthly schedule",
        "Prevented in planning",
    ):
        expect(summary).to_contain_text(expected)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture(page, "contract-rule")


def test_documentation_zonneplan_contract_shows_daylight_bonus(app_page):
    """Save the documented Zonneplan rule and capture the actual Contract screen."""
    page, url = app_page
    example = _documented_supplier_example("Zonneplan Zonnebonus")
    bonus = example["bonuses"][0]
    place = bonus["daylight_location"]
    start = bonus["effective_from"][:10]
    page.clock.set_fixed_time(START)
    page.route(
        "**/v1/locations/search?q=De%20Bilt",
        lambda route: route.fulfill(json={"places": [place]}),
    )
    discover(page, url)
    authenticate(page, url, "/contract")
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill(start)
    page.get_by_label("Price rule starts", exact=True).fill(start)
    page.get_by_label("Import formula", exact=True).fill(example["import_formula"])
    page.get_by_label("Export formula", exact=True).fill(example["export_formula"])
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill(bonus["rate_formula"])
    page.get_by_label("Annual export cap (kWh)", exact=True).fill(str(bonus["cap_kwh"]))
    page.get_by_label("Annual reset", exact=True).select_option("calendar_year")
    page.get_by_label("Paid window", exact=True).select_option("daylight")
    page.get_by_role("button", name="Change location", exact=True).click()
    dialog = page.get_by_role("dialog", name="Change location", exact=True)
    dialog.get_by_role("searchbox", name="Search for a place").fill(place["name"])
    dialog.get_by_role("button", name=place["name"], exact=True).click()
    page.get_by_role(
        "checkbox", name="Prevent battery export during paid window", exact=True
    ).check()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")

    saved = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert saved["periods"][0]["export_formula"] == example["export_formula"]
    for field in (
        "rate_formula",
        "cap_kwh",
        "prevent_battery_export",
        "window",
        "daylight_location",
    ):
        assert saved["bonuses"][0][field] == bonus[field], field
    summary = page.locator("#contract-summary")
    expect(summary).to_contain_text(place["name"])
    expect(summary).to_contain_text("7,500.00 kWh")
    capture(page, "contract-zonneplan")


def test_documentation_quality_shows_complete_nonconstant_hourly_comparison(app_page):
    """Render an explicitly synthetic full day whose evening timing errors survive similar daily totals."""
    page, url = app_page
    document = quality_document()
    page.route(
        "**/v1/forecast-quality/days",
        lambda route: route.fulfill(json={"days": ["2026-11-04"], "next_before": None}),
    )
    page.route("**/v1/forecast-quality/days/2026-11-04", lambda route: route.fulfill(json=document))
    authenticate(page, url, "/quality")
    expect(page.locator("#quality-status")).to_contain_text("11/4/2026")
    data = page.locator("#quality-chart-0").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets.slice(0,2).map(series => series.data.map(point => point.y))"
    )
    assert len(data[0]) == len(data[1]) == 24
    assert max(data[0]) == 1.7 and data[0][17] != data[1][17]
    capture(page, "forecast-quality", "#quality-charts")


def test_documentation_appliance_has_a_nonempty_cycle_and_explicit_readiness(app_page):
    """A synthetic 0.83-kWh, 120-minute profile explains the ready action without issuing physical work."""
    page, url = app_page
    state = {
        "revision": "documentation-example",
        "issue": None,
        "devices": [
            {
                "entity_id": "sensor.example_dishwasher",
                "name": "Example dishwasher",
                "shiftable": True,
                "profile": {
                    "power_w": [1800, 80, 80, 0, 80, 1200, 80, 0],
                    "samples": 3,
                    "evidence": "synthetic",
                },
                "task": None,
            }
        ],
    }
    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "selected": [{"entity_id": "sensor.example_dishwasher"}],
                "options": [
                    {"entity_id": "sensor.example_dishwasher", "name": "Example dishwasher"}
                ],
                "thermal_meters": [],
                "charging_meters": [],
            }
        ),
    )
    authenticate(page, url, "/appliances")
    expect(page.locator("#appliance-list")).to_contain_text("0.83 kWh")
    expect(page.locator("#appliance-list")).to_contain_text("120 minutes")
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_be_visible()
    capture(page, "appliance-request")


@pytest.mark.parametrize("app_site", ["maintenance"], indirect=True)
def test_documentation_storage_describes_the_actual_isolated_sqlite_backend(app_page):
    """Show a real local SQLite connection and measured capacity without opening migration consent."""
    page, url = app_page
    authenticate(page, url, "/data-storage")
    expect(page.locator("#connection-summary")).to_have_text("SQLite: Local database")
    expect(page.get_by_role("button", name="Change database", exact=True)).to_be_visible()
    capture(page, "data-storage")
