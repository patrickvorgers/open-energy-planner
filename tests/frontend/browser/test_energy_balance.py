"""Responsive app-owned setup against real authenticated API/storage, without physical devices."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    balances,
    open_chart_series,
    physical_plan,
)


@pytest.mark.parametrize(
    "app_site,correction",
    [
        ("savings", ""),
        (
            "savings_corrected",
            ("Contract updated. Self-consumption costs were repriced without re-optimization. "),
        ),
    ],
    indirect=["app_site"],
)
def test_reference_balances_and_original_price_inputs_cover_the_complete_plan(app_page, correction):
    """Desktop/mobile lead with the optimizer, retain both references and keep .1/.3/0 original price inputs."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    original = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0]
    document = page.request.get(url + f"/v1/plans/{original['plan_id']}", headers=headers).json()
    page.clock.set_fixed_time(
        datetime.fromisoformat(document["input_snapshot"]["problem"]["intervals"][0]["start"])
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#reference-scenario")).to_have_count(0)
    expect(page.locator("#reference-heading")).to_contain_text("Without battery")
    expect(page.locator("#reference-issue")).to_have_text("")
    expect(page.locator("#expected-benefit")).to_have_text(correction.strip())
    expect(page.locator("#plan-description")).to_be_empty()
    expect(page.locator("#current-price-status")).to_be_empty()
    expect(page.get_by_text("Read this chart", exact=True)).to_have_count(0)
    expect(page.locator("#energy-chart").locator("..").locator("..")).not_to_contain_text(
        "These are net grid flows, not a whole-installation balance."
    )
    expect(page.locator("#reference-costs")).to_contain_text("Expected economic cost")
    expect(page.locator("#self-consumption-costs")).to_contain_text(
        "Expected benefit versus without battery"
    )
    expect(page.locator("#ems-costs")).to_contain_text("Expected benefit versus without battery")
    state = page.evaluate("""() => {
        const reference = Chart.getChart(document.getElementById('reference-chart'));
        const prices = Chart.getChart(document.getElementById('price-chart'));
        return {reference: reference.data.datasets.map(dataset => dataset.label),
            scales: ['reference-chart','self-consumption-chart','plan-chart'].map(id => {
                const axis = Chart.getChart(document.getElementById(id)).scales.y;
                return [axis.min,axis.max,...axis.ticks.map(tick => tick.value)];
            }),
            prices: prices.data.datasets.map(dataset => ({label: dataset.label, values: dataset.data.map(point => point.y)})),
            scenarioOrder: ['plan-chart','price-chart','self-consumption-chart','reference-chart'].map(id => document.getElementById(id).getBoundingClientRect().top),
            evidenceLast: document.getElementById('plan-chart').getBoundingClientRect().top < document.getElementById('plan-evidence-panel').getBoundingClientRect().top};
    }""")
    assert not any("Battery" in name for name in state["reference"])
    assert state["scales"][0] == state["scales"][1] == state["scales"][2]
    assert state["scenarioOrder"] == sorted(state["scenarioOrder"])
    assert len(set(state["scenarioOrder"])) == 4
    assert state["evidenceLast"]
    assert [row["label"] for row in state["prices"]] == [
        "Spot market rate",
        "Import rate",
        "Export rate",
    ]
    assert set(state["prices"][0]["values"]) == {0.1}
    assert set(state["prices"][1]["values"]) == {0.3}
    assert set(state["prices"][2]["values"]) == {0}
    expect(page.locator("#self-consumption-chart")).to_be_visible()
    expect(page.locator("#self-consumption-chart-legend")).to_contain_text("SoC")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def vehicle_soc_plan(named):
    """Supply two independently sized vehicles and three known delivered-energy intervals."""
    start = datetime(2026, 10, 26, tzinfo=UTC)
    return {
        "comparison_names": {"car-a": "City car", "car-b": "Family car"} if named else {},
        "input_snapshot": {
            "problem": {
                "intervals": [
                    {
                        "start": (start + timedelta(minutes=15 * interval_index)).isoformat(),
                        "duration_h": 0.25,
                        "load_kwh": 0,
                    }
                    for interval_index in range(3)
                ],
                "batteries": [],
                "pv_sources": [],
                "inverters": [],
                "ev_work": [
                    {
                        "vehicle_id": "car-a",
                        "point_id": "point-a",
                        "session_id": "a",
                        "capacity_kwh": 10,
                        "initial_soc": 50,
                    },
                    {
                        "vehicle_id": "car-b",
                        "point_id": "point-b",
                        "session_id": "b",
                        "capacity_kwh": 20,
                        "initial_soc": 25,
                    },
                ],
            }
        },
        "expected_flows": [
            {
                "grid_import": 1,
                "grid_export": 0,
                "ev": [
                    {"session_id": session_id, "ac_kwh": 0.5, "stored_kwh": 0.4}
                    for session_id in ("a", "b")
                ],
            }
            for _ in range(3)
        ],
    }


@pytest.mark.parametrize("named", [False, True])
def test_multiple_vehicle_soc_lines_have_distinct_names_colors_and_physical_progress(
    app_page, named
):
    """Each car receives .4 usable kWh per quarter. Three quarters raise a 10-kWh car 50→62% and a 20-kWh car 25→31%."""
    page, url = app_page
    plan = vehicle_soc_plan(named)
    group = balances(page, url, plan)[0]
    assert group["missing"] == 0
    soc = [series for series in group["series"] if series.get("axis") == "soc"]
    assert [series["name"] for series in soc] == (
        ["City car: SoC", "Family car: SoC"] if named else ["Vehicle 1: SoC", "Vehicle 2: SoC"]
    )
    assert len({series["color"] for series in soc}) == 2
    assert [series["points"][0][1] for series in soc] == [50, 25]
    assert [series["points"][-1][1] for series in soc] == pytest.approx([62, 31])


@pytest.mark.parametrize("deferred", [False, True])
def test_vehicle_legend_stays_when_commands_drop_out(app_page, deferred):
    """Distinguish zero planned charge from forecast charging outside optimizer control."""
    page, url = app_page
    plan = vehicle_soc_plan(named=True)
    original = [row for row in balances(page, url, plan)[0]["series"] if row.get("axis") == "soc"]
    plan["input_snapshot"]["ev_connections"] = [
        {"point_id": "point-a", "vehicle_id": "car-a", "soc": 50},
        {"point_id": "point-b", "vehicle_id": "car-b", "soc": 25},
    ]
    works = plan["input_snapshot"]["problem"]["ev_work"]
    works.pop(0)
    for row in plan["expected_flows"]:
        row["ev"].pop(0)
        row["grid_import"] -= 0.5
    if deferred:
        plan["ev_control_deferred"] = True
        works.clear()
        for interval, flow in zip(
            plan["input_snapshot"]["problem"]["intervals"], plan["expected_flows"], strict=True
        ):
            interval["load_kwh"] = 1
            flow.update(ev=[], grid_import=1)

    group = balances(page, url, plan)[0]
    assert group["missing"] == 0
    lines = [row for row in group["series"] if row.get("axis") == "soc"]
    for field in ("name", "color", "legendId"):
        assert [line[field] for line in lines] == [line[field] for line in original]
    if deferred:
        assert all(not row["points"] for row in lines)
    else:
        assert {point[1] for point in lines[0]["points"]} == {50}
        assert lines[1]["points"] == original[1]["points"]


def test_terminal_balance_losses_soc_and_mixed_duration_are_independent(app_page):
    """4 DC in = 1 load + .8 export + 1.6 charge + .6 loss.

    SoC starts at 5/10 kWh (50%). 1.6 * .95 = 1.52 kWh raises it to 6.52 kWh (65.2%).
    The .95 internal charge efficiency is an explicit assumption of physical_plan.
    """
    page, url = app_page
    plan = physical_plan()
    original = deepcopy(plan)
    groups = balances(page, url, plan)
    assert len(groups) == 2
    for group in groups:
        assert group["missing"] == 0
        bars = [series for series in group["series"] if series.get("type") == "bar"]
        for index in range(3):
            assert sum(series["intervals"][index]["value"] for series in bars) == pytest.approx(0)
    series = {series["name"]: series for series in groups[0]["series"]}
    assert [point["value"] for point in series["Conversion losses"]["intervals"]] == pytest.approx(
        [-2.4, -0.56, -0.56]
    )
    assert series["Solar production: DC"]["intervals"][0]["value"] == 16
    assert [point[1] for point in series["Home battery: SoC"]["points"]][:2] == pytest.approx(
        [50, 65.2]
    )
    assert groups[1]["series"][1]["intervals"][2]["value"] == 2
    assert plan == original


@pytest.mark.parametrize(
    "defect",
    [
        "missing_solar",
        "missing_converter",
        "missing_battery",
        "missing_grid",
        "inconsistent",
        "bad_efficiency",
    ],
)
def test_missing_or_inconsistent_evidence_cannot_be_presented_as_balanced(app_page, defect):
    """Omit each physical boundary or alter conservation. Bars become unavailable instead of inventing losses."""
    page, url = app_page
    plan = physical_plan()
    flow = plan["expected_flows"][0]
    if defect.startswith("missing_"):
        flow.pop(
            {
                "missing_solar": "solar",
                "missing_converter": "inverters",
                "missing_battery": "batteries",
                "missing_grid": "grid_import",
            }[defect]
        )
    elif defect == "inconsistent":
        flow["grid_export"] = 10
    else:
        plan["input_snapshot"]["problem"]["inverters"][0]["efficiency"] = 0
    group = balances(page, url, plan)[0]
    assert group["missing"] >= 1
    assert all(
        series["intervals"][0]["value"] is None
        for series in group["series"]
        if series.get("type") == "bar"
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_balance_axis_bounds_change_after_real_legend_and_time_controls(app_page):
    """A 102-kW late import widens all three charts until hidden or outside the six-hour window.

    The last interval consumes 100 kWh and charges the converter with 2 kWh.
    Its 102-kW grid import exceeds the earlier quarter's 4/0.25 = 16-kW solar production.
    This deliberately large simulated peak independently proves both UI handlers.
    """
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    response = page.request.get(url + f"/v1/plans/{plan_id}/comparison", headers=headers).json()
    fixture = physical_plan()
    fixture["input_snapshot"]["problem"]["intervals"][-1].update(
        start="2026-10-23T07:00:00Z", load_kwh=100
    )
    fixture["expected_flows"][-1]["grid_import"] = 102
    page.clock.set_fixed_time(
        datetime.fromisoformat(fixture["input_snapshot"]["problem"]["intervals"][0]["start"])
    )
    response["plan"]["input_snapshot"]["problem"] = fixture["input_snapshot"]["problem"]
    response["plan"]["expected_flows"] = fixture["expected_flows"]
    response["comparison"], response["scenarios"] = None, {}
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=response))
    page.route(
        "**/v1/plans/*/comparison?view=simulations",
        lambda route: route.fulfill(
            json={
                "plan_id": response["plan"]["plan_id"],
                **{
                    key: value for key, value in response.items() if key not in ("plan", "evidence")
                },
            }
        ),
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    read_bounds = "['reference-chart','self-consumption-chart','plan-chart'].map(id => {const scale=Chart.getChart(document.getElementById(id)).scales.y;return [scale.min,scale.max,...scale.ticks.map(tick=>tick.value)];})"
    full_bounds = page.evaluate(read_bounds)
    assert full_bounds[2][:2] == pytest.approx([-127.5, 127.5])
    assert full_bounds[0] == full_bounds[1] == full_bounds[2]
    grid_import = (
        page.locator("#plan-chart-legend label").filter(has_text="Grid import").locator("input")
    )
    page.locator("#plan-chart-legend").get_by_text("Chart series", exact=True).click()
    grid_import.uncheck()
    hidden_bounds = page.evaluate(read_bounds)
    assert hidden_bounds[0] == hidden_bounds[1] == hidden_bounds[2]
    assert hidden_bounds[2][:2] == pytest.approx([-116.75, 30.75])
    grid_import.check()
    assert page.evaluate(read_bounds) == full_bounds
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    limited_bounds = page.evaluate(read_bounds)
    assert limited_bounds[0] == limited_bounds[1] == limited_bounds[2]
    assert limited_bounds[2][:2] == pytest.approx([-20, 20])


def _assert_inspection_with_only_battery_state_visible(page, canvas, popup):
    """The opening quarter retains its recorded 50% SoC and 16 kW balance with every flow hidden."""
    open_chart_series(page, "plan-chart")
    legend = page.locator("#plan-chart-legend")
    legend.get_by_role("button", name="Deselect all", exact=True).click()
    legend.locator("label").filter(has_text="SoC").get_by_role("checkbox").check()
    page.keyboard.press("Escape")

    def expect_balance():
        """Check only the visible series and the totals of the independently specified flows."""
        expect(popup).not_to_contain_text("SoC at start")
        expect(popup.locator(".chart-tooltip-state .chart-tooltip-value")).to_have_text("50.0")
        expect(popup.locator(".chart-tooltip-total .chart-tooltip-value")).to_have_text(
            ["16", "-16"]
        )
        expect(popup).not_to_contain_text("Household demand")

    midpoint = datetime(2026, 10, 23, 0, 7, 30, tzinfo=UTC).timestamp() * 1000
    point = canvas.evaluate(
        """(canvas, time) => {
            const chart = Chart.getChart(canvas);
            return {x: chart.scales.x.getPixelForValue(time), y: chart.chartArea.top + 20};
        }""",
        midpoint,
    )
    canvas.hover(position=point)
    expect_balance()
    canvas.press("Home")
    expect_balance()
    reading = page.locator("#linked-chart-reading")
    expect(reading).to_contain_text("50.0")
    if page.viewport_size["width"] < 500:
        canvas.press("Escape")
        canvas.tap(position=point)
        expect_balance()
        expect(reading).to_contain_text("50.0")
    open_chart_series(page, "plan-chart")
    legend.get_by_role("button", name="Select all", exact=True).click()
    page.keyboard.press("Escape")
    page.mouse.move(0, 0)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_rendered_balances_keep_real_widths_zero_sum_soc_and_accessible_inspection(app_page):
    """Desktop and mobile preserve signed powers, stored charge and original interval inspection."""
    page, url = app_page
    errors = _open_physical_balance(page, url)
    _assert_rendered_balance_geometry(page)
    canvas = page.locator("#plan-chart")
    popup = page.locator("#plan-chart-tooltip")
    _assert_inspection_with_only_battery_state_visible(page, canvas, popup)
    _assert_first_balance_tooltip(page, canvas, popup)
    _assert_balance_totals_after_filtering(page, popup)
    _assert_balance_touch_and_interval_details(page, canvas, popup)
    assert errors == []


def _open_physical_balance(page, url):
    """Display independently specified physical evidence through the normal Planning page."""
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(url + f"/v1/plans/{plan_id}/comparison", headers=headers).json()
    fixture = physical_plan()
    body["plan"]["input_snapshot"]["problem"] = fixture["input_snapshot"]["problem"]
    body["plan"]["expected_flows"] = fixture["expected_flows"]
    page.clock.set_fixed_time(
        datetime.fromisoformat(fixture["input_snapshot"]["problem"]["intervals"][0]["start"])
    )
    body["comparison"] = None
    body["scenarios"] = {}
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=body))
    page.route(
        "**/v1/plans/*/comparison?view=simulations",
        lambda route: route.fulfill(
            json={
                "plan_id": body["plan"]["plan_id"],
                **{key: value for key, value in body.items() if key not in ("plan", "evidence")},
            }
        ),
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    return errors


def _assert_rendered_balance_geometry(page):
    """Check equal quarter widths, conservation, margins and the independent SoC axis."""
    state = page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('plan-chart'));
        return {widths: chart.getDatasetMeta(0).data.map(bar => bar.width),
            sums: [0,1,2].map(index => chart.data.datasets.filter(dataset => dataset.type === 'bar').reduce((sum, dataset) => sum + dataset.data[index].y, 0)),
            limits: [chart.scales.y.min, chart.scales.y.max],
            stackExtremes: [0,1,2].flatMap(index => [
                chart.data.datasets.filter(dataset => dataset.type === 'bar').reduce((sum, dataset) => sum + Math.min(0, dataset.data[index].y), 0),
                chart.data.datasets.filter(dataset => dataset.type === 'bar').reduce((sum, dataset) => sum + Math.max(0, dataset.data[index].y), 0)]),
            socMargins: [chart.scales.soc.getPixelForValue(100) - chart.chartArea.top,
                chart.chartArea.bottom - chart.scales.soc.getPixelForValue(0)],
            socTicks: chart.scales.soc.ticks.map(tick => tick.value),
            socLabels: chart.scales.soc.ticks.map(tick => tick.label),
            timeTitle: chart.options.scales.x.title.display,
            wattLabels: [0.2,0.4].map(value => Chart.getChart(document.getElementById("energy-chart")).options.scales.y.ticks.callback(value)),
            values: chart.data.datasets.map(dataset => ({label:dataset.label,color:dataset.backgroundColor,axis:dataset.yAxisID}))};
    }""")
    assert len(state["widths"]) == 9
    assert state["widths"] == pytest.approx([state["widths"][0]] * 9)
    assert state["sums"] == pytest.approx([0, 0, 0])
    lowest, highest = min(state["stackExtremes"]), max(state["stackExtremes"])
    margin = (highest - lowest) * 0.1
    assert state["limits"][0] <= lowest - margin
    assert state["limits"][1] >= highest + margin
    assert min(state["socMargins"]) >= 5
    assert state["socTicks"][0] == 0
    assert state["socTicks"][-1] == 100
    assert all(0 <= tick <= 100 for tick in state["socTicks"])
    assert state["socLabels"] and all(label.endswith(".0") for label in state["socLabels"])
    assert state["timeTitle"] is False
    assert state["wattLabels"] == ["0.2", "0.4"]
    assert len({entry["color"] for entry in state["values"] if entry["axis"] == "y"}) == 8
    expect(page.locator("[id^=converter-balance]")).to_have_count(0)
    expect(page.get_by_role("heading", name="converter balance", exact=False)).to_have_count(0)
    expect(page.get_by_role("heading", name="Battery converter", exact=False)).to_have_count(0)
    expect(page.locator("#plan-chart-legend label .series-swatch")).to_have_count(9)


def _assert_first_balance_tooltip(page, canvas, popup):
    """Inspect original signed terminal powers and accessible responsive placement."""
    canvas.scroll_into_view_if_needed()
    point = page.evaluate(
        "Chart.getChart(document.getElementById('plan-chart')).getDatasetMeta(0).data[0].getCenterPoint()"
    )
    canvas.hover(position={"x": point["x"], "y": point["y"]})
    expect(popup).to_be_visible()
    formatted_timestamps = page.evaluate(
        "values => values.map(value => new Date(value).toLocaleString('en-US', {year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZone: 'UTC'}))",
        ["2026-10-23T00:00:00Z", "2026-10-23T00:15:00Z"],
    )
    expect(popup).to_contain_text(f"From {formatted_timestamps[0]} to {formatted_timestamps[1]}")
    expect(popup).to_contain_text("Solar production")
    expect(popup.get_by_role("heading")).to_have_text(
        ["Production", "Consumption", "Battery state"]
    )
    expect(popup.locator("section").nth(2)).not_to_contain_text("SoC at start")
    expect(popup.locator("section").nth(2).locator(".chart-tooltip-value")).to_have_text("50.0")
    sections = popup.locator("section")
    expect(sections.nth(0)).to_contain_text("Solar production")
    expect(sections.nth(0)).to_contain_text("Grid import")
    expect(sections.nth(0)).to_contain_text("Battery discharge")
    expect(sections.nth(1)).to_contain_text("Household demand")
    expect(sections.nth(1)).to_contain_text("Grid export")
    expect(sections.nth(1)).to_contain_text("Battery charge")
    expect(sections.nth(1)).to_contain_text("Conversion losses")
    assert sections.nth(1).locator(".chart-tooltip-value").all_text_contents() == [
        "-4",
        "-3.2",
        "-6.4",
        "-2.4",
        "-16",
    ]
    expect(popup.locator(".chart-tooltip-total .chart-tooltip-value")).to_have_text(["16", "-16"])
    plot_bounds = canvas.bounding_box()
    legend_bounds = page.locator("#plan-chart-legend").bounding_box()
    assert legend_bounds["y"] + legend_bounds["height"] <= plot_bounds["y"]
    assert legend_bounds["width"] == pytest.approx(plot_bounds["width"], abs=1)
    edges = popup.locator(".chart-tooltip-value").evaluate_all(
        "cells => cells.map(cell => cell.getBoundingClientRect().right)"
    )
    assert len(edges) >= 7
    assert max(edges) - min(edges) <= 1
    popup_bounds = popup.bounding_box()
    assert popup_bounds["x"] >= 0
    assert popup_bounds["x"] + popup_bounds["width"] <= page.viewport_size["width"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def _assert_balance_totals_after_filtering(page, popup):
    """Keep full totals after hiding a series and expose gaps independently of visibility."""
    # Hiding the 4-kW household demand must not change the independently specified 16-kW total.
    page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('plan-chart'));
        const index = chart.data.datasets.findIndex(dataset => dataset.label === 'Household demand: AC');
        chart.setDatasetVisibility(index, false);
        chart.tooltip.setActiveElements([{datasetIndex: 0, index: 0}], {x: 0, y: 0});
        chart.update('none');
    }""")
    expect(popup.locator("tr").filter(has_text="Household demand: AC")).to_have_count(0)
    expect(popup.locator(".chart-tooltip-total .chart-tooltip-value")).to_have_text(["16", "-16"])
    # A missing hidden flow remains unknown rather than being summed as zero.
    page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('plan-chart'));
        chart.data.datasets.find(dataset => dataset.label === 'Household demand: AC').data[0].y = null;
        chart.update('none');
        chart.options.plugins.tooltip.external({chart, tooltip: chart.tooltip});
    }""")
    expect(popup.locator(".chart-tooltip-total .chart-tooltip-value")).to_have_text(["16", "-"])
    page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('plan-chart'));
        const datasetIndex = chart.data.datasets.findIndex(dataset => dataset.yAxisID === 'soc');
        chart.tooltip.setActiveElements([{datasetIndex, index: 0}], {x: 0, y: 0});
        chart.update('none');
    }""")
    expect(popup.get_by_role("heading")).to_have_text(["Battery state"])
    expect(popup.get_by_text("Original battery", exact=True)).to_be_visible()
    expect(popup).to_contain_text("50")


