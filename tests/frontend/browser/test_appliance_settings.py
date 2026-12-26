"""Responsive app-owned setup against real authenticated API/storage, without physical devices."""

import json
import re
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from tests.app.appliance.support import NOW as LEARNING_FIXTURE_NOW
from tests.app.appliance.support import readings
from tests.frontend.browser.appliance_settings_fixture import (
    open_appliance_view,
    publish_cycle_sources,
)
from tests.frontend.browser.ev_settings_fixture import (
    add_ev_appliance,
    complete_ev_source_refresh,
    discover_charging_sources,
    open_vehicle_section,
    save_ev_settings_with_typed_sources,
)
from tests.frontend.browser.helpers import (
    TOKEN,
    assert_floating_save_bar,
    discover,
    discover_boiler_sources,
    sign_in,
)
from tests.frontend.browser.sensor_picker import pick_sensor


def assert_appliance_toolbar(page, state):
    """Keep status above actions and align the actions with the picker on wide screens."""
    toolbar = page.locator(".settings-toolbar")
    picker = toolbar.get_by_role("combobox", name="Appliance", exact=True).bounding_box()
    status = toolbar.get_by_role("status").bounding_box()
    actions = toolbar.locator(
        ".settings-actions > button:visible, .save-bar > button:visible, .settings-more > summary:visible"
    ).all()
    assert picker and status and actions
    width = page.viewport_size["width"]
    previous_action = None
    for action in actions:
        bounds = action.bounding_box()
        assert bounds
        assert status["y"] + status["height"] <= bounds["y"]
        if width > 950:
            assert bounds["y"] + bounds["height"] == pytest.approx(
                picker["y"] + picker["height"], abs=1
            )
        else:
            assert picker["y"] + picker["height"] <= status["y"]
            assert bounds["x"] >= picker["x"] and bounds["x"] + bounds["width"] <= width
            if previous_action and bounds["y"] < previous_action["y"] + previous_action["height"]:
                assert bounds["y"] == pytest.approx(previous_action["y"], abs=1)
                assert bounds["height"] == pytest.approx(previous_action["height"], abs=1)
            previous_action = bounds
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    toolbar.screenshot(path=str(directory / f"appliance-toolbar-{state}-{width}.png"))


def wait_cycle_charts(page):
    """Wait for actual final plotted values before inspecting or capturing the cycle charts."""
    page.wait_for_function("""() => ["cycle-chart", "cycle-energy-chart"].every(id => {
        const chart = Chart.getChart(id);
        return chart && chart.getDatasetMeta(0).data.every((element, index) =>
            Math.abs(element.y - chart.scales.y.getPixelForValue(chart.data.datasets[0].data[index])) < 0.1);
    })""")


def _publish_refinement_washer_sources(page, url):
    """Bind the synthetic cycle to the washer meter and its independent power sensor."""
    body = discover(page, url)
    entity, power = "sensor.refinement_washer_energy", "sensor.refinement_washer_power"
    body["entities"].extend(
        [
            {
                "entity_id": entity,
                "name": "Example washer",
                "unit": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
                "device_id": "",
            },
            {
                "entity_id": power,
                "name": "Example washer power",
                "unit": "W",
                "device_class": "power",
                "state_class": "measurement",
                "device_id": "",
            },
        ]
    )
    body["suggestions"]["consumers"] = [
        {"entity_id": entity, "upstream": None, "power_entity": power}
    ]
    headers = publish_cycle_sources(page, url, body, (entity,))
    return headers, {"entity_id": entity, "power_entity": power, "synthetic": True}


def _measured_refinement_history(first):
    """Build the original five-minute cumulative energy and power samples."""
    total, rows = 0, []
    for index, watts in enumerate([0] * 12 + [1800, 1200, 600, 0, 1200, 1200, 1000] + [0] * 12):
        total += watts / 12000
        rows.append(
            {
                "at": (first + timedelta(minutes=5 * index)).isoformat(),
                "power_w": watts,
                "kwh": total,
            }
        )
    return rows


def _assert_hourly_cycle_before_refinement(page, url, headers, pair, first):
    """Upload the hourly estimate and retain its independent plotted values."""
    coarse, total = [], 0
    for index, watts in enumerate([0, 0, 7000 / 12, 0]):
        total += watts / 1000
        coarse.append(
            {
                "at": (first - timedelta(hours=1) + timedelta(hours=index)).isoformat(),
                "power_w": watts,
                "kwh": total,
            }
        )
    assert page.request.post(
        url + "/v1/appliances/history",
        headers=headers,
        data={**pair, "rows": coarse, "resolution": "hour"},
    ).ok
    open_appliance_view(page, url, "/appliance-cycles")
    expect(page.locator("#profile-evidence")).to_contain_text("Historical estimate")
    expect(page.locator("#profile-evidence")).to_contain_text("Cycle time: 60 minutes")
    expect(page.locator("#profile-history")).to_contain_text(
        "Each energy bar estimates one twelfth of its hour"
    )
    wait_cycle_charts(page)
    assert page.evaluate("Chart.getChart('cycle-chart').data.datasets[0].data") == pytest.approx(
        [7000 / 12] * 12
    )
    assert page.evaluate(
        "Chart.getChart('cycle-energy-chart').data.datasets[0].data"
    ) == pytest.approx([7 / 144] * 12)
    assert page.evaluate("Chart.getChart('cycle-chart').data.labels.at(-1)") == "55–60 min"
    page.screenshot(
        path=f"results/ci/cycle-hourly-estimate-{page.viewport_size['width']}.png", full_page=True
    )


def _publish_fine_cycle_and_active_history(page, url, headers, pair, rows, now):
    """Publish the refined completed cycle, current cycle and processing evidence."""
    result = page.request.post(
        url + "/v1/appliances/history", headers=headers, data={**pair, "rows": rows}
    )
    assert result.ok, f"Appliance fixture upload failed with HTTP {result.status}"
    [device] = result.json()["appliances"]["devices"]
    assert device["profile"]["samples"] == 1
    assert device["profile"]["phase_seconds"] == 300
    assert len(device["profile"]["power_w"]) == 7
    active = []
    total = 0
    for index, watts in enumerate([0] * 12 + [1000] * 3):
        total += watts / 12000
        active.append(
            {
                "at": (now - timedelta(minutes=75) + timedelta(minutes=5 * index)).isoformat(),
                "power_w": watts,
                "kwh": total,
            }
        )
    accepted = page.request.post(
        url + "/v1/appliances/history", headers=headers, data={**pair, "rows": active}
    )
    assert accepted.ok, f"Appliance activity fixture upload failed with HTTP {accepted.status}"
    [device] = accepted.json()["appliances"]["devices"]
    assert device["observed_run"]["status"] == "observed"
    assert page.request.post(
        url + "/v1/appliances/history_scan",
        headers=headers,
        data={
            "entity_id": pair["entity_id"],
            "power_entity": pair["power_entity"],
            "resolution": "5minute",
            "phase": "processing",
            "start": (now - timedelta(days=40)).isoformat(),
            "end": (now - timedelta(hours=1)).isoformat(),
        },
    ).ok


@pytest.mark.parametrize(
    "app_page", [{"width": 1280, "height": 1000}, {"width": 390, "height": 844}], indirect=True
)
def test_first_cycle_exact_timing_and_measured_activity_are_visible(app_page, monkeypatch):
    """One synthetic 35-minute .58-kWh cycle is usable and ongoing measurements stay distinct from execution."""
    page, url = app_page
    headers, pair = _publish_refinement_washer_sources(page, url)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    now = now.replace(minute=now.minute // 5 * 5)
    first = (now - timedelta(days=1)).replace(minute=0)
    rows = _measured_refinement_history(first)
    _assert_hourly_cycle_before_refinement(page, url, headers, pair, first)
    from open_energy_planner.appliances.cycles import api as cycles_api

    # Keep admission inside the sampled live-evidence window independently of UI/request latency.
    monkeypatch.setattr(
        cycles_api, "datetime", SimpleNamespace(now=lambda _zone: now + timedelta(seconds=1))
    )
    _publish_fine_cycle_and_active_history(page, url, headers, pair, rows, now)
    open_appliance_view(page, url, "/appliance-cycles")
    expect(page.locator("#profile-evidence")).to_contain_text("Cycle time: 35 minutes")
    expect(page.locator("#profile-evidence")).to_contain_text("Energy: 0.58 kWh")
    history = page.locator("#profile-history")
    expect(history).to_contain_text("Provisional profile: One complete cycle")
    expect(history).to_contain_text("Cycle in progress")
    expect(history).to_contain_text("Fine history: Processing")
    expect(page.locator("#cycle-charts")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    wait_cycle_charts(page)
    assert page.evaluate("Chart.getChart('cycle-chart').data.labels.at(-1)") == "30–35 min"
    assert page.evaluate(
        "Chart.getChart('cycle-energy-chart').data.datasets[0].data"
    ) == pytest.approx([0.15, 0.1, 0.05, 0, 0.1, 0.1, 1 / 12])
    page.screenshot(
        path=f"results/ci/cycle-refinement-{page.viewport_size['width']}.png", full_page=True
    )


@pytest.mark.parametrize("action", ["click", "enter"])
def test_appliance_connect_waits_for_module_initialization(app_page, action):
    """Delayed initialization blocks native submission, then accepts clicks and Enter without navigation."""
    page, url = app_page
    held_modules, document_requests = [], []
    page.on(
        "request",
        lambda request: (
            document_requests.append(request.url) if request.resource_type == "document" else None
        ),
    )
    page.route("**/appliances.js", lambda route: held_modules.append(route))
    with page.expect_request("**/appliances.js"):
        page.goto(url + "/appliances", wait_until="commit")
    connect = page.get_by_role("button", name="Connect", exact=True)
    token_field = page.get_by_label("Installation API token", exact=True)
    try:
        expect(connect).to_be_disabled()
        token_field.fill(TOKEN)
        token_field.press("Enter")
        assert page.url == url + "/appliances"
        assert document_requests == [url + "/appliances"]
    finally:
        for route in held_modules:
            route.continue_()
        page.unroute("**/appliances.js")
    expect(connect).to_be_enabled()
    token_field.fill(TOKEN)
    if action == "click":
        connect.click()
    else:
        token_field.press("Enter")
    expect(page.locator("#status")).to_contain_text("Connected")
    assert page.url == url + "/appliances"
    assert document_requests == [url + "/appliances"]
    assert all(TOKEN not in request_url for request_url in document_requests)


def _start_washer_history_learning(page, url):
    """Select the source, start its original backfill and retain the accepted request."""
    body = discover(page, url)
    entity, power = "sensor.washer_energy", "sensor.washer_power"
    for identity, unit, kind, state_class in (
        (entity, "kWh", "energy", "total_increasing"),
        (power, "W", "power", "measurement"),
    ):
        body["entities"].append(
            {
                "entity_id": identity,
                "name": "Washer",
                "unit": unit,
                "device_class": kind,
                "state_class": state_class,
                "device_id": "",
            }
        )
    body["suggestions"]["consumers"] = [
        {"entity_id": entity, "upstream": None, "power_entity": power}
    ]
    headers = publish_cycle_sources(page, url, body, (entity,))
    start = (datetime.now(UTC) - timedelta(days=500)).replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(days=14)
    pair = {"entity_id": entity, "power_entity": power}
    response = page.request.post(
        url + "/v1/appliances/history_scan",
        headers=headers,
        data={**pair, "phase": "processing", "start": start.isoformat(), "end": end.isoformat()},
    )
    assert response.ok, response.text()
    pending = response.json()["appliances"]["devices"][0]["history_request"]
    return body, headers, pair, start, pending


def _assert_hourly_learning_midpoint(page, url, headers, pair, start, pending):
    """Publish the first window and verify the corresponding provisional progress."""
    page.clock.install()
    open_appliance_view(page, url, "/appliance-cycles")
    history = page.locator("#profile-history")
    expect(history).to_contain_text("Processing hourly history")
    page.get_by_text("Learning and usable history", exact=True).click()
    expect(history).to_contain_text("0.0%")
    expect(page.locator("#cycle-charts")).to_be_hidden()
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_have_count(0)
    assert page.request.post(
        url + "/v1/appliances/hourly_history",
        headers=headers,
        data={
            **pair,
            **pending,
            "synthetic": True,
            "rows": [
                {
                    "at": (start + timedelta(hours=index)).isoformat(),
                    "power_w": power_w,
                    "kwh": energy_kwh,
                }
                for index, (power_w, energy_kwh) in enumerate(
                    [(0, 0), (0, 0), (500, 0.5), (0, 0.5), (0, 0.5), (1000, 1.5), (0, 1.5)]
                )
            ],
        },
    ).ok
    page.clock.fast_forward(300000)
    expect(history).to_contain_text("50.0%")
    expect(history).to_contain_text("Hourly evidence: Simulated data")
    expect(history).to_contain_text("Hourly estimated cycles2")
    expect(page.get_by_role("progressbar", name="Hourly history progress")).to_have_attribute(
        "value", "604800000"
    )
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.screenshot(
        path=str(directory / f"historical-learning-progress-{width}.png"), full_page=True
    )
    pending = page.request.get(url + "/v1/appliances", headers=headers).json()["devices"][0][
        "history_request"
    ]
    return pending


def _assert_learning_refresh_preserves_draft(page, url, headers, pair, pending):
    """Complete the evidence while suspended and preserve the failed stale edit."""
    open_appliance_view(page, url, "/appliance-settings")
    evidence = page.locator("#appliance-evidence")
    expect(evidence).to_contain_text("Profile: Historical estimate: Simulated data")
    expect(page.get_by_role("heading", name="Planning readiness", exact=True)).to_be_visible()
    expect(page.get_by_role("progressbar", name="Hourly history progress")).to_have_count(0)
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    duration = page.get_by_label("Duration (minutes)", exact=True)
    energy = page.get_by_label("Energy consumption (kWh)", exact=True)
    duration.fill("90")
    energy.fill("0.6")
    duration.focus()
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    assert page.request.post(
        url + "/v1/appliances/hourly_history",
        headers=headers,
        data={
            **pair,
            **pending,
            "synthetic": True,
            "rows": [
                {
                    "at": (
                        datetime.fromisoformat(pending["start"]) + timedelta(hours=index)
                    ).isoformat(),
                    "power_w": watts,
                    "kwh": total,
                }
                for index, (watts, total) in enumerate([(0, 0), (0, 0), (750, 0.75), (0, 0.75)])
            ],
        },
    ).ok
    page.clock.fast_forward(10000)
    expect(evidence).to_contain_text("Profile: Historical estimate: Simulated data")
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    page.clock.fast_forward(10000)
    expect(evidence).to_contain_text("Profile: Historical estimate: Simulated data")
    expect(duration).to_have_value("90")
    expect(energy).to_have_value("0.6")
    expect(duration).to_be_focused()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/appliances/manual_profile")
        )
    ) as saving:
        page.get_by_role("button", name="Save appliance settings", exact=True).click()
    assert saving.value.status == 400
    assert saving.value.text() == "Appliance settings changed. Reload before saving"
    expect(page.locator("#save-state")).to_contain_text("Settings were rejected")
    expect(duration).to_have_value("90")
    expect(energy).to_have_value("0.6")
    return evidence


