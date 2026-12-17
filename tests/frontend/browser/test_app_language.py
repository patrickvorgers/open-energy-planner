"""Exercise the language setting through the real workspace and ingress pages."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import discover, open_primary_navigation
from tests.frontend.browser.test_unsaved_navigation import add_vehicle_draft


def _open_language(container):
    """Expand the compact setting in the open navigation area."""
    disclosure = container.locator(".app-language")
    if disclosure.get_attribute("open") is None:
        disclosure.locator("summary").click()


@pytest.mark.parametrize("app_site", ["activity_ingress"], indirect=True)
def test_language_follows_ha_and_can_be_overridden(app_page):
    """The HA profile wins by default and an override survives reopening the same page."""
    page, url = app_page
    fixture_url = f"{url}/ha-language-fixture"
    page.route(
        fixture_url,
        lambda route: route.fulfill(
            content_type="text/html",
            body=(
                "<home-assistant></home-assistant><script>"
                "document.querySelector('home-assistant').hass={user:{id:'demo-nl'},"
                "locale:{language:'nl-NL',date_format:'DMY'}};</script>"
                f'<iframe id="ha-app" src="{url}/workspace?page=%2Foverview%23savings" '
                'style="position:absolute;inset:0;width:100%;height:100%;border:0"></iframe>'
            ),
        ),
    )
    page.goto(fixture_url)
    app = page.frame_locator("#ha-app")
    content = app.frame_locator("#workspace-content")
    expect(content.locator("html")).to_have_attribute("lang", "nl")
    expect(content.get_by_role("heading", name="Besparing", exact=True)).to_be_visible()

    def open_menu():
        """Open the responsive menu only when it is collapsed."""
        toggle = app.get_by_role("button", name="Menu", exact=True)
        if toggle.is_visible() and toggle.get_attribute("aria-expanded") == "false":
            toggle.click()

    open_menu()
    expect(app.get_by_role("link", name="Gegevensopslag", exact=True)).to_be_visible()
    expect(app.get_by_role("combobox", name="Taal", exact=True, include_hidden=True)).to_be_hidden()
    _open_language(app)
    control = app.get_by_role("combobox", name="Taal", exact=True)
    expect(control).to_have_value("auto")
    control_box = control.bounding_box()
    summary_box = app.locator(".app-language summary").bounding_box()
    assert 24 <= control_box["height"] <= 32
    assert control_box["width"] < 160
    assert summary_box["width"] < 90
    expect(
        content.get_by_role("heading", name="Geschatte batterijbesparing", exact=True)
    ).to_be_visible()
    expect(content.get_by_role("heading", name="Dagelijkse besparing", exact=True)).to_be_visible()
    width = page.viewport_size["width"]
    screenshots = Path("results/ci")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshots / f"app-language-{width}.png")

    control.select_option("en")
    expect(content.locator("html")).to_have_attribute("lang", "en")
    expect(content.get_by_role("heading", name="Savings", exact=True)).to_be_visible()
    page.reload()
    expect(content.locator("html")).to_have_attribute("lang", "en")
    open_menu()
    _open_language(app)
    control = app.get_by_role("combobox", name="Language", exact=True)
    expect(control).to_have_value("en")
    control.select_option("auto")
    expect(content.get_by_role("heading", name="Besparing", exact=True)).to_be_visible()


def test_standalone_language_preference_is_browser_local(app_page):
    """Without an HA parent, an English browser can choose Dutch and keep its active page."""
    page, url = app_page
    page.goto(url + "/activity")
    menu = page.get_by_role("button", name="Menu", exact=True)
    if menu.is_visible():
        menu.click()
    _open_language(page)
    language = page.get_by_role("combobox", name="Language", exact=True)
    expect(language).to_have_value("auto")
    language.select_option("nl")
    expect(page).to_have_url(url + "/activity")
    expect(page.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_asks_before_discarding_a_workspace_draft(app_page):
    """Cancel retains both the draft and the previous language in the real EV editor."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/workspace?page=%2Fappliance-settings%2Fev")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#settings")).to_be_visible()
    capacity = add_vehicle_draft(content)
    open_primary_navigation(page)

    _open_language(page)
    control = page.get_by_role("combobox", name="Language", exact=True)
    control.select_option("nl")
    confirmation = content.get_by_role("alertdialog", name="Leave without saving?", exact=True)
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(capacity).to_have_value("74")
    open_primary_navigation(page)
    _open_language(page)
    expect(control).to_have_value("auto")
    control.select_option("nl")
    confirmation.get_by_role("button", name="Discard and leave", exact=True).click()
    expect(content.locator("html")).to_have_attribute("lang", "nl")
    expect(content.get_by_role("heading", name="Apparaatinstellingen", exact=True)).to_be_visible()
