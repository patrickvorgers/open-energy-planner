"""Exercise clustered daily appliance learning through the real Activity page."""

from datetime import UTC, datetime, timedelta

from playwright.sync_api import expect

from tests.app.appliance.raw_support import raw_trace, retime_raw_trace
from tests.frontend.browser.appliance_settings_fixture import (
    open_appliance_view,
    publish_cycle_sources,
)
from tests.frontend.browser.helpers import discover
from tests.frontend.browser.test_documentation_examples import capture


def _sources(page, url):
    """Select three distinct synthetic Energy source pairs through the real configuration API."""
    catalogue = discover(page, url, publish=False)
    sources = {}
    suggestions = []
    for name in ("Washer", "Dryer", "Dishwasher"):
        energy = f"sensor.example_{name.lower()}_energy"
        power = f"sensor.example_{name.lower()}_power"
        sources[energy] = power
        for entity, unit, kind, state_class in (
            (energy, "kWh", "energy", "total_increasing"),
            (power, "W", "power", "measurement"),
        ):
            catalogue["entities"].append(
                {
                    "entity_id": entity,
                    "name": name if kind == "energy" else name + " power",
                    "unit": unit,
                    "device_class": kind,
                    "state_class": state_class,
                    "device_id": "",
                }
            )
        suggestions.append({"entity_id": energy, "upstream": None, "power_entity": power})
    catalogue["suggestions"]["consumers"] = suggestions
    return sources, publish_cycle_sources(page, url, catalogue, sources, settings_view=True)


def _report(page, url, headers, sources):
    """Send routine live updates and grouped daily results through the actual API."""
    now = datetime.now(UTC)
    results = {}
    for index, (entity, power) in enumerate(sources.items()):
        frame = retime_raw_trace(raw_trace(completed=False), now - timedelta(seconds=1))
        frame.update(entity_id=entity, power_entity=power, observation_only=True)
        assert page.request.post(url + "/v1/appliances/raw_history", headers=headers, data=frame).ok
        if index != 1:
            for resolution in ("hour", "5minute"):
                payload = {
                    "entity_id": entity,
                    "power_entity": power,
                    "resolution": resolution,
                    "daily_until": now.isoformat(),
                    "rows": [],
                    "synthetic": True,
                }
                assert page.request.post(
                    url + "/v1/appliances/history", headers=headers, data=payload
                ).ok
        results[entity] = "failed" if index == 1 else "completed"
    assert page.request.post(
        url + "/v1/appliances/learning_round",
        headers=headers,
        data={"id": "2" * 32, "results": results},
    ).ok


def test_activity_shows_one_daily_learning_row_and_per_device_outcomes(app_page):
    """Show one daily result and its failed appliance while quiet live uploads add no rows."""
    page, url = app_page
    sources, headers = _sources(page, url)
    open_appliance_view(page, url, "/activity")
    _report(page, url, headers, sources)
    page.get_by_label("Activity type").select_option("history")
    rows = page.locator("#activity-list .activity-row")
    expect(rows).to_have_count(1)
    rows.first.locator("summary").click()
    expect(rows.first).to_contain_text("Learn appliance profiles")
    expect(rows.first).to_contain_text("Washer: Completed")
    expect(rows.first).to_contain_text("Dryer: Failed")
    expect(rows.first).to_contain_text("Dishwasher: Completed")
    capture(page, "daily-appliance-learning", 'section[aria-labelledby="history-heading"]')
    page.evaluate("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.reload()
    expect(rows.filter(has_text="Apparaatprofielen leren")).to_have_count(1)
    learning = rows.filter(has_text="Apparaatprofielen leren")
    learning.locator("summary").click()
    expect(learning).to_contain_text("Washer: Voltooid")
    expect(learning).to_contain_text("Dryer: Mislukt")