def _assert_suspended_settings_defers_evidence_outage(page, evidence):
    """Keep suspended polling quiet until the editor is visible again."""
    page.route(
        "**/v1/appliances", lambda route: route.fulfill(status=503, body="Fixture evidence outage")
    )
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    page.clock.fast_forward(10000)
    expect(evidence).not_to_contain_text("Learning evidence refresh unavailable")
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    page.clock.fast_forward(10000)
    expect(evidence).to_contain_text("Learning evidence refresh unavailable")
    expect(evidence).to_contain_text("Historical estimate")
    page.unroute("**/v1/appliances")


def _assert_retained_learning_after_completion(page, url, body, headers, start):
    """Retain the completed chart, focus and time-zone evidence across later refreshes."""
    directory = Path("results/ci")
    width = page.viewport_size["width"]
    open_appliance_view(page, url, "/appliance-cycles")
    history = page.locator("#profile-history")
    expect(page.locator("#profile-evidence")).to_contain_text("Profile: Historical estimate")
    expect(history).to_contain_text("Historical scan complete")
    expect(history).to_contain_text("Provisional planning profile")
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_have_count(0)
    page.evaluate(
        "document.querySelectorAll('canvas').forEach(canvas => { const chart = Chart.getChart(canvas); chart?.stop(); chart?.update('none'); })"
    )
    page.screenshot(
        path=str(directory / f"historical-learning-provisional-{width}.png"), full_page=True
    )
    chart_id = page.locator("#cycle-chart").evaluate("canvas => Chart.getChart(canvas).id")
    page.locator("#profile-device").focus()
    body["timezone"] = "Europe/London"
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    with page.expect_response(url + "/setup/session") as metadata:
        page.clock.fast_forward(300000)
    assert metadata.value.json()["timezone"] == "Europe/London"
    page.clock.fast_forward(10000)
    expected_start = page.evaluate(
        "value => new Date(value).toLocaleString(undefined, {timeZone: 'Europe/London', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit'})",
        start.isoformat(),
    )
    expect(history).to_contain_text(expected_start)
    expect(page.locator("#profile-device")).to_be_focused()
    assert page.locator("#cycle-chart").evaluate("canvas => Chart.getChart(canvas).id") == chart_id
    page.route(
        "**/v1/appliances", lambda route: route.fulfill(status=503, body="Fixture evidence outage")
    )
    page.clock.fast_forward(300000)
    expect(page.locator("#status")).to_contain_text("Learning evidence refresh unavailable")
    expect(history).to_contain_text("Historical scan complete")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 768, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_historical_learning_progress_preserves_drafts_and_concurrent_write_guard(app_page):
    """Real source-bound progress refreshes on desktop/mobile without changing drafts or hiding a stale save."""
    page, url = app_page
    body, headers, pair, start, pending = _start_washer_history_learning(page, url)
    pending = _assert_hourly_learning_midpoint(page, url, headers, pair, start, pending)
    evidence = _assert_learning_refresh_preserves_draft(page, url, headers, pair, pending)
    _assert_suspended_settings_defers_evidence_outage(page, evidence)
    _assert_retained_learning_after_completion(page, url, body, headers, start)


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_ev_selected_device_summary_add_edit_cancel_and_remove_preserve_saved_ids(app_page):
    """Typed EV drafts keep original IDs until Save, display kW precisely and restore the selected item on Cancel."""
    page, url = app_page
    body = discover(page, url)
    page.goto(url + "/appliance-settings/ev")
    if "/api/hassio_ingress/" not in url:
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#ev-empty")).to_be_visible()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    for index in range(2):
        with complete_ev_source_refresh(app_page, body):
            add_ev_appliance(page, "vehicle")
        card = page.locator("#vehicles > section").nth(index)
        pick_sensor(
            page,
            "Vehicle state of charge",
            f"sensor.soc{index}",
            container=card,
            search=f"sensor.soc{index}",
        )
        card.locator('[data-field="capacity_kwh"]').fill("60")
        card.locator('[data-field="maximum_w"]').fill("11.001")
        page.get_by_role("button", name="Save settings", exact=True).click()
        expect(page.locator("#dirty")).to_have_text("All changes saved.")
    before = page.request.get(url + "/v1/ev", headers=headers).json()
    first, second = before["vehicles"]
    assert [row["maximum_w"] for row in before["vehicles"]] == [11001, 11001]
    _assert_ev_navigation_keeps_draft(app_page, first["id"], before["vehicles"])
    _assert_ev_removal_confirmation_owns_selection(app_page, second["id"], before["vehicles"])
    for save_removal in (False, True):
        page.locator("#ev-more summary").click()
        page.get_by_role("button", name="Remove appliance", exact=True).click()
        page.get_by_role("alertdialog").get_by_role(
            "button", name="Remove vehicle", exact=True
        ).click()
        expect(page.locator("#dirty")).to_contain_text("Unsaved changes")
        assert len(page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"]) == 2
        page.get_by_role(
            "button", name="Save settings" if save_removal else "Cancel", exact=True
        ).click()
        expect(page.locator("#dirty")).to_have_text("All changes saved.")
    after = page.request.get(url + "/v1/ev", headers=headers).json()
    assert [row["id"] for row in after["vehicles"]] == [first["id"]]
    assert after["vehicles"][0] == first
    page.get_by_role("button", name="Add vehicle or charge point", exact=True).click()
    page.screenshot(path=f"results/ci/ev-add-{page.viewport_size['width']}.png")
    page.get_by_role("dialog", name="Add vehicle or charge point", exact=True).get_by_role(
        "button", name="Cancel", exact=True
    ).click()
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == after["vehicles"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def _assert_ev_navigation_keeps_draft(app_page, first_id, saved_vehicles):
    """Keep selected settings and precision through dirty navigation and Cancel."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    page.get_by_role("combobox", name="Appliance", exact=True).select_option(first_id)
    expect(page.locator("#ev-summary")).to_contain_text("11.001 kW")
    expect(page.locator("#ev-editor")).to_be_hidden()
    expect(page.locator("#ev-summary")).to_be_visible()
    assert_appliance_toolbar(page, "ev-saved")
    page.screenshot(path=f"results/ci/ev-saved-{page.viewport_size['width']}.png", full_page=True)
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "basics")
    page.locator('#vehicles > section [data-field="maximum_w"]').first.fill("7.4")
    expect(page.locator("#ev-device-select")).to_be_disabled()
    page.get_by_role("navigation", name="Appliance settings", exact=True).get_by_role(
        "link", name="Thermal", exact=True
    ).click()
    page.get_by_role("alertdialog", name="Leave without saving?", exact=True).get_by_role(
        "button", name="Cancel", exact=True
    ).click()
    expect(page).to_have_url(url + "/appliance-settings/ev")
    expect(page.locator("#dirty")).to_contain_text("Unsaved changes")
    assert_appliance_toolbar(page, "ev-editing")
    page.screenshot(path=f"results/ci/ev-editing-{page.viewport_size['width']}.png", full_page=True)
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#ev-summary")).to_contain_text("11.001 kW")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles


def _assert_ev_removal_confirmation_owns_selection(app_page, second_id, saved_vehicles):
    """Keep focus, avoid writes on dismissal and disregard confirmation after reloading."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    page.locator("#ev-device-select").select_option(second_id)
    for dismissal in ("Cancel", "Escape"):
        page.locator("#ev-more summary").click()
        page.get_by_role("button", name="Remove appliance", exact=True).click()
        confirmation = page.get_by_role("alertdialog", name="Remove vehicle?", exact=True)
        expect(confirmation).to_contain_text(
            "Home Assistant sources and historical evidence are retained"
        )
        expect(confirmation.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        Path("results/ci").mkdir(parents=True, exist_ok=True)
        page.screenshot(path=f"results/ci/confirmation-ev-{page.viewport_size['width']}.png")
        if dismissal == "Cancel":
            confirmation.get_by_role("button", name="Cancel", exact=True).click()
        else:
            page.keyboard.press("Escape")
        expect(confirmation).to_have_count(0)
        expect(page.locator("#ev-more summary")).to_be_focused()
        expect(page.locator("#dirty")).to_have_text("All changes saved.")
        assert (
            page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles
        )
    page.locator("#ev-more summary").click()
    page.get_by_role("button", name="Remove appliance", exact=True).click()
    with page.expect_response(url + "/v1/ev"):
        page.evaluate("document.getElementById('reload-ev').click()")
    expect(page.locator("#ev-device-select")).to_be_enabled()
    page.get_by_role("alertdialog").get_by_role("button", name="Remove vehicle", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"] == saved_vehicles


def _configure_two_vehicles_and_bound_point(page, url):
    """Save a point that initially depends on one of two configured vehicles."""
    discover_charging_sources(page, url)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    initial = page.request.get(url + "/v1/ev", headers=headers).json()
    vehicles = [
        {
            "id": f"00000000-0000-4000-8000-00000000020{index}",
            "soc_entity": f"sensor.soc{index}",
            "soc_timestamp_attribute": None,
            "capacity_kwh": 60,
            "maximum_w": 11000,
            "target_soc": 80,
            "departure_time": "07:00",
        }
        for index in range(2)
    ]
    point = {
        "id": "00000000-0000-4000-8000-000000000301",
        "energy_entity": "sensor.charger_energy",
        "power_entity": "sensor.charger_power",
        "connected_entity": "binary_sensor.charger_connected",
        "minimum_w": 1400,
        "maximum_w": 22000,
        "control": "variable",
        "vehicle_ids": [vehicles[0]["id"]],
    }
    configured = page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={
            "configuration": {"vehicles": vehicles, "points": [point]},
            "expected_version": initial["configuration_version"],
        },
    )
    assert configured.ok, configured.text()
    before = page.request.get(url + "/v1/ev", headers=headers).json()
    return headers, before, vehicles, point


def _remove_selected_ev_appliance(page):
    """Use the dependency-aware More action and its confirmation when available."""
    page.locator("#ev-more summary").click()
    page.get_by_role("button", name="Remove appliance", exact=True).click()
    confirmation = page.get_by_role("alertdialog")
    if confirmation.count():
        confirmation.get_by_role(
            "button", name=re.compile("^Remove (vehicle|charge point)$")
        ).click()


def _assert_only_allowed_vehicle_cannot_be_removed(page, url, headers, before, vehicles, point):
    """Check that the blocked UI removal creates no draft or saved revision."""
    _remove_selected_ev_appliance(page)
    expect(page.locator("#dirty")).to_contain_text("only allowed vehicle")
    expect(page.get_by_role("combobox", name="Appliance", exact=True)).to_be_enabled()
    expect(page.locator("#ev-editor")).to_be_hidden()
    page.screenshot(
        path=f"results/ci/ev-removal-blocked-{page.viewport_size['width']}.png",
        full_page=True,
    )
    unchanged = page.request.get(url + "/v1/ev", headers=headers).json()
    assert unchanged["configuration_version"] == before["configuration_version"]
    for actual, expected in zip(unchanged["vehicles"], vehicles, strict=True):
        for key, value in expected.items():
            assert actual[key] == value
    for key, value in point.items():
        assert unchanged["points"][0][key] == value


def _assert_ev_removal_follows_saved_dependencies(page, url, headers, selector, vehicles, point):
    """Retain the point on first removal and allow the remaining devices to be removed in order."""
    selector.select_option(point["id"])
    page.get_by_role("button", name="Edit settings", exact=True).click()
    page.locator('#points input[type="checkbox"]').nth(1).check()
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    selector.select_option(vehicles[0]["id"])
    _remove_selected_ev_appliance(page)
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    after = page.request.get(url + "/v1/ev", headers=headers).json()
    assert [vehicle["id"] for vehicle in after["vehicles"]] == [vehicles[1]["id"]]
    for key, value in {**point, "vehicle_ids": [vehicles[1]["id"]]}.items():
        assert after["points"][0][key] == value
    _remove_selected_ev_appliance(page)
    expect(page.locator("#dirty")).to_contain_text("only allowed vehicle")
    selector.select_option(point["id"])
    _remove_selected_ev_appliance(page)
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    selector.select_option(vehicles[1]["id"])
    _remove_selected_ev_appliance(page)
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    final = page.request.get(url + "/v1/ev", headers=headers).json()
    assert final["vehicles"] == [] and final["points"] == []


def test_ev_removal_preserves_charge_point_vehicle_dependencies(app_page):
    """Block sole-vehicle removal without a draft, then retain point settings when another allowed car remains."""
    page, url = app_page
    headers, before, vehicles, point = _configure_two_vehicles_and_bound_point(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    selector = page.get_by_role("combobox", name="Appliance", exact=True)
    expect(selector).to_have_value(vehicles[0]["id"])
    _assert_only_allowed_vehicle_cannot_be_removed(page, url, headers, before, vehicles, point)
    _assert_ev_removal_follows_saved_dependencies(page, url, headers, selector, vehicles, point)


def test_ev_configuration_reuses_typed_ha_sources_and_preserves_native_intent(app_page):
    """Keep precise defaults, explicit request overrides and stale-read protection on desktop/mobile."""
    saved = save_ev_settings_with_typed_sources(app_page)
    _publish_concurrent_ev_default(app_page, saved)
    _assert_concurrent_ev_save_preserves_the_draft(app_page, saved)
    _save_exact_ev_default(app_page)
    _assert_explicit_ev_request_keeps_saved_settings(app_page, saved)


def test_ev_charge_point_island_start_explains_effect(app_page):
    """Show the shared island start explanation on an editable charge point."""
    page, url = app_page
    saved = save_ev_settings_with_typed_sources(app_page)

    def with_island_mode(route):
        """Expose the configured island sensor to the EV editor."""
        response = route.fetch()
        document = response.json()
        document["island_mode_configured"] = True
        route.fulfill(response=response, json=document)

    page.route("**/v1/ev", with_island_mode)
    page.goto(url + "/appliance-settings/ev")
    sign_in(page)
    page.get_by_role("combobox", name="Appliance", exact=True).select_option(
        saved["points"][0]["id"]
    )
    page.get_by_role("button", name="Edit settings", exact=True).click()
    point = page.locator("#points > section")
    island = point.get_by_role("checkbox", name="Allow starts in island mode", exact=True)
    expect(island).to_be_visible()
    help = point.get_by_text("Allow this device to be scheduled during island mode.", exact=True)
    expect(help).to_be_visible()
    expect(island).to_have_attribute("aria-describedby", help.get_attribute("id"))
    island.evaluate("(element) => element.scrollIntoView({block: 'center', behavior: 'instant'})")
    page.screenshot(path=f"results/ci/ev-island-device-{page.viewport_size['width']}.png")


def test_ev_charge_point_requires_existing_vehicle(app_page):
    """Disable the charge point choice until a vehicle exists and ignore a forced point selection."""
    page, url = app_page
    discover_charging_sources(page, url)
    page.goto(url + "/appliance-settings/ev")
    sign_in(page)
    expect(page.locator("#dirty")).to_have_text("All changes saved.")

    def open_add_dialog():
        """Open the shared add dialog through its visible action."""
        page.get_by_role("button", name="Add vehicle or charge point", exact=True).click()
        dialog = page.get_by_role("dialog", name="Add vehicle or charge point", exact=True)
        expect(dialog).to_be_visible()
        return dialog

    dialog = open_add_dialog()
    point_choice = dialog.get_by_role("radio", name=re.compile("^Charge point"))
    note = dialog.locator("#ev-add-note")
    expect(point_choice).to_be_disabled()
    expect(note).to_be_visible()
    expect(note).to_contain_text("Add a vehicle first.")
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=f"results/ci/ev-charge-point-guard-{page.viewport_size['width']}.png")
    point_choice.evaluate("element => { element.disabled = false; element.checked = true; }")
    dialog.get_by_role("button", name="Continue", exact=True).click()
    expect(dialog).to_be_visible()
    expect(page.get_by_role("dialog", name="Add charge point", exact=True)).to_have_count(0)
    expect(note).to_be_visible()
    dialog.get_by_role("button", name="Cancel", exact=True).click()

    with complete_ev_source_refresh(app_page):
        add_ev_appliance(page, "vehicle")
    card = page.locator("#vehicles > section").first
    pick_sensor(
        page,
        "Vehicle state of charge",
        "sensor.soc0",
        container=card,
        search="sensor.soc0",
    )
    card.locator('[data-field="capacity_kwh"]').fill("60")
    card.locator('[data-field="maximum_w"]').fill("11")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")

    dialog = open_add_dialog()
    point_choice = dialog.get_by_role("radio", name=re.compile("^Charge point"))
    note = dialog.locator("#ev-add-note")
    expect(point_choice).to_be_enabled()
    expect(note).to_be_hidden()
    dialog.get_by_role("button", name="Cancel", exact=True).click()

    _remove_selected_ev_appliance(page)
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    dialog = open_add_dialog()
    expect(dialog.get_by_role("radio", name=re.compile("^Charge point"))).to_be_disabled()
    expect(dialog.locator("#ev-add-note")).to_be_visible()
    dialog.get_by_role("button", name="Cancel", exact=True).click()


def _publish_concurrent_ev_default(app_page, saved):
    """Apply a newer version while keeping the open editor on its original evidence."""
    page, url = app_page
    headers = {"Authorization": f"Bearer {TOKEN}"}
    concurrent = {
        "vehicles": [
            {
                key: vehicle[key]
                for key in (
                    "id",
                    "soc_entity",
                    "soc_timestamp_attribute",
                    "capacity_kwh",
                    "maximum_w",
                    "target_soc",
                    "departure_time",
                )
            }
            for vehicle in saved["vehicles"]
        ],
        "points": [
            {
                key: point[key]
                for key in (
                    "id",
                    "energy_entity",
                    "power_entity",
                    "connected_entity",
                    "minimum_w",
                    "maximum_w",
                    "control",
                    "vehicle_ids",
                )
            }
            for point in saved["points"]
        ],
    }
    concurrent["vehicles"][0]["target_soc"] = 85.25
    assert page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={"expected_version": saved["configuration_version"], "configuration": concurrent},
    ).ok


def _assert_concurrent_ev_save_preserves_the_draft(app_page, saved):
    """Reject stale settings while retaining the client's unsaved draft."""
    page, url = app_page
    headers = {"Authorization": f"Bearer {TOKEN}"}
    page.locator("#ev-device-select").select_option(saved["vehicles"][0]["id"])
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "preferences")
    page.locator('#vehicles > section [data-field="target_soc"]').first.fill("90")
    page.get_by_role("button", name="Check saved settings", exact=True).click()
    expect(page.locator("#dirty")).to_contain_text("Save or discard your changes")
    expect(page.locator('#vehicles > section [data-field="target_soc"]').first).to_have_value(
        "90.0"
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#status")).to_contain_text(
        "Settings were rejected. Your edits are retained. Refresh before saving and review the selected sources and physical settings."
    )
    assert (
        page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]["target_soc"]
        == 85.25
    )
    expect(page.locator("#dirty")).to_contain_text("Unsaved changes")
    page.get_by_role(
        "button",
        name="Cancel" if page.locator(".settings-toolbar").count() else "Discard changes",
        exact=True,
    ).click()
    expect(page.locator('#vehicles > section [data-field="target_soc"]').first).to_have_value(
        "85.3"
    )
    expect(page.locator("#dirty")).to_have_text("All changes saved.")


