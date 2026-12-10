"""Verify Energy setup recovery through the real wizard and catalogue API."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, discover

MY_ENERGY_SETTINGS = "https://my.home-assistant.io/redirect/config_energy/"


def _publish(page, url, catalogue):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=catalogue).ok


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("version", ["2026.11.0", "2026.12.1", "unknown"])
def test_energy_setup_lists_each_battery_and_checks_host_version(app_page, version):
    """Open the reported battery only on hosts with a direct editor."""
    page, url = app_page
    catalogue = discover(page, url, devices=True, publish=False)
    batteries = catalogue["suggestions"]["batteries"]
    batteries[0].update(soc_entity=None, capacity_kwh=None)
    batteries[1].update(power_entity=None)
    for entity in catalogue["entities"]:
        if entity["entity_id"] == "sensor.discharge0":
            entity["energy_name"] = "Workshop battery"
        elif entity["entity_id"] == "sensor.discharge1":
            entity["energy_name"] = "Garage battery"
    catalogue["suggestions"].update(grid_power=None, grid_power_entities=[])
    _publish(page, url, catalogue)
    if version != "unknown":
        page.add_init_script(
            f"""document.addEventListener('DOMContentLoaded', () => {{
                const host = document.createElement('home-assistant');
                host.hass = {{config: {{version: {version!r}}}}};
                document.body.append(host);
            }});"""
        )
    page.reload()
    help_panel = page.get_by_role("region", name="Home Assistant Energy settings")
    expect(help_panel.get_by_role("listitem")).to_have_text(
        [
            "Electricity grid: Net grid power sensor",
            (
                "Workshop battery: Battery state of charge sensor (%), "
                "Battery capacity (enter usable kWh manually)"
            ),
            "Garage battery: Battery power",
        ]
    )
    expect(
        help_panel.get_by_role("link", name="Open Home Assistant Energy settings")
    ).to_have_attribute("href", MY_ENERGY_SETTINGS if version == "unknown" else "/config/energy")
    for name, meter in (("Workshop battery", "discharge0"), ("Garage battery", "discharge1")):
        link = help_panel.get_by_role("link", name=name)
        if version == "2026.12.1":
            expect(link).to_have_attribute(
                "href", f"/config/energy/electricity/battery/sensor.{meter}"
            )
            expect(link).to_have_attribute("target", "_blank")
        else:
            expect(link).to_have_count(0)
    if version == "2026.12.1":
        help_panel.screenshot(path=f"results/ci/energy-setup-{page.viewport_size['width']}.png")
        page.context.route(
            "**/config/energy/electricity/battery/**",
            lambda route: route.fulfill(body="Home Assistant battery settings"),
        )
        with page.expect_popup() as new_tab:
            help_panel.get_by_role("link", name="Garage battery").click()
        battery_page = new_tab.value
        battery_page.wait_for_url("**/config/energy/electricity/battery/sensor.discharge1")
        expect(help_panel).to_be_visible()
        battery_page.close()
