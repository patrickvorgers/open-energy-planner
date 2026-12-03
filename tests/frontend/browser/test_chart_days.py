"""Prove calendar ownership and rendering with real Chart.js on desktop and mobile."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


def _calendar_snapshot(page):
    """Read laid-out headings and actual pixels, rather than source-code fragments."""
    return page.evaluate("""() => {
        const chart=window.calendar, area=chart.chartArea;
        const headings=[...document.querySelector('.chart-day-headings').children];
        return {headings:headings.map(heading=>({label:heading.getAttribute('aria-label'),
            text:heading.textContent,left:parseFloat(heading.style.left),width:heading.getBoundingClientRect().width,
            fits:[...heading.children].every(child=>child.scrollWidth<=child.clientWidth),
            pixel:[...chart.ctx.getImageData(Math.round((parseFloat(heading.style.left)+heading.getBoundingClientRect().width/2)*chart.currentDevicePixelRatio),
                Math.round((area.bottom-8)*chart.currentDevicePixelRatio),1,1).data]})),
            ticks:chart.scales.x.ticks.map(tick=>tick.label),
            left:area.left,right:area.right,top:area.top,data:chart.data.datasets[0].data,
            overflow:document.documentElement.scrollWidth>innerWidth};
    }""")


def _assert_full_calendar_bands(initial, hours):
    """Require three local day headings, contrasting bands and true-duration widths."""
    assert len(initial["headings"]) == 3
    assert "Today:" in initial["headings"][0]["label"]
    assert "Tomorrow:" in initial["headings"][1]["label"]
    assert all(heading["text"] and heading["fits"] for heading in initial["headings"])
    assert initial["headings"][0]["left"] == pytest.approx(initial["left"], abs=0.1)
    assert initial["headings"][-1]["left"] + initial["headings"][-1]["width"] == pytest.approx(
        initial["right"], abs=0.1
    )
    for heading, duration in zip(initial["headings"], hours, strict=True):
        assert heading["width"] / (initial["right"] - initial["left"]) == pytest.approx(
            duration / sum(hours), abs=0.001
        )
        assert heading["pixel"] in ([243, 248, 252, 255], [243, 250, 246, 255])

        def luminance(channels):
            """Use WCAG luminance to protect the existing yellow solar forecast against the actual plot pixels."""
            linear = [
                channel / 255 / 12.92
                if channel / 255 <= 0.04045
                else ((channel / 255 + 0.055) / 1.055) ** 2.4
                for channel in channels[:3]
            ]
            return sum(
                value * weight
                for value, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True)
            )

        assert (luminance(heading["pixel"]) + 0.05) / (luminance([181, 137, 0]) + 0.05) >= 3
        assert "UTC" not in heading["label"]
    assert initial["headings"][0]["pixel"] != initial["headings"][1]["pixel"]
    assert initial["ticks"]
    assert all(re.fullmatch(r"\d{2}:\d{2}", label) for label in initial["ticks"])
    assert not initial["overflow"]


def _assert_calendar_resize_and_clipping(page, initial, hours):
    """Adjust pixel geometry without altering data or the underlying accessible days."""
    page.set_viewport_size({"width": 768, "height": 700})
    page.wait_for_function(
        "window.calendar.width === document.querySelector('.chart-wrap').clientWidth"
    )
    page.evaluate("window.calendar.update('none')")
    resized = _calendar_snapshot(page)
    assert resized["top"] == initial["top"]
    assert resized["data"] == initial["data"]
    assert len(resized["headings"]) == 3
    assert not resized["overflow"]
    page.evaluate("""() => {
        window.calendar.options.scales.x.min += 6*3600000;
        window.calendar.options.scales.x.max -= 6*3600000;
        window.calendar.setDatasetVisibility(0,false);
        window.calendar.update('none');
    }""")
    clipped = _calendar_snapshot(page)
    for heading, duration in zip(clipped["headings"], [18, hours[1], 18], strict=True):
        assert heading["width"] / (clipped["right"] - clipped["left"]) == pytest.approx(
            duration / (sum(hours) - 12), abs=0.001
        )
    assert clipped["data"] == initial["data"]
    assert [heading["label"] for heading in clipped["headings"]] == [
        heading["label"] for heading in initial["headings"]
    ]


def _assert_calendar_heading_lifecycle(page, initial):
    """Keep one visible heading owner through redraw, empty data, refill and destruction."""
    assert page.evaluate("""() => {
        const original = [...document.querySelector('.chart-day-headings').children];
        window.calendar.draw();
        return original.every((heading,index) =>
            heading === document.querySelector('.chart-day-headings').children[index]);
    }""")
    page.evaluate("window.calendar.data.datasets=[];window.calendar.update('none')")
    assert page.locator(".chart-day-headings > span").count() == 0
    assert page.evaluate("window.calendar.options.layout.padding.top") == 0
    assert page.evaluate("window.calendar.chartArea.top") < initial["top"]
    page.evaluate(
        "data=>{window.calendar.data.datasets=[{data}];window.calendar.update('none')}",
        initial["data"],
    )
    assert page.locator(".chart-day-headings > span").count() == 3
    assert page.evaluate("window.calendar.chartArea.top") == initial["top"]
    page.evaluate("window.calendar.destroy()")
    assert page.locator(".chart-day-headings").count() == 0


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize(
    ("start", "end", "hours", "utc", "zone"),
    [
        ("2026-03-27T23:00:00Z", "2026-03-30T22:00:00Z", [24, 23, 24], False, "Europe/Amsterdam"),
        ("2026-10-23T22:00:00Z", "2026-10-26T23:00:00Z", [24, 25, 24], False, "Europe/Amsterdam"),
        ("2026-03-28T00:00:00Z", "2026-03-31T00:00:00Z", [24, 24, 24], True, "Europe/Amsterdam"),
        ("2026-09-05T04:00:00Z", "2026-09-08T03:00:00Z", [24, 23, 24], False, "America/Santiago"),
    ],
)
def test_calendar_bands_follow_installation_days_and_resize(
    app_site, browser, width, start, end, hours, utc, zone
):
    """Installation days span 23/25 actual hours across DST, including skipped midnight. A New York browser cannot move their boundaries. UTC history keeps 24-hour bins."""
    with browser.new_context(
        viewport={"width": width, "height": 700},
        timezone_id="America/New_York",
        locale="en-GB",
    ) as context:
        page = context.new_page()
        page.clock.install(time=datetime.fromisoformat(start) + timedelta(hours=12))
        page.route(
            "**/calendar-preview",
            lambda route: route.fulfill(
                content_type="text/html",
                body="""<link rel="stylesheet" href="/setup/workspace.css">
                <style>body{margin:16px;font-family:system-ui}.chart-wrap{height:280px}</style>
                <h2>Planning</h2><div class="chart-wrap"><canvas id="calendar"></canvas></div>
                <script src="/setup/chart.umd.min.js"></script>""",
            ),
        )
        page.goto(app_site + "/calendar-preview")
        page.evaluate(
            """async ({start,end,utc,zone}) => {
                const {useHomeAssistantTimezone} = await import('/setup/display.js');
                const {calendarDays,calendarTime} = await import('/setup/chart_days.js');
                useHomeAssistantTimezone(zone);
                const beginning=Date.parse(start), ending=Date.parse(end);
                window.calendar = new Chart(document.getElementById('calendar'), {
                    type:'line',plugins:[calendarDays],data:{datasets:[{label:'Power',
                        borderColor:'#078b80',pointRadius:0,data:[{x:beginning,y:1},
                        {x:beginning+3600000,y:null},{x:beginning+7200000,y:2},{x:ending,y:4}]}]},
                    options:{responsive:true,maintainAspectRatio:false,animation:false,parsing:false,
                        plugins:{calendarDays:{utc},legend:{display:false}},
                        scales:{x:{type:'linear',min:beginning,max:ending,ticks:{maxTicksLimit:5,maxRotation:0,
                            callback:calendarTime}},y:{min:0,max:5}}}
                });
            }""",
            {"start": start, "end": end, "utc": utc, "zone": zone},
        )
        initial = _calendar_snapshot(page)
        _assert_full_calendar_bands(initial, hours)
        zone_name = zone.replace("/", "-")
        mode = "utc" if utc else "local"
        screenshot = (
            Path("results/ci") / f"calendar-days-{width}-{zone_name}-{mode}-{hours[1]}h.png"
        )
        page.screenshot(path=str(screenshot))
        _assert_calendar_resize_and_clipping(page, initial, hours)
        _assert_calendar_heading_lifecycle(page, initial)


def _stage_folded_hour_plan(page, url, day_start):
    """Hold the original plan across the two distinct UTC occurrences of 02:30."""
    from tests.frontend.browser.helpers import TOKEN

    headers = {"Authorization": "Bearer " + TOKEN}
    plan_id = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    response = page.request.get(
        url + f"/v1/plans/{plan_id}/comparison?view=plan", headers=headers
    ).json()
    plan = response["plan"]
    snapshot = plan["input_snapshot"]
    first_interval = snapshot["problem"]["intervals"][0]
    first_tariff = snapshot["tariff_evidence"][0]
    snapshot["problem"].update(intervals=[], batteries=[])
    snapshot["tariff_evidence"] = []
    plan.update(generated_at=day_start.isoformat(), steps=[], expected_flows=[])
    for index in range(5):
        start = day_start + timedelta(minutes=30 + index * 15)
        end = start + timedelta(minutes=15)
        buy_price = 0.2 if index == 4 else 0.1
        snapshot["problem"]["intervals"].append(
            {**first_interval, "start": start.isoformat(), "buy_price": buy_price}
        )
        snapshot["tariff_evidence"].append(
            {
                **first_tariff,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "market_price": buy_price,
                "buy_price": buy_price,
            }
        )
        plan["expected_flows"].append({"grid_import": 1, "grid_export": 0})
    plan["valid_until"] = snapshot["tariff_evidence"][-1]["end"]
    page.route("**/comparison?view=plan", lambda route: route.fulfill(json=response))
    return plan_id


def _assert_calendar_redraw_preserves_owners(page, canvas):
    """Redraw original plan and price charts without duplicating or changing their data."""
    from playwright.sync_api import expect

    optimizer_days = (
        page.locator("#plan-chart").locator("..").get_by_role("list", name="Chart calendar days")
    )
    price_days = canvas.locator("..").get_by_role("list", name="Chart calendar days")
    expect(optimizer_days).to_be_visible()
    headings = optimizer_days.locator(":scope > *")
    original_headings = headings.all_text_contents()
    assert original_headings
    price_headings = price_days.locator(":scope > *")
    expect(price_headings).to_have_text(original_headings)
    before = page.evaluate(
        "JSON.stringify(Chart.getChart(document.getElementById('price-chart')).data)"
    )
    page.evaluate("""() => {
        for (const id of ['plan-chart', 'price-chart']) {
            const chart = Chart.getChart(document.getElementById(id));
            for (let index = 0; index < 3; index++) chart.update('none');
        }
    }""")
    expect(optimizer_days).to_have_count(1)
    expect(headings).to_have_text(original_headings)
    expect(price_days).to_have_count(1)
    expect(price_headings).to_have_text(original_headings)
    assert (
        page.evaluate("JSON.stringify(Chart.getChart(document.getElementById('price-chart')).data)")
        == before
    )


def _assert_repeated_price_tooltips(page, canvas, day_start):
    """Expect identical visible minutes to keep their separate physical prices."""
    from playwright.sync_api import expect

    page.evaluate("""async () => {
        const pageModule = document.querySelector('script[type="module"][src]').src;
        const {useHomeAssistantTimezone}=await import(new URL('./display.js', pageModule).href);
        useHomeAssistantTimezone('Europe/Amsterdam');
        const chart=Chart.getChart(document.getElementById('price-chart'));
        chart.options.scales.x.min=Date.parse('2026-10-24T22:00:00Z');
        chart.options.scales.x.max=Date.parse('2026-10-25T02:00:00Z');
        chart.update('none');
    }""")
    axis_labels = canvas.evaluate(
        "canvas=>Chart.getChart(canvas).scales.x.ticks.map(tick=>tick.label)"
    )
    assert axis_labels[0].startswith("00:00")
    assert all(re.fullmatch(r"\d{2}:\d{2}", label) for label in axis_labels)
    assert axis_labels.count("02:00") == 2
    tooltip = page.locator("#price-chart-tooltip")
    for hour, expected_price in ((0, "0.10"), (1, "0.20")):
        point = canvas.evaluate(
            """(node, time) => {
                const chart = Chart.getChart(node);
                return {x: chart.scales.x.getPixelForValue(time), y: chart.chartArea.top + 12};
            }""",
            (day_start + timedelta(hours=hour, minutes=37)).timestamp() * 1000,
        )
        canvas.hover(position=point)
        expect(tooltip.locator(".chart-tooltip-title")).to_have_text(
            "From 10/25/2026, 2:30 AM to 10/25/2026, 2:45 AM"
        )
        expect(tooltip.locator(".chart-linked-rates").get_by_role("row").nth(1)).to_contain_text(
            expected_price
        )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_overview_calendar_headers_refresh_without_duplicates(app_page):
    """Retain the shared day header and distinguish the two real quarters labeled 02:30."""
    from playwright.sync_api import expect

    from tests.frontend.browser.helpers import TOKEN

    page, url = app_page
    # Start on a quarter so wall-clock rollover cannot reset the tested DST bounds.
    day_start = datetime(2026, 10, 25, tzinfo=UTC)
    page.clock.install(time=day_start)
    plan_id = _stage_folded_hour_plan(page, url, day_start)
    page.goto(url + "/overview?plan=" + plan_id)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    canvas = page.locator("#price-chart")
    _assert_calendar_redraw_preserves_owners(page, canvas)
    page.locator(".optimizer-scenario").screenshot(
        path=f"results/ci/calendar-overview-{page.viewport_size['width']}.png"
    )
    _assert_repeated_price_tooltips(page, canvas, day_start)
