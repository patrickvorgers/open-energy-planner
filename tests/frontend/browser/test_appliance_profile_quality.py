"""Representative complete cycles distinguish statistical estimates from followed measured profiles."""

from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest
from playwright.sync_api import expect

from tests.app.appliance.support import ENTITY, POWER
from tests.frontend.browser.helpers import TOKEN, discover


@pytest.mark.parametrize(
    "statistical,app_site",
    [(False, "appliance_quality_observed"), (True, "appliance_quality_statistics")],
    indirect=["app_site"],
)
@pytest.mark.parametrize(
    "app_page", [{"width": 1280, "height": 1000}, {"width": 390, "height": 844}], indirect=True
)
def test_profile_quality_explains_full_cycle_on_desktop_and_mobile(app_page, app_site, statistical):
    """Actual charts show the complete wash and pause with honest provenance after storage restart."""
    page, url = app_page
    connect_profile(page, url)
    expect(page.locator("#cycle-charts")).to_be_visible()
    page.wait_for_function("""() => ['cycle-chart', 'cycle-energy-chart'].every(id => {
        const chart = Chart.getChart(id), meta = chart?.getDatasetMeta(0);
        return meta?.data.length && meta.data.every((element, index) => Math.abs(element.y - chart.scales.y.getPixelForValue(meta._parsed[index].y)) < .1);
    })""")
    page.screenshot(
        path=f"results/ci/cycle-layout-{'statistics' if statistical else 'observed'}-{page.viewport_size['width']}.png",
        full_page=True,
    )
    history = page.locator("#profile-history")
    statistical_provenance = "Provisional statistical profile"
    observed_provenance = "Continuously followed profile"
    expect(history).to_contain_text(statistical_provenance if statistical else observed_provenance)
    expect(history).not_to_contain_text(
        observed_provenance if statistical else statistical_provenance
    )
    if not statistical:
        # Eighteen five-minute phases total 11800 W, plus a 900-W lift lasting twenty seconds.
        energy_total = page.evaluate(
            "Chart.getChart('cycle-energy-chart').data.datasets[0].data.reduce((total, value) => total + value, 0)"
        )
        assert energy_total == pytest.approx(593 / 600, abs=0.001)
        expect(page.locator("#profile-evidence")).to_contain_text("Cycle time: 90 minutes")
        learned_power = page.evaluate("Chart.getChart('cycle-chart').data.datasets[0].data")
        assert learned_power[-1]["x"] == 90
        pauses = [
            (phase["x"], following["x"])
            for phase, following in pairwise(learned_power)
            if phase["y"] == 0
        ]
        assert pauses == [(40, 45), (45, 50), (50, 55)]
        assert sum(end - start for start, end in pauses) == 15
    page.wait_for_function("""() => ['cycle-chart', 'cycle-energy-chart'].every(id => {
        const chart = Chart.getChart(id), meta = chart.getDatasetMeta(0);
        return meta.data.every((element, index) => Math.abs(element.y - chart.scales.y.getPixelForValue(meta._parsed[index].y)) < .1);
    })""")
    page.screenshot(
        path=f"results/ci/cycle-quality-{'statistics' if statistical else 'observed'}-{page.viewport_size['width']}.png",
        full_page=True,
    )


@pytest.mark.parametrize("app_site", ["appliance_quality_legacy"], indirect=True)
@pytest.mark.parametrize(
    "app_page", [{"width": 1280, "height": 1000}, {"width": 390, "height": 844}], indirect=True
)
def test_legacy_counter_only_profile_does_not_claim_interval_mean_power(app_page, app_site):
    """A retained quarter-hour counter archive reaches the actual UI after refinement and restart."""
    page, url = app_page
    connect_profile(page, url)
    response = page.request.get(
        url + "/v1/appliances", headers={"Authorization": "Bearer " + TOKEN}
    )
    assert response.ok
    device = next(row for row in response.json()["devices"] if row["entity_id"] == ENTITY)
    assert device["profile_basis"] == "statistics"
    assert device["profile"]["phase_seconds"] == 900
    expect(page.locator("#profile-evidence")).to_contain_text("Energy: 0.50 kWh")
    expect(page.locator("#profile-evidence")).to_contain_text("Cycle time: 60 minutes")
    expect(page.locator("#profile-history")).to_contain_text("Provisional statistical profile")
    expect(page.locator("#profile-history")).not_to_contain_text("Five-minute mean power")


