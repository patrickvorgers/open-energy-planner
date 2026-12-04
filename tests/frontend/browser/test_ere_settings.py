"""Exercise the Dutch charge point ERE opt-in through the real EV settings and API."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from playwright.sync_api import expect

from open_energy_planner.appliances.ev.ere import MeterEvidence
from open_energy_planner.history.importer import EnergyEndpoint
from tests.frontend.browser.ev_settings_fixture import (
    discover_charging_sources,
    save_ev_settings_with_typed_sources,
)
from tests.frontend.browser.helpers import TOKEN


def test_dutch_ere_settings_use_the_existing_save_flow_and_hide_for_other_countries(app_page):
    """Persist the net rate and period, and hide both editor and status for a Belgian site."""
    page, url = app_page
    saved = save_ev_settings_with_typed_sources(app_page)
    section = page.get_by_role("group", name="Renewable charging credits (ERE)")
    status = page.locator("#ev-summary")
    expect(status.get_by_text("Off", exact=True)).to_be_visible()
    page.get_by_role("button", name="Edit settings", exact=True).click()
    section.get_by_role("checkbox", name="Include ERE in planning").check()
    javascript_errors = []
    page.on("pageerror", lambda error: javascript_errors.append(error.message))
    control = page.get_by_role("combobox", name="Control capability")
    control.select_option("on_off")
    expect(control).to_have_value("on_off")
    assert not javascript_errors
    expect(section.get_by_role("checkbox", name="Include ERE in planning")).to_be_checked()
    expect(section.get_by_role("spinbutton", name="Net compensation (EUR/kWh)")).to_have_value("")
    section.get_by_role("combobox", name="Booking period").select_option("year")
    section.get_by_role("spinbutton", name="Net compensation (EUR/kWh)").fill("0.083")
    with page.expect_request("**/v1/ev/configuration") as save_request:
        page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    expect(status.get_by_text("Calendar year", exact=True)).to_be_visible()
    expect(status.get_by_text("0.08 EUR/kWh", exact=True)).to_be_visible()
    expect(status.get_by_text("Waiting for matching Home Assistant meter history")).to_be_visible()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    configured = page.request.get(url + "/v1/ev", headers=headers).json()
    assert configured["points"][0]["ere"] == {"period": "year", "rate": 0.083}
    _assert_oversized_rate_preserves_booking(
        app_page, headers, save_request.value.post_data_json, configured
    )
    capture_meter_totals(page, saved["points"][0]["id"])
    discover_charging_sources(page, url, country="BE")
    page.reload()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.locator("#ev-device-select").select_option(saved["points"][0]["id"])
    expect(status.get_by_text("Renewable charging credits (ERE)")).to_have_count(0)
    page.get_by_role("button", name="Edit settings", exact=True).click()
    expect(section).to_have_count(0)
    current = page.request.get(url + "/v1/ev", headers=headers).json()
    invalid = page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={
            "configuration": {"vehicles": [], "points": [None]},
            "expected_version": current["configuration_version"],
        },
    )
    assert invalid.status == 400


def _assert_oversized_rate_preserves_booking(app_page, headers, payload, configured):
    """Keep the stored rate and show the ERE-specific message for oversized JSON integers."""
    page, url = app_page
    payload["expected_version"] = configured["configuration_version"]
    payload["configuration"]["points"][0]["ere"]["rate"] = 10**400
    # Send the JSON integer as text. JavaScript numbers cannot represent it exactly.
    rejected = page.request.post(
        url + "/v1/ev/configuration",
        headers={**headers, "Content-Type": "application/json"},
        data=json.dumps(payload),
    )
    assert rejected.status == 400
    assert rejected.text() == "Choose a booking period and enter a positive ERE rate in EUR per kWh"
    unchanged = page.request.get(url + "/v1/ev", headers=headers).json()
    assert unchanged["configuration_version"] == configured["configuration_version"]
    assert unchanged["points"][0]["ere"] == configured["points"][0]["ere"]


def capture_meter_totals(page, point_id):
    """Render a measured booking summary from known synthetic cumulative observations."""
    start = datetime(2025, 12, 31, 23, tzinfo=UTC)
    through = datetime(2026, 11, 24, 21, tzinfo=UTC)
    zone = "Europe/Amsterdam"
    opening = start - timedelta(hours=1)
    closing = through - timedelta(hours=1)
    evidence = MeterEvidence(
        {"period": "year", "rate": 0.083},
        zone,
        (point_id,),
        ((EnergyEndpoint(opening, 1400), EnergyEndpoint(closing, 3820)),),
        ((EnergyEndpoint(opening, 4500), EnergyEndpoint(closing, 6680)),),
    )

    booking = replace(evidence, overlapping_meters=True)

    def with_history(route):
        response = route.fetch()
        body = response.json()
        body["ere_booking"] = booking.summary(through)
        route.fulfill(response=response, json=body)

    page.route("**/v1/ev", with_history)
    page.get_by_role("button", name="Check saved settings").click()
    summary = page.locator("#ev-summary > section").filter(
        has_text="Renewable charging credits (ERE)"
    )
    expect(
        summary.get_by_text(
            "Use separate charge point and gross grid import meters in Home Assistant Energy."
        )
    ).to_be_visible()
    booking = evidence
    page.get_by_role("button", name="Check saved settings").click()
    expect(summary.get_by_text("2,420 kWh", exact=True)).to_be_visible()
    expect(summary.get_by_text("2,180 kWh", exact=True)).to_have_count(2)
    expect(summary.get_by_text("180.94 EUR", exact=True)).to_be_visible()
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    summary.evaluate("""(element) => {
        const toolbarBottom = document.querySelector(".settings-toolbar").getBoundingClientRect().bottom;
        window.scrollBy({top: element.getBoundingClientRect().top - toolbarBottom - 16, behavior: "instant"});
    }""")
    summary.screenshot(path=f"results/ci/ere-charge-point-{page.viewport_size['width']}.png")
    page.unroute("**/v1/ev", with_history)