def _save_exact_ev_default(app_page):
    """Save the full SoC precision while idle values use the existing display precision."""
    page, url = app_page
    headers = {"Authorization": f"Bearer {TOKEN}"}
    page.get_by_role("button", name="Edit settings", exact=True).click()
    open_vehicle_section(page, "preferences")
    target = page.locator('#vehicles > section [data-field="target_soc"]').first
    target.focus()
    expect(target).to_have_value("85.25")
    target.fill("86.125")
    target.press("Tab")
    expect(target).to_have_value("86.1")
    assert target.evaluate("input => input.validity.valid")
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert (
        page.request.get(url + "/v1/ev", headers=headers).json()["vehicles"][0]["target_soc"]
        == 86.125
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(
        path=f"results/ci/ev-settings-{page.viewport_size['width']}.png", full_page=True
    )


def _assert_explicit_ev_request_keeps_saved_settings(app_page, saved):
    """An explicit charging request and its stale evidence read cannot rewrite defaults or meter ownership."""
    page, url = app_page
    headers = {"Authorization": f"Bearer {TOKEN}"}
    page.goto(url + "/ev")
    sign_in(page)
    expect(page.locator("#vehicle-controls > article")).to_have_count(2)
    expect(page.get_by_role("button", name="Add vehicle", exact=True)).to_have_count(0)
    vehicle = page.locator("#vehicle-controls > article").first
    vehicle.get_by_role("button", name="Plan charging request", exact=True).click()
    target = vehicle.get_by_label("Target state of charge (%)", exact=True)
    target.focus()
    expect(target).to_have_value("86.125")
    target.fill("87.125")
    departure = vehicle.get_by_label("Ready by", exact=True)
    departure.fill("2027-03-28T02:30")
    vehicle.get_by_role("button", name="Plan charging request", exact=True).click()
    expect(vehicle.get_by_role("status")).to_contain_text("does not exist")
    local_departure = (datetime.now(ZoneInfo("Europe/Amsterdam")) + timedelta(days=1)).replace(
        hour=9, minute=30, second=0, microsecond=0
    )
    departure.fill(local_departure.strftime("%Y-%m-%dT%H:%M"))
    stale = page.request.get(url + "/v1/ev", headers=headers).json()
    delayed = []

    def hold_ev_evidence(route):
        """Release an old read after the complete request write to prove it cannot undo the write."""
        if not delayed:
            delayed.append(route)
        else:
            route.fallback()

    page.route("**/v1/ev", hold_ev_evidence)
    page.get_by_role("button", name="Refresh charging evidence", exact=True).click()
    vehicle.get_by_role("button", name="Plan charging request", exact=True).click()
    expect(vehicle).to_contain_text("Planned charging request")
    delayed[0].fulfill(json=stale)
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    expect(vehicle).to_contain_text("Planned charging request")
    page.unroute("**/v1/ev")
    updated = page.request.get(url + "/v1/ev", headers=headers).json()
    assert updated["vehicles"][0]["target_soc"] == 86.125
    assert updated["vehicles"][0]["charging_request"]["target_soc"] == 87.125
    assert (
        updated["vehicles"][0]["charging_request"]["departure"]
        == local_departure.astimezone(UTC).isoformat()
    )
    assert updated["points"] == saved["points"]
    for field in ("id", "soc_entity", "capacity_kwh", "maximum_w"):
        assert updated["vehicles"][0][field] == saved["vehicles"][0][field]


def _configure_ready_dishwasher_projection(page):
    """Keep one usable dishwasher profile and an unrelated wallbox in the reported state."""
    state = {
        "revision": "fixture",
        "issue": None,
        "devices": [
            {
                "entity_id": "sensor.dishwasher_energy",
                "name": "Dishwasher",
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
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "thermal_meters": [],
                "charging_meters": ["sensor.wallbox_energy"],
                "selected": [
                    {"entity_id": "sensor.dishwasher_energy"},
                    {"entity_id": "sensor.wallbox_energy"},
                ],
                "options": [
                    {"entity_id": "sensor.dishwasher_energy", "name": "Dishwasher"},
                    {"entity_id": "sensor.wallbox_energy", "name": "Wallbox"},
                ],
            }
        ),
    )
    page.route(
        "**/v1/ev",
        lambda route: route.fulfill(status=503, body="EV status unavailable"),
    )
    state["devices"].append(
        {
            "entity_id": "sensor.wallbox_energy",
            "name": "Wallbox",
            "shiftable": False,
            "profile": {"power_w": [7000], "samples": 1, "evidence": "synthetic"},
            "task": None,
        }
    )
    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    return state


def _hold_committed_dishwasher_task(page, state):
    """Capture write failures and hold the exact original acknowledgement until released."""
    task_requests, failed_writes = [], []
    page.on(
        "requestfailed",
        lambda request: (
            failed_writes.append(request.failure)
            if request.method == "POST" and request.url.endswith("/v1/appliances/tasks")
            else None
        ),
    )

    def submit(route):
        """Hold the committed task acknowledgement while asserting a helper-free request contract."""
        body = route.request.post_data_json
        assert set(body) == {"entity_id", "request_id", "ready_at", "deadline"}
        assert re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            body["request_id"],
        )
        assert body["entity_id"] == "sensor.dishwasher_energy"
        state["devices"][0]["task"] = {
            "id": "task",
            "status": "scheduled",
            "deadline": body["deadline"],
            "scheduled_start": body["ready_at"],
            "attempt": None,
            "events": [],
        }
        task_requests.append(route)
        page.evaluate("window.applianceTaskRequestHeld = true")

    page.route("**/v1/appliances/tasks", submit)
    return task_requests, failed_writes


