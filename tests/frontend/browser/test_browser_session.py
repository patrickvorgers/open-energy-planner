"""Prove standalone browser trust remains opt-in, persistent and easy to clear."""

import time

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, discover


def _session_cookie(page, url):
    """Return the current standalone session cookie from the browser context."""
    return next(cookie for cookie in page.context.cookies(url) if cookie["name"] == "oep_session")


def _open_sign_out(page):
    """Reveal the sidebar footer on mobile and return its sign-out button."""
    menu = page.get_by_role("button", name="Menu", exact=True)
    if menu.is_visible() and menu.get_attribute("aria-expanded") != "true":
        menu.click()
    button = page.get_by_role("button", name="Sign out", exact=True)
    button.scroll_into_view_if_needed()
    expect(button).to_be_visible()
    return button


def test_standalone_browser_trust_defaults_off_and_keeps_session_cookie(app_page):
    """An unchecked trust option creates a browser-session cookie without persistence."""
    page, url = app_page
    trust = page.get_by_role("checkbox", name="Trust this browser", exact=True)
    expect(trust).to_be_visible()
    expect(trust).not_to_be_checked()
    expect(
        page.get_by_text(
            "Use this only on a personal device. Skip it on shared devices.", exact=True
        )
    ).to_be_visible()

    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#installation-shell")).to_be_visible()

    cookie = _session_cookie(page, url)
    assert "." not in cookie["value"] and TOKEN not in cookie["value"]
    assert cookie["expires"] == -1
    assert cookie["httpOnly"] is True
    assert cookie["sameSite"] == "Strict"
    assert cookie["path"] == "/"
    assert cookie["secure"] is False


def test_failed_browser_cookie_exchange_prevents_token_only_login(app_page):
    """A failed session exchange keeps the visible token form usable for retry."""
    page, url = app_page
    page.route("**/setup/sign-in", lambda route: route.fulfill(status=503))
    form = page.locator("#connect")
    field = form.get_by_label("Installation API token", exact=True)
    button = form.get_by_role("button", name="Connect", exact=True)
    protected_reads = []
    page.on(
        "request",
        lambda request: (
            protected_reads.append(request.url) if request.url.endswith("/v1/setup") else None
        ),
    )

    field.fill(TOKEN)
    with page.expect_response("**/setup/sign-in") as failed:
        button.click()
    assert failed.value.status == 503
    expect(form).to_be_visible()
    expect(page.locator("#installation-shell")).to_be_hidden()
    assert protected_reads == []

    page.unroute("**/setup/sign-in")
    field.fill(TOKEN)
    with page.expect_response("**/setup/sign-in") as accepted:
        button.click()
    assert accepted.value.status == 204
    expect(page.locator("#installation-shell")).to_be_visible()
    assert _session_cookie(page, url)["expires"] == -1


def test_overview_refresh_uses_cookie_after_failed_sign_in_in_this_tab(app_page):
    """A later overview refresh can use the cookie issued to another tab."""
    page, url = app_page
    page.goto(url + "/overview")
    page.route("**/setup/sign-in", lambda route: route.fulfill(status=503))
    form = page.locator("#overview-connect")
    form.get_by_label("Installation API token", exact=True).fill(TOKEN)
    form.get_by_role("button", name="Connect", exact=True).click()
    status = page.locator("#overview-status")
    expect(status).to_contain_text("503")

    other_tab = page.context.new_page()
    other_tab.goto(url + "/setup")
    other_tab.get_by_label("Installation API token", exact=True).fill(TOKEN)
    other_tab.get_by_role("button", name="Connect", exact=True).click()
    expect(other_tab.locator("#installation-shell")).to_be_visible()
    other_tab.close()

    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(status).to_have_text("Connected")