def _assert_balance_touch_and_interval_details(page, canvas, popup):
    """Reach the original interval detail with touch or keyboard without changing chart data."""
    if page.viewport_size["width"] < 500:
        # Touch keeps the chart in view and selects the same interval for subsequent evidence inspection.
        point = page.evaluate(
            "Chart.getChart(document.getElementById('plan-chart')).getDatasetMeta(0).data[0].getCenterPoint()"
        )
        canvas.tap(position=point)
        expect(popup).to_contain_text("Total production")
        expect(popup.locator(".chart-linked-cost")).to_have_count(0)
        expect(page.locator("#plan-evidence-panel")).to_have_js_property("open", False)
        expect(page.locator("#inspect-time")).to_have_value("0")
    if not page.get_by_label("Inspect planning time", exact=True).is_visible():
        if not page.get_by_text("Selected interval details", exact=True).is_visible():
            page.get_by_text("Understand this plan", exact=True).click()
        page.get_by_text("Selected interval details", exact=True).click()
    page.get_by_label("Inspect planning time", exact=True).focus()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_label("Inspect planning time", exact=True)).to_be_focused()
    inverter = page.locator("#inspect-values .evidence-inverter-group").filter(
        has=page.get_by_role("heading", name="Inverter 1", exact=True)
    )
    expect(inverter.get_by_role("heading", name="Inverter 1", exact=True)).to_be_visible()
    technical = inverter.get_by_role("heading", name="AC/DC flows and losses").locator("..")
    expect(technical.get_by_text("Converter output to AC", exact=True)).to_be_visible()
    expect(technical.get_by_text("-1.44 kW", exact=True)).to_be_visible()
    expect(technical.get_by_text("AC supply to converter", exact=True)).to_have_count(0)


