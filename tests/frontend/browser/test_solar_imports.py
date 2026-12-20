"""Follow HA panel geometry through real setup without losing independent manual settings or drafts."""

from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    connect,
    discover,
    finish,
    grid,
    installation_area,
    read_settings,
    wait_for_product_reads,
)


def connect_solar_setup(page, url):
    """Open setup through standalone authentication or the already authenticated ingress session."""
    if "/api/hassio_ingress/" not in url:
        connect(page)
        return
    expect(page.locator("#installation-shell")).to_be_visible()
    if page.locator("#installation-wizard-actions").is_visible():
        expect(page.locator("#progress")).to_have_text("Stage 1 of 5")
        page.get_by_role("button", name="Continue", exact=True).click()


def _discover_prefilled_roof(page, url, body):
    """Register a Home Assistant roof with imported geometry and an explicit export meter."""
    incoming = next(
        entity for entity in body["entities"] if entity["entity_id"] == "sensor.incoming"
    )
    body["entities"].append({**incoming, "entity_id": "sensor.outgoing", "name": "Grid export"})
    body["suggestions"].update(
        solar=True,
        solar_sources=["sensor.roof"],
        grid_export="sensor.outgoing",
        terms=[
            {"entity_id": "sensor." + name, "sign": sign}
            for name, sign in (("incoming", 1), ("roof", 1), ("outgoing", -1))
        ],
        solar_configurations=[
            {
                "entity_id": "sensor.roof",
                "issue": None,
                "providers": [
                    {
                        "adapter": "forecast_solar",
                        "entry_id": "core",
                        "panels": [
                            {
                                "panel_id": "core.plane",
                                "capacity_w": 1000,
                                "azimuth": 205,
                                "tilt": 35,
                            }
                        ],
                        "inverter_limit_w": 5000,
                    }
                ],
            }
        ],
    )
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok


def _assert_unconfirmed_solar_save(page, url, failure):
    """Verify a failed write preserves the ratings and every prior saved revision."""
    source = page.locator("#solar-rows > fieldset").first
    save = page.get_by_role("button", name="Save installation", exact=True)
    state = page.locator("#installation-save-state")
    if failure == "unavailable":
        mode = "ingress" if "/api/hassio_ingress/" in url else "standalone"
        page.screenshot(
            path=f"results/ci/solar-new-source-{page.viewport_size['width']}-{mode}.png",
            full_page=True,
        )
    pattern = "**/v1/setup"
    before_attempt = read_settings(page, url)

    def fail_write(route):
        """Simulate storage or connection failure without changing the real reads."""
        if route.request.method != "PUT":
            route.continue_()
        elif failure == "unavailable":
            route.fulfill(status=503, body="Fixture storage unavailable")
        else:
            route.abort()

    page.route(pattern, fail_write)
    save.click()
    expect(state).to_contain_text("Save could not be confirmed")
    expect(state).to_contain_text("Unsaved changes")
    expect(save).to_be_enabled()
    expect(source.get_by_label("Inverter AC rating (kW)", exact=True)).to_have_value("3")
    unchanged = read_settings(page, url)
    for section in ("installation", "solar", "demand"):
        assert unchanged[section] == before_attempt[section]
    page.unroute(pattern, fail_write)


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
@pytest.mark.parametrize("failure", ["unavailable", "disconnected"])
def test_new_prefilled_solar_source_can_retry_a_failed_setup_save(app_page, failure):
    """Confirm a prefilled Energy source in one save and keep the draft after a failed request."""
    page, url = app_page
    body = discover(page, url)
    page.reload()
    connect_solar_setup(page, url)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    original = read_settings(page, url)
    assert original["solar"]["sources"] == []
    next(entity for entity in body["entities"] if entity["entity_id"] == "sensor.roof")[
        "device_class"
    ] = ""
    _discover_prefilled_roof(page, url, body)
    page.reload()
    connect_solar_setup(page, url)
    state = page.locator("#installation-save-state")
    expect(state).to_contain_text("Unsaved changes")
    expect(state).to_contain_text("Review and save new Home Assistant solar sources")
    installation_area(page, 1, edit=True)
    expect(state).to_contain_text("Unsaved changes")
    source = page.locator("#solar-rows > fieldset").first
    meter = source.get_by_label("Production energy sensor", exact=True)
    expect(meter).to_be_disabled()
    expect(meter.locator("option:checked")).to_have_text("roof (sensor.roof)")
    expect(source.get_by_label("Inverter AC rating (kW)", exact=True)).to_have_value("")
    source.get_by_label("Inverter AC rating (kW)", exact=True).fill("3")
    expect(source.get_by_label("Panel capacity (kWp)", exact=True)).to_have_value("1")
    save = page.get_by_role("button", name="Save installation", exact=True)
    expect(save).to_be_enabled()
    _assert_unconfirmed_solar_save(page, url, failure)
    pattern = "**/v1/setup"

    def pause_background_refresh(route):
        """Observe the rebuilt form before periodic metadata reads can relabel its fields."""
        if route.request.method == "GET":
            route.abort()
        else:
            route.continue_()

    page.route(pattern, pause_background_refresh)
    save.click()
    expect(state).to_contain_text("All changes saved")
    expect(meter.locator("option:checked")).to_have_text("roof (sensor.roof)")
    page.unroute(pattern, pause_background_refresh)
    saved = read_settings(page, url)
    assert saved["installation"]["grid_export_entity"] == "sensor.outgoing"
    assert len(saved["solar"]["sources"]) == 1
    assert saved["solar"]["sources"][0]["entity_id"] == "sensor.roof"
    assert saved["solar"]["sources"][0]["panels"][0]["azimuth"] == 205
    page.reload()
    connect_solar_setup(page, url)
    expect(state).to_contain_text("All changes saved")