def test_trusted_browser_cookie_persists_and_sign_out_returns_to_token_form(app_page):
    """Checking trust persists the session across browser restarts until sign-out clears it."""
    page, url = app_page
    trust = page.get_by_role("checkbox", name="Trust this browser", exact=True)
    expect(trust).to_be_visible()
    trust.check()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#installation-shell")).to_be_visible()

    cookie = _session_cookie(page, url)
    assert TOKEN not in cookie["value"]
    now = time.time()
    assert now + 399 * 86400 < cookie["expires"] < now + 401 * 86400
    assert cookie["httpOnly"] is True
    assert cookie["sameSite"] == "Strict"
    assert cookie["path"] == "/"
    assert cookie["secure"] is False

    sign_out = _open_sign_out(page)
    expect(sign_out).to_have_attribute("title", "Sign out")
    expect(sign_out).to_have_attribute("aria-label", "Sign out")
    language = page.locator(".language-trigger")
    build = page.locator(".sidebar-build > div").first
    sign_out_box = sign_out.bounding_box()
    language_box = language.bounding_box()
    build_box = build.bounding_box()
    assert sign_out_box is not None and language_box is not None and build_box is not None
    assert abs(sign_out_box["width"] - language_box["width"]) <= 1
    assert abs(sign_out_box["x"] - language_box["x"]) <= 1
    assert sign_out_box["y"] >= language_box["y"] + language_box["height"] - 1
    assert (
        abs(
            sign_out_box["y"]
            + sign_out_box["height"] / 2
            - build_box["y"]
            - build_box["height"] / 2
        )
        <= 2
    )
    language_text_box = language.locator("span").bounding_box()
    sign_out_icon_box = sign_out.locator("svg").bounding_box()
    assert language_text_box is not None and sign_out_icon_box is not None
    assert (
        abs(
            language_text_box["x"]
            + language_text_box["width"]
            - sign_out_icon_box["x"]
            - sign_out_icon_box["width"]
        )
        <= 1
    )
    sign_out.click()
    expect(page.locator("#connect")).to_be_visible()
    expect(page.get_by_role("checkbox", name="Trust this browser", exact=True)).not_to_be_checked()
    expect(page.get_by_role("button", name="Sign out", exact=True)).to_be_hidden()
    assert all(item["name"] != "oep_session" for item in page.context.cookies(url))
    session = page.request.get(url + "/setup/session").json()
    assert session["authenticated"] is False


def test_trusted_sign_in_survives_aborted_notification_read(app_page):
    """Background notification reads cannot consume the token form's browser-session exchange."""
    page, url = app_page
    expect(page.locator(".notification-center")).to_be_attached()
    aborted = []

    def abort_notifications(route):
        """Fail the notification read started by the shared submit listener."""
        aborted.append(route.request.url)
        route.abort()

    page.route("**/v1/notifications", abort_notifications)
    trust = page.get_by_role("checkbox", name="Trust this browser", exact=True)
    trust.check()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#installation-shell")).to_be_visible()

    cookie = _session_cookie(page, url)
    assert cookie["expires"] > time.time() + 399 * 86400
    assert aborted


def test_embedded_workspace_exposes_shell_sign_out_after_trusted_login(app_page):
    """A trusted login inside the workspace frame updates the shell sign-out and clears the cookie."""
    page, url = app_page
    page.goto(url + "/workspace?page=%2Foverview")
    content = page.frame_locator("#workspace-content")
    content.get_by_role("checkbox", name="Trust this browser", exact=True).check()
    content.get_by_label("Installation API token", exact=True).fill(TOKEN)
    content.get_by_role("button", name="Connect", exact=True).click()
    expect(content.locator("#overview-status")).to_have_text("Connected")

    _open_sign_out(page).click()
    expect(content.get_by_label("Installation API token", exact=True)).to_be_visible()
    assert all(item["name"] != "oep_session" for item in page.context.cookies(url))


