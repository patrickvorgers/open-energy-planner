"""Exercise the language setting through the real workspace and ingress pages."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import discover
from tests.frontend.browser.test_unsaved_navigation import add_vehicle_draft


def _open_language(container, name):
    """Use the code button in the shell or the standalone app."""
    container.get_by_role("button", name=name, exact=True).click()
    dialog = container.locator(".language-dialog")
    expect(dialog).to_be_visible()
    return dialog


@pytest.mark.parametrize("app_site", ["activity_ingress"], indirect=True)
def test_language_follows_ha_and_can_be_overridden(app_page):
    """The language code follows HA, accepts an override, and restores Auto on request."""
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
    expect(content.locator(".language-trigger")).to_have_count(0)
    trigger = app.get_by_role("button", name="Taal: Nederlands", exact=True)
    expect(trigger).to_have_text("NL")
    width = page.viewport_size["width"]
    button_box = trigger.bounding_box()
    assert 44 <= button_box["height"] <= 50
    assert 44 <= button_box["width"] <= 72
    if width < 641:
        menu_box = app.get_by_role("button", name="Menu", exact=True).bounding_box()
        assert 0 < menu_box["x"] - (button_box["x"] + button_box["width"]) <= 12
    else:
        assert 0 < width - (button_box["x"] + button_box["width"]) <= 60
    expect(
        content.get_by_role("heading", name="Geschatte batterijbesparing", exact=True)
    ).to_be_visible()
    expect(content.get_by_role("heading", name="Dagelijkse besparing", exact=True)).to_be_visible()
    screenshots = Path("results/ci")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshots / f"app-language-closed-{width}.png")

    dialog = _open_language(app, "Taal: Nederlands")
    expect(dialog.get_by_role("radio", name="Home Assistant volgen (Nederlands)")).to_be_checked()
    page.screenshot(path=screenshots / f"app-language-{width}.png")
    dialog.get_by_role("radio", name="English", exact=True).check()
    dialog.get_by_role("button", name="Toepassen", exact=True).click()
    expect(content.get_by_role("heading", name="Savings", exact=True)).to_be_visible()
    page.reload()
    expect(content.locator("html")).to_have_attribute("lang", "en")
    expect(app.get_by_role("button", name="Language: English", exact=True)).to_have_text("EN")
    dialog = _open_language(app, "Language: English")
    expect(dialog.get_by_role("radio", name="English", exact=True)).to_be_checked()
    dialog.get_by_role("radio", name="Follow Home Assistant (Dutch)", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(content.get_by_role("heading", name="Besparing", exact=True)).to_be_visible()


def test_standalone_language_preference_is_browser_local(app_page):
    """An English standalone browser can cancel a change and apply Dutch without leaving Activity."""
    page, url = app_page
    page.goto(url + "/activity")
    dialog = _open_language(page, "Language: English")
    expect(dialog.get_by_role("radio", name="Follow Home Assistant (English)")).to_be_checked()
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    page.keyboard.press("Escape")
    expect(page.get_by_role("heading", name="Activity", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Language: English", exact=True)).to_be_focused()
    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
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

    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    confirmation = content.get_by_role("alertdialog", name="Leave without saving?", exact=True)
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(capacity).to_have_value("74")

    dialog = _open_language(page, "Language: English")
    expect(dialog.get_by_role("radio", name="Follow Home Assistant (English)")).to_be_checked()
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    confirmation.get_by_role("button", name="Discard and leave", exact=True).click()
    expect(content.locator("html")).to_have_attribute("lang", "nl")
    expect(content.get_by_role("heading", name="Apparaatinstellingen", exact=True)).to_be_visible()