def _publish_linked_roof(page, url):
    """Provide Home Assistant panels and return the shared mutable source and its refresh operation."""
    body = discover(page, url, devices=True)
    body["suggestions"]["batteries"] = []
    body["suggestions"]["soc"] = []
    body["suggestions"]["terms"] = [
        {"entity_id": "sensor." + name, "sign": sign}
        for name, sign in (("incoming", 1), ("roof", 1), ("shed", 1), ("outgoing", -1))
    ]
    providers = [
        {
            "adapter": "forecast_solar",
            "entry_id": "synthetic-roof",
            "inverter_limit_w": 9900,
            "panels": [
                {
                    "panel_id": "east",
                    "name": "East roof",
                    "capacity_w": 1500,
                    "azimuth": 100,
                    "tilt": 25,
                },
                {
                    "panel_id": "west",
                    "name": "West roof",
                    "capacity_w": 2200,
                    "azimuth": 280,
                    "tilt": 40,
                },
            ],
        }
    ]
    linked = {"entity_id": "sensor.roof", "providers": providers, "issue": None}
    body["suggestions"]["solar_configurations"] = [
        linked,
        {"entity_id": "sensor.shed", "providers": [], "issue": "solar_configuration_not_available"},
    ]

    def refresh():
        """Send real HA metadata, then let the normal read-only polling consume it."""
        response = page.request.post(
            url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
        )
        assert response.ok, response.text()
        # Clock jumps must not expire unfinished reads from the preceding phase.
        wait_for_product_reads(page)
        page.clock.fast_forward(31000)
        wait_for_product_reads(page)

    refresh()
    return providers, linked, refresh