@pytest.mark.parametrize("storage", [False, True])
def test_separate_solar_and_shared_battery_converters_keep_ac_routes(app_page, storage):
    """4kWh PV yields 3.6 AC. Separate storage takes 2 AC into 1.44 terminal kWh with .56 conversion loss."""
    page, url = app_page
    plan = physical_plan()
    problem = plan["input_snapshot"]["problem"]
    problem["intervals"] = problem["intervals"][1:2]
    problem["intervals"][0]["load_kwh"] = 1
    problem["pv_sources"] = [
        {"source_id": "east", "inverter_id": "solar"},
        {"source_id": "west", "inverter_id": "solar"},
    ]
    problem["inverters"] = [{"inverter_id": "solar", "efficiency": 0.9}]
    problem["batteries"] = []
    flow = {
        "grid_import": 0,
        "grid_export": 2.6,
        "solar": [{"source_id": "east", "used_kwh": 2}, {"source_id": "west", "used_kwh": 2}],
        "inverters": [{"inverter_id": "solar", "import_kwh": 0, "export_kwh": 3.6}],
        "batteries": [],
    }
    if storage:
        problem["inverters"].append({"inverter_id": "plant", "efficiency": 0.9})
        for identity in ("battery", "spare"):
            problem["batteries"].append(
                {
                    "device_id": identity,
                    "inverter_id": "plant",
                    "dc_efficiency": 0.8,
                    "battery": {"capacity_kwh": 10, "initial_kwh": 1.5},
                }
            )
            flow["batteries"].append(
                {"device_id": identity, "charge_kwh": 0.72, "discharge_kwh": 0, "end_kwh": 2.184}
            )
        flow["inverters"].append({"inverter_id": "plant", "import_kwh": 2, "export_kwh": 0})
        flow["grid_export"] = 0.6
    plan["expected_flows"] = [flow]
    groups = balances(page, url, plan)
    assert len(groups) == (2 if storage else 1)
    for group in groups:
        assert group["missing"] == 0
        assert sum(
            series["intervals"][0]["value"]
            for series in group["series"]
            if series.get("type") == "bar"
        ) == pytest.approx(0)
    if storage:
        converter = {series["name"]: series for series in groups[1]["series"]}
        assert converter["Solar production: DC"]["intervals"][0]["value"] == 0
        assert converter["AC supply to converter"]["intervals"][0]["value"] == 2
        assert converter["Battery charge: DC"]["intervals"][0]["value"] == pytest.approx(-1.44)
        assert converter["Conversion losses"]["intervals"][0]["value"] == pytest.approx(-0.56)
        assert len([series for series in groups[1]["series"] if series.get("axis") == "soc"]) == 2
    else:
        assert not any(series.get("axis") == "soc" for series in groups[0]["series"])