def test_sign_out_reloads_another_standalone_view_with_a_retained_token(app_page):
    """Sign-out reloads another same-origin view so its retained token cannot recreate a session."""
    page, url = app_page
    other = page.context.new_page()
    other.goto(url + "/setup")
    for view in (page, other):
        view.get_by_label("Installation API token", exact=True).fill(TOKEN)
        view.get_by_role("button", name="Connect", exact=True).click()
        expect(view.locator("#installation-shell")).to_be_visible()

    _open_sign_out(page).click()

    expect(page.locator("#connect")).to_be_visible()
    expect(other.locator("#connect")).to_be_visible()
    assert all(item["name"] != "oep_session" for item in page.context.cookies(url))


@pytest.mark.parametrize("notification", ["storage", "channel", "unavailable"])
def test_sign_out_blocks_retained_token_when_dirty_contract_cancels_reload(app_page, notification):
    """Keep the draft, clear its token and reauthenticate even without storage events."""
    page, url = app_page
    discover(page, url)
    contract = page.context.new_page()
    if notification == "unavailable":
        contract.add_init_script("window.BroadcastChannel = undefined;")
    contract.goto(url + "/contract")
    expect(contract.locator("#contract-connect")).to_be_visible()
    contract.get_by_label("Installation API token", exact=True).fill(TOKEN)
    contract.get_by_role("button", name="Connect", exact=True).click()
    expect(contract.locator("#contract-editor")).to_be_visible()
    formula = contract.get_by_label("Import formula", exact=True).first
    formula.fill("market + 0.12")
    expect(contract.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()

    page.get_by_role("checkbox", name="Trust this browser", exact=True).check()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#installation-shell")).to_be_visible()

    dialogs = []

    def dismiss_reload(dialog):
        """Keep the dirty contract open by declining its native unload prompt."""
        dialogs.append(dialog.type)
        dialog.dismiss()

    contract.on("dialog", dismiss_reload)
    if notification != "storage":
        page.evaluate("""() => {
            const setItem = Storage.prototype.setItem;
            Storage.prototype.setItem = function (key, value) {
                if (key === "oep-session-signed-out") throw new DOMException("Storage blocked");
                return setItem.call(this, key, value);
            };
        }""")
    _open_sign_out(page).click()
    page.get_by_role("alertdialog", name="Leave without saving?", exact=True).get_by_role(
        "button", name="Discard and leave", exact=True
    ).click()
    expect(page.locator("#connect")).to_be_visible()
    if notification != "unavailable":
        for _ in range(100):
            if dialogs:
                break
            page.wait_for_timeout(20)
        assert dialogs == ["beforeunload"]
    else:
        assert not dialogs
        expect(contract.locator("#contract-connect")).to_be_hidden()
    expect(formula).to_have_value("market + 0.12")

    with contract.expect_response(
        lambda response: response.url.endswith("/v1/contracts/preview"), timeout=3000
    ) as rejected:
        formula.fill("market + 0.13")
    assert rejected.value.status == 401
    assert "authorization" not in rejected.value.request.all_headers()
    expect(contract.locator("#contract-save-state")).to_contain_text(
        "The installation token was rejected."
    )

    connect = contract.locator("#contract-connect")
    expect(connect).to_be_visible()
    connect.get_by_label("Installation API token", exact=True).fill(TOKEN)
    connect.get_by_role("button", name="Connect", exact=True).click()
    expect(connect).to_be_hidden()
    expect(formula).to_have_value("market + 0.13")
    expect(contract.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    assert _session_cookie(contract, url)["expires"] == -1


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_ha_ingress_hides_browser_trust_and_sign_out(app_page):
    """Trusted HA ingress owns authentication and exposes neither standalone browser action."""
    page, _url = app_page
    expect(page.locator("#connect")).to_be_hidden()
    expect(page.get_by_role("checkbox", name="Trust this browser", exact=True)).to_be_hidden()
    expect(page.locator("#session-sign-out")).to_be_hidden()