def _save_linked_and_manual_roofs(page, url, providers):
    """Save Home Assistant and manual roofs together without replacing either source's ownership."""
    connect_solar_setup(page, url)
    grid(page)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    panels = source.locator(".solar-panel")
    angle = panels.first.get_by_label("Azimuth (° clockwise from north)", exact=True)
    expect(panels).to_have_count(2)
    expect(angle).to_have_value("100")
    expect(angle).to_be_disabled()
    expect(source.get_by_role("button", name="Add panel group", exact=True)).to_be_disabled()
    expect(
        panels.first.get_by_role("button", name="Remove panel group", exact=True)
    ).to_be_disabled()
    expect(source).to_contain_text("Managed by Home Assistant")
    rating = source.get_by_label("Inverter AC rating (kW)", exact=True)
    expect(rating).to_have_value("")
    expect(rating).to_be_enabled()
    rating.fill("2.9")
    page.locator("#installation-solar").select_option("1")
    manual = page.locator("#solar-rows > fieldset").nth(1)
    expect(manual).to_contain_text("Manual panel settings")
    manual.get_by_label("Panel capacity (kWp)", exact=True).fill("1")
    manual.get_by_label("Panel group name", exact=True).fill("Garden roof")
    manual.get_by_label("Direction shortcut", exact=True).select_option("45")
    expect(manual.get_by_label("Azimuth (° clockwise from north)", exact=True)).to_have_value("45")
    manual.get_by_label("Azimuth (° clockwise from north)", exact=True).fill("22.7")
    expect(manual.get_by_label("Direction shortcut", exact=True)).to_have_value("")
    manual.get_by_label("Inverter AC rating (kW)", exact=True).fill("2")
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["solar"]
    assert saved["sources"][0]["capacity_w"] == 3700
    assert saved["sources"][0]["ha_imports"] == providers
    assert saved["sources"][1]["panels"][0]["azimuth"] == 22.7
    return saved