@pytest.mark.parametrize(
    "noise,missing", [(-0.00000000000000005, 0), (-0.00000001, 0), (-0.01, 1), (None, 1)]
)
def test_balance_accepts_only_finite_zero_noise_without_rewriting_archives(
    app_page, noise, missing
):
    """Solver-scale negative zero renders as zero. Material negative or absent grid energy leaves a gap."""
    page, url = app_page
    plan = physical_plan()
    plan["expected_flows"][0]["grid_import"] = noise
    group = balances(page, url, plan)[0]
    assert group["missing"] == missing
    imported = next(series for series in group["series"] if series["name"] == "Grid import: AC")
    assert imported["intervals"][0]["value"] == (None if missing else 0)
    assert plan["expected_flows"][0]["grid_import"] == noise


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("missing", ["battery", "interval"])
def test_incomplete_first_flow_keeps_metadata_names_gap_and_later_inspection(app_page, missing):
    """Missing first evidence retains its slot. The second slot still shows its own independently known 4kW discharge."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    identity = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(url + f"/v1/plans/{identity}/comparison", headers=headers).json()
    body["plan"]["comparison_names"] = {"battery": "Home battery"}
    if missing == "battery":
        body["plan"]["expected_flows"][0].pop("batteries")
    else:
        body["plan"]["expected_flows"][0] = None
    page.route("**/v1/plans/*/comparison?view=plan", lambda route: route.fulfill(json=body))
    page.route(
        "**/v1/plans/*/comparison?view=simulations",
        lambda route: route.fulfill(
            json={
                "plan_id": body["plan"]["plan_id"],
                **{key: value for key, value in body.items() if key not in ("plan", "evidence")},
            }
        ),
    )
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("[id^=converter-balance]")).to_have_count(0)
    expect(page.locator("#plan-chart-legend")).to_contain_text("Home battery: SoC")
    expect(page.locator("#plan-chart-legend .balance-warning")).to_contain_text("1 interval(s)")
    page.get_by_text("Understand this plan", exact=True).click()
    page.get_by_text("Selected interval details", exact=True).click()
    page.get_by_label("Inspect planning time", exact=True).focus()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_label("Inspect planning time", exact=True)).to_have_value("1")
    converter = page.locator("#interval-evidence .evidence-inverter-group").first
    balance = converter.get_by_role("heading", name="AC/DC flows and losses", exact=True).locator(
        ".."
    )
    discharge = balance.get_by_text("Battery discharge: DC", exact=True)
    assert discharge.evaluate("term => term.nextElementSibling.textContent") == "4 kW"
    if missing == "interval":
        assert page.evaluate(
            "Chart.getChart(document.getElementById('energy-chart')).data.datasets[0].data.slice(0,2).map(point => point.y)"
        ) == [None, None]


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize(
    ("grid_mode", "limits", "expected_status"),
    [
        (None, None, "Not recorded"),
        ("solar_surplus", None, "Inactive"),
        ("zero_grid", None, "Active: Direction not recorded"),
        ("zero_grid", (1200, 0), "Active: Charge only"),
        ("zero_grid", (0, 1200), "Active: Discharge only"),
        ("zero_grid", (0, 0), "Active: Neither direction"),
        ("zero_grid", (None, 1200), "Active: Direction not recorded"),
        ("zero_grid", (1200, 0, 0, 1200), "Active: Varies within the interval"),
    ],
)
def test_split_quarter_tooltips_show_compact_balance_and_original_cash(
    app_page, grid_mode, limits, expected_status
):
    """Split tariffs share one readout while solar-surplus control stays distinct from missing evidence."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    body = page.request.get(
        url + f"/v1/plans/{plan_id}/comparison?view=plan", headers=headers
    ).json()
    start = _set_split_quarter_fixture(body["plan"])
    _set_split_quarter_grid_mode(body["plan"], grid_mode, limits)
    battery_id = body["plan"]["input_snapshot"]["problem"]["batteries"][0]["device_id"]
    body["plan"]["battery_calibration"] = {
        battery_id: {
            "hold_hours": 3,
            "hold_until": (start + timedelta(hours=3)).isoformat(),
            "estimated": True,
        }
    }
    page.clock.set_fixed_time(start)
    page.route("**/comparison?view=plan", lambda route: route.fulfill(json=body))
    page.goto(url + "/overview?plan=" + plan_id)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")

    optimizer = page.locator("#plan-chart")
    optimizer.scroll_into_view_if_needed()
    optimizer.press("Home")
    optimizer_tooltip = page.locator("#plan-chart-tooltip")
    expect(optimizer_tooltip.locator("section h4")).to_have_text(
        ["Production", "Consumption", "Battery state"]
    )
    expect(optimizer_tooltip.locator(".chart-tooltip-total")).to_have_count(2)
    expect(optimizer_tooltip).not_to_contain_text("SoC at start")
    expect(optimizer_tooltip).to_contain_text("(Calibration, 3hr hold)")
    expect(optimizer_tooltip).not_to_contain_text("expected until")
    expect(optimizer_tooltip.locator(".chart-tooltip-explanation")).to_have_text(
        f"Zero on the meter: {expected_status}"
    )
    width = page.viewport_size["width"]
    page.screenshot(path=f"results/ci/planning-quarter-optimizer-{width}.png")
    title = optimizer_tooltip.locator(".chart-tooltip-title").text_content()
    _assert_split_quarter_prices(page, start, title)
    reference = page.locator("#self-consumption-chart")
    page.wait_for_function("() => Boolean(Chart.getChart('self-consumption-chart'))")
    reference.evaluate(
        """canvas => {
            const chart = Chart.getChart(canvas);
            const datasetIndex = chart.data.datasets.findIndex(
                dataset => dataset.tooltipGroup === "Battery state");
            const point = chart.getDatasetMeta(datasetIndex).data[0];
            chart.tooltip.setActiveElements([{datasetIndex, index: 0}], {x: point.x, y: point.y});
            chart.options.plugins.tooltip.external({chart, tooltip: chart.tooltip});
        }"""
    )
    reference_tooltip = page.locator("#self-consumption-chart-tooltip")
    expect(reference_tooltip.locator(".chart-tooltip-state .chart-tooltip-value")).to_be_visible()
    expect(reference_tooltip).not_to_contain_text("SoC at start")