def _assert_visible_dishwasher_cycle_profile(page, url):
    """Verify plotted measurements and read-only cycle evidence independently."""
    page.goto(url + "/appliances")
    expect(page.get_by_role("heading", name="Wallbox", exact=True)).to_have_count(0)
    expect(page.locator("#appliance-profiles")).to_have_count(0)
    page.get_by_role("link", name="View cycle insights", exact=True).click()
    expect(page.locator("#profile-device option")).to_have_text(["Dishwasher"])
    expect(page.locator("#profile-evidence")).to_contain_text("0.83 kWh")
    energy = page.locator("#cycle-energy-chart").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets[0].data"
    )
    assert energy == pytest.approx(
        [quarter / 3 for quarter in [0.45, 0.02, 0.02, 0, 0.02, 0.30, 0.02, 0] for _ in range(3)]
    )
    assert sum(energy) == pytest.approx(0.83)
    power_bounds = page.locator("#cycle-chart").bounding_box()
    energy_bounds = page.locator("#cycle-energy-chart").bounding_box()
    assert energy_bounds["y"] >= power_bounds["y"] + power_bounds["height"]
    assert page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('cycle-chart'));
        return chart.config.type === 'line' && chart.data.datasets[0].stepped === true;
    }""")
    expect(page.locator(".save-bar")).to_have_count(0)
    expect(page.get_by_label("Use in OEP", exact=True)).to_have_count(0)
    expect(page.get_by_label("Allow shifting complete cycles", exact=True)).to_have_count(0)
    expect(page.locator("#profile-evidence")).to_have_text(
        "Profile: Learned: Completed cycles: 3: Evidence: Synthetic: Energy: 0.83 kWh: Cycle time: 120 minutes: Zero-power phases remain part of the cycle."
    )
    assert (
        page.evaluate("Chart.getChart(document.getElementById('cycle-chart')).data.labels[0]")
        == "0–5 min"
    )
    assert page.evaluate(
        "Chart.getChart(document.getElementById('cycle-chart')).data.datasets[0].data"
    ) == [power for power in [1800, 80, 80, 0, 80, 1200, 80, 0] for _ in range(3)]


def _assert_single_dishwasher_submission(page, url, state, task_requests, failed_writes):
    """Keep the readiness draft through polling and allow exactly one held task request."""
    page.get_by_role("link", name="Open appliance planning", exact=True).click()
    page.get_by_label("Finish before (Home Assistant time)").fill("2026-10-26T18:00")
    with page.expect_response(url + "/v1/appliances"):
        page.clock.fast_forward(10000)
    expect(page.get_by_label("Finish before (Home Assistant time)")).to_have_value(
        "2026-10-26T18:00"
    )
    page.get_by_role("button", name="Appliance is ready", exact=True).click()
    page.wait_for_function("window.applianceTaskRequestHeld === true")
    try:
        page.clock.run_for(31000)
        assert failed_writes == []
        assert len(task_requests) == 1
    finally:
        for route in task_requests:
            route.fulfill(json={"appliances": state})
    expect(page.locator("#appliance-list")).to_contain_text("Task: scheduled")


def _assert_unknown_dishwasher_cancel_available(page, state):
    """Block retries of unknown execution until an explicit cancellation."""
    state["devices"][0]["task"].update(
        status="start_not_confirmed",
        attempt={"id": "attempt", "status": "unknown", "expires_at": "2026-10-25T10:02:00Z"},
    )
    page.get_by_role("button", name="Refresh task evidence", exact=True).click()
    expect(page.locator("#appliance-list")).to_contain_text("start not confirmed")
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_be_disabled()

    def cancel(route):
        """Explicit user cancellation withdraws unknown planning without claiming physical completion."""
        assert route.request.post_data_json == {
            "entity_id": "sensor.dishwasher_energy",
            "task_id": "task",
        }
        state["devices"][0]["task"]["status"] = "cancelled"
        route.fulfill(json={"appliances": state})

    page.route("**/v1/appliances/cancel", cancel)
    page.get_by_role("button", name="Cancel planning", exact=True).click()
    page.get_by_role("alertdialog").get_by_role(
        "button", name="Cancel planning", exact=True
    ).click()
    expect(page.locator("#appliance-list")).to_contain_text("Task: cancelled")
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("secure_uuid", [True, False])
def test_appliance_profile_task_request_and_unknown_execution_are_visible(app_page, secure_uuid):
    """A known .83-kWh cycle submits readiness even without secure-context UUID support and blocks ambiguous retries."""
    page, url = app_page
    page.clock.install()
    if not secure_uuid:
        page.add_init_script("Object.defineProperty(crypto, 'randomUUID', {value: undefined})")
    # The synthetic appliance reads cannot establish a real browser session.
    page.goto(url + "/setup")
    sign_in(page)
    expect(page.locator("#installation-shell")).to_be_visible()
    state = _configure_ready_dishwasher_projection(page)
    task_requests, failed_writes = _hold_committed_dishwasher_task(page, state)
    _assert_visible_dishwasher_cycle_profile(page, url)
    _assert_single_dishwasher_submission(page, url, state, task_requests, failed_writes)
    _assert_unknown_dishwasher_cancel_available(page, state)


def test_appliance_permissions_save_explicitly_and_retain_only_failed_changes(app_page):
    """Staged permission edits survive evidence refresh and partial failure, while discard retains an accepted write."""
    page, url = app_page
    state = {
        "devices": [
            {"entity_id": entity, "name": entity, "shiftable": False, "profile": None, "task": None}
            for entity in ("sensor.dishwasher", "sensor.dryer")
        ],
        "issue": None,
    }
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": row["entity_id"]} for row in state["devices"]],
                "options": [
                    {"entity_id": row["entity_id"], "name": row["name"]} for row in state["devices"]
                ],
            }
        ),
    )
    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    writes = []

    def save(route):
        """Accept the first independent configuration write and fail the second before persistence."""
        body = route.request.post_data_json
        writes.append(body)
        if body["entity_id"] == "sensor.dryer":
            route.fulfill(status=503, body="Dryer storage unavailable")
        else:
            state["devices"][0]["shiftable"] = body["shiftable"]
            route.fulfill(json={"appliances": state})

    page.route("**/v1/appliances/device", save)
    page.goto(url + "/appliance-settings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    permissions = page.get_by_label("Allow shifting complete cycles", exact=True)
    expect(permissions).to_have_count(2)
    assert_appliance_toolbar(page, "ordinary-saved")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    permissions.nth(0).check()
    assert writes == []
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    page.locator("#appliance-select").select_option("sensor.dryer")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    permissions.nth(1).check()
    page.locator("#appliance-more summary").click()
    page.get_by_role("button", name="Reload appliance settings", exact=True).click()
    expect(permissions.nth(1)).to_be_checked()
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("Save could not be confirmed")
    expect(page.locator("#save-state")).not_to_contain_text("Dryer storage unavailable")
    expect(page.locator("#save-state")).to_contain_text("Unsaved changes")
    assert_appliance_toolbar(page, "ordinary-error")
    assert writes == [
        {"entity_id": "sensor.dishwasher", "shiftable": True},
        {"entity_id": "sensor.dryer", "shiftable": True},
    ]
    assert_floating_save_bar(page)
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(permissions.nth(0)).to_be_checked()
    expect(permissions.nth(1)).not_to_be_checked()
    expect(page.locator("#save-state")).to_have_text("All changes saved.")
    expect(page.get_by_role("button", name="Edit appliance settings", exact=True)).to_be_visible()
    assert len(writes) == 2


def test_additional_appliance_profile_opt_in_and_selection(app_page):
    """Save a generic per-device opt-in and submit the explicitly selected learned profile."""
    page, url = app_page
    entity_id = "sensor.example_washer"
    device = {
        "entity_id": entity_id,
        "shiftable": True,
        "learning_status": "ready",
        "profile": {"power_w": [400] * 6, "samples": 3, "evidence": "measured"},
    }
    state = {"revision": "one", "devices": [device]}
    writes = []
    page.route(
        "**/v1/consumers?view=settings",
        lambda route: route.fulfill(
            json={
                "version": "selected",
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": entity_id, "weather_sensitive": False}],
                "options": [
                    {
                        "entity_id": entity_id,
                        "name": "Example washer",
                        "power_entity": "sensor.example_washer_power",
                    }
                ],
            }
        ),
    )
    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))

    def save_option(route):
        """Return a supported learned alternate after saving the opt-in."""
        writes.append(route.request.post_data_json)
        device.update(
            learn_additional_profile=True,
            additional_profile={"power_w": [800] * 12, "samples": 3, "evidence": "measured"},
        )
        state["revision"] = "two"
        route.fulfill(json={"appliances": state})

    page.route("**/v1/appliances/profile_options", save_option)

    def submit(route):
        """Capture the selected profile in the readiness request."""
        writes.append(route.request.post_data_json)
        route.fulfill(json={})

    page.route("**/v1/appliances/tasks", submit)
    page.goto(url + "/appliance-settings")
    sign_in(page)
    option = page.get_by_role("checkbox", name="Learn one additional cycle profile")
    expect(option).not_to_be_checked()
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    option.check()
    assert not writes
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.locator("#appliance-detail").screenshot(
        path=f"results/ci/extra-profile-settings-{width}.png"
    )
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#appliance-evidence")).to_contain_text("Additional profile: 180 minutes")
    assert writes == [
        {"entity_id": entity_id, "learn_additional_profile": True, "expected_version": "one"}
    ]

    page.goto(url + "/appliances")
    sign_in(page)
    program = page.get_by_role("combobox", name="Cycle profile")
    expect(program).to_have_value("")
    program.select_option("additional")
    page.get_by_label("Finish before (Home Assistant time)").fill("2026-12-01T16:00")
    page.locator("[data-appliance-entity]").screenshot(
        path=f"results/ci/extra-profile-planning-{width}.png"
    )
    with page.expect_response("**/v1/appliances/tasks"):
        page.get_by_role("button", name="Appliance is ready", exact=True).click()
    assert len(writes) == 2 and writes[-1]["program"] == "additional"


def test_appliance_without_complete_cycle_cannot_submit_runnable_work(app_page):
    """A selected meter alone grants no scheduling authority. Missing profile keeps readiness disabled on desktop/mobile."""
    page, url = app_page
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": "sensor.dishwasher"}],
                "options": [{"entity_id": "sensor.dishwasher", "name": "Dishwasher"}],
            }
        ),
    )
    page.route(
        "**/v1/appliances",
        lambda route: route.fulfill(
            json={
                "revision": "fixture",
                "issue": None,
                "devices": [
                    {
                        "entity_id": "sensor.dishwasher",
                        "name": "Dishwasher",
                        "shiftable": True,
                        "profile": None,
                        "task": None,
                    }
                ],
            }
        ),
    )
    page.goto(url + "/appliances")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_be_disabled()
    expect(page.locator("#appliance-list")).to_contain_text(
        "Waiting for a completed measured cycle"
    )


def test_appliance_settings_lock_writes_reload_and_open_cycle_removal(app_page):
    """Settings excludes operational commands, locks through post-save reads and protects unresolved cycles from removal."""
    page, url = app_page
    state = {
        "devices": [
            {
                "entity_id": "sensor.dishwasher",
                "name": "Dishwasher",
                "shiftable": True,
                "profile": {"power_w": [1000, 0], "samples": 1, "evidence": "synthetic"},
                "task": None,
            }
        ],
        "issue": None,
    }
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "version": "fixture",
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": "sensor.dishwasher", "weather_sensitive": False}],
                "options": [{"entity_id": "sensor.dishwasher", "name": "Dishwasher"}],
            }
        ),
    )
    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    page.route("**/v1/ev", lambda route: route.fulfill(json={"points": []}))
    held = []
    page.route("**/v1/appliances/device", lambda route: held.append(route))

    reads = []

    def evidence(route):
        """Hold the confirmed post-save read while newly rebuilt fields remain locked."""
        if held:
            reads.append(route)
        else:
            route.fulfill(json=state)

    page.route("**/v1/appliances", evidence)
    page.goto(url + "/appliance-settings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    permission = page.get_by_label("Allow shifting complete cycles", exact=True)
    expect(permission).to_be_checked()
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    permission.uncheck()
    expect(page.locator("#discard-settings")).to_be_enabled()
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(permission).to_be_disabled()
    expect(page.locator("#discard-settings")).to_be_disabled()
    expect(page.locator("#save-state")).to_contain_text("Saving changes")
    assert len(held) == 1
    state["devices"][0]["shiftable"] = False
    with page.expect_request(
        lambda request: request.method == "GET" and request.url.endswith("/v1/appliances")
    ):
        held[0].fulfill(json={"appliances": state})
    expect(page.locator("#save-state")).to_contain_text("Saving changes")
    assert len(reads) == 1
    expect(permission).to_be_disabled()
    reads[0].fulfill(json=state)
    expect(permission).to_be_disabled()
    expect(permission).not_to_be_checked()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    state["devices"][0]["task"] = {"status": "scheduled"}
    held.clear()
    page.locator("#appliance-more summary").click()
    page.get_by_role("button", name="Reload appliance settings", exact=True).click()
    page.locator("#appliance-more summary").click()
    page.get_by_role("button", name="Remove appliance", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("Resolve this appliance's open cycle")
    expect(permission).to_be_disabled()


def test_appliance_settings_refreshes_the_open_cycle_removal_guard(app_page):
    """A newly scheduled cycle blocks a confirmation already open in Appliance settings."""
    page, url = app_page
    page.clock.install()
    source = {
        "entity_id": "sensor.washer",
        "name": "Washer",
        "power_entity": "sensor.washer_power",
    }
    device = {
        **source,
        "shiftable": True,
        "task": None,
        "learning_status": "collecting",
    }
    state = {"devices": [device], "issue": None, "revision": "first"}
    writes = []

    def settings(route):
        if route.request.method == "PUT":
            first_write(route)
            return
        route.fulfill(
            json={
                "version": "fixture",
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": source["entity_id"], "weather_sensitive": False}],
                "options": [source],
            }
        )

    def first_write(route):
        writes.append(route.request.method)
        route.fulfill(
            status=409, json={"error": "Appliance settings changed. Reload before saving"}
        )

    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    page.route("**/v1/appliances/device", first_write)
    page.route("**/v1/consumers{,?view=settings}", settings)
    page.goto(url + "/appliance-settings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    membership = page.locator("#appliance-membership")
    expect(membership).to_have_text("Added")
    remove = page.get_by_role("button", name="Remove appliance", exact=True)
    page.locator("#appliance-more summary").click()
    remove.click()
    confirmation = page.get_by_role("alertdialog", name="Remove appliance?", exact=True)
    expect(confirmation).to_be_visible()

    device.update(task={"status": "scheduled"}, learning_status="ready")
    state["revision"] = "scheduled"
    page.clock.fast_forward(11000)
    expect(page.locator("#appliance-evidence")).to_contain_text("Automatic learning: Ready")
    confirmation.get_by_role("button", name="Remove appliance", exact=True).click()
    expect(membership).to_have_text("Open cycle")
    expect(page.locator("#save-state")).to_contain_text("Resolve this appliance's open cycle")
    assert writes == []

    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    permission = page.get_by_label("Allow shifting complete cycles", exact=True)
    expect(permission).to_be_disabled()
    device["task"] = {"status": "completed"}
    state["revision"] = "completed"
    page.clock.fast_forward(11000)
    expect(membership).to_have_text("Added")
    expect(permission).to_be_enabled()
    page.locator("#discard-settings").click()
    page.locator("#appliance-more summary").click()
    remove.click()
    expect(confirmation).to_be_visible()


def _configure_concurrent_appliance_fixture(page):
    """Keep the polled state and current-revision write response connected."""
    source = {
        "entity_id": "sensor.washer",
        "name": "Washer",
        "power_entity": "sensor.washer_power",
    }
    device = {
        **source,
        "shiftable": False,
        "manual_profile": {"duration_minutes": 35, "energy_kwh": 0.5},
    }
    state = {"devices": [device], "revision": "initial"}
    consumers = {
        "version": "consumer",
        "thermal_meters": [],
        "charging_meters": [],
        "selected": [{"entity_id": source["entity_id"], "weather_sensitive": False}],
        "options": [source],
    }

    def configure(route):
        """Accept writes against the current revision only."""
        body = route.request.post_data_json
        if body["expected_version"] != state["revision"]:
            route.fulfill(status=409)
            return
        device.update({key: body[key] for key in ("shiftable",) if key in body})
        state["revision"] = "saved"
        route.fulfill(json={"appliances": state})

    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    page.route("**/v1/consumers?view=settings", lambda route: route.fulfill(json=consumers))
    page.route("**/v1/appliances/{device,manual_profile}", configure)
    return state, device


def _assert_current_appliance_revision_saved(page, permission, duration, dirty):
    """Check the actual revision used by the draft save and its retained result."""
    path = "/v1/appliances/manual_profile" if dirty else "/v1/appliances/device"
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(path)
    ) as write:
        page.get_by_role("button", name="Save appliance settings", exact=True).click()
    assert write.value.status == (409 if dirty else 200)
    assert write.value.request.post_data_json["expected_version"] == (
        "initial" if dirty else "current"
    )
    if dirty:
        expect(duration).to_have_value("40")
        expect(page.locator("#appliance-save-bar")).to_have_attribute("data-save-state", "dirty")
    else:
        expect(page.locator("#appliance-save-bar")).to_have_attribute("data-save-state", "saved")
        expect(permission).not_to_be_checked()


@pytest.mark.parametrize("dirty", [False, True], ids=["clean-editor", "retained-draft"])
def test_appliance_settings_poll_reconciles_only_clean_editors(app_page, dirty):
    """Use one confirmed appliance revision for clean edits while protecting unsaved changes."""
    page, url = app_page
    page.clock.install()
    state, device = _configure_concurrent_appliance_fixture(page)
    open_appliance_view(page, url, "/appliance-settings")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    permission = page.get_by_label("Allow shifting complete cycles", exact=True)
    duration = page.get_by_label("Duration (minutes)", exact=True)
    energy = page.get_by_label("Energy consumption (kWh)", exact=True)
    additional = page.get_by_label("Learn one additional cycle profile", exact=True)
    if dirty:
        duration.fill("40")

    state["revision"] = "current"
    device.update(
        shiftable=True,
        manual_profile={"duration_minutes": 50, "energy_kwh": 0.8},
        learn_additional_profile=True,
        learning_status="ready",
    )
    page.clock.fast_forward(11000)
    expect(page.locator("#appliance-evidence")).to_contain_text("Automatic learning: Ready")
    expect(duration).to_have_value("40" if dirty else "50")
    expect(energy).to_have_value("0.5" if dirty else "0.8")
    if dirty:
        expect(permission).not_to_be_checked()
        expect(additional).not_to_be_checked()
    else:
        expect(permission).to_be_checked()
        expect(additional).to_be_checked()
        expect(page.locator("#appliance-save-bar")).to_have_attribute("data-save-state", "saved")
        permission.uncheck()

    _assert_current_appliance_revision_saved(page, permission, duration, dirty)


def _admit_removable_learning_sources(page, url):
    """Give the real settings editor a persisted washer and its own Energy evidence."""
    entity, power = "sensor.washer_energy", "sensor.washer_power"
    catalogue = discover(page, url, publish=False)
    for identity, kind, unit, state_class in (
        (entity, "energy", "kWh", "total_increasing"),
        (power, "power", "W", "measurement"),
    ):
        catalogue["entities"].append(
            {
                "entity_id": identity,
                "name": "Washer" if identity == entity else "Washer power",
                "unit": unit,
                "device_class": kind,
                "state_class": state_class,
                "device_id": "",
            }
        )
    catalogue["suggestions"]["consumers"] = [
        {"entity_id": entity, "upstream": None, "power_entity": power},
    ]
    headers = publish_cycle_sources(page, url, catalogue, (entity,), settings_view=True)
    return headers, entity, power


def _open_learned_cycle_task(post, power):
    """Learn and schedule the original 5-minute cycle through the real request route."""
    now = datetime.now(UTC)
    interval_start = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    shift = interval_start - LEARNING_FIXTURE_NOW
    rows = [
        {**row, "at": (datetime.fromisoformat(row["at"]) + shift).isoformat()}
        for row in readings(cycles=1)[6:33]
    ]
    [device] = post(
        "history",
        {
            "power_entity": power,
            "rows": rows,
            "synthetic": True,
        },
    )["appliances"]["devices"]
    task = post(
        "tasks",
        {
            "request_id": "browser-learned-cycle",
            "ready_at": (now + timedelta(minutes=30)).isoformat(),
            "deadline": (now + timedelta(hours=4)).isoformat(),
        },
    )["result"]
    assert task["profile"] == device["profile"]
    return task


def test_appliance_settings_releases_removal_after_a_learned_task_is_cancelled(app_page):
    """A real learned task guards an already-open dialog until the task settles."""
    page, url = app_page
    page.clock.install()
    headers, entity, power = _admit_removable_learning_sources(page, url)

    def post(operation, data):
        response = page.request.post(
            f"{url}/v1/appliances/{operation}", headers=headers, data={"entity_id": entity, **data}
        )
        assert response.ok, (response.status, response.text())
        return response.json()

    post("device", {"shiftable": True})
    open_appliance_view(page, url, "/appliance-settings")
    membership = page.locator("#appliance-membership")
    expect(membership).to_have_text("Added")
    remove = page.get_by_role("button", name="Remove appliance", exact=True)
    page.locator("#appliance-more summary").click()
    remove.click()
    confirmation = page.get_by_role("alertdialog", name="Remove appliance?", exact=True)
    expect(confirmation).to_be_visible()

    writes = []

    def track(request):
        if request.method in {"POST", "PUT"}:
            route = request.url.removeprefix(url)
            if route.startswith(("/v1/appliances/device", "/v1/consumers")):
                writes.append(route)

    page.on("request", track)
    task = _open_learned_cycle_task(post, power)

    page.clock.fast_forward(11000)
    expect(page.locator("#appliance-evidence")).to_contain_text("Automatic learning: Ready")
    confirmation.get_by_role("button", name="Remove appliance", exact=True).click()
    expect(membership).to_have_text("Open cycle")
    expect(page.locator("#save-state")).to_contain_text("Resolve this appliance's open cycle")
    assert writes == []

    settled = post("cancel", {"task_id": task["id"]})["appliances"]
    page.clock.fast_forward(11000)
    expect(membership).to_have_text("Added")
    page.locator("#appliance-more summary").click()
    remove.click()
    expect(confirmation).to_be_visible()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/appliances/device")
        )
    ) as permission_write:
        confirmation.get_by_role("button", name="Remove appliance", exact=True).click()
    assert permission_write.value.status == 200
    assert permission_write.value.request.post_data_json["expected_version"] == settled["revision"]
    expect(page.locator("#appliance-empty")).to_be_visible()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    persisted = page.request.get(url + "/v1/consumers", headers=headers).json()
    assert all(item["entity_id"] != entity for item in persisted["selected"])
    assert writes == ["/v1/appliances/device", "/v1/consumers"]


@pytest.mark.parametrize("lose_acknowledgement", [False, True])
def test_saves_appliance_edits_after_the_consumer_update_in_one_request(
    app_page, lose_acknowledgement
):
    """Use two ordered requests and safely reconcile an interrupted appliance acknowledgement."""
    page, url = app_page
    headers, entity, _ = _admit_removable_learning_sources(page, url)
    open_appliance_view(page, url, "/appliance-settings")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    weather = page.get_by_label("Consumption depends on outdoor temperature", exact=True)
    shifting = page.get_by_label("Allow shifting complete cycles", exact=True)
    additional = page.get_by_label("Learn one additional cycle profile", exact=True)
    duration = page.get_by_label("Duration (minutes)", exact=True)
    weather.check()
    shifting.check()
    additional.check()
    duration.fill("90")
    page.get_by_label("Energy consumption (kWh)", exact=True).fill("0.4")
    writes = _track_appliance_settings_writes(page, url)

    if lose_acknowledgement:

        def drop_reply(route):
            """Commit on the production app before losing the response at the browser."""
            assert route.fetch().ok
            route.abort()

        page.route("**/v1/appliances/settings", drop_reply, times=1)

    save = page.get_by_role("button", name="Save appliance settings", exact=True)
    status = page.locator("#save-state")
    save.click()
    if lose_acknowledgement:
        expect(status).to_contain_text("Save could not be confirmed")
        assert writes == ["/v1/consumers", "/v1/appliances/settings"]
        committed = page.request.get(url + "/v1/appliances", headers=headers).json()
        save.click()
        expect(status).to_contain_text("Settings were rejected")
        assert writes == ["/v1/consumers", "/v1/appliances/settings", "/v1/appliances/settings"]
        assert page.request.get(url + "/v1/appliances", headers=headers).json() == committed
        page.get_by_role("button", name="Cancel", exact=True).click()
    else:
        expect(status).to_have_text("All changes saved.")
        assert writes == ["/v1/consumers", "/v1/appliances/settings"]

    expect(status).to_have_text("All changes saved.")
    expect(duration).to_have_value("90")
    expect(weather).to_be_checked()
    expect(shifting).to_be_checked()
    expect(additional).to_be_checked()
    _assert_appliance_settings_save(page, url, headers, entity)


def _track_appliance_settings_writes(page, url):
    """Keep save traffic separate from evidence reads and fixture setup."""
    writes = []

    def track(request):
        """Include only mutations from the settings page."""
        if request.method in {"POST", "PUT"}:
            writes.append(request.url.removeprefix(url))

    page.on("request", track)
    return writes


def _assert_appliance_settings_save(page, url, headers, entity):
    """Read the selected member and its new settings back from the real API."""
    consumers = page.request.get(url + "/v1/consumers", headers=headers).json()
    assert consumers["selected"] == [{"entity_id": entity, "weather_sensitive": True}]
    [saved] = page.request.get(url + "/v1/appliances", headers=headers).json()["devices"]
    assert saved["shiftable"] is True
    assert saved["learn_additional_profile"] is True
    assert saved["manual_profile"] == {"duration_minutes": 90, "energy_kwh": 0.4}


def test_removing_appliance_revokes_shifting_before_source_removal(app_page):
    """Explicit removal revokes cycle permission first and a later re-add keeps permission off."""
    page, url = app_page
    device = {
        "entity_id": "sensor.washer",
        "name": "Washer",
        "shiftable": True,
        "profile": None,
        "task": None,
    }
    appliances = {"revision": "before-permission", "devices": [device], "issue": None}
    consumers = {
        "version": "fixture",
        "thermal_meters": [],
        "charging_meters": [],
        "selected": [{"entity_id": "sensor.washer", "weather_sensitive": False}],
        "options": [{"entity_id": "sensor.washer", "name": "Washer"}],
    }
    writes = []

    def select(route):
        """Store only source selections after the prior permission write has succeeded."""
        if route.request.method == "PUT":
            assert not device["shiftable"]
            writes.append("selection")
            consumers["selected"] = route.request.post_data_json["selected"]
        route.fulfill(json=consumers)

    def configure(route):
        """Revoke shiftability while its source is still selected."""
        assert consumers["selected"]
        assert route.request.post_data_json == {
            "entity_id": "sensor.washer",
            "shiftable": False,
            "expected_version": "before-permission",
        }
        writes.append("permission")
        device["shiftable"] = False
        appliances["revision"] = "after-permission"
        route.fulfill(json={"appliances": appliances})

    page.route("**/v1/appliances", lambda route: route.fulfill(json=appliances))
    page.route("**/v1/consumers{,?view=settings}", select)
    page.route("**/v1/appliances/device", configure)
    page.route("**/v1/ev", lambda route: route.fulfill(json={"points": []}))
    page.goto(url + "/appliance-settings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    permission = page.get_by_label("Allow shifting complete cycles", exact=True)
    expect(permission).to_be_checked()
    page.locator("#appliance-more summary").click()
    page.get_by_role("button", name="Remove appliance", exact=True).click()
    page.get_by_role("alertdialog").get_by_role(
        "button", name="Remove appliance", exact=True
    ).click()
    expect(page.locator("#appliance-empty")).to_be_visible()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    assert writes == ["permission", "selection"]
    page.get_by_role("button", name="Add appliance", exact=True).click()
    page.locator(".source-choice").filter(has_text="Washer").click()
    permission = page.get_by_label("Allow shifting complete cycles", exact=True)
    expect(permission).to_be_enabled()
    expect(permission).not_to_be_checked()


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_appliance_source_picker_searches_large_catalogue_and_preserves_ha_membership(app_page):
    """Thirty-four HA sources remain searchable without injection, duplicate membership or writes before explicit saving."""
    page, url = app_page
    options = [
        {"entity_id": f"sensor.device_{index}", "name": f"Energy device {index:02d}"}
        for index in range(34)
    ]
    options[1]["name"] = "Washer <img src=x onerror=alert(1)>"
    state = {
        "version": "first",
        "thermal_meters": [],
        "charging_meters": ["sensor.device_33"],
        "selected": [
            {"entity_id": "sensor.device_0", "weather_sensitive": False},
            {"entity_id": "sensor.device_33", "weather_sensitive": False},
        ],
        "options": options,
    }
    writes = []

    def consumers(route):
        """Persist only explicit selection writes and retain the charging point's membership."""
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            assert route.request.post_data_json["expected_version"] == state["version"]
            state["selected"] = route.request.post_data_json["selected"]
            state["version"] = "next"
        route.fulfill(json=state)

    page.route("**/v1/consumers{,?view=settings}", consumers)
    page.route("**/v1/appliances", lambda route: route.fulfill(json={"devices": [], "issue": None}))
    page.goto(url + "/appliance-settings")
    if "hassio_ingress" not in url:
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
    page.get_by_role("button", name="Add appliance", exact=True).click()
    expect(page.locator(".source-choice")).to_have_count(32)
    expect(page.locator("#source-results img")).to_have_count(0)
    search = page.get_by_label("Search devices", exact=True)
    search.fill("SENSOR.DEVICE_32")
    expect(page.locator(".source-choice")).to_have_count(1)
    expect(page.locator(".source-choice")).to_contain_text("Energy device 32")
    search.fill("not found")
    expect(page.locator("#source-results")).to_contain_text("No matching devices")
    search.fill("")
    page.get_by_label("Show", exact=True).select_option("added")
    expect(page.locator(".source-choice")).to_have_count(2)
    expect(page.locator(".source-choice:disabled")).to_have_count(2)
    page.get_by_label("Show", exact=True).select_option("all")
    expect(page.locator(".source-choice")).to_have_count(34)
    before = search.bounding_box()
    footer = page.get_by_role("button", name="Cancel", exact=True).bounding_box()
    page.locator("#source-results").press("End")
    expect(page.locator(".source-choice").last).to_be_visible()
    assert search.bounding_box()["y"] == before["y"]
    assert page.get_by_role("button", name="Cancel", exact=True).bounding_box()["y"] == footer["y"]
    assert page.locator("#source-results").evaluate(
        "element => element.scrollHeight > element.clientHeight"
    )
    assert footer["y"] + footer["height"] <= page.viewport_size["height"]
    search.fill("sensor.device_32")
    page.locator(".source-choice").click()
    expect(page.locator("#appliance-title")).to_have_text("Energy device 32")
    assert writes == []
    page.get_by_label("Consumption depends on outdoor temperature", exact=True).last.check()
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    assert len(writes) == 1
    assert state["selected"] == [
        {"entity_id": "sensor.device_0", "weather_sensitive": False},
        {"entity_id": "sensor.device_32", "weather_sensitive": True},
        {"entity_id": "sensor.device_33", "weather_sensitive": False},
    ]
    page.get_by_role("button", name="Add appliance", exact=True).click()
    page.get_by_label("Search devices", exact=True).fill("sensor.device_32")
    expect(page.locator(".source-choice")).to_have_count(0)
    page.get_by_label("Show", exact=True).select_option("added")
    expect(page.locator(".source-choice")).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_appliance_prototype_cycle_facts_keep_zero_power_phases(app_page):
    """A synthetic 1-kW quarter and zero-power quarter give 0.25 kWh over 30 minutes, not a 15-minute active-only cycle."""
    page, url = app_page
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "version": "fixture",
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": "sensor.dishwasher", "weather_sensitive": False}],
                "options": [{"entity_id": "sensor.dishwasher", "name": "Dishwasher"}],
            }
        ),
    )
    page.route(
        "**/v1/appliances",
        lambda route: route.fulfill(
            json={
                "devices": [
                    {
                        "entity_id": "sensor.dishwasher",
                        "name": "Dishwasher",
                        "shiftable": True,
                        "profile": {"power_w": [1000, 0], "samples": 3, "evidence": "synthetic"},
                        "task": None,
                    }
                ],
                "issue": None,
            }
        ),
    )
    page.goto(url + "/appliance-settings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_role("heading", name="Dishwasher", exact=True)).to_be_visible()
    expect(page.locator("#appliance-membership")).to_have_text("Added")
    expect(page.locator("#appliance-evidence")).to_contain_text("Profile: Learned: Simulated data")
    expect(page.locator("#appliance-evidence")).to_contain_text("0.25 kWh")
    expect(page.locator("#appliance-evidence")).to_contain_text("30 minutes")
    expect(page.locator("#settings-devices code")).to_have_text("sensor.dishwasher")
    expect(page.locator("#settings-devices legend")).to_be_hidden()
    expect(page.get_by_label("Allow shifting complete cycles", exact=True)).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_ev_unchanged_fold_departures_keep_exact_latest_saved_instant(app_page):
    """Preserve exact second-fold instants and whole drafts, converting only changed HA-local times."""
    page, url = app_page
    vehicle_id = "00000000-0000-4000-8000-000000000201"
    request = {
        "id": "00000000-0000-4000-8000-000000000301",
        "version": "first",
        "target_soc": 80,
        "departure": "2026-10-25T01:30:42+00:00",
        "repeat_weekdays": [],
    }
    vehicle = {
        "id": vehicle_id,
        "name": "Family car",
        "actual": {"soc": 50},
        "target_soc": 80,
        "default_departure": "2026-10-25T06:00:00+00:00",
        "charging_request": request,
    }
    document = {"timezone": "Europe/Amsterdam", "vehicles": [vehicle], "points": [], "issue": None}
    writes = []
    page.route("**/v1/ev", lambda route: route.fulfill(json=document))
    page.route(
        "**/v1/ev/requests",
        lambda route: (
            accept_request(route)
            if route.request.method == "POST"
            else route.fulfill(json={"requests": [], "next_cursor": None})
        ),
    )

    def accept_request(route):
        """Record submitted precision independently of the server's allowed future date window."""
        body = route.request.post_data_json
        writes.append(body)
        request.update(target_soc=body["target_soc"], departure=body["departure"])
        route.fulfill(json=document)

    page.goto(url + "/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit = page.get_by_role("button", name="Edit charging request", exact=True)
    edit.click()
    deadline = page.get_by_label("Ready by", exact=True)
    expect(deadline).to_have_value("2026-10-25T02:30")
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(edit).to_be_visible()
    assert writes[-1]["departure"] == "2026-10-25T01:30:42+00:00"
    edit.click()
    target = page.get_by_label("Target state of charge (%)", exact=True)
    target.fill("83.25")
    request.update(departure="2026-10-25T01:45:23+00:00", version="second")
    document["issue"] = "Newer vehicle preference available"
    page.get_by_role("button", name="Refresh charging evidence", exact=True).click()
    expect(page.locator("#status")).to_have_text("Newer vehicle preference available")
    expect(deadline).to_have_value("2026-10-25T02:30")
    target.focus()
    expect(target).to_have_value("83.25")
    page.get_by_role("button", name="Cancel changes", exact=True).click()
    edit.click()
    expect(deadline).to_have_value("2026-10-25T02:45")
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(edit).to_be_visible()
    assert writes[-1]["departure"] == "2026-10-25T01:45:23+00:00"
    edit.click()
    deadline.fill("2026-10-25T03:15")
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(edit).to_be_visible()
    assert writes[-1]["departure"] == "2026-10-25T02:15:00.000Z"
    assert len(writes) == 3


def test_partial_profile_save_keeps_reversal_pending(app_page):
    """Use the accepted option as the baseline even when the later manual profile fails."""
    page, url = app_page
    headers, source = _publish_refinement_washer_sources(page, url)
    entity = source["entity_id"]
    appliances = url + "/v1/appliances"
    initial = page.request.get(appliances, headers=headers).json()["revision"]
    original = {"duration_minutes": 60, "energy_kwh": 0.4}
    assert page.request.post(
        appliances + "/manual_profile",
        headers=headers,
        data={"entity_id": entity, "expected_version": initial, **original},
    ).ok
    revision = page.request.get(appliances, headers=headers).json()["revision"]
    open_appliance_view(page, url, "/appliance-settings")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    additional = page.get_by_label("Learn one additional cycle profile", exact=True)
    duration = page.get_by_label("Duration (minutes)", exact=True)
    energy = page.get_by_label("Energy consumption (kWh)", exact=True)
    submit = page.get_by_role("button", name="Save appliance settings", exact=True)
    writes = _track_appliance_settings_writes(page, url)
    additional.check()
    duration.fill("15")
    energy.fill("6")
    with page.expect_response(appliances + "/settings") as batch:
        submit.click()
    assert batch.value.request.post_data_json == {
        "expected_version": revision,
        "edits": [
            {
                "operation": "profile_options",
                "fields": {"entity_id": entity, "learn_additional_profile": True},
            },
            {
                "operation": "manual_profile",
                "fields": {"entity_id": entity, "duration_minutes": 15, "energy_kwh": 6},
            },
        ],
    }
    committed = page.request.get(appliances, headers=headers).json()
    assert batch.value.json() == {
        "revision": committed["revision"],
        "applied": 1,
        "error": "Manual average power exceeds 20000 W",
    }
    [device] = committed["devices"]
    assert device["learn_additional_profile"] is True
    assert device["manual_profile"] == original
    expect(page.locator("#save-state")).to_contain_text("Remaining changes are retained")
    expect(page.locator("#save-state")).to_contain_text("Manual average power exceeds 20000 W")
    expect(additional).to_be_checked()
    expect(duration).to_have_value("15")
    expect(energy).to_have_value("6")
    page.screenshot(
        path=f"results/ci/appliance-partial-save-{page.viewport_size['width']}.png",
        full_page=True,
    )
    additional.uncheck()
    duration.fill("60")
    energy.fill("0.4")
    expect(page.locator("#save-state")).to_contain_text("Unsaved changes")
    with page.expect_response(appliances + "/profile_options") as compensation:
        submit.click()
    expect(page.locator("#save-state")).to_have_text("All changes saved.")
    assert writes == ["/v1/appliances/settings", "/v1/appliances/profile_options"]
    assert compensation.value.request.post_data_json == {
        "entity_id": entity,
        "learn_additional_profile": False,
        "expected_version": committed["revision"],
    }
    expect(additional).not_to_be_checked()
    [device] = page.request.get(appliances, headers=headers).json()["devices"]
    assert device["learn_additional_profile"] is False
    assert device["manual_profile"] == original


def test_appliance_learning_manual_save_failure_and_retained_evidence(app_page):
    """Desktop/mobile retain failed drafts, save explicit estimates and show learned simulated cycles."""
    page, url = app_page
    width = page.viewport_size["width"]
    device = {
        "entity_id": "sensor.washer_energy",
        "name": "Washer",
        "shiftable": False,
        "task": None,
        "manual_profile": None,
        "profile": None,
        "learning_status": "waiting_for_complete_cycles",
        "recent_cycles": [],
    }
    state = {"revision": "initial", "issue": None, "devices": [device]}
    page.route("**/v1/appliances", lambda route: route.fulfill(json=state))
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={
                "version": "selection",
                "thermal_meters": [],
                "charging_meters": [],
                "selected": [{"entity_id": "sensor.washer_energy", "weather_sensitive": False}],
                "options": [
                    {
                        "entity_id": "sensor.washer_energy",
                        "name": "Washer",
                        "power_entity": "sensor.washer_power",
                    }
                ],
            }
        ),
    )
    writes, permission_writes = [], []

    def configure(route):
        """The permission write must guard its original revision before advancing the manual-write revision."""
        request = route.request.post_data_json
        permission_writes.append(request)
        assert request == {
            "entity_id": "sensor.washer_energy",
            "shiftable": True,
            "expected_version": "initial",
        }
        state["revision"] = "permission-saved"
        device["shiftable"] = True
        route.fulfill(json={"appliances": state})

    page.route("**/v1/appliances/device", configure)

    def save(route):
        """Reject the first write, then expose only the subsequently confirmed persisted values."""
        body = route.request.post_data_json
        writes.append(body)
        if len(writes) == 1:
            route.fulfill(status=503, body="Storage temporarily unavailable")
            return
        assert body == {
            "entity_id": "sensor.washer_energy",
            "duration_minutes": 90,
            "energy_kwh": 0.6,
            "expected_version": "permission-saved",
        }
        device.update(
            manual_profile={"duration_minutes": 90, "energy_kwh": 0.6},
            profile={"power_w": [400] * 6, "samples": 1, "evidence": "manual"},
            profile_kind="Manual",
            learned_profile={"power_w": [1000, 0, 1000 / 3], "samples": 1, "evidence": "synthetic"},
        )
        state["revision"] = "saved"
        route.fulfill(json={"appliances": state})

    page.route("**/v1/appliances/manual_profile", save)
    page.goto(url + "/appliance-settings")
    sign_in(page)
    duration = page.get_by_label("Duration (minutes)", exact=True)
    energy = page.get_by_label("Energy consumption (kWh)", exact=True)
    expect(duration).to_be_disabled()
    expect(page.locator("#appliance-evidence")).to_contain_text(
        "Waiting for sufficient power history"
    )
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    page.get_by_label("Allow shifting complete cycles", exact=True).check()
    save = page.get_by_role("button", name="Save appliance settings", exact=True)
    save.click()
    expect(page.locator("#save-state")).to_have_text("All changes saved.")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    duration.fill("90")
    energy.fill("0.6")
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("Save could not be confirmed")
    expect(page.locator("#save-state")).not_to_contain_text("Storage temporarily unavailable")
    expect(duration).to_have_value("90")
    expect(energy).to_have_value("0.6")
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    assert len(permission_writes) == 1
    expect(page.locator("#appliance-evidence")).to_contain_text("Profile: Manual")
    expect(
        page.locator("#appliance-evidence")
        .get_by_text("Cycles in profile", exact=True)
        .locator("..")
        .locator("dd")
    ).to_have_text("0")
    device.update(
        profile={"power_w": [1000, 0, 1000 / 3], "samples": 2, "evidence": "synthetic"},
        profile_kind="Learned",
        learning_status="ready",
        learned_profile={"power_w": [1000, 0, 1000 / 3], "samples": 2, "evidence": "synthetic"},
        recent_cycles=[
            {
                "started_at": "2026-10-29T09:00:00Z",
                "completed_at": "2026-10-29T09:45:00Z",
                "energy_kwh": 0.333,
                "synthetic": True,
            }
        ],
    )
    page.locator("#appliance-more summary").click()
    page.get_by_role("button", name="Reload appliance settings", exact=True).click()
    expect(page.locator("#appliance-evidence")).to_contain_text("Profile: Learned: Simulated data")
    expect(page.locator("#appliance-evidence")).to_contain_text("45 minutes")
    expect(duration).to_have_value("90")
    expect(energy).to_have_value("0.6")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    expect(page.get_by_role("heading", name="Daily use stays separate", exact=True)).to_have_count(
        0
    )
    page.screenshot(path=str(directory / f"appliance-learning-{width}.png"), full_page=True)
    expect(page.get_by_role("heading", name="Detected cycles", exact=True)).to_have_count(0)
    device["shiftable"] = False
    page.get_by_role("link", name="View cycle profiles and detected runs", exact=True).click()
    sign_in(page)
    expect(page.locator("#profile-device")).to_have_value("sensor.washer_energy")
    expect(page.locator("#profile-evidence")).to_contain_text("0.33 kWh")
    expect(page.locator("#profile-evidence")).to_contain_text("45 minutes")
    expect(page.locator("#profile-history")).to_contain_text("45 minutes: 0.33 kWh: Simulated")
    expect(page.get_by_role("button", name="Appliance is ready", exact=True)).to_have_count(0)
    page.screenshot(path=str(directory / f"appliance-cycle-evidence-{width}.png"), full_page=True)