def _assert_temporary_solar_notification(page, url):
    """Exercise the refresh notification's expiry and keyboard and pointer affordances."""
    wait_for_product_reads(page)
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    wait_for_product_reads(page)
    expiry_label = "Temporary notification. Disappears automatically after 5 minutes."
    banner = page.get_by_role("region", name="Notifications", exact=True)
    badge = banner.get_by_role("img", name=expiry_label, exact=True)
    expect(badge).to_have_text("5 min" + expiry_label)
    badge.focus()
    expect(badge.locator(".notification-expiry-tooltip")).to_be_visible()
    page.locator(".notification-toggle").click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    badge = popup.get_by_role("img", name=expiry_label, exact=True)
    expect(badge).to_be_visible()
    if page.viewport_size["width"] < 500:
        badge.tap()
        badge.dispatch_event("pointerleave", {"pointerType": "touch"})
        expect(badge.locator(".notification-expiry-tooltip")).to_be_visible()
        badge.tap()
        expect(badge.locator(".notification-expiry-tooltip")).to_be_hidden()
        badge.tap()
    else:
        badge.hover()
        badge.focus()
        badge.dispatch_event("pointerleave", {"pointerType": "mouse"})
        expect(badge.locator(".notification-expiry-tooltip")).to_be_visible()
        badge.dispatch_event("pointerenter", {"pointerType": "mouse"})
        popup.get_by_role("button", name="Close notifications", exact=True).focus()
    expect(badge.locator(".notification-expiry-tooltip")).to_be_visible()
    mode = "ingress" if "/api/hassio_ingress/" in url else "standalone"
    popup.screenshot(
        path=f"results/ci/solar-panel-notice-expiry-{page.viewport_size['width']}-{mode}.png"
    )
    badge.focus()
    badge.press("Escape")
    expect(badge.locator(".notification-expiry-tooltip")).to_be_hidden()
    expect(badge).to_be_focused()
    expect(popup).to_be_visible()
    popup.get_by_role("button", name="Close notifications", exact=True).click()


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
@pytest.mark.parametrize(
    "app_page",
    [
        {"width": 1440, "height": 1000},
        {"width": 768, "height": 1024},
        {"width": 390, "height": 844},
    ],
    indirect=True,
)
def test_solar_panels_follow_ha_without_losing_physical_drafts(app_page):
    """Retain HA panel drafts and expose temporary badges with touch, hover, focus and Escape."""
    page, url = app_page
    page.clock.install()
    providers, linked, refresh = _publish_linked_roof(page, url)
    saved = _save_linked_and_manual_roofs(page, url, providers)
    source = page.locator("#solar-rows > fieldset").first
    angle = source.locator(".solar-panel").first.get_by_label(
        "Azimuth (° clockwise from north)", exact=True
    )
    rating = source.get_by_label("Inverter AC rating (kW)", exact=True)
    installation_area(page, 1)
    page.locator("#installation-solar").select_option("0")
    providers[0]["panels"][0]["azimuth"] = 115
    refresh()
    expect(page.locator("#installation-summary")).to_contain_text("115")
    _assert_temporary_solar_notification(page, url)
    installation_area(page, 1, edit=True)
    expect(angle).to_have_value("115")
    expect(angle).to_be_disabled()
    rating.fill("3.1")
    providers[0]["panels"][0]["azimuth"] = 120
    refresh()
    expect(rating).to_have_value("3.1")
    expect(angle).to_have_value("115")
    expect(source).to_contain_text("Your draft is retained")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Reload before saving")
    expect(rating).to_have_value("3.1")
    page.get_by_role("button", name="Cancel", exact=True).click()
    installation_area(page, 1, edit=True)
    expect(angle).to_have_value("120")
    expect(rating).to_have_value("2.9")
    linked.update(issue="solar_configuration_incomplete", providers=[])
    refresh()
    expect(angle).to_have_value("120")
    expect(angle).to_be_disabled()
    expect(source).to_contain_text("Last accepted settings are retained")
    mode = "ingress" if "/api/hassio_ingress/" in url else "standalone"
    page.screenshot(
        path=f"results/ci/solar-follow-outage-{page.viewport_size['width']}-{mode}.png",
        full_page=True,
    )
    linked["issue"] = "solar_configuration_not_available"
    refresh()
    expect(angle).to_be_enabled()
    expect(angle).to_have_value("120")
    angle.fill("135")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("Reload before saving")
    expect(angle).to_have_value("135")
    page.get_by_role("button", name="Cancel", exact=True).click()
    installation_area(page, 1, edit=True)
    angle.fill("140")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    linked.update(issue=None, providers=providers)
    providers[0]["panels"][0]["azimuth"] = 85
    refresh()
    installation_area(page, 1, edit=True)
    expect(angle).to_have_value("85")
    expect(angle).to_be_disabled()
    expect(rating).to_have_value("2.9")
    assert read_settings(page, url)["solar"]["inverters"] == saved["inverters"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(
        path=f"results/ci/solar-follow-linked-{page.viewport_size['width']}-{mode}.png",
        full_page=True,
    )


def _refresh_catalogue_with_history(page, url, body, days, imported_kwh, produced_kwh):
    """Submit the accepted household history with the latest linked roof metadata."""
    end = int(datetime.now(UTC).timestamp()) // 86_400 * 86_400
    body["history"] = [
        {"entity_id": meter, "points": [[end - days * 86_400, 0], [end, total_kwh]]}
        for meter, total_kwh in (
            ("sensor.incoming", imported_kwh),
            ("sensor.roof", produced_kwh),
        )
    ]
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok
    wait_for_product_reads(page)
    page.clock.fast_forward(31_000)
    wait_for_product_reads(page)


def _assert_recovered_roof_can_save(
    page, url, recovered_link, body, proposal, angle, ownership, rating
):
    """Verify that unlinking or recovering Home Assistant ownership can be saved with the physical draft."""
    if recovered_link == "removed":
        proposal.update(issue="solar_configuration_not_available", providers=[])
        assert page.request.post(
            url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
        ).ok
        page.clock.fast_forward(31000)
        expect(angle).to_be_enabled()
        expect(ownership).to_contain_text("Manual panel settings")
        angle.fill("123")
        expect(rating).to_have_value("2.4")
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["solar"]
    assert saved["sources"][0]["capacity_w"] == 2800
    assert saved["sources"][0]["panels"][0]["azimuth"] == (
        123 if recovered_link == "removed" else 91
    )
    imports = saved["sources"][0]["ha_imports"]
    if recovered_link == "removed":
        assert imports == []
    else:
        assert len(imports) == 1 and imports[0]["entry_id"] == "synthetic-recovery"
        assert [
            (panel["capacity_w"], panel["azimuth"], panel["tilt"]) for panel in imports[0]["panels"]
        ] == [
            (1850, 91, 22),
            (950, 277, 37),
        ]
    assert saved["inverters"][0]["ac_limit_w"] == 2400
    assert saved["inverters"][0]["efficiency"] == 0.96
    assert not saved["inverters"][0].get("charge_stages")
    assert not saved["inverters"][0].get("discharge_stages")


def _discover_unreadable_link(page, url, issue="solar_configuration_incomplete"):
    """Publish a linked source before Home Assistant can read any panel geometry."""
    body = discover(page, url)
    body["suggestions"].update(
        solar=True,
        solar_sources=["sensor.roof"],
        terms=[
            {"entity_id": "sensor.incoming", "sign": 1},
            {"entity_id": "sensor.roof", "sign": 1},
        ],
        solar_configurations=[{"entity_id": "sensor.roof", "providers": [], "issue": issue}],
    )
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": f"Bearer {TOKEN}"}, data=body
    ).ok
    return body


