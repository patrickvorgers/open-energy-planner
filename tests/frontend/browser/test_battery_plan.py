"""Verify the optional Optimizer chart using a validated two-battery plan."""

from datetime import timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.helpers import TOKEN, open_chart_series
from tests.frontend.browser.plan_helpers import HEADERS, open_plan
from tests.frontend.browser.test_planning_window_costs import assert_amounts


@pytest.mark.parametrize("app_site", ["battery_planning"], indirect=True)
@pytest.mark.parametrize(
    "app_page",
    [{"width": width, "height": 900} for width in (1440, 1024, 768, 390)],
    indirect=True,
)
def test_optimizer_battery_plan_shares_the_window_and_groups_each_battery(app_page):
    """A real two-battery plan opens on demand with signed power and independently stored SoC."""
    page, url = app_page
    page.clock.set_fixed_time(START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    images = Path("results/ci/battery-plan")
    images.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    panel, summary, canvas = _open_battery_plan(page, images)
    expect(canvas).to_be_visible()
    legend = open_chart_series(page, "battery-plan-chart")
    garage = legend.get_by_role("checkbox", name="Example garage battery", exact=True)
    home = legend.get_by_role("checkbox", name="Example home battery", exact=True)
    expect(garage).to_be_checked()
    expect(home).to_be_checked()
    legend.get_by_text("Chart series", exact=True).press("Escape")
    state = _battery_chart_state(page)
    _assert_batteries_match_optimizer(state)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture = panel if width < 500 else page.locator(".optimizer-scenario")
    capture.screenshot(path=str(images / f"expanded-{width}.png"))
    point = _inspect_battery_sources(page, canvas, images, state["pvColor"])
    _assert_battery_series_controls(page, canvas, summary, garage)
    if width == 1440:
        _assert_battery_source_evidence(page, point, images)


@pytest.mark.parametrize("app_site", ["battery_reserve_recovery"], indirect=True)
@pytest.mark.parametrize(
    "app_page",
    [{"width": width, "height": 900} for width in (1440, 390)],
    indirect=True,
)
def test_reserve_recovery_labels_only_the_affected_charge(app_page):
    """Show mandatory reserve charging on the optimizer and the affected battery's sources."""
    page, url = app_page
    open_plan(page, url)
    images = Path("results/ci/battery-reserve-recovery")
    images.mkdir(parents=True, exist_ok=True)
    optimizer = page.locator("#plan-chart")
    tooltip = _inspect_recovery_charge(page, optimizer, "Battery charge: DC")
    expect(tooltip.get_by_text("Battery charge: DC (reserve recovery)", exact=True)).to_be_visible()
    width = page.viewport_size["width"]
    tooltip.screenshot(path=str(images / f"tooltip-{width}.png"))
    page.locator(".optimizer-scenario").screenshot(path=str(images / f"optimizer-{width}.png"))

    tooltip = _inspect_recovery_charge(page, optimizer, "Battery charge: DC", later=True)
    expect(tooltip.get_by_text("Battery charge: DC", exact=True)).to_be_visible()
    expect(tooltip).not_to_contain_text("reserve recovery")

    _, _, canvas = _open_battery_plan(page, images)
    tooltip = _inspect_recovery_charge(page, canvas, "Example home battery: Other")
    expect(tooltip).to_contain_text("Example home battery: Other (reserve recovery)")
    expect(tooltip.get_by_text("Example garage battery: Other", exact=True)).to_be_visible()


def _inspect_recovery_charge(page, canvas, label, *, later=False):
    """Hover or tap a known early or midday charging interval on the real chart."""
    canvas.scroll_into_view_if_needed()
    point = canvas.evaluate(
        """(canvas, {label, later}) => {
            const chart = Chart.getChart(canvas);
            const index = chart.data.datasets.findIndex(dataset => dataset.label === label);
            const points = chart.data.datasets[index].data;
            const interval = points.findIndex(point => point.y < -0.1
                && (!later || point.x - points[0].x > 6 * 3600000));
            const bar = chart.getDatasetMeta(index).data[interval];
            const rect = canvas.getBoundingClientRect();
            return {x: rect.x + bar.x, y: rect.y + (bar.y + bar.base) / 2};
        }""",
        {"label": label, "later": later},
    )
    if page.viewport_size["width"] < 500:
        page.touchscreen.tap(point["x"], point["y"])
    else:
        page.mouse.move(point["x"], point["y"])
    return page.locator(f"#{canvas.get_attribute('id')}-tooltip")


@pytest.mark.parametrize("app_site", ["battery_planning"], indirect=True)
def test_retained_battery_chart_and_costs_use_one_saved_plan(app_page):
    """The historical chart keeps its original battery trajectories and reference costs when cropped."""
    page, url = app_page
    with page.expect_response(
        lambda response: response.url.endswith("/comparison?view=plan")
    ) as chart_read:
        identity = open_plan(page, url, now=START + timedelta(hours=9), linked=True)

    original_url = url + f"/v1/plans/{identity}"
    original = page.request.get(original_url, headers=HEADERS).json()
    chart = chart_read.value
    assert chart.ok
    assert chart.url == original_url + "/comparison?view=plan"
    projected = chart.json()["plan"]
    assert projected["plan_id"] == identity
    assert projected["expected_flows"] == original["expected_flows"]
    assert any(routes for routes in projected["battery_flow_attribution"])

    page.locator("#battery-plan-panel > summary").click()
    page.wait_for_function("() => Boolean(Chart.getChart('battery-plan-chart'))")
    full = _battery_chart_state(page)
    _assert_batteries_match_optimizer(full)

    with page.expect_response(
        lambda response: response.url.startswith(original_url + "/comparison?start=")
    ) as window_read:
        page.get_by_role("button", name="Next 6 hours", exact=True).click()

    window = window_read.value
    assert window.ok
    costs = window.json()
    assert costs["valuation_basis"] == "original_plan"
    assert costs["period"] == {
        "start": START.isoformat(),
        "end": (START + timedelta(hours=6)).isoformat(),
        "duration_h": 6,
    }
    assert_amounts(page, costs)

    cropped = _battery_chart_state(page)
    assert cropped["series"] == full["series"]
    assert cropped["range"] == cropped["optimizerRange"]
    assert cropped["range"][1] - cropped["range"][0] == 6 * 60 * 60 * 1000
    assert page.request.get(original_url, headers=HEADERS).json() == original


@pytest.mark.parametrize("app_site", ["battery_calibration_planning"], indirect=True)
@pytest.mark.parametrize(
    "app_page",
    [{"width": width, "height": 900} for width in (1440, 390)],
    indirect=True,
)
def test_planned_calibration_hold_colors_only_the_holding_battery(app_page):
    """Show the solved, fractional hold as a solid magenta part of each battery chart."""
    page, url = app_page
    identity = open_plan(page, url)
    plan = page.request.get(url + f"/v1/plans/{identity}", headers=HEADERS).json()
    hold = plan["battery_calibration"]["battery"]
    assert hold["estimated"] is True
    assert hold["hold_hours"] == 2.375
    assert "battery-2" not in plan["battery_calibration"]

    page.locator("#battery-plan-panel > summary").click()
    page.wait_for_function("() => Boolean(Chart.getChart('battery-plan-chart'))")
    images = Path("results/ci/calibration-hold-color")
    images.mkdir(parents=True, exist_ok=True)
    for chart_id in ("plan-chart", "battery-plan-chart"):
        _assert_hold_chart(page, chart_id, hold)
        canvas = page.locator(f"#{chart_id}")
        canvas.evaluate("(element) => element.scrollIntoView({block: 'center', inline: 'nearest'})")
        canvas.screenshot(path=str(images / f"{chart_id}-{page.viewport_size['width']}.png"))


def _assert_hold_chart(page, chart_id, hold):
    """Check the rendered line styles against the independently published hold window."""
    state = page.evaluate(
        """({chartId, hold}) => {
            const chart = Chart.getChart(chartId);
            const end = Date.parse(hold.hold_until);
            const start = end - 2.375 * 60 * 60 * 1000;
            const lines = chart.data.datasets
                .map((dataset, index) => ({dataset, index}))
                .filter(({dataset}) => dataset.yAxisID === 'soc');
            return lines.map(({dataset, index}) => ({
                label: dataset.label,
                solid: dataset.borderDash.length === 0,
                colored: chart.getDatasetMeta(index).dataset.segments.flatMap(({start, end, style}) =>
                    style?.borderColor === '#b02673' ? [[dataset.data[start].x, dataset.data[end].x]] : []),
                edge: chart.getDatasetMeta(index).dataset.segments.some(segment =>
                    dataset.data[segment.start].x < end && dataset.data[segment.end].x > end &&
                    Object.prototype.toString.call(segment.style?.borderColor) === '[object CanvasGradient]'),
                start,
                end,
            }));
        }""",
        {"chartId": chart_id, "hold": hold},
    )
    home = next(line for line in state if line["label"] == "Example home battery: SoC")
    garage = next(line for line in state if line["label"] == "Example garage battery: SoC")
    assert home["solid"] and garage["solid"]
    assert home["colored"] and home["edge"]
    assert home["colored"][0][0] == home["start"]
    assert all(home["start"] <= start < end <= home["end"] for start, end in home["colored"])
    assert not garage["colored"] and not garage["edge"]


@pytest.mark.parametrize(
    "app_site,expected,default_visible",
    [
        ("battery_time_limits", [-0.75, -0.5, 0, 0.75], True),
        ("battery_time_limits_override", [-1.5, -0.5, 0, 1.5], True),
        ("battery_planning", [-1.5, -1.5, 1.5, 1.5], False),
    ],
    indirect=["app_site"],
)
def test_battery_power_limits_follow_the_schedule_and_use_the_soc_color(
    app_page, expected, default_visible
):
    """Render the configured limits and allow ordinary ratings to be shown on demand."""
    page, url = app_page

    open_plan(page, url)
    page.locator("#battery-plan-panel > summary").click()
    page.wait_for_function("() => Boolean(Chart.getChart('battery-plan-chart'))")
    series = open_chart_series(page, "battery-plan-chart")
    for name in ("Example home battery", "Example garage battery"):
        checkbox = series.get_by_role("checkbox", name=f"{name}: Power limits", exact=True)
        if default_visible:
            expect(checkbox).to_be_checked()
        else:
            expect(checkbox).not_to_be_checked()
            checkbox.check()
    series.get_by_text("Chart series", exact=True).press("Escape")
    lines = page.evaluate("""() => {
        const chart = Chart.getChart('battery-plan-chart');
        return Object.fromEntries(chart.data.datasets.flatMap((row, index) => {
            if (row.type !== 'line') return [];
            const meta = chart.getDatasetMeta(index);
            return [[row.label, {color: row.borderColor, dash: row.borderDash,
                first: row.data[0].y, distinct: new Set(row.data.map(point => point.y)).size,
                rendered: meta.yScale.getValueForPixel(meta.data[0].y),
                axis: row.yAxisID}]];
        }));
    }""")
    limits = {name: line for name, line in lines.items() if name.endswith(" limit")}
    assert len(limits) == 4
    for name, line in limits.items():
        battery, _ = name.rsplit(": ", 1)
        assert line["color"] == lines[battery + ": SoC"]["color"]
        assert line["dash"] == [4, 4]
        assert line["axis"] != "soc"
        assert line["rendered"] == pytest.approx(line["first"], abs=0.01)
    assert sorted(line["first"] for line in limits.values()) == expected
    assert sum(line["distinct"] == 1 for line in limits.values()) == expected.count(-1.5) * 2
    if expected == [-0.75, -0.5, 0, 0.75]:
        images = Path("results/ci/battery-time-limits")
        images.mkdir(parents=True, exist_ok=True)
        viewport = page.viewport_size
        page.set_viewport_size({**viewport, "height": 1700})
        panel = page.locator("#battery-plan-panel")
        panel.evaluate("(node) => node.scrollIntoView({block: 'center', behavior: 'instant'})")
        panel.screenshot(path=str(images / f"planning-{viewport['width']}.png"))


@pytest.mark.parametrize("app_site", ["battery_planning"], indirect=True)
def test_battery_power_limit_scale_uses_each_rating_once(app_page):
    """The two sides of a quarter boundary represent one limit each."""
    page, url = app_page
    open_plan(page, url)
    page.locator("#battery-plan-panel > summary").click()
    page.wait_for_function("() => Boolean(Chart.getChart('battery-plan-chart'))")
    series = open_chart_series(page, "battery-plan-chart")
    for name in ("Example home battery", "Example garage battery"):
        series.get_by_role("checkbox", name=f"{name}: Power limits", exact=True).check()
        series.get_by_role("checkbox", name=name, exact=True).uncheck()

    bounds = page.evaluate("""() => {
        const {min, max} = Chart.getChart('battery-plan-chart').scales.y;
        return [min, max];
    }""")
    # Ratings are 1.5 kW; the left axis reserves 10% at each end.
    assert bounds == pytest.approx([-1.875, 1.875])


def _open_battery_plan(page, images):
    """Keep the chart lazy until a keyboard or touch action opens the Battery plan."""
    panel = page.locator(".optimizer-scenario #battery-plan-panel")
    summary = panel.locator(":scope > summary")
    expect(summary).to_have_text("Battery plan")
    expect(summary).to_be_visible()
    canvas = panel.get_by_role("img", name="Planned power and state of charge by battery")
    expect(canvas).to_be_hidden()
    assert not page.evaluate("Boolean(Chart.getChart('battery-plan-chart'))")
    width = page.viewport_size["width"]
    if width == 1440:
        page.locator(".optimizer-scenario").screenshot(path=str(images / "collapsed-desktop.png"))
    if width >= 500:
        summary.focus()
        summary.press("Enter")
    else:
        summary.tap()
    return panel, summary, canvas


def _battery_chart_state(page):
    """Read shared time, colors and separately attributed battery powers from the live charts."""
    return page.evaluate("""() => {
        const chart = Chart.getChart('battery-plan-chart');
        const optimizer = Chart.getChart('plan-chart');
        const optimizerDataset = name => optimizer.data.datasets.find(dataset => dataset.label === name);
        const optimizerColor = name => optimizerDataset(name).backgroundColor;
        const powerError = (label, sign) => Math.max(...optimizerDataset(label).data.map((point, index) =>
            Math.abs(point.y - chart.data.datasets.filter(dataset => dataset.type === 'bar')
                .reduce((total, dataset) => {
                    const power = dataset.data[index].y;
                    return sign * power > 0 ? total + power : total;
                }, 0))));
        return {socMargins: [chart.scales.soc.getPixelForValue(100) - chart.chartArea.top,
                    chart.chartArea.bottom - chart.scales.soc.getPixelForValue(0)],
            range: [chart.scales.x.min, chart.scales.x.max],
            optimizerRange: [optimizer.scales.x.min, optimizer.scales.x.max],
            pvColor: optimizerColor("Solar production: DC"),
            pvAcColor: optimizerColor("Solar production: AC"),
            gridColor: optimizerColor("Grid import: AC"),
            householdBaseColor: optimizerColor("Household demand: AC"),
            chargeError: powerError("Battery charge: DC", -1),
            dischargeError: powerError("Battery discharge: DC", 1),
            series: chart.data.datasets.filter(dataset => dataset.legendKey !== false).map(dataset => ({
                name: dataset.label,
                edge: dataset.borderColor, color: dataset.backgroundColor, stack: dataset.stack,
                min: Math.min(...dataset.data.map(point => point.y)),
                max: Math.max(...dataset.data.map(point => point.y)),
                first: dataset.data[0].y,
                points: dataset.data,
            }))};
    }""")


def _assert_batteries_match_optimizer(state):
    """Require every battery series and combined terminal power to match the optimizer evidence."""
    assert min(state["socMargins"]) >= 5
    assert state["range"] == state["optimizerRange"]
    assert state["chargeError"] < 0.00001
    assert state["dischargeError"] < 0.00001
    assert len(state["series"]) == 16
    for offset, initial_soc in [(0, 40), (8, 62.5)]:
        pv_dc, pv_ac, grid_import, other_charge, own_use, grid_export, other_discharge, soc = state[
            "series"
        ][offset : offset + 8]
        assert all(bar["max"] == 0 for bar in (pv_dc, pv_ac, grid_import, other_charge))
        assert all(bar["min"] == 0 for bar in (own_use, grid_export, other_discharge))
        assert pv_dc["color"] == state["pvColor"]
        assert pv_ac["color"] == state["pvAcColor"]
        assert grid_import["color"] == grid_export["color"] == state["gridColor"]
        assert own_use["color"] != state["householdBaseColor"]
        assert all(
            bar["stack"] == "energy" and bar["edge"] == soc["color"]
            for bar in state["series"][offset : offset + 7]
        )
        assert soc["first"] == initial_soc
    assert state["series"][0]["edge"] != state["series"][8]["edge"]
    for label, bound in [
        ("PV DC", "min"),
        ("PV AC", "min"),
        ("Grid import", "min"),
        ("Own use", "max"),
        ("Grid export", "max"),
    ]:
        assert any(
            abs(series[bound]) > 0.01
            for series in state["series"]
            if series["name"].endswith(f": {label}")
        )


def _inspect_battery_sources(page, canvas, images, pv_color):
    """Check source attribution in a real tooltip and capture the exercised routes."""
    width = page.viewport_size["width"]
    canvas.scroll_into_view_if_needed()
    point = canvas.evaluate("""element => {
        const chart = Chart.getChart(element);
        const rect = element.getBoundingClientRect();
        const index = chart.data.datasets[0].data.findIndex(point => point.y < -0.1);
        const bar = chart.getDatasetMeta(0).data[index];
        const pvDcKw = -chart.data.datasets[0].data[index].y;
        return {x: rect.x + bar.x, y: rect.y + (bar.y + bar.base) / 2, index, pvDcKw};
    }""")
    if width < 500:
        page.touchscreen.tap(point["x"], point["y"])
    else:
        page.mouse.move(point["x"], point["y"])
    tooltip = page.locator("#battery-plan-chart-tooltip")
    expect(tooltip).to_contain_text("Example home battery: PV DC")
    if width < 500:
        expect(tooltip).to_be_visible()
        canvas.dispatch_event("mouseout")
        page.evaluate(
            "new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
    expect(tooltip.get_by_text("Example garage battery", exact=True)).to_be_visible()
    expect(tooltip).not_to_contain_text("SoC at start")
    source_color = tooltip.get_by_text("Example home battery: PV DC", exact=True).locator(
        ".series-swatch"
    )
    assert source_color.evaluate(
        """(element, color) => {
            const comparison = document.createElement('span');
            comparison.style.backgroundColor = color;
            return comparison.style.backgroundColor === element.style.backgroundColor;
        }""",
        pv_color,
    )
    if width == 1440:
        tooltip.screenshot(path=str(images / "charging-sources.png"))
        export_point = canvas.evaluate("""element => {
            const chart = Chart.getChart(element);
            const dataset = chart.data.datasets.findIndex(series => series.label.endsWith(': Grid export')
                && series.data.some(point => point.y > 0.1));
            const index = chart.data.datasets[dataset].data.findIndex(point => point.y > 0.1);
            const bar = chart.getDatasetMeta(dataset).data[index];
            const rect = element.getBoundingClientRect();
            const stack = chart.getSortedVisibleDatasetMetas()
                .filter(meta => meta.type === 'bar' && chart.data.datasets[meta.index].data[index].y > 0.001)
                .map(meta => ({base: meta.data[index].base, route: meta.label.split(': ').at(-1)}))
                .sort((left, right) => right.base - left.base).map(segment => segment.route);
            return {x: rect.x + bar.x, y: rect.y + (bar.y + bar.base) / 2, stack};
        }""")
        assert export_point["stack"] == ["Own use", "Own use", "Grid export", "Grid export"]
        page.mouse.move(export_point["x"], export_point["y"])
        expect(tooltip).to_contain_text("Grid export")
        expect(tooltip).to_contain_text("Own use")
        tooltip.screenshot(path=str(images / "discharge-destinations.png"))
    elif width < 500:
        tooltip.screenshot(path=str(images / "charging-sources-mobile.png"))
        page.touchscreen.tap(1, point["y"])
        expect(tooltip).to_be_hidden()
    return point


def _assert_battery_series_controls(page, canvas, summary, garage):
    """Preserve selected battery visibility and a six-hour window after reopening."""
    open_chart_series(page, "battery-plan-chart")
    garage.uncheck()
    assert (
        page.evaluate("""() => {
        const chart = Chart.getChart('battery-plan-chart');
        return chart.data.datasets.flatMap((dataset, index) =>
            dataset.legendKey === false ? [] : [chart.isDatasetVisible(index)]);
    }""")
        == [True] * 8 + [False] * 8
    )
    page.get_by_role("button", name="Next 6 hours").click()
    assert (
        page.evaluate("""() => {
        const {min, max} = Chart.getChart('battery-plan-chart').scales.x;
        return max - min;
    }""")
        == 6 * 60 * 60 * 1000
    )
    summary.click()
    expect(canvas).to_be_hidden()
    summary.click()
    open_chart_series(page, "battery-plan-chart")
    expect(garage).not_to_be_checked()


def _assert_battery_source_evidence(page, point, images):
    """Match the original interval kWh to the same chart quarter and source."""
    evidence = page.locator("#plan-evidence-panel > summary")
    evidence.press("Enter")
    page.locator("#interval-evidence-panel > summary").press("Enter")
    inspector = page.get_by_role("slider", name="Inspect planning time")
    inspector.press("Home")
    # The captured PV example is within the first day of original quarter hours.
    for _ in range(point["index"]):
        inspector.press("ArrowRight")
    sources = page.locator("#inspect-values article").filter(
        has=page.get_by_role("heading", name="Example home battery: Charging sources")
    )
    expect(sources.get_by_text("PV DC", exact=True)).to_be_visible()
    amount = sources.locator("dd").first
    expect(amount).to_contain_text(" kWh")
    energy_kwh = float(amount.inner_text().removesuffix(" kWh"))
    assert energy_kwh == pytest.approx(point["pvDcKw"] * 0.25, abs=0.0005)
    sources.screenshot(path=str(images / "charging-sources-inspector.png"))
    inspector.press("Home")
    expect(sources.get_by_text("PV DC", exact=True)).to_have_count(0)