@pytest.mark.parametrize("failure", ["parse", "fetch", "http"])
@pytest.mark.parametrize("entry", ["startup", "connect"])
def test_appliance_session_failures_show_only_owned_messages(app_page, failure, entry):
    """Metadata parse, fetch and HTTP failures never expose private values in the page or console."""
    page, url = app_page
    page.clock.install()
    marker = "synthetic-private-session-value"
    diagnostics = []
    page.on("pageerror", lambda error: diagnostics.append(str(error)))
    page.on("console", lambda message: diagnostics.append(message.text))
    page.add_init_script(
        f"""(() => {{
            window.failApplianceSession = {str(entry == "startup").lower()};
            const original = window.fetch;
            window.fetch = function(input, options) {{
                if ({str(failure == "fetch").lower()} && window.failApplianceSession && new URL(input, location.href).pathname.endsWith('/setup/session')) return Promise.reject(new TypeError('{marker}'));
                return original.call(this, input, options);
            }};
        }})();"""
    )

    def session(route):
        """Return healthy initial metadata or one controlled untrusted failure payload."""
        if not page.evaluate("window.failApplianceSession"):
            route.fulfill(json={"ingress": False, "timezone": "UTC"})
        elif failure == "http":
            route.fulfill(status=503, body=marker)
        else:
            route.fulfill(body=marker + "{broken")

    page.route("**/setup/session", session)
    page.route("**/v1/appliances", lambda route: route.fulfill(json={"devices": [], "issue": None}))
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={"charging_meters": [], "thermal_meters": [], "selected": [], "options": []}
        ),
    )
    page.goto(url + "/appliances")
    if entry == "connect":
        page.evaluate("window.failApplianceSession = true")
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#status")).to_have_text(
        "Session information could not be loaded. Refresh this page and try again."
        if entry == "startup"
        else "Appliance information could not be loaded. Check the connection and try Refresh."
    )
    expect(page.locator("body")).not_to_contain_text(marker)
    assert all(marker not in message for message in diagnostics)