def _assert_unreadable_roof_has_no_assumed_geometry(page, url, source):
    """Verify that unverified panel geometry stays blank and can be entered manually."""
    for label in ("Panel capacity (kWp)", "Azimuth (° clockwise from north)", "Tilt (°)"):
        expect(source.get_by_label(label, exact=True)).to_have_value("")
        expect(source.get_by_label(label, exact=True)).to_be_enabled()
    expect(source).to_contain_text("Enter the panel groups here")
    expect(source.get_by_label("Inverter AC rating (kW)", exact=True)).to_be_enabled()
    mode = "ingress" if "/api/hassio_ingress/" in url else "standalone"
    page.screenshot(
        path=f"results/ci/solar-follow-incomplete-{page.viewport_size['width']}-{mode}.png",
        full_page=True,
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
@pytest.mark.parametrize("recovered_link", ["linked", "removed"])
def test_first_unreadable_link_has_no_assumed_panel_geometry(app_page, recovered_link):
    """Refresh geometry and annual evidence together without overwriting the physical draft."""
    page, url = app_page
    page.clock.install()
    body = _discover_unreadable_link(page, url)
    page.reload()
    connect_solar_setup(page, url)
    grid(page)
    source = page.locator("#solar-rows > fieldset").first
    _assert_unreadable_roof_has_no_assumed_geometry(page, url, source)
    rating = source.get_by_label("Inverter AC rating (kW)", exact=True)
    rating.fill("2.4")
    expect(source.get_by_role("button", name="Edit conversion stages")).to_be_visible()
    facts = page.locator("#ha-installation-facts")
    expect(facts).not_to_contain_text("Annual household consumption")

    proposal = body["suggestions"]["solar_configurations"][0]
    proposal.update(
        issue=None,
        providers=[
            {
                "adapter": "forecast_solar",
                "entry_id": "synthetic-recovery",
                "panels": [
                    {"panel_id": "morning", "capacity_w": 1850, "azimuth": 82, "tilt": 22},
                    {"panel_id": "evening", "capacity_w": 950, "azimuth": 277, "tilt": 37},
                ],
            }
        ],
    )
    _refresh_catalogue_with_history(page, url, body, 365, 2500, 1150)
    panels = source.locator(".solar-panel")
    expect(panels).to_have_count(2)
    angle = panels.first.get_by_label("Azimuth (° clockwise from north)", exact=True)
    expect(angle).to_have_value("82")
    expect(angle).to_be_disabled()
    expect(rating).to_have_value("2.4")
    expect(facts).to_contain_text("3650 kWh/year. Measured over 365 complete days.")
    ownership = source.locator("[data-panel-ownership]")
    expect(ownership).to_contain_text("Managed by Home Assistant")
    expect(ownership).not_to_contain_text("Your draft is retained")
    assert read_settings(page, url)["solar"] is None
    proposal["providers"][0]["panels"][0]["azimuth"] = 91
    _refresh_catalogue_with_history(page, url, body, 180, 1700, 460)
    expect(angle).to_have_value("91")
    expect(rating).to_have_value("2.4")
    expect(facts).to_contain_text("4380 kWh/year. Extrapolated from 180 complete days")
    expect(facts).not_to_contain_text("Measured over 365 complete days")
    _assert_recovered_roof_can_save(
        page, url, recovered_link, body, proposal, angle, ownership, rating
    )


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
@pytest.mark.parametrize(
    "issue", ["solar_configuration_unsupported", "solar_configuration_incomplete"]
)
def test_unreadable_link_can_finish_wizard_with_manual_panels(app_page, issue):
    """Complete the wizard using explicit geometry while the forecast association remains selected."""
    page, url = app_page
    _discover_unreadable_link(page, url, issue)
    page.reload()
    connect_solar_setup(page, url)
    grid(page)
    source = page.locator("#solar-rows > fieldset").first
    _assert_unreadable_roof_has_no_assumed_geometry(page, url, source)
    if issue == "solar_configuration_unsupported":
        expect(source).to_contain_text("update or reload the integration if supported")
        mode = "ingress" if "/api/hassio_ingress/" in url else "standalone"
        source.locator("[data-panel-ownership]").evaluate(
            "(message) => message.scrollIntoView({block: 'center'})"
        )
        page.screenshot(
            path=f"results/ci/solar-unsupported-{page.viewport_size['width']}-{mode}.png"
        )
    else:
        expect(source).to_contain_text(
            "The linked forecast did not supply complete panel settings."
        )
    source.get_by_label("Panel capacity (kWp)", exact=True).fill("2.8")
    source.get_by_label("Azimuth (° clockwise from north)", exact=True).fill("123")
    source.get_by_label("Tilt (°)", exact=True).fill("22")
    source.get_by_label("Inverter AC rating (kW)", exact=True).fill("2.4")
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    saved = read_settings(page, url)["solar"]["sources"][0]
    assert saved["capacity_w"] == 2800
    assert saved["panels"][0]["azimuth"] == 123
    assert saved["panels"][0]["tilt"] == 22
    assert saved["ha_imports"] == []


def test_unsupported_schema_retains_saved_panels_and_offers_override(app_page):
    """Keep accepted geometry when the linked format changes and expose manual editing."""
    page, url = app_page
    page.clock.install()
    providers, linked, refresh = _publish_linked_roof(page, url)
    accepted = _save_linked_and_manual_roofs(page, url, providers)
    linked.update(issue="solar_configuration_unsupported", providers=[])
    refresh()
    assert read_settings(page, url)["solar"] == accepted
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    expect(source).to_contain_text("update or reload the integration if supported")
    expect(source).to_contain_text("Last accepted settings are retained.")
    angle = source.locator(".solar-panel").first.get_by_label(
        "Azimuth (° clockwise from north)", exact=True
    )
    expect(angle).to_have_value("100")
    expect(angle).to_be_disabled()
    source.locator("[data-panel-ownership]").evaluate(
        "(message) => message.scrollIntoView({block: 'center'})"
    )
    page.screenshot(path=f"results/ci/solar-retained-unsupported-{page.viewport_size['width']}.png")
    source.get_by_label("Use manual panel settings", exact=True).check()
    expect(angle).to_be_enabled()
    angle.fill("123")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["solar"]["sources"][0]
    assert saved["manual_panel_settings"] is True
    assert saved["panels"][0]["azimuth"] == 123
    assert saved["ha_imports"] == []


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_manual_panel_override_prefills_and_preserves_geometry(app_page):
    """Switch off HA following with the imported values, retain edits through refresh, then follow again."""
    page, url = app_page
    page.clock.install()
    providers, _, refresh = _publish_linked_roof(page, url)
    _save_linked_and_manual_roofs(page, url, providers)
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    source = page.locator("#solar-rows > fieldset").first
    control = source.get_by_label("Use manual panel settings", exact=True)
    angle = source.locator(".solar-panel").first.get_by_label(
        "Azimuth (° clockwise from north)", exact=True
    )
    expect(control).not_to_be_checked()
    expect(angle).to_be_disabled()
    control.check()
    expect(angle).to_be_enabled()
    expect(angle).to_have_value("100")
    angle.fill("123")
    mode = "ingress" if "/api/hassio_ingress/" in url else "standalone"
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=f"results/ci/solar-override-{page.viewport_size['width']}-{mode}.png", full_page=True
    )
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    saved = read_settings(page, url)["solar"]["sources"][0]
    assert saved["manual_panel_settings"] is True
    assert saved["panels"][0]["azimuth"] == 123
    assert saved["ha_imports"] == []
    providers[0]["panels"][0]["azimuth"] = 85
    refresh()
    installation_area(page, 1, edit=True)
    page.locator("#installation-solar").select_option("0")
    expect(control).to_be_checked()
    expect(angle).to_have_value("123")
    expect(angle).to_be_enabled()
    control.uncheck()
    expect(angle).to_have_value("85")
    expect(angle).to_be_disabled()
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
    followed = read_settings(page, url)["solar"]["sources"][0]
    assert not followed.get("manual_panel_settings", False)
    assert followed["panels"][0]["azimuth"] == 85
    assert followed["ha_imports"] == providers