def _set_split_quarter_grid_mode(plan, grid_mode, limits):
    """Write known, absent or changing command permissions onto the two archived fragments."""
    command = plan["steps"][0]
    if grid_mode is not None:
        command["grid_control_mode"] = grid_mode
    if grid_mode != "zero_grid":
        return
    target = command["devices"]["battery"]
    target.update(mode="follow_grid_target", power_w=None)
    if limits is None:
        return
    target["dispatch"] = {"charge_limit_w": limits[0], "discharge_limit_w": limits[1]}
    if len(limits) == 4:
        later = deepcopy(command)
        boundary = plan["input_snapshot"]["problem"]["intervals"][1]["start"]
        command["end"] = later["start"] = boundary
        later["devices"]["battery"]["dispatch"] = {
            "charge_limit_w": limits[2],
            "discharge_limit_w": limits[3],
        }
        plan["steps"].append(later)


def _set_split_quarter_fixture(plan):
    """Retain a quarter assembled from two differently priced and weighted archive fragments."""
    physical = physical_plan()
    problem = physical["input_snapshot"]["problem"]
    opening, *following = problem["intervals"]
    start = datetime.fromisoformat(opening["start"])
    middle = start + timedelta(minutes=5)
    end = start + timedelta(minutes=15)
    problem["intervals"] = [
        {**opening, "duration_h": 1 / 12, "load_kwh": 1 / 3, "pv_kwh": 8 / 3, "sell_price": 0.10},
        {
            **opening,
            "start": middle.isoformat(),
            "duration_h": 1 / 6,
            "load_kwh": 2 / 3,
            "pv_kwh": 16 / 3,
            "sell_price": 0.40,
        },
        *[{**step, "buy_price": 0.30, "sell_price": 0.40} for step in following],
    ]
    problem["export_bonuses"] = [{"rates": [0, 0.15, 0, 0]}]
    plan["input_snapshot"]["problem"] = problem
    plan["input_snapshot"]["tariff_evidence"] = [
        {
            "start": begin.isoformat(),
            "end": finish.isoformat(),
            "buy_price": 0.30,
            "sell_price": sell,
            "market_price": spot,
            "price_kind": "published",
            "native_resolution_minutes": 15,
        }
        for begin, finish, sell, spot in ((start, middle, 0.10, 0.04), (middle, end, 0.40, 0.10))
    ]
    plan["expected_flows"] = _split_opening_flows(physical["expected_flows"])
    plan["appliance_schedule"] = []
    plan["comparison_names"] = {"battery": "Example battery"}
    plan["steps"] = [
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "devices": {"battery": {"mode": "fixed_power", "power_w": -6400}},
        }
    ]
    return start