def test_appliance_evidence_waits_for_all_reads_before_next_poll(app_page):
    """An early failed read retains drafts and holds the poll guard until all companion reads settle."""
    page, url = app_page
    page.clock.install()
    device = {
        "entity_id": "sensor.washer_energy",
        "name": "Washer",
        "shiftable": True,
        "task": None,
        "profile": {"power_w": [400], "samples": 1, "evidence": "manual"},
        "profile_kind": "Manual",
        "recent_cycles": [],
    }
    data = {"devices": [device], "issue": None}
    sources = {
        "charging_meters": [],
        "thermal_meters": [],
        "selected": [{"entity_id": device["entity_id"]}],
        "options": [{"entity_id": device["entity_id"], "name": "Washer"}],
    }
    failing = [False]
    reads, held = [], []
    page.route(
        "**/setup/session", lambda route: route.fulfill(json={"ingress": False, "timezone": "UTC"})
    )

    def appliances(route):
        """Fail only the evidence poll while retaining a real initialized UI."""
        reads.append(route.request.url)
        if failing[0]:
            route.fulfill(status=503, body="synthetic-private-read-failure")
        else:
            route.fulfill(json=data)

    def consumers(route):
        """Keep the companion request active until explicitly released by the test."""
        if failing[0]:
            held.append(route)
            page.evaluate(
                "() => { document.documentElement.dataset.applianceCompanionRead = 'held'; }"
            )
        else:
            route.fulfill(json=sources)

    page.route("**/v1/appliances", appliances)
    page.route("**/v1/consumers{,?view=settings}", consumers)
    page.goto(url + "/appliances")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#appliance-list")).to_contain_text("Washer")
    draft = page.get_by_label("Finish before (Home Assistant time)")
    draft.fill("2026-11-07T12:00")
    draft.focus()
    failing[0] = True
    initial_reads = len(reads)
    try:
        page.clock.fast_forward(10000)
        expect(page.locator("html")).to_have_attribute("data-appliance-companion-read", "held")
        page.clock.fast_forward(10000)
        page.evaluate("async () => (await fetch('/setup/session')).json()")
        assert len(reads) == initial_reads + 1
        assert len(held) == 1
        expect(draft).to_have_value("2026-11-07T12:00")
        expect(draft).to_be_focused()
    finally:
        for route in held:
            route.fulfill(json=sources)
    expect(page.locator("#status")).to_have_text(
        "Learning evidence refresh unavailable. Retained evidence is shown."
    )
    failing[0] = False
    page.clock.fast_forward(10000)
    expect(page.locator("#status")).to_have_text(
        "Connected: A schedule never proves physical execution."
    )
    assert len(reads) == initial_reads + 2
    expect(draft).to_have_value("2026-11-07T12:00")
    expect(draft).to_be_focused()


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_appliance_read_deadline_cancels_stalled_network_and_recovers(app_page, phase):
    """Real stalled headers and response bodies time out without blocking subsequent evidence polls."""
    page, url = app_page
    page.clock.install()
    entered, release = Event(), Event()
    payload = json.dumps({"devices": [], "issue": None}).encode()

    class StalledResponse(BaseHTTPRequestHandler):
        """Hold an actual socket at the selected response boundary without exposing diagnostics."""

        def do_GET(self):
            """Send headers or a partial body and retain the connection until the test releases it."""
            if phase == "headers":
                entered.set()
                release.wait(60)
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(200)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if phase == "body":
                    self.wfile.write(payload[:1])
                    self.wfile.flush()
                    entered.set()
                    release.wait(60)
                    self.wfile.write(payload[1:])
                else:
                    self.wfile.write(payload)

        def log_message(self, _format, *_arguments):
            """Keep synthetic HTTP request logging out of browser error assertions."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), StalledResponse)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stalled = [False]
    failures = []

    def appliances(route):
        """Use the real browser fetch and AbortSignal against a deliberately stalled HTTP response."""
        if stalled[0]:
            route.continue_(url=f"http://127.0.0.1:{server.server_port}/v1/appliances")
        else:
            route.fulfill(json={"devices": [], "issue": None})

    page.route("**/v1/appliances", appliances)
    page.route(
        "**/v1/consumers{,?view=settings}",
        lambda route: route.fulfill(
            json={"charging_meters": [], "thermal_meters": [], "selected": [], "options": []}
        ),
    )
    page.route(
        "**/setup/session", lambda route: route.fulfill(json={"ingress": False, "timezone": "UTC"})
    )
    page.on(
        "requestfailed",
        lambda request: (
            failures.append(request.failure) if request.url.endswith("/v1/appliances") else None
        ),
    )
    try:
        page.goto(url + "/appliances")
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
        expect(page.locator("#status")).to_have_text(
            "Connected: A schedule never proves physical execution."
        )
        stalled[0] = True
        page.clock.run_for(10000)
        page.evaluate("async () => (await fetch('/setup/session')).json()")
        assert entered.wait(2)
        page.clock.run_for(29000)
        assert failures == []
        expect(page.locator("#status")).to_have_text(
            "Connected: A schedule never proves physical execution."
        )
        page.clock.run_for(1001)
        expect(page.locator("#status")).to_have_text(
            "Learning evidence refresh unavailable. Retained evidence is shown."
        )
        assert len(failures) == 1
        stalled[0] = False
        release.set()
        page.clock.run_for(10000)
        expect(page.locator("#status")).to_have_text(
            "Connected: A schedule never proves physical execution."
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


def test_boiler_saved_summary_and_editor_retain_the_existing_navigation(app_page):
    """The real boiler route uses the approved saved/edit layout and keeps category and primary navigation."""
    from tests.frontend.browser.thermal_fixture import document

    page, url = app_page
    page.route("**/v1/thermal", lambda route: route.fulfill(json=document()))
    page.goto(url + "/appliance-settings/thermal")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_role("heading", name="Utility boiler", exact=True)).to_be_visible()
    expect(page.get_by_role("combobox", name="Appliance", exact=True)).to_be_visible()
    expect(page.locator("#thermal-summary")).to_contain_text("sensor.boiler_energy")
    expect(page.locator("#thermal-editor")).to_be_hidden()
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    assert_appliance_toolbar(page, "boiler-saved")
    page.screenshot(path=str(directory / f"boiler-saved-{width}.png"), full_page=True)
    page.get_by_role("button", name="Edit settings", exact=True).click()
    expect(page.locator("#thermal-editor")).to_be_visible()
    expect(page.locator("#thermal-store-select")).to_be_disabled()
    expect(page.get_by_role("button", name="Save settings", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Cancel", exact=True)).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_appliance_toolbar(page, "boiler-editing")
    page.screenshot(path=str(directory / f"boiler-editing-{width}.png"), full_page=True)
    page.get_by_role("button", name="Cancel", exact=True).click()
    for accept in (False, True):
        page.locator("#thermal-more summary").click()
        page.locator("#remove-thermal").click()
        confirmation = page.get_by_role("alertdialog", name="Remove electric boiler?", exact=True)
        expect(confirmation).to_contain_text("Utility boiler")
        confirmation.get_by_role(
            "button", name="Remove boiler" if accept else "Cancel", exact=True
        ).click()
        if not accept:
            expect(page.get_by_role("heading", name="Utility boiler", exact=True)).to_be_visible()
        else:
            expect(page.locator("#thermal-save-state")).to_contain_text("Unsaved changes")


def test_consumer_put_conflict_requires_current_version_and_explicit_reconciliation(app_page):
    """A concurrent durable selection survives stale retries. Explicit reload and review permit a fresh versioned save."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    discover_boiler_sources(page, url)
    page.goto(url + "/appliance-settings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    initial = page.request.get(url + "/v1/consumers", headers=headers).json()
    page.get_by_role("button", name="Add appliance", exact=True).click()
    page.locator("#source-dialog button.source-choice:enabled").first.click()
    weather = page.get_by_label("Consumption depends on outdoor temperature", exact=True)
    weather.check()
    competing_selection = [
        {"entity_id": "sensor.synthetic_boiler_energy", "weather_sensitive": False}
    ]
    concurrent = page.request.put(
        url + "/v1/consumers",
        headers=headers,
        data={"expected_version": initial["version"], "selected": competing_selection},
    )
    assert concurrent.status == 200
    persisted = concurrent.json()
    assert persisted["version"] != initial["version"]
    assert persisted["selected"] == competing_selection
    page.evaluate("""() => {
        const original=window.fetch;
        window.writeDeadlines=[];window.consumerWrites=[];
        window.fetch=(path,options)=>{
            if(options?.method==='PUT'){
                window.writeDeadlines.push(options.signal==null);
                window.consumerWrites.push(JSON.parse(options.body));
            }
            return original(path,options);
        };
    }""")
    for _attempt in range(2):
        with page.expect_response(
            lambda response: (
                response.request.method == "PUT" and response.url.endswith("/v1/consumers")
            )
        ) as rejected:
            page.get_by_role("button", name="Save appliance settings", exact=True).click()
        assert rejected.value.status == 409
        expect(page.locator("#save-state")).to_contain_text("Settings were rejected")
        expect(page.locator("#save-state")).to_contain_text("Refresh before saving")
        expect(weather).to_be_checked()
        expect(page.locator("#appliance-save-bar")).to_have_attribute("data-save-state", "dirty")
        unchanged = page.request.get(url + "/v1/consumers", headers=headers).json()
        assert unchanged["version"] == persisted["version"]
        assert unchanged["selected"] == competing_selection
    stale_write = {
        "expected_version": initial["version"],
        "selected": [{"entity_id": "sensor.synthetic_boiler_energy", "weather_sensitive": True}],
    }
    assert page.evaluate("window.consumerWrites") == [stale_write, stale_write]
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#appliance-save-bar")).to_have_attribute("data-save-state", "saved")
    expect(page.get_by_role("heading", name="Synthetic boiler", exact=True)).to_be_visible()
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    expect(weather).not_to_be_checked()
    weather.check()
    with page.expect_response(
        lambda response: response.request.method == "PUT" and response.url.endswith("/v1/consumers")
    ) as accepted:
        page.get_by_role("button", name="Save appliance settings", exact=True).click()
    assert accepted.value.status == 200
    expect(page.locator("#appliance-save-bar")).to_have_attribute("data-save-state", "saved")
    assert page.evaluate("window.writeDeadlines") == [True, True, True]
    assert page.evaluate("window.consumerWrites") == [
        stale_write,
        stale_write,
        {
            "expected_version": persisted["version"],
            "selected": [
                {"entity_id": "sensor.synthetic_boiler_energy", "weather_sensitive": True}
            ],
        },
    ]
    confirmed = page.request.get(url + "/v1/consumers", headers=headers).json()
    assert confirmed["version"] != persisted["version"]
    assert confirmed["selected"] == [
        {"entity_id": "sensor.synthetic_boiler_energy", "weather_sensitive": True}
    ]


def _open_configured_washer_task(app_page):
    """Configure one shiftable device through the real catalogue and app API."""
    page, url = app_page
    headers, source = _publish_refinement_washer_sources(page, url)
    entity = source["entity_id"]
    assert page.request.post(
        url + "/v1/appliances/device",
        headers=headers,
        data={"entity_id": entity, "shiftable": True},
    ).ok
    status = page.request.get(url + "/v1/appliances", headers=headers).json()
    assert page.request.post(
        url + "/v1/appliances/manual_profile",
        headers=headers,
        data={
            "entity_id": entity,
            "duration_minutes": 60,
            "energy_kwh": 0.8,
            "expected_version": status["revision"],
        },
    ).ok
    now = datetime.now(UTC)
    page.clock.install(time=now)
    open_appliance_view(page, url, "/appliances")
    return page, url, headers, entity, now


def test_poll_shows_task_saved_elsewhere_without_losing_deadline_draft(app_page):
    """Refresh persisted readiness and keep this browser's independent deadline draft."""
    page, url, headers, entity, now = _open_configured_washer_task(app_page)
    card = page.locator("[data-appliance-entity]")
    expect(card).to_contain_text("Task: None")
    draft = (now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
    deadline = card.get_by_label("Finish before (Home Assistant time)")
    deadline.fill(draft)
    submission = page.request.post(
        url + "/v1/appliances/tasks",
        headers=headers,
        data={
            "entity_id": entity,
            "request_id": "independent-readiness",
            "ready_at": now.isoformat(),
            "deadline": (now + timedelta(hours=6)).isoformat(),
        },
    )
    assert submission.ok, submission.text()
    task = submission.json()["result"]
    with page.expect_response(url + "/v1/appliances") as response:
        page.clock.fast_forward(10000)
    assert response.value.json()["devices"][0]["task"]["id"] == task["id"]
    expect(card).to_contain_text("Task: pending")
    submit = card.get_by_role("button", name="Appliance is ready", exact=True)
    expect(submit).to_be_disabled()
    expect(deadline).to_have_value(draft)
    expect(deadline).to_be_focused()
    page.screenshot(
        path=f"results/ci/appliance-task-poll-{page.viewport_size['width']}.png",
        full_page=True,
    )

    cancel = card.get_by_role("button", name="Cancel planning", exact=True)
    cancel.click()
    dialog = page.get_by_role("alertdialog", name="Cancel appliance planning?", exact=True)
    assert page.request.post(
        url + "/v1/appliances/cancel",
        headers=headers,
        data={"entity_id": entity, "task_id": task["id"]},
    ).ok
    with page.expect_response(url + "/v1/appliances"):
        page.clock.fast_forward(10000)
    expect(card).to_contain_text("Task: cancelled")
    expect(cancel).to_have_count(0)
    writes = []
    page.on("request", lambda request: writes.append(request) if request.method == "POST" else None)
    dialog.get_by_role("button", name="Cancel planning", exact=True).click()
    expect(dialog).to_have_count(0)
    assert not writes
    expect(submit).to_be_enabled()
    expect(deadline).to_have_value(draft)


def test_lost_readiness_response_retries_same_durable_request(app_page):
    """Retry a committed readiness response that never reached the browser."""
    page, _, _, _, now = _open_configured_washer_task(app_page)
    requests, accepted = [], []

    def lose_first_response(route):
        """Forward each real HTTP mutation and lose only the first committed response."""
        requests.append(route.request.post_data_json)
        committed = route.fetch()
        if len(requests) == 1:
            assert committed.ok, committed.text()
            accepted.append(committed.json()["result"])
            route.abort("connectionreset")
        else:
            route.fulfill(response=committed)

    page.route("**/v1/appliances/tasks", lose_first_response)
    deadline = page.get_by_label("Finish before (Home Assistant time)")
    deadline.fill((now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M"))
    submit = page.get_by_role("button", name="Appliance is ready", exact=True)
    with page.expect_event("requestfailed", predicate=lambda failed: failed.url.endswith("/tasks")):
        submit.click()
    expect(submit).to_be_enabled()
    page.clock.fast_forward(1000)
    with page.expect_response("**/v1/appliances/tasks") as response:
        submit.click()
    assert requests[0] == requests[1]
    assert response.value.ok
    assert response.value.json()["result"] == accepted[0]
    expect(page.locator("[data-appliance-entity]")).to_contain_text("Task: pending")


def _hold_read_before_ready_and_fail_reload(page, appliances):
    """Hold a pre-submit snapshot and fail only the forced read after acceptance."""
    deferred = []

    def intercept(route):
        if not deferred:
            response = route.fetch()
            deferred.append((route, response))
            page.evaluate("document.documentElement.dataset.taskRead = 'held'")
        else:
            route.fulfill(status=503)

    page.route(appliances, intercept)
    page.clock.fast_forward(10000)
    expect(page.locator("html")).to_have_attribute("data-task-read", "held")
    return deferred[0]


def test_readiness_recovers_when_another_browser_replaces_acknowledged_task(app_page):
    """Keep admission blocked until fresh task evidence proves the accepted task was replaced."""
    page, url, headers, entity, now = _open_configured_washer_task(app_page)
    appliances = url + "/v1/appliances"

    def submit_external_task(request_id, *, hours=6):
        """Create a replacement through the same durable API used by a second browser."""
        response = page.request.post(
            appliances + "/tasks",
            headers=headers,
            data={
                "entity_id": entity,
                "request_id": request_id,
                "ready_at": now.isoformat(),
                "deadline": (now + timedelta(hours=hours)).isoformat(),
            },
        )
        assert response.ok, response.text()
        return response.json()["result"]["id"]

    card = page.locator("[data-appliance-entity]")
    expect(card).to_contain_text("Task: None")
    draft = (now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
    deadline = card.get_by_label("Finish before (Home Assistant time)")
    deadline.fill(draft)
    submit = card.get_by_role("button", name="Appliance is ready", exact=True)
    older = submit_external_task("older-readiness")
    assert page.request.post(
        appliances + "/cancel", headers=headers, data={"entity_id": entity, "task_id": older}
    ).ok
    known = page.request.get(appliances, headers=headers).json()
    page.clock.fast_forward(10000)
    expect(card).to_contain_text("Task: cancelled")
    task_times = card.get_by_text("Finish before:", exact=False)
    known_times = task_times.inner_text()

    unseen = submit_external_task("unseen", hours=7)
    assert page.request.post(
        appliances + "/cancel", headers=headers, data={"entity_id": entity, "task_id": unseen}
    ).ok
    writes = _track_appliance_settings_writes(page, url)
    delayed, previous = _hold_read_before_ready_and_fail_reload(page, appliances)
    with page.expect_response(appliances + "/tasks") as accepted:
        submit.click()
    own_task = accepted.value.json()["result"]["id"]
    expect(page.locator("#status")).to_contain_text("Appliance information could not be loaded")
    delayed.fulfill(response=previous)
    page.unroute(appliances)
    expect(task_times).not_to_have_text(known_times)
    expect(submit).to_be_disabled()
    page.route(appliances, lambda route: route.fulfill(json=known))
    page.clock.fast_forward(10000)
    expect(task_times).to_have_text(known_times)
    expect(submit).to_be_disabled()
    known["devices"][0]["task"] = None
    page.clock.fast_forward(10000)
    expect(card).to_contain_text("Task: None")
    expect(submit).to_be_disabled()
    page.unroute(appliances)

    assert page.request.post(
        appliances + "/cancel", headers=headers, data={"entity_id": entity, "task_id": own_task}
    ).ok
    replacement = submit_external_task("replacement")
    page.clock.fast_forward(10000)
    expect(card).to_contain_text("Task: pending")
    expect(submit).to_be_disabled()
    card.get_by_role("button", name="Cancel planning", exact=True).click()
    dialog = page.get_by_role("alertdialog", name="Cancel appliance planning?", exact=True)
    page.route(appliances, lambda route: route.fulfill(status=503))
    with (
        page.expect_response(appliances + "/cancel") as cancelled,
        page.expect_response(appliances) as failed_reload,
    ):
        dialog.get_by_role("button", name="Cancel planning", exact=True).click()
    assert cancelled.value.request.post_data_json["task_id"] == replacement
    assert cancelled.value.json()["result"]["status"] == "cancelled"
    assert failed_reload.value.status == 503
    expect(page.locator("#status")).to_contain_text("Appliance information could not be loaded")
    page.unroute(appliances)
    page.clock.fast_forward(10000)
    expect(card).to_contain_text("Task: cancelled")
    expect(submit).to_be_enabled()
    expect(deadline).to_have_value(draft)
    assert writes == ["/v1/appliances/tasks", "/v1/appliances/cancel"]


def test_grouped_settings_admit_readiness_then_poll_and_cancel(app_page):
    """Follow one persisted profile and task from Settings to the open Planning card."""
    page, url = app_page
    headers, source = _publish_refinement_washer_sources(page, url)
    entity = source["entity_id"]
    open_appliance_view(page, url, "/appliance-settings")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    page.get_by_label("Allow shifting complete cycles", exact=True).check()
    page.get_by_label("Duration (minutes)", exact=True).fill("90")
    page.get_by_label("Energy consumption (kWh)", exact=True).fill("0.4")
    writes = _track_appliance_settings_writes(page, url)
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_have_text("All changes saved.")
    assert writes == ["/v1/appliances/settings"]
    [saved] = page.request.get(url + "/v1/appliances", headers=headers).json()["devices"]
    assert saved["shiftable"] is True
    assert saved["manual_profile"] == {"duration_minutes": 90, "energy_kwh": 0.4}

    now = datetime.now(UTC)
    page.clock.install(time=now)
    open_appliance_view(page, url, "/appliances")
    card = page.locator("[data-appliance-entity]")
    expect(card).to_contain_text("Average cycle: 0.40 kWh, 90 minutes.")
    submit = card.get_by_role("button", name="Appliance is ready", exact=True)
    expect(submit).to_be_enabled()
    draft = (now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
    deadline = card.get_by_label("Finish before (Home Assistant time)")
    deadline.fill(draft)
    submission = page.request.post(
        url + "/v1/appliances/tasks",
        headers=headers,
        data={
            "entity_id": entity,
            "request_id": "readiness-from-grouped-authority",
            "ready_at": now.isoformat(),
            "deadline": (now + timedelta(hours=6)).isoformat(),
        },
    )
    assert submission.ok, submission.text()
    task = submission.json()["result"]
    assert task["profile"] == saved["profile"]
    with page.expect_response(url + "/v1/appliances") as response:
        page.clock.fast_forward(10000)
    assert response.value.json()["devices"][0]["task"]["id"] == task["id"]
    expect(card).to_contain_text("Task: pending")
    expect(submit).to_be_disabled()
    expect(deadline).to_have_value(draft)
    assert writes == ["/v1/appliances/settings"]
    card.screenshot(path=f"results/ci/grouped-appliance-task-{page.viewport_size['width']}.png")

    card.get_by_role("button", name="Cancel planning", exact=True).click()
    dialog = page.get_by_role("alertdialog", name="Cancel appliance planning?", exact=True)
    with page.expect_response("**/v1/appliances/cancel") as cancellation:
        dialog.get_by_role("button", name="Cancel planning", exact=True).click()
    assert cancellation.value.json()["result"]["id"] == task["id"]
    assert cancellation.value.json()["result"]["status"] == "cancelled"
    expect(card).to_contain_text("Task: cancelled")
    assert writes == ["/v1/appliances/settings", "/v1/appliances/cancel"]