def _persist_legacy_roof_configuration(page, url, geometry):
    """Store the fixture's exact roof geometry through the versioned solar endpoint."""
    body = discover(page, url)
    body["suggestions"].update(
        solar=True,
        solar_sources=["sensor.roof"],
        terms=[
            {"entity_id": "sensor.incoming", "sign": 1},
            {"entity_id": "sensor.roof", "sign": 1},
        ],
        solar_configurations=[
            {
                "entity_id": "sensor.roof",
                "providers": [],
                "issue": "solar_configuration_not_available",
            }
        ],
    )
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    initial = read_settings(page, url)["solar"]
    response = page.request.put(
        url + "/v1/solar",
        headers=headers,
        data={
            "sources": [
                {
                    "source_id": "roof",
                    "entity_id": "sensor.roof",
                    "inverter_id": "roof",
                    "tilt": 35,
                    **geometry,
                }
            ],
            "inverters": [
                {
                    "inverter_id": "roof",
                    "ac_limit_w": 3000,
                    "charge_stages": [{"power_w": 3000, "efficiency": 0.91}],
                    "discharge_stages": [{"power_w": 3000, "efficiency": 0.94}],
                }
            ],
            "expected_version": initial["version"] if initial else None,
        },
    )
    assert response.ok, response.text()
    original = read_settings(page, url)["solar"]
    return original


