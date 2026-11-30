"""Full-horizon synthetic plans exercise shared legend layout without changing their data."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.helpers import TOKEN, open_chart_series, wait_for_product_reads

WEB = Path(__file__).resolve().parents[3] / "src/open_energy_planner/web/public"
LONG_NAME = "Synthetic upstairs heat pump with an unusually long descriptive meter name"


@pytest.mark.parametrize("app_site", ["device_planning_legend"], indirect=True)
@pytest.mark.parametrize(
    "app_page",
    [{"width": width, "height": 1800} for width in (1600, 1280, 768, 390)],
    indirect=True,
)
def test_shared_legends_use_full_plot_width_and_keep_controls(app_page):
    """Real 48-hour charts retain labels and controls and link optimizer and price inspection."""
    page, url = app_page
    page.clock.set_fixed_time(START)

    def name_device(route):
        """Vary only a display name in the real projection, retaining all stored numerical inputs."""
        document = route.fetch().json()
        document["plan"]["comparison_names"]["sensor.charger_energy"] = LONG_NAME
        route.fulfill(json=document)

    page.route("**/comparison?view=plan", name_device)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    wait_for_product_reads(page)
    optimizer = page.locator(".optimizer-scenario")
    series = page.locator("#plan-chart-legend").get_by_text("Chart series", exact=True)
    expect(series).to_be_visible()
    expect(
        page.locator("#plan-chart-legend").get_by_role("button", name="Deselect all", exact=True)
    ).to_be_hidden()
    _assert_linked_plot_layout_and_inspection(page, optimizer)
    _assert_each_chart_has_series_controls(page)
    legend = page.locator("#plan-chart-legend")
    series.click()
    expect(legend.get_by_role("checkbox", name=LONG_NAME, exact=True)).to_be_visible()
    expect(legend.get_by_role("checkbox", name="Unused appliance", exact=True)).not_to_be_visible()
    if page.viewport_size["width"] > 640:
        assert (
            legend.evaluate(
                "legend => new Set([...legend.querySelectorAll('label:not([hidden])')].map(label=>Math.round(label.getBoundingClientRect().left))).size"
            )
            > 1
        )
    bulk = legend.get_by_role("button", name="Deselect all", exact=True)
    bulk.focus()
    page.keyboard.press("Space")
    expect(legend.get_by_role("button", name="Select all", exact=True)).to_be_focused()
    expect(legend.locator(".planning-series:visible")).to_have_count(0)
    page.keyboard.press("Space")
    expect(legend.get_by_role("checkbox", name="Grid import: AC", exact=True)).to_be_checked()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.keyboard.press("Escape")
    expect(series).to_be_focused()


def _assert_each_chart_has_series_controls(page):
    """Individual toggles share the collapsed interaction and preserve source series."""
    page.locator("#battery-plan-panel > summary").click()
    for identity in (
        "self-consumption-chart",
        "reference-chart",
        "price-chart",
        "forecast-chart",
        "energy-chart",
        "battery-plan-chart",
    ):
        canvas = page.locator("#" + identity)
        legend = page.locator("#" + identity + "-legend")
        plot = canvas.locator("..").bounding_box()
        bounds = legend.bounding_box()
        assert bounds["y"] >= plot["y"] + plot["height"] - 1
        assert bounds["x"] == pytest.approx(plot["x"], abs=1)
        assert bounds["width"] == pytest.approx(plot["width"], abs=1)
        expect(legend.get_by_role("checkbox").first).to_be_hidden()
        open_chart_series(page, identity)
        for label in legend.locator("label:visible").all():
            label_bounds = label.bounding_box()
            assert label_bounds["x"] >= bounds["x"] - 1
            assert label_bounds["x"] + label_bounds["width"] <= bounds["x"] + bounds["width"] + 1
        original = canvas.evaluate(
            "canvas => JSON.stringify(Chart.getChart(canvas).data.datasets.map(dataset=>dataset.data))"
        )
        checkbox = legend.get_by_role("checkbox").first
        checkbox.focus()
        page.keyboard.press("Space")
        expect(checkbox).not_to_be_checked()
        page.keyboard.press("Space")
        expect(checkbox).to_be_checked()
        assert (
            canvas.evaluate(
                "canvas => JSON.stringify(Chart.getChart(canvas).data.datasets.map(dataset=>dataset.data))"
            )
            == original
        )


def _assert_linked_plot_layout_and_inspection(page, optimizer):
    """Exercise matching plot edges and a shared cursor through keyboard and touch."""
    plan = page.locator("#plan-chart")
    price = page.locator("#price-chart")
    assert price.bounding_box()["y"] > plan.bounding_box()["y"] + plan.bounding_box()["height"]
    spacing = plan.evaluate("""canvas => {
        const stripBottom = canvas.parentElement.querySelector(".grid-mode-track").getBoundingClientRect().bottom;
        const priceTop = document.getElementById("linked-price-heading").getBoundingClientRect().top;
        return priceTop - stripBottom;
    }""")
    assert 0 < spacing <= 14
    assert (
        page.locator(".linked-price").evaluate(
            "section => getComputedStyle(section).borderTopWidth"
        )
        == "0px"
    )
    assert plan.evaluate("canvas => Chart.getChart(canvas).scales.x.options.display") is False
    assert price.evaluate("canvas => Chart.getChart(canvas).scales.x.options.display") is True
    expect(plan.locator("..").get_by_role("list", name="Chart calendar days")).to_be_visible()
    expect(price.locator("..").get_by_role("list", name="Chart calendar days")).to_have_count(0)
    scales = page.evaluate("""() => ["plan-chart", "price-chart"].map(id => {
        const chart = Chart.getChart(id);
        return [chart.scales.x.min, chart.scales.x.max, chart.chartArea.left, chart.chartArea.right];
    })""")
    assert scales[0] == pytest.approx(scales[1], abs=1)
    labels = plan.evaluate("""canvas => {
        const chart = Chart.getChart(canvas);
        return chart.data.datasets.filter((_, index) => chart.isDatasetVisible(index))
            .map(dataset => dataset.label);
    }""")
    key = page.locator("#plan-chart-legend .planning-series:visible")
    expect(key).to_have_text(labels)
    assert "Solar production: DC" in labels
    assert "Battery charge: DC" in labels
    assert "Battery discharge: DC" in labels
    expect(
        key.filter(has_text=f"{LONG_NAME}: Expected").locator(".series-swatch-expected")
    ).to_have_count(1)
    directory = Path("results/ci/chart-legend-columns")
    directory.mkdir(parents=True, exist_ok=True)
    optimizer.screenshot(path=str(directory / f"planning-{page.viewport_size['width']}.png"))
    _assert_interval_tooltip_placement(page, plan, directory)
    images = (
        "() => ['plan-chart', 'price-chart'].map(id => document.getElementById(id).toDataURL())"
    )
    idle = page.evaluate(images)
    price.focus()
    page.keyboard.press("ArrowRight")
    assert all(before != after for before, after in zip(idle, page.evaluate(images), strict=True))
    expect(page.locator("#linked-chart-reading")).to_contain_text("Revenue")
    price_tooltip = page.locator("#price-chart-tooltip")
    expect(price_tooltip).to_be_visible()
    expect(price_tooltip.locator(".chart-linked-cost th[scope=rowgroup]")).to_have_text(
        ["Grid import", "Grid export"]
    )
    expect(price_tooltip.locator(".chart-linked-rates tr")).to_have_count(3)
    page.screenshot(path=str(directory / f"price-tooltip-{page.viewport_size['width']}.png"))
    page.keyboard.press("Escape")
    expect(page.locator("#price-chart-tooltip")).to_be_hidden()
    if page.viewport_size["width"] < 500:
        price.tap()
        expect(page.locator("#price-chart-tooltip")).to_be_visible()
        expect(page.locator("#plan-evidence-panel")).to_have_js_property("open", False)


def _assert_interval_tooltip_placement(page, plan, directory):
    """Keep the rendered width at either edge and switch sides when there is room."""
    plan.scroll_into_view_if_needed()
    tooltip = page.locator("#plan-chart-tooltip")
    for near_right in (False, True):
        cursor = plan.evaluate(
            """(canvas, nearRight) => {
            const {left, right, top, bottom} = Chart.getChart(canvas).chartArea;
            return {x: nearRight ? right - 4 : left + 4, y: (top + bottom) / 2};
        }""",
            near_right,
        )
        plan.hover(position=cursor)
        expect(tooltip).to_be_visible()
        bounds = tooltip.bounding_box()
        natural_width = tooltip.evaluate("""tip => {
            const original = tip.style.left;
            tip.style.left = "12px";
            const width = tip.getBoundingClientRect().width;
            tip.style.left = original;
            return width;
        }""")
        x = plan.bounding_box()["x"] + cursor["x"]
        width = page.viewport_size["width"]
        assert bounds["width"] == pytest.approx(natural_width, abs=1)
        assert bounds["x"] >= 11
        assert bounds["x"] + bounds["width"] <= width - 11
        if width >= 1280 and near_right:
            assert bounds["x"] + bounds["width"] < x
        if width >= 1280 and not near_right:
            assert bounds["x"] > x
        if near_right:
            page.screenshot(path=str(directory / f"tooltip-right-edge-{width}.png"))
    page.mouse.move(0, 0)
    expect(tooltip).to_be_hidden()


@pytest.mark.parametrize("width", [1280, 390])
def test_native_legends_stay_below_for_existing_new_and_resized_charts(browser, width):
    """Use the shipped renderer with synthetic 24-hour series and native legend hit targets."""
    with browser.new_context(viewport={"width": width, "height": 800}) as context:
        page = context.new_page()
        page.set_content('<div style="height:300px"><canvas id="plot"></canvas></div>')
        page.add_script_tag(path=str(WEB / "chart.umd.min.js"))
        page.evaluate("""() => {
            window.chart=new Chart(document.getElementById('plot'),{type:'bar',
                data:{labels:Array.from({length:24},(_,hour)=>hour),datasets:[
                    {label:'Measured energy',data:Array.from({length:24},(_,hour)=>hour%4)},
                    {label:'Expected energy',data:Array.from({length:24},(_,hour)=>1+hour%3)}]},
                options:{animation:false,responsive:true,maintainAspectRatio:false}});
        }""")
        page.add_script_tag(path=str(WEB / "chart_theme.js"), type="module")
        page.wait_for_function("Chart.registry.plugins.get('valueAxisHeadroom')")
        assert page.evaluate("Chart.defaults.plugins.legend.position") == "bottom"
        original = page.evaluate(
            "JSON.stringify(window.chart.data.datasets.map(dataset=>dataset.data))"
        )
        for viewport_width in (width, 390 if width > 640 else 1280, width):
            page.set_viewport_size({"width": viewport_width, "height": 800})
            page.wait_for_function(
                "window.chart.width===document.getElementById('plot').parentElement.clientWidth"
            )
            assert page.evaluate("window.chart.legend.position") == "bottom"
            assert page.evaluate("window.chart.legend.top >= window.chart.chartArea.bottom")
            assert (
                page.evaluate(
                    "JSON.stringify(window.chart.data.datasets.map(dataset=>dataset.data))"
                )
                == original
            )
        bounds = page.locator("#plot").bounding_box()
        target = page.evaluate("window.chart.legend.legendHitBoxes[0]")
        page.mouse.click(
            bounds["x"] + target["left"] + target["width"] / 2,
            bounds["y"] + target["top"] + target["height"] / 2,
        )
        page.wait_for_function("!window.chart.isDatasetVisible(0)")
        page.evaluate(
            "window.chart.destroy();window.chart=new Chart(document.getElementById('plot'),{type:'line',data:{labels:[0,1],datasets:[{label:'New forecast',data:[1,2]}]},options:{animation:false}})"
        )
        assert page.evaluate("window.chart.legend.position") == "bottom"


@pytest.mark.parametrize("app_site", ["device_planning_legend"], indirect=True)
def test_pinned_quarter_follows_visible_chart_scroll(app_page):
    """Pinned inspection follows an on-screen chart and dismisses after it leaves the viewport."""
    page, url = app_page
    page.clock.set_fixed_time(START)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    wait_for_product_reads(page)
    identity = "plan-chart"
    canvas = page.locator("#" + identity)
    canvas.evaluate("canvas => canvas.scrollIntoView({block: 'center', behavior: 'instant'})")
    canvas.press("Home")
    tooltip = page.locator(f"#{identity}-tooltip.chart-tooltip-linked")
    expect(tooltip).to_be_visible()
    title = tooltip.locator(".chart-tooltip-title").inner_text()
    page.evaluate("window.scrollBy({top: 40, behavior: 'instant'})")
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    expect(tooltip).to_be_visible()
    expect(tooltip.locator(".chart-tooltip-title")).to_have_text(title)
    page.evaluate(
        "window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})"
    )
    page.wait_for_function(
        "id => document.getElementById(id).getBoundingClientRect().bottom < 0",
        arg=identity,
    )
    expect(page.locator(f"#{identity}-tooltip")).to_be_hidden()
    expect(page.locator(f"#{identity}-tooltip.chart-tooltip-linked")).to_have_count(0)