def _split_opening_flows(flows):
    """Split terminal power while preserving conserved energy and both stored endpoints."""
    first, *later = flows
    fragments = []
    for fraction, stored, exported in ((1 / 3, 5 + 1.52 / 3, 0.2), (2 / 3, 6.52, 0.6)):
        fragment = deepcopy(first)
        # Give the fragments different export power while conserving the DC and AC balances.
        export_delta = exported - first["grid_export"] * fraction
        fragment["grid_export"] = exported
        fragment["solar"][0]["used_kwh"] = (
            first["solar"][0]["used_kwh"] * fraction + export_delta / 0.9
        )
        fragment["inverters"][0]["export_kwh"] = (
            first["inverters"][0]["export_kwh"] * fraction + export_delta
        )
        fragment["batteries"][0]["charge_kwh"] *= fraction
        fragment["batteries"][0]["end_kwh"] = stored
        fragments.append(fragment)
    return [*fragments, *later]


def _assert_split_quarter_prices(page, start, title):
    """Compare hover and keyboard reads against the same quarter and original cash amount."""
    width = page.viewport_size["width"]
    prices = page.locator("#price-chart")
    price_tooltip = page.locator("#price-chart-tooltip")
    positions = prices.evaluate(
        """(canvas, times) => {
            const chart = Chart.getChart(canvas);
            return times.map(time => ({
                x: chart.scales.x.getPixelForValue(time), y: chart.chartArea.top + 12,
            }));
        }""",
        [(start + timedelta(minutes=minutes)).timestamp() * 1000 for minutes in (2, 8, 20, 35)],
    )
    for position in positions[:2]:
        prices.hover(position=position)
        expect(price_tooltip.locator(".chart-tooltip-title")).to_have_text(title)
        expect(price_tooltip.locator(".chart-linked-cost tbody").nth(1)).to_contain_text("0.35")
        expect(price_tooltip).not_to_contain_text("spot-price quarters")
    # Cross the quarter boundary while Chart.js retains the same nearest price points.
    active_prices = """canvas => Chart.getChart(canvas).tooltip.getActiveElements()
        .map(({datasetIndex, index}) => [datasetIndex, index])"""
    prices.hover(position=positions[2])
    price_title = price_tooltip.locator(".chart-tooltip-title")
    expect(price_title).not_to_have_text(title)
    first_hour_title = price_title.inner_text()
    previous_points = prices.evaluate(active_prices)
    prices.hover(position=positions[-1])
    expect(price_tooltip).to_be_visible()
    expect(price_title).not_to_have_text(first_hour_title)
    assert previous_points and prices.evaluate(active_prices) == previous_points
    prices.press("Home")
    expect(price_tooltip.locator(".chart-tooltip-title")).to_have_text(title)
    expect(page.locator("#linked-chart-reading")).not_to_contain_text("spot-price quarters")
    exports = price_tooltip.locator(".chart-linked-cost tbody").nth(1)
    expect(exports.locator("th[scope=row]")).to_have_text(
        ["Energy", "Effective rate", "Revenue incl. bonus"]
    )
    # 0.2 kWh at 0.10 plus 0.6 kWh at 0.55 yields 0.35 EUR.
    # The volume-weighted effective rate is 0.4375, distinct from the time-weighted 0.40.
    expect(exports.locator(".chart-tooltip-value")).to_have_text(["0.8", "0.44", "0.35"])
    rates = price_tooltip.locator(".chart-linked-rates")
    expect(rates.locator(".chart-tooltip-value")).to_have_text(["0.08", "0.30", "0.30", "0.40"])
    page.screenshot(path=f"results/ci/planning-quarter-prices-{width}.png")
    # Arrow navigation advances to the next quarter rather than the 00:05 tariff boundary.
    prices.press("ArrowRight")
    expect(page.locator("#inspect-time")).to_have_value("2")


