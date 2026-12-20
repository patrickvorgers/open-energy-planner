"""Shared browser setup for the EV settings page and its synthetic Energy devices."""

import re
from contextlib import contextmanager

from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, assert_floating_save_bar, discover
from tests.frontend.browser.sensor_picker import pick_sensor


def open_vehicle_section(page, section):
    """Open one section through the selected vehicle's actual accordion control."""
    group = page.locator(f'#vehicles > section:visible > details[data-ev-section="{section}"]')
    if group.get_attribute("open") is None:
        group.locator(":scope > summary").click()
    expect(group).to_have_attribute("open", "")


def add_ev_appliance(page, kind, energy_entity=None):
    """Choose one typed EV draft through the shared Add action rather than editing every device at once."""
    page.get_by_role("button", name="Add vehicle or charge point", exact=True).click()
    dialog = page.get_by_role("dialog", name="Add vehicle or charge point", exact=True)
    dialog.get_by_role(
        "radio", name=re.compile("^Vehicle" if kind == "vehicle" else "^Charge point")
    ).check()
    dialog.get_by_role("button", name="Continue", exact=True).click()
    if kind == "point":
        sources = page.get_by_role("dialog", name="Add charge point", exact=True)
        choice = (
            sources.locator(f'button.source-choice[title="{energy_entity}"]')
            if energy_entity
            else sources.locator("button.source-choice:enabled").first
        )
        choice.click()


@contextmanager
def complete_ev_source_refresh(app_page, catalogue):
    """Answer the refresh triggered by an EV editor action using the supplied Home Assistant data."""
    page, url = app_page
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.endswith("/v1/ha/source-choices/ev")
        )
    ) as pending:
        yield
    response = page.request.post(
        url + "/v1/ha/source-choices",
        headers={"Authorization": "Bearer " + TOKEN},
        data={"scope": "ev", "id": pending.value.json()["id"], "page": catalogue},
    )
    assert response.ok and response.json()["accepted"]
    expect(page.locator("#status")).to_contain_text("sources refreshed")


def discover_charging_sources(page, url, *, country="NL"):
    """Expose one Energy-owned charge point and two vehicle SoC sources through the normal API."""
    body = discover(page, url, history=True, country=country)
    for entity, name, unit, kind, state_class in (
        ("sensor.charger_energy", "Wallbox", "kWh", "energy", "total_increasing"),
        ("sensor.charger_power", "Wallbox power", "W", "power", "measurement"),
        ("binary_sensor.charger_connected", "Vehicle connected", "", "plug", ""),
    ):
        body["entities"].append(
            {
                "entity_id": entity,
                "name": name,
                "device_name": name,
                "unit": unit,
                "device_class": kind,
                "state_class": state_class,
                "device_id": "",
            }
        )
    body["suggestions"]["consumers"] = [
        {
            "entity_id": "sensor.charger_energy",
            "power_entity": "sensor.charger_power",
            "upstream": None,
        }
    ]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok


def save_ev_settings_with_typed_sources(app_page):
    """Configure two compatible cars and one Energy-owned charge point through the editor."""
    page, url = app_page
    discover_charging_sources(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert_floating_save_bar(page)
    for index in range(2):
        add_ev_appliance(page, "vehicle")
        card = page.locator("#vehicles > section").nth(index)
        pick_sensor(
            page,
            "Vehicle state of charge",
            f"sensor.soc{index}",
            container=card,
            search=f"sensor.soc{index}",
        )
        assert "wrong_soc" not in card.locator('[data-field="soc_entity"]').inner_text()
        card.locator('[data-field="capacity_kwh"]').fill("60" if index == 0 else "40")
        card.locator('[data-field="maximum_w"]').fill("11" if index == 0 else "7.4")
        page.get_by_role("button", name="Save settings", exact=True).click()
        expect(page.locator("#dirty")).to_have_text("All changes saved.")
    add_ev_appliance(page, "point")
    point = page.locator("#points > section")
    pick_sensor(
        page,
        "Vehicle connected",
        "binary_sensor.charger_connected",
        container=point,
        search="binary_sensor.charger_connected",
    )
    point.locator('[data-field="control"]').select_option("variable")
    point.locator('[data-field="minimum_w"]').fill("1.4")
    point.locator('[data-field="maximum_w"]').fill("22")
    for checkbox in (
        point.get_by_role("group", name="Allowed vehicles").get_by_role("checkbox").all()
    ):
        checkbox.check()
    page.get_by_role("button", name="Save settings", exact=True).click()
    expect(page.locator("#dirty")).to_have_text("All changes saved.")
    assert page.locator("#vehicles > section").count() == 2
    assert page.locator("#points > section").count() == 1
    headers = {"Authorization": f"Bearer {TOKEN}"}
    saved = page.request.get(url + "/v1/ev", headers=headers).json()
    assert len(saved["vehicles"]) == 2
    assert len(saved["points"][0]["vehicle_ids"]) == 2
    assert [vehicle["maximum_w"] for vehicle in saved["vehicles"]] == [11000, 7400]
    assert saved["points"][0]["minimum_w"] == 1400
    assert saved["points"][0]["maximum_w"] == 22000
    return saved
