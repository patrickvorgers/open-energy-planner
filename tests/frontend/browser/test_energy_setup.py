"""Verify Energy setup recovery through the real wizard and catalogue API."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    connect,
    discover,
    edit_strategy,
    finish,
    grid,
    installation_area,
    open_primary_navigation,
    read_settings,
    sign_in,
    wait_for_product_reads,
)
from tests.frontend.browser.sensor_picker import (
    choose_sensor_in_dialog,
    clear_sensor,
    click_choice,
    expect_sensor,
    open_sensor_picker,
    pick_sensor,
)

MY_ENERGY_SETTINGS = "https://my.home-assistant.io/redirect/config_energy/"


def test_island_mode_settings_save_per_appliance_permission(app_page):
    """Offer only binary sensors and persist individual permission through the real setup wizard."""
    page, url = app_page
    page.clock.install()
    catalogue = discover(page, url, publish=False)
    catalogue["entities"].append(
        {
            "entity_id": "binary_sensor.island",
            "name": "Inverter island mode",
            "unit": "",
            "device_class": "",
            "state_class": "",
            "device_id": "",
        }
    )
    catalogue["suggestions"]["consumers"] = [
        {"entity_id": "sensor.shed", "upstream": None},
        {"entity_id": "sensor.roof", "upstream": None},
    ]
    next(entity for entity in catalogue["entities"] if entity["entity_id"] == "sensor.shed")[
        "name"
    ] = "Dishwasher"
    next(entity for entity in catalogue["entities"] if entity["entity_id"] == "sensor.roof")[
        "name"
    ] = "Dryer"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=catalogue).ok
    connect(page)
    expect_sensor(page, "Island mode sensor", "")
    expect(page.locator("#island-mode-settings legend")).to_have_text("Island mode")
    invert = page.get_by_role("checkbox", name="Invert island mode sensor", exact=True)
    expect(invert).to_be_visible()
    expect(invert).to_be_disabled()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/ha/source-choices/island")
        )
    ) as island_request:
        _, dialog = open_sensor_picker(page, "Island mode sensor")
    assert page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "island", "id": island_request.value.json()["id"], "page": catalogue},
    ).ok
    with page.expect_response(
        lambda response: (
            response.request.method == "GET"
            and response.url.endswith("/v1/ha/source-choices/island")
        )
    ):
        page.clock.fast_forward(1000)
    expect(dialog.locator("#sensor-picker-refresh-status")).to_be_empty()
    search = dialog.get_by_role("searchbox")
    search.fill("sensor.grid")
    expect(dialog.get_by_text("No matching sensors. Adjust your search.")).to_be_visible()
    search.fill("Inverter island mode")
    page.screenshot(path=f"results/ci/island-picker-{page.viewport_size['width']}.png")
    choose_sensor_in_dialog(dialog, "binary_sensor.island")
    clear_sensor(page, "Island mode sensor", "No island mode sensor")
    pick_sensor(page, "Island mode sensor", "binary_sensor.island", search="Inverter island mode")
    expect(page.get_by_role("checkbox", name="Allow starts in island mode")).to_have_count(0)
    expect(invert).to_be_visible()
    expect(invert).to_be_enabled()
    expect(invert).not_to_be_checked()
    settings = page.locator("#island-mode-settings")
    expect(settings).to_contain_text("On means island mode. Off means grid connected.")
    invert.check()
    expect(settings).to_contain_text("On means grid connected. Off means island mode.")
    settings.evaluate("(element) => element.scrollIntoView({block: 'center', behavior: 'instant'})")
    page.screenshot(path=f"results/ci/island-mode-{page.viewport_size['width']}.png")
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    installation = read_settings(page, url)["installation"]
    assert installation["island_mode_entity"] == "binary_sensor.island"
    assert installation["island_mode_inverted"] is True
    page.reload()
    connect(page)
    installation_area(page, 0)
    page.get_by_role("tab", name="Connection and household settings", exact=True).click()
    saved = page.get_by_role("tabpanel", name="Connection and household settings", exact=True)
    expect(saved).to_contain_text("binary_sensor.island")
    expect(saved).to_contain_text("Invert island mode sensor")
    expect(saved).to_contain_text("Enabled")
    page.get_by_role("button", name="Edit installation", exact=True).click()
    expect(
        saved.get_by_role("checkbox", name="Invert island mode sensor", exact=True)
    ).to_be_checked()
    expect(saved).to_contain_text("On means grid connected. Off means island mode.")
    expect(saved.get_by_text("Waiting for the island mode sensor", exact=True)).to_be_visible()
    _assert_island_sensor_status(page, url, headers, installation["version"])
    _assert_island_status_waits_for_matching_inversion(page, saved)
    _save_island_appliance_permission(page, url, headers)


def test_island_picker_loads_unconfigured_binary_sensors_on_demand(app_page):
    """Opening the island picker requests every binary sensor, including an MQTT inverter status."""
    page, url = app_page
    active = discover(page, url)
    candidates = deepcopy(active)
    candidates["entities"].append(
        {
            "entity_id": "binary_sensor.mqtt_grid_connected",
            "name": "Grid connected",
            "unit": "",
            "device_class": "connectivity",
            "state_class": "",
            "device_id": "deye-inverter",
            "device_name": "Deye",
            "integration_domain": "mqtt",
            "integration_display_name": "MQTT",
            "integration_id": "mqtt-deye",
            "integration_name": "Deye",
        }
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    connect(page)
    expect_sensor(page, "Island mode sensor", "")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/v1/ha/source-choices/island")
        )
    ) as pending:
        _, dialog = open_sensor_picker(page, "Island mode sensor")
    nonce = pending.value.json()["id"]
    expect(dialog.locator("#sensor-picker-refresh-status")).to_have_text(
        "Loading sensors from Home Assistant…"
    )
    result = page.request.post(
        url + "/v1/ha/source-choices",
        headers=headers,
        data={"scope": "island", "id": nonce, "page": candidates},
    )
    assert result.ok and result.json()["accepted"]
    expect(dialog.locator("#sensor-picker-refresh-status")).to_be_empty()
    dialog.locator("#sensor-picker-search").fill("Grid connected")
    click_choice(dialog, "integration", "MQTT")
    expect(
        dialog.locator('button[data-sensor="binary_sensor.mqtt_grid_connected"]')
    ).to_be_visible()
    page.screenshot(path=f"results/ci/island-picker-mqtt-{page.viewport_size['width']}.png")
    choose_sensor_in_dialog(dialog, "binary_sensor.mqtt_grid_connected")
    expect_sensor(page, "Island mode sensor", "binary_sensor.mqtt_grid_connected")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")


def _assert_island_sensor_status(page, url, headers, revision):
    """Refresh confirmed and unavailable evidence without reloading Installation."""
    saved = page.get_by_role("tabpanel", name="Connection and household settings", exact=True)
    for value, label in (
        (1, "Island mode active"),
        (None, "Island mode sensor unavailable. Still using island mode."),
        (0, "Grid connected"),
    ):
        now = datetime.now(UTC).isoformat()
        sample = {"observed_at": now, "reported_at": now, "timestamp_kind": "ha_report"}
        island = {"key": "grid.island_mode", "entity_id": "binary_sensor.island"}
        readings = [
            {**sample, "key": "grid.power", "entity_id": "sensor.grid", "value": 0, "unit": "W"}
        ]
        issues = []
        if value is None:
            issues.append({**island, "reason": "unavailable"})
        else:
            readings.append({**island, **sample, "value": value, "unit": "binary"})
        response = page.request.post(
            url + "/v1/observations",
            headers=headers,
            data={
                "config_revision": revision,
                "captured_at": now,
                "readings": readings,
                "issues": issues,
            },
        )
        assert response.ok
        wait_for_product_reads(page)
        with page.expect_response(lambda response: response.url.endswith("/v1/setup")):
            page.clock.fast_forward(31000)
        expect(saved.get_by_text(label, exact=True)).to_be_visible()


def _assert_island_status_waits_for_matching_inversion(page, saved):
    """Keep the saved status when another tab changes inversion without changing the sensor."""

    def changed_inversion(route):
        response = route.fetch()
        state = response.json()
        state["installation"]["island_mode_inverted"] = False
        state["island_mode_status"] = {"available": True, "confirmed": True}
        route.fulfill(response=response, json=state)

    page.route("**/v1/setup", changed_inversion)
    try:
        with page.expect_response(lambda response: response.url.endswith("/v1/setup")):
            page.clock.fast_forward(31000)
        expect(saved.get_by_text("Grid connected", exact=True)).to_be_visible()
        expect(saved.get_by_text("Island mode active", exact=True)).to_have_count(0)
    finally:
        page.unroute("**/v1/setup", changed_inversion)


def _save_island_appliance_permission(page, url, headers):
    """Select an Energy appliance and save its opt-in through its own versioned settings."""
    consumers = page.request.get(url + "/v1/consumers", headers=headers).json()
    response = page.request.put(
        url + "/v1/consumers",
        headers=headers,
        data={
            "expected_version": consumers["version"],
            "selected": [
                {"entity_id": "sensor.shed", "weather_sensitive": False},
                {"entity_id": "sensor.roof", "weather_sensitive": False},
            ],
        },
    )
    assert response.ok
    page.goto(url + "/appliance-settings")
    sign_in(page)
    selector = page.locator("#appliance-select")
    selector.select_option("sensor.shed")
    page.get_by_role("button", name="Edit appliance settings", exact=True).click()
    permission = page.get_by_role("checkbox", name="Allow starts in island mode", exact=True)
    expect(permission).to_have_attribute("data-field", "allow_island_start")
    expect(permission).not_to_be_checked()
    device_card = permission.locator("xpath=ancestor::fieldset")
    help = device_card.get_by_text(
        "Allow this device to be scheduled during island mode.", exact=True
    )
    expect(help).to_be_visible()
    expect(permission).to_have_attribute("aria-describedby", help.get_attribute("id"))
    page.get_by_role("checkbox", name="Allow shifting complete cycles", exact=True).check()
    permission.check()
    permission.evaluate(
        "(element) => element.scrollIntoView({block: 'center', behavior: 'instant'})"
    )
    page.screenshot(path=f"results/ci/island-device-{page.viewport_size['width']}.png")
    page.get_by_role("button", name="Save appliance settings", exact=True).click()
    expect(page.locator("#save-state")).to_contain_text("All changes saved")
    devices = page.request.get(url + "/v1/appliances", headers=headers).json()["devices"]
    confirmed = {row["entity_id"]: row for row in devices}
    assert confirmed["sensor.shed"]["allow_island_start"] is True
    assert not confirmed.get("sensor.roof", {}).get("allow_island_start")
    selector.select_option("sensor.roof")
    expect(permission).not_to_be_checked()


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
    return page.get_by_role("region", name="Complete your Energy settings")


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
    expect(help_panel.get_by_role("link", name="Edit battery", exact=False)).to_have_count(0)
    expect(help_panel).to_contain_text("Edit each listed battery under Home battery storage")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_energy_setup_opens_the_selected_battery_without_leaving_setup(app_page):
    """The supported editor opens the chosen entry in a second tab."""
    page, _ = app_page
    help_panel = _open_energy_help(app_page, "2026.12.1")
    sources = help_panel.locator("#energy-setup-fields > li")
    expect(sources).to_have_count(3)
    expect(sources.nth(0)).to_contain_text("measures live import and export in W or kW")
    workshop = sources.filter(has_text="Workshop battery")
    expect(workshop.get_by_role("listitem")).to_have_text(
        [
            "Under Battery state of charge sensor, select the sensor that reports how full the battery is in percent.",
            "Under Battery capacity, choose Enter manually and enter the total usable capacity in kWh.",
        ]
    )
    expect(sources.filter(has_text="Garage battery")).to_contain_text(
        "measures live charging and discharging power in W or kW"
    )
    expect(help_panel).to_contain_text("Save your changes in Home Assistant. Return to this tab")
    expect(help_panel.get_by_role("button", name="Refresh Home Assistant data")).to_be_enabled()
    expect(
        help_panel.get_by_role("link", name="Open Home Assistant Energy settings")
    ).to_have_attribute("href", "/config/energy")
    for name, meter in (("Workshop battery", "discharge0"), ("Garage battery", "discharge1")):
        expect(help_panel.get_by_role("link", name=f"Edit battery: {name}")).to_have_attribute(
            "href", f"/config/energy/electricity/battery/sensor.{meter}"
        )
    help_panel.screenshot(path=f"results/ci/energy-setup-{page.viewport_size['width']}.png")
    page.context.route(
        "**/config/energy/electricity/battery/**",
        lambda route: route.fulfill(body="Home Assistant battery settings"),
    )
    with page.expect_popup() as new_tab:
        help_panel.get_by_role("link", name="Edit battery: Garage battery").click()
    battery_page = new_tab.value
    battery_page.wait_for_url("**/config/energy/electricity/battery/sensor.discharge1")
    expect(help_panel).to_be_visible()
    battery_page.close()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_energy_setup_shows_refresh_failure_and_allows_retry(app_page):
    """A failed refresh leaves Energy help and an actionable status visible."""
    page, url = app_page
    panel = _open_energy_help(app_page, "2026.12.1")
    refresh = panel.get_by_role("button", name="Refresh Home Assistant data")
    refresh_route = "**/v1/setup?refresh=1"
    page.route(refresh_route, lambda route: route.fulfill(status=503, body="PRIVATE-SENTINEL"))
    refresh.click()
    status = page.get_by_role("status", name="Installation status")
    expect(status).to_have_text("Could not refresh Home Assistant data. Try again.")
    expect(refresh).to_be_enabled()
    page.unroute(refresh_route)

    with page.expect_response(lambda response: response.url.endswith("/v1/setup?refresh=1")):
        refresh.click()
    discover(page, url, devices=True)
    expect(panel).to_be_hidden()
    expect(page.get_by_role("button", name="Continue", exact=True)).to_be_enabled(timeout=12000)


def test_late_energy_refresh_cannot_hide_sign_in_after_other_tab_logs_out(app_page):
    """A read already in flight cannot apply a catalogue after the login view was cleared."""
    page, url = app_page
    _publish_incomplete_energy(page, url)
    sign_in(page)
    refresh = page.get_by_role("button", name="Refresh Home Assistant data")
    expect(refresh).to_be_visible()

    signer = page.context.new_page()
    signer.goto(url + "/quality")
    open_primary_navigation(signer)
    sign_out = signer.get_by_role("button", name="Sign out", exact=True)
    expect(sign_out).to_be_visible()

    held = []
    refresh_url = url + "/v1/setup?refresh=1"
    page.route(refresh_url, lambda route: held.append(route))
    page.evaluate("""() => {
        addEventListener('beforeunload', event => event.preventDefault());
    }""")
    with page.expect_request(refresh_url):
        refresh.click()
    discover(page, url, devices=True)
    latest = page.request.get(url + "/v1/setup", headers={"Authorization": f"Bearer {TOKEN}"})
    assert latest.ok

    with page.expect_event("dialog") as canceled_reload:
        sign_out.click()
    assert canceled_reload.value.type == "beforeunload"
    canceled_reload.value.dismiss()
    expect(page.locator("#connect")).to_be_visible()
    with page.expect_response(refresh_url):
        held[0].fulfill(response=latest)
    expect(refresh).to_be_enabled()
    expect(page.locator("#connect")).to_be_visible()


def test_reconnect_resumes_pending_catalogue_and_keeps_strategy_draft(app_page):
    """Reconnect checks for Home Assistant again while preserving an unsaved goal."""
    page, url = app_page
    sign_in(page)
    expect(page.locator("#status")).to_contain_text("Waiting for Home Assistant")
    edit_strategy(page)
    goal = page.locator("#strategy")
    expect(goal).to_have_value("minimize cost")
    goal.select_option("minimize consumption")

    signer = page.context.new_page()
    signer.goto(url + "/quality")
    open_primary_navigation(signer)
    sign_out = signer.get_by_role("button", name="Sign out", exact=True)
    with page.expect_event("dialog") as canceled_reload:
        sign_out.click()
    assert canceled_reload.value.type == "beforeunload"
    canceled_reload.value.dismiss()
    expect(page.locator("#connect")).to_be_visible()

    discover(page, url, devices=True)
    with page.expect_response(url + "/v1/setup", timeout=5000) as checked:
        sign_in(page)
    assert checked.value.ok
    expect(page.locator("#connect")).to_be_hidden()
    expect(goal).to_have_value("minimize consumption")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_energy_setup_cancels_stalled_refresh_and_unlocks_retry(app_page):
    """The recovery request has a deadline and returns control after cancellation."""
    page, _ = app_page
    panel = _open_energy_help(app_page, "2026.12.1")
    page.evaluate(
        """() => {
            const fetchNow = window.fetch, timeout = AbortSignal.timeout.bind(AbortSignal);
            AbortSignal.timeout = delay => {
                if (delay !== 65000) return timeout(delay);
                window.energyRefreshTimeout = delay;
                return timeout(100);
            };
            window.fetch = (input, options) => {
                if (!String(input).endsWith("/v1/setup?refresh=1")) return fetchNow(input, options);
                const signal = options.signal;
                return new Promise((resolve, reject) => {
                    signal.addEventListener("abort", () => {
                        window.energyRefreshAborted = true;
                        reject(signal.reason);
                    }, {once: true});
                });
            };
        }"""
    )
    refresh = panel.get_by_role("button", name="Refresh Home Assistant data")
    refresh.click()
    expect(page.get_by_role("status", name="Installation status")).to_contain_text("Try again")
    assert page.evaluate("window.energyRefreshTimeout") == 65000
    assert page.evaluate("window.energyRefreshAborted") is True
    expect(refresh).to_be_enabled()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_energy_setup_refresh_rechecks_readiness_with_unsaved_strategy(app_page):
    """The recovery refresh loads Energy while keeping a separate strategy draft."""
    page, url = app_page
    panel = _open_energy_help(app_page, "2026.12.1")
    edit_strategy(page)
    goal = page.locator("#strategy")
    expect(goal).to_have_value("minimize cost")
    goal.select_option("minimize consumption")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")

    with page.expect_response(lambda response: response.url.endswith("/v1/setup?refresh=1")):
        panel.get_by_role("button", name="Refresh Home Assistant data").click()
    discover(page, url, devices=True)
    expect(panel).to_be_hidden()
    expect(goal).to_have_value("minimize consumption")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    page.get_by_role("button", name="Back to setup", exact=True).click()
    expect(page.get_by_role("button", name="Continue", exact=True)).to_be_enabled(timeout=12000)


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_energy_recovery_does_not_wait_for_stalled_strategy_read(app_page):
    """Strategy recovery survives stalled pricing and a superseding installation save."""
    page, url = app_page
    panel = _open_energy_help(app_page, "2026.12.1")
    expect(page.locator("#strategy")).to_have_value("minimize cost")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.put(
        url + "/v1/strategy",
        headers=headers,
        data={"strategy": "minimize consumption", "expected_strategy": "minimize cost"},
    ).ok
    discover(page, url)
    page.route("**/v1/setup?refresh=1", lambda route: route.continue_(url=url + "/v1/setup"))
    page.clock.install()
    page.evaluate(
        """() => {
            const fetchNow = window.fetch;
            AbortSignal.timeout = delay => {
                const controller = new AbortController();
                setTimeout(() => controller.abort(), delay);
                return controller.signal;
            };
            window.fetch = (input, options) => {
                if (String(input).endsWith("/v1/setup?refresh=1")) {
                    window.energyRecoverySignal = options.signal;
                }
                if (window.energyRecoverySignal && String(input).endsWith("/v1/prices")) {
                    window.priceReadStalled = true;
                    return new Promise(() => {});
                }
                if (!String(input).endsWith("/v1/strategy") || !window.energyRecoverySignal
                    || window.allowStrategyRetry) {
                    return fetchNow(input, options);
                }
                window.strategyRecoverySignal ??= options.signal;
                window.heldStrategyReads = (window.heldStrategyReads ?? 0) + 1;
                return new Promise((resolve, reject) => {
                    window.releaseStrategyRead = () => resolve(fetchNow(input, options));
                    options.signal.addEventListener("abort", () => reject(options.signal.reason), {once: true});
                });
            };
        }"""
    )
    panel.get_by_role("button", name="Refresh Home Assistant data").click()
    expect(page.get_by_role("button", name="Continue", exact=True)).to_be_enabled()
    assert page.evaluate(
        "() => window.strategyRecoverySignal instanceof AbortSignal && "
        "window.strategyRecoverySignal !== window.energyRecoverySignal"
    )
    wait_for_product_reads(page)
    page.clock.fast_forward(66000)
    expect(page.locator("#strategy")).to_have_value("")
    assert page.evaluate("window.priceReadStalled") is True
    page.clock.fast_forward(31000)
    page.wait_for_function("() => window.heldStrategyReads === 2")
    page.get_by_role("button", name="Continue", exact=True).click()
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    with page.expect_response(lambda response: response.url.endswith("/v1/strategy")):
        page.evaluate("() => { window.releaseStrategyRead(); }")
    wait_for_product_reads(page)
    expect(page.locator("#strategy")).to_have_value("")
    page.evaluate("() => { window.allowStrategyRetry = true; }")
    with page.expect_response(lambda response: response.url.endswith("/v1/strategy")):
        page.clock.fast_forward(31000)
    expect(page.locator("#strategy")).to_have_value("minimize consumption")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_failed_passive_strategy_read_explains_retained_draft(app_page):
    """A failed background read explains which settings remain in the editor."""
    page, _ = app_page
    page.clock.install()
    _open_energy_help(app_page, "2026.12.1")
    edit_strategy(page)
    goal = page.locator("#strategy")
    goal.select_option("minimize consumption")
    wait_for_product_reads(page)
    page.route("**/v1/strategy", lambda route: route.fulfill(status=503))

    with page.expect_response(lambda response: response.url.endswith("/v1/strategy")):
        page.clock.fast_forward(31000)
    expect(page.locator("#strategy-status")).to_have_text(
        "Could not refresh the planning strategy. Your current settings and edits are retained."
    )
    expect(goal).to_have_value("minimize consumption")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
