"""Shared sensor chooser navigation, search, current selection and cancellation."""

from pathlib import Path

from playwright.sync_api import expect

from tests.frontend.browser.ev_settings_fixture import add_ev_appliance, complete_ev_source_refresh
from tests.frontend.browser.helpers import TOKEN, discover
from tests.frontend.browser.sensor_picker import (
    choice_labels,
    choose_sensor_in_dialog,
    click_choice,
    expect_sensor,
    open_sensor_picker,
    sensor_labels,
)

SELECTED = "sensor.synthetic_family_soc"
OTHER = "sensor.synthetic_other_soc"


def _catalogue_with_two_cars(page, url):
    """Publish one integration with two cars and one compatible battery sensor each."""
    body = discover(page, url)
    for entity_id, device_id, device_name, sensor_name in (
        (SELECTED, "family-car", "Family car", "Battery level"),
        (OTHER, "other-car", "Other car", "Other battery"),
    ):
        body["entities"].append(
            {
                "entity_id": entity_id,
                "device_id": device_id,
                "device_name": device_name,
                "name": sensor_name,
                "unit": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "integration_id": "family-account",
                "integration_name": "Family account",
            }
        )
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    return body


def test_sensor_picker_navigates_searches_and_cancels_on_desktop_and_mobile(app_page):
    """The shared chooser drills down, highlights the current sensor and cancels without change."""
    page, url = app_page
    catalogue = _catalogue_with_two_cars(page, url)
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, catalogue):
        add_ev_appliance(page, "vehicle")
    expect_sensor(page, "Vehicle state of charge", "")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    use = dialog.get_by_role("button", name="Use sensor", exact=True)
    expect(use).to_be_disabled()
    assert choice_labels(dialog, "integration") == [
        "Family account",
        "Other Home Assistant sources",
    ]
    dialog.locator("button[data-integration] strong", has_text="Family account").click()
    assert choice_labels(dialog, "device") == ["Family car", "Other car"]
    expect(use).to_be_disabled()
    dialog.locator("button[data-device] strong", has_text="Family car").click()
    assert sensor_labels(dialog) == [["Battery level", SELECTED]]
    expect(use).to_be_enabled()
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=f"results/ci/sensor-picker-{page.viewport_size['width']}.png")
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_be_hidden()
    expect_sensor(page, "Vehicle state of charge", "")

    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    dialog.locator("#sensor-picker-search").fill("Other battery")
    choose_sensor_in_dialog(dialog, OTHER)
    expect_sensor(page, "Vehicle state of charge", OTHER)
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    selected = dialog.locator(f'button[data-sensor="{OTHER}"]')
    expect(selected).to_have_attribute("aria-pressed", "true")
    expect(selected).to_contain_text("Other car: Current choice")
    dialog.locator("#sensor-picker-search").fill("no matching name")
    expect(
        dialog.get_by_text("No matching sensors. Adjust your search.", exact=True)
    ).to_be_visible()
    dialog.locator("#sensor-picker-cancel").click()
    expect(dialog).to_be_hidden()
    expect_sensor(page, "Vehicle state of charge", OTHER)


def test_scrollable_integration_rows_keep_sensor_counts_inside_the_buttons(app_page):
    """Keep both text lines inside every integration row while the list scrolls."""
    page, url = app_page
    body = discover(page, url)
    for index in range(14):
        body["entities"].append(
            {
                "entity_id": f"sensor.synthetic_charge_{index}",
                "name": "Battery level",
                "unit": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "device_id": f"synthetic-device-{index}",
                "device_name": "Synthetic battery",
                "integration_id": f"synthetic-account-{index}",
                "integration_name": f"Synthetic integration {index + 1:02}",
            }
        )
    assert page.request.post(
        url + "/v1/ha/catalogue",
        headers={"Authorization": "Bearer " + TOKEN},
        data=body,
    ).ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    rows = dialog.locator("button[data-integration]")
    expect(rows.filter(has_text="Synthetic integration")).to_have_count(14)
    measurements = rows.filter(has_text="Synthetic integration").evaluate_all(
        """rows => rows.map(row => {
            const box = row.getBoundingClientRect();
            const title = row.querySelector("strong").getBoundingClientRect();
            const count = row.querySelector("small").getBoundingClientRect();
            return {
                titleInside: title.top >= box.top + 2,
                linesOrdered: title.bottom <= count.top,
                countInside: count.bottom <= box.bottom - 2,
                aligned: Math.abs(title.left - count.left) < 1,
            };
        })"""
    )
    assert all(all(row.values()) for row in measurements), measurements
    assert rows.last.evaluate(
        "row => row.parentElement.scrollHeight > row.parentElement.clientHeight"
    )
    if page.viewport_size["width"] > 760:
        rows.filter(has_text="Synthetic integration 01").click()
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    dialog.screenshot(path=f"results/ci/sensor-picker-alignment-{page.viewport_size['width']}.png")


def test_sensor_picker_scopes_sourceless_devices_to_their_integration(app_page):
    """Two integration domains without devices must not share one sensor list."""
    page, url = app_page
    body = discover(page, url)
    for entity_id, domain, display_name, sensor_name in (
        ("sensor.template_battery", "template", "Template", "Template battery"),
        ("sensor.derivative_battery", "derivative", "Derivative", "Derivative battery"),
    ):
        body["entities"].append(
            {
                "entity_id": entity_id,
                "device_id": "",
                "device_name": "",
                "name": sensor_name,
                "unit": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "integration_domain": domain,
                "integration_display_name": display_name,
            }
        )
    assert page.request.post(
        url + "/v1/ha/catalogue",
        headers={"Authorization": "Bearer " + TOKEN},
        data=body,
    ).ok
    page.goto(url + "/appliance-settings/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    with complete_ev_source_refresh(app_page, body):
        add_ev_appliance(page, "vehicle")
    _, dialog = open_sensor_picker(page, "Vehicle state of charge")
    click_choice(dialog, "integration", "Template")
    assert choice_labels(dialog, "device") == ["Sources without a Home Assistant device"]
    assert sensor_labels(dialog) == [["Template battery", "sensor.template_battery"]]
    dialog.locator("#sensor-picker-cancel").click()
    expect(dialog).to_be_hidden()


def test_sensor_picker_offers_home_assistant_source_refresh(app_page):
    """The shared chooser exposes a Home Assistant source refresh action."""
    from playwright.sync_api import expect

    page, url = app_page
    from tests.frontend.browser.helpers import connect, discover

    discover(page, url)
    connect(page)
    _, dialog = open_sensor_picker(page, "Island mode sensor")
    expect(
        dialog.get_by_role("button", name="Refresh Home Assistant sources", exact=True)
    ).to_be_visible()
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_be_hidden()