@pytest.mark.parametrize(
    "orientation,capacity_w,azimuth_degrees,explicit_panels,panel_name",
    [
        ("south", 1005, [180], False, ""),
        ("east-west", 2010, [90, 270], False, ""),
        ("south", 1005, [180], True, "  Forecast roof  "),
        ("south", 1005, [180], True, "Forecast\r\nroof"),
        ("south", 1005, [180], True, "Forecast\nroof"),
        ("south", 1005, [180], True, "Forecast\rroof"),
    ],
)
def test_unrelated_save_preserves_panel_watts_and_configuration_version(
    app_page, orientation, capacity_w, azimuth_degrees, explicit_panels, panel_name
):
    """Unchanged watt ratings and raw names survive the editor without drift or implicit legacy conversion."""
    page, url = app_page
    geometry = {"capacity_w": capacity_w, "orientation": orientation, "panels": []}
    if explicit_panels:
        geometry["panels"] = [
            {
                "panel_id": "exact",
                "name": panel_name,
                "capacity_w": 1005,
                "azimuth": 180,
                "tilt": 35,
            }
        ]
    original = _persist_legacy_roof_configuration(page, url, geometry)
    connect_solar_setup(page, url)
    grid(page)
    groups = page.locator("#solar-rows .solar-panel")
    expect(groups).to_have_count(len(azimuth_degrees))
    if explicit_panels:
        expect(groups.first.get_by_label("Panel group name", exact=True)).to_have_value(
            "Forecastroof" if "\n" in panel_name or "\r" in panel_name else panel_name
        )
    for index, azimuth in enumerate(azimuth_degrees):
        expect(groups.nth(index).get_by_label("Panel capacity (kWp)", exact=True)).to_have_value(
            "1.005"
        )
        expect(
            groups.nth(index).get_by_label("Azimuth (° clockwise from north)", exact=True)
        ).to_have_value(str(azimuth))
    page.get_by_role("button", name="Continue", exact=True).click()
    finish(page)
    assert read_settings(page, url)["solar"] == original
    if "\n" in panel_name or "\r" in panel_name:
        installation_area(page, 1, edit=True)
        shortcut = groups.first.get_by_label("Direction shortcut", exact=True)
        expect(shortcut).to_have_value("180")
        shortcut.select_option("")
        expect(page.locator("#installation-save-state")).not_to_contain_text("Unsaved changes")
        groups.first.get_by_label("Panel group name", exact=True).fill("Forecastroof")
        expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
        page.get_by_role("button", name="Save installation", exact=True).click()
        expect(page.locator("#installation-save-state")).to_contain_text("All changes saved")
        assert (
            read_settings(page, url)["solar"]["sources"][0]["panels"][0]["name"] == "Forecastroof"
        )