def connect_profile(page, url):
    """Publish synthetic Energy entities and connect the real appliance page."""
    catalogue = discover(page, url, publish=False)
    catalogue["entities"].extend(
        {
            "entity_id": entity,
            "name": name,
            "unit": unit,
            "device_class": kind,
            "state_class": state_class,
            "device_id": "",
        }
        for entity, name, unit, kind, state_class in (
            (ENTITY, "Synthetic washer", "kWh", "energy", "total_increasing"),
            (POWER, "Synthetic washer power", "W", "power", "measurement"),
        )
    )
    catalogue["suggestions"]["consumers"] = [
        {"entity_id": ENTITY, "upstream": None, "power_entity": POWER}
    ]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": "Bearer " + TOKEN}, data=catalogue
    ).ok
    page.goto(url + "/appliance-cycles")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()


def appliance_mutation(page, url, operation, payload):
    """Use the real authenticated service and assert a successful durable mutation."""
    response = page.request.post(
        f"{url}/v1/appliances/{operation}",
        headers={"Authorization": "Bearer " + TOKEN},
        data=payload,
    )
    assert response.ok, response.text()
    return response.json()["result"]


@pytest.mark.parametrize("app_site", ["appliance_quality_observed"], indirect=True)
def test_current_task_cancellation_keeps_followed_archive_after_obsolete_poll(app_page):
    """A real cancellation and task archive remain visible after an older poll fails."""
    page, url = app_page
    page.clock.install()
    connect_profile(page, url)
    expect(page.locator("#profile-history")).to_contain_text("Continuously followed profile")
    archive_rows = page.locator("#detected-cycles > li").all_inner_texts()

    appliance_mutation(page, url, "device", {"entity_id": ENTITY, "shiftable": True})
    now = datetime.now(UTC)
    payload = {
        "entity_id": ENTITY,
        "request_id": "synthetic-browser-archive",
        "ready_at": now.isoformat(),
        "deadline": (now + timedelta(hours=4)).isoformat(),
    }
    task = appliance_mutation(page, url, "tasks", payload)
    page.goto(url + "/appliances")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    card = page.locator(f'[data-appliance-entity="{ENTITY}"]')
    expect(card).to_contain_text("Task: pending")
    connected = page.locator("#status").inner_text()
    held = []

    def hold_poll(route):
        """Hold only the old read. The cancellation and new projection use the production API."""
        held.append(route)
        page.evaluate("document.documentElement.dataset.heldAppliancePoll = 'yes'")

    page.route("**/v1/appliances", hold_poll, times=1)
    page.clock.fast_forward(10000)
    expect(page.locator("html")).to_have_attribute("data-held-appliance-poll", "yes")
    card.get_by_role("button", name="Cancel planning", exact=True).click()
    confirmation = page.get_by_role("alertdialog", name="Cancel appliance planning?", exact=True)
    with page.expect_response("**/v1/appliances/cancel") as cancellation:
        confirmation.get_by_role("button", name="Cancel planning", exact=True).click()
    assert cancellation.value.ok
    expect(card).to_contain_text("Task: cancelled")

    page.evaluate("delete document.documentElement.dataset.heldAppliancePoll")
    page.route("**/v1/appliances", hold_poll, times=1)
    with page.expect_response(lambda response: response.status == 503):
        held[0].fulfill(status=503, body="synthetic-obsolete-refresh")
    page.clock.fast_forward(10000)
    expect(page.locator("html")).to_have_attribute("data-held-appliance-poll", "yes")
    expect(page.locator("#status")).to_have_text(connected)
    expect(card).to_contain_text("Task: cancelled")
    held[1].continue_()

    replacement = appliance_mutation(
        page, url, "tasks", {**payload, "request_id": "synthetic-replacement"}
    )
    archived = appliance_mutation(page, url, "tasks", payload)
    assert replacement["id"] != task["id"]
    assert archived["id"] == task["id"] and archived["status"] == "cancelled"
    card.get_by_role("link", name="View cycle insights", exact=True).click()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#profile-history")).to_contain_text("Continuously followed profile")
    assert page.locator("#detected-cycles > li").all_inner_texts() == archive_rows