def test_archived_power_stages_use_actual_ac_exchange_and_interval_duration(app_page):
    """Retain every bar and account for distinct directional losses on the saved curves."""
    page, url = app_page
    plan = physical_plan()
    converter = plan["input_snapshot"]["problem"]["inverters"][0]
    converter.update(
        ac_limit_w=8000,
        charge_stages=[{"power_w": 2000, "efficiency": 0.75}, {"power_w": 8000, "efficiency": 0.9}],
        discharge_stages=[
            {"power_w": 6400, "efficiency": 0.8},
            {"power_w": 8000, "efficiency": 0.85},
        ],
    )
    first, second, third = plan["expected_flows"]
    first["inverters"][0]["export_kwh"] = 1.6
    first["grid_export"] = 0.6
    second["inverters"][0]["export_kwh"] = 1.28
    second["grid_import"] = 0.72
    third["batteries"][0].update(charge_kwh=1.2, end_kwh=6.52 - 2 / 0.9 + 1.14)
    original = deepcopy(plan)
    for group in balances(page, url, plan):
        assert group["missing"] == 0
        losses = next(series for series in group["series"] if series["name"] == "Conversion losses")
        assert [point["value"] for point in losses["intervals"]] == pytest.approx(
            [-3.2, -0.72, -0.8]
        )
    assert plan == original