def test_solar_geometry_keeps_legacy_east_west_and_compass_boundaries(app_page):
    """Compass labels never alter degrees and the legacy east/west split retains two equal planes."""
    page, _url = app_page
    result = page.evaluate("""async () => {
        const {azimuthLabel, editableSolarPanels} = await import('./setup/solar-geometry.js');
        return {
            labels: [0, 205, 360, null].map(azimuthLabel),
            panels: editableSolarPanels({orientation: 'east-west', capacity_w: 3000, tilt: 35}),
        };
    }""")
    assert result["labels"] == [
        "0°: North",
        "205°: South-southwest",
        "360°: North",
        "Not configured",
    ]
    assert result["panels"] == [
        {"panel_id": "0", "name": "", "capacity_w": 1500, "azimuth": 90, "tilt": 35},
        {"panel_id": "1", "name": "", "capacity_w": 1500, "azimuth": 270, "tilt": 35},
    ]


def test_solar_accuracy_comparison_explains_current_source_and_matched_error(app_page):
    """Desktop/mobile show the selected source, common evidence window and per-candidate MAE without economic claims."""
    page, url = app_page
    page.route("**/v1/models", lambda route: route.fulfill(json={"models": [], "issue": None}))
    page.route(
        "**/v1/forecast-quality/days",
        lambda route: route.fulfill(
            json={
                "days": [],
                "next_before": None,
                "current_models": {
                    "solar": {
                        "configuration": {
                            "sources": [{"source_id": "roof", "entity_id": "sensor.roof"}]
                        },
                        "source_models": {"roof": "ha-production-v1"},
                        "source_names": {"roof": "South roof"},
                        "source_model_labels": {"roof": "Home Assistant solar production forecast"},
                        "calibration_status": {"roof": "waiting_for_accuracy_evidence"},
                        "source_selection": {
                            "roof": {
                                "requested": "automatic",
                                "active": "ha",
                                "complete_days": 3,
                                "required_days": 3,
                                "mae_kwh": {"pvwatts": 0.1, "ha": 0.04, "ml": 0.07},
                                "issue": None,
                            }
                        },
                    }
                },
            }
        ),
    )
    page.goto(url + "/quality")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    source = page.locator("#quality-models article").filter(has_text="South roof")
    page.get_by_role("button", name="Solar", exact=True).click()
    expect(page.get_by_role("button", name="Solar", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    page.get_by_label("Solar source", exact=True).select_option("roof")
    source.get_by_text("Current model and learning", exact=True).click()
    expect(source).to_contain_text("Forecast source: Automatic: Active: Home Assistant")
    expect(source).to_contain_text(
        "Forecasts saved before the measured day are compared on the same actual production hours."
    )
    expect(source).to_contain_text(
        "Historical forecast assessment can admit machine learning without waiting for new daily comparisons."
    )
    comparison = source.get_by_role("region", name="Complete forecast comparison", exact=True)
    table = comparison.get_by_role("table")
    expect(table.get_by_role("columnheader")).to_have_text(["Prediction", "MAE (kWh/hour)"])
    expect(table.get_by_role("row")).to_have_count(4)
    for prediction, error in (
        ("PVWatts", "0.100"),
        ("Home Assistant", "0.040"),
        ("Machine learning", "0.070"),
    ):
        row = table.get_by_role("row").filter(
            has=page.get_by_role("rowheader", name=prediction, exact=True)
        )
        expect(row).to_have_count(1)
        expect(row.get_by_role("cell")).to_have_text(error)
    expect(source).not_to_contain_text("Simulated baseline cost")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    source.screenshot(path=f"results/ci/solar-accuracy-{page.viewport_size['width']}.png")
