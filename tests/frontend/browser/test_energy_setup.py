"""Verify Energy setup recovery through the real wizard and catalogue API."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, discover

MY_ENERGY_SETTINGS = "https://my.home-assistant.io/redirect/config_energy/"


def _publish_incomplete_energy(page, url):
    """Provide one affected grid connection and two separately measured batteries."""
    catalogue = discover(page, url, devices=True, publish=False)
    batteries = catalogue["suggestions"]["batteries"]
    batteries[0].update(soc_entity=None, capacity_kwh=None)
    batteries[1].update(power_entity=None)
    names = {"sensor.discharge0": "Workshop battery", "sensor.discharge1": "Garage battery"}
    for entity in catalogue["entities"]:
        if entity["entity_id"] in names:
            entity["energy_name"] = names[entity["entity_id"]]
    catalogue["suggestions"].update(grid_power=None, grid_power_entities=[])
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=catalogue).ok


def _open_energy_help(app_page, version):
    page, url = app_page
    _publish_incomplete_energy(page, url)
    page.add_init_script(
        f"""document.addEventListener('DOMContentLoaded', () => {{
            const host = document.createElement('home-assistant');
            host.hass = {{config: {{version: {version!r}}}}};
            document.body.append(host);
        }});"""
    )
    page.reload()
    return page.get_by_role("region", name="Home Assistant Energy settings")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize(
    ("version", "destination"),
    [("2026.11.0", "/config/energy"), ("", MY_ENERGY_SETTINGS)],
)
def test_energy_setup_uses_general_link_without_a_known_battery_editor(
    app_page, version, destination
):
    """Old and unidentified hosts can still open the Energy settings page."""
    help_panel = _open_energy_help(app_page, version)
    expect(help_panel.get_by_role("link")).to_have_attribute("href", destination)
    expect(help_panel.get_by_role("listitem").get_by_role("link")).to_have_count(0)


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_energy_setup_opens_the_selected_battery_without_leaving_setup(app_page):
    """The supported editor opens the chosen entry in a second tab."""
    page, _ = app_page
    help_panel = _open_energy_help(app_page, "2026.12.1")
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
    ).to_have_attribute("href", "/config/energy")
    for name, meter in (("Workshop battery", "discharge0"), ("Garage battery", "discharge1")):
        expect(help_panel.get_by_role("link", name=name)).to_have_attribute(
            "href", f"/config/energy/electricity/battery/sensor.{meter}"
        )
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
