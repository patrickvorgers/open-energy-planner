"""Verify ingress token hiding, pairing, overview authentication and wizard save recovery."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    connect,
    discover,
    grid,
    open_primary_navigation,
    read_settings,
)


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_ingress_never_paints_token_forms_before_scripts_or_session_discovery(app_page):
    """Initial HTML hides token prompts only for trusted ingress, even when scripts cannot run."""
    page, url = app_page
    ingress = "/api/hassio_ingress/" in url
    page.route("**/setup/**/*.js", lambda route: route.abort())
    if not ingress:
        page.set_extra_http_headers({"X-Ingress-Path": "/api/hassio_ingress/forged"})
    for path in (
        "/setup",
        "/overview",
        "/contract",
        "/data-storage",
        "/appliances",
        "/appliance-settings",
        "/appliance-settings/ev",
        "/appliance-settings/thermal",
        "/ev",
        "/thermal",
        "/quality",
    ):
        page.goto(url + path)
        installation_token_input = page.get_by_label("Installation API token", exact=True)
        expect(installation_token_input).to_have_count(1)
        connect_form = page.locator("form").filter(has=installation_token_input)
        trust_browser = page.get_by_role("checkbox", name="Trust this browser", exact=True)
        if ingress:
            expect(installation_token_input).to_be_hidden()
            expect(connect_form).to_be_hidden()
            expect(trust_browser).to_be_hidden()
        else:
            expect(installation_token_input).to_be_visible()
            expect(connect_form).to_be_visible()
            expect(trust_browser).to_be_visible()
            expect(trust_browser).not_to_be_checked()
    if not ingress:
        assert page.request.get(url + "/v1/setup").status == 401


def test_savings_overview_authentication_empty_coverage_and_mobile_layout(app_page):
    """Desktop/mobile users open the real overview, authenticate, see explicit missing coverage and return to setup."""
    page, url = app_page
    page.goto(url + "/overview")
    expect(page.get_by_role("heading", name="Planning", exact=True)).to_be_visible()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_have_text("Connected")
    open_primary_navigation(page)
    page.get_by_role("link", name="Savings", exact=True).click()
    expect(page.locator("#savings-total")).to_have_text("Not available")
    expect(page.locator("#savings-status")).to_contain_text(
        "No savings estimate is available for this period."
    )
    expect(page.locator("#savings-actual")).to_have_text("Unavailable")
    expect(page.locator("#savings-without")).to_have_text("Unavailable")
    page.evaluate("document.fonts.ready")
    buttons = page.locator("#savings-period .period-control button")
    expect(buttons).to_have_count(3)
    centers = buttons.evaluate_all(
        "buttons => buttons.map(button => {const bounds=button.getBoundingClientRect(); return bounds.top + bounds.height / 2;})"
    )
    assert max(centers) - min(centers) < 1.5
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    open_primary_navigation(page)
    page.get_by_role("link", name="Installation", exact=True).click()
    expect(page.get_by_role("heading", name="Installation settings", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_savings_overview_uses_ingress_without_asking_for_token(app_page):
    """Desktop/mobile ingress users return from the overview to the unconfigured installation wizard.

    The app_site fixture pairs ingress without discovering an installation.
    The app_page fixture supplies isolated desktop and touch-sized mobile contexts.
    Navigation preserves the ingress prefix and never asks for a token.
    """
    page, url = app_page
    page.goto(url + "/overview")
    expect(page.locator("#overview-connect")).to_be_hidden()
    expect(page.locator("#overview-status")).to_have_text("Connected")
    open_primary_navigation(page)
    page.get_by_role("link", name="Installation", exact=True).click()
    expect(page).to_have_url(url + "/setup")
    expect(
        page.get_by_role("heading", name="Set up Open Energy Planner", exact=True)
    ).to_be_visible()


@pytest.mark.parametrize("app_site", ["pairing"], indirect=True)
@pytest.mark.parametrize("failed_action", [None, "approve", "reset"])
def test_app_confirms_discovered_home_assistant_once_without_copying_credentials(
    app_page, failed_action
):
    """Desktop/mobile users approve a code-matched candidate in the authenticated app. A paired peer then appears without entering a HA token."""
    page, url = app_page
    discover(page, url)
    connect(page)
    page.get_by_role("button", name="Home Assistant", exact=True).click()
    expect(
        page.get_by_text("Browser test Home Assistant. Verification code:", exact=False)
    ).to_be_visible()

    def change_pairing(action, label):
        button = page.get_by_role("button", name=label, exact=True)
        if action == failed_action:
            path = f"**/v1/pairing/{action}"
            page.route(
                path,
                lambda route: route.fulfill(status=503, body="private-test-only-pairing-detail"),
            )
            button.click()
            expected = {
                "approve": "Could not pair with Home Assistant. Try again.",
                "reset": "Could not remove the Home Assistant pairing. Try again.",
            }
            expect(page.locator("#status")).to_contain_text(expected[action])
            expect(page.locator("#status")).not_to_contain_text("private-test-only-pairing-detail")
            expect(button).to_be_enabled()
            page.unroute(path)
        button.click()

    change_pairing("approve", "Pair this Home Assistant")
    expect(page.get_by_text("Connected to Browser test Home Assistant.", exact=True)).to_be_visible(
        timeout=10000
    )
    response = page.request.get(url + "/v1/pairing", headers={"Authorization": "Bearer " + TOKEN})
    assert response.json()["paired"] is True
    assert "token" not in response.json()
    change_pairing("reset", "Forget Home Assistant connection")
    expect(page.get_by_role("button", name="Forget Home Assistant connection")).to_be_hidden(
        timeout=10000
    )
    assert (
        page.request.get(url + "/v1/pairing", headers={"Authorization": "Bearer " + TOKEN}).json()[
            "paired"
        ]
        is False
    )


@pytest.mark.parametrize("outage", ["delayed", "unavailable", "timeout"])
def test_standalone_setup_remains_ready_during_pairing_read_failure(app_page, outage):
    """Keep valid installation settings visible while optional pairing status retries."""
    page, url = app_page
    discover(page, url)
    page.clock.install()
    pending = []
    reads = []

    def pairing(route):
        reads.append(route.request.method)
        if len(reads) == 1:
            if outage in ("delayed", "timeout"):
                pending.append(route)
            else:
                route.fulfill(status=503)
            return
        route.fulfill(
            json={
                "supervisor_managed": False,
                "paired": True,
                "peer_name": "Browser pairing fixture",
                "pending": [],
            }
        )

    page.route("**/v1/pairing", pairing)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    with page.expect_request("**/v1/pairing"):
        page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#wizard")).to_be_visible()
    expect(page.locator("#connect")).to_be_hidden()
    expect(page.locator("#status")).to_contain_text("Home Assistant Energy configuration is ready")
    if outage == "delayed":
        pending[0].fulfill(status=503)
    pairing_status = page.locator("#pairing-read-status")
    expect(pairing_status).to_have_text(
        "Home Assistant pairing status unavailable. Retrying automatically.", timeout=6500
    )
    expect(page.locator("#status")).to_contain_text("Home Assistant Energy configuration is ready")
    page.clock.fast_forward(4000)
    expect(page.get_by_text("Connected to Browser pairing fixture.", exact=True)).to_be_visible()
    expect(pairing_status).to_be_hidden()
    assert len(reads) >= 2 and set(reads) == {"GET"}


def test_app_wizard_recovers_authentication_and_retries_configuration(app_page):
    """Wrong tokens are rejected. A setup network failure retains all edits for a safe retry."""
    page, url = app_page
    discover(page, url)
    page.get_by_label("Installation API token").fill("wrong-token")
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#status")).to_contain_text("token was rejected")
    connect(page)
    grid(page)
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    expect(page.get_by_role("heading", name="Review your installation", exact=True)).to_be_visible()
    page.route(
        "**/v1/setup",
        lambda route: route.abort() if route.request.method == "PUT" else route.continue_(),
    )
    with page.expect_event(
        "requestfailed",
        predicate=lambda request: request.url.endswith("/v1/setup") and request.method == "PUT",
    ):
        page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Your edits are retained")
    expect(page.locator("#installation-save-state")).to_contain_text("Unsaved changes")
    unchanged = read_settings(page, url)
    assert all(unchanged[name] is None for name in ("demand", "solar", "installation"))
    page.unroute("**/v1/setup")
    page.get_by_role("button", name="Save installation", exact=True).click()
    expect(page.locator("#status")).to_contain_text("Installation saved.")
    saved = read_settings(page, url)
    assert saved["demand"]["annual_kwh"] == 3500 and saved["solar"]["version"]
    assert saved["installation"]["version"]


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_ha_ingress_opens_setup_without_token_or_pairing_clicks(app_page):
    """Desktop/mobile ingress uses existing HA trust and renders the detected wizard without another login or approval."""
    page, url = app_page
    discover(page, url, history=True)
    page.get_by_role("button", name="Refresh Home Assistant data").click()
    expect(page.locator("#progress")).to_have_text("Stage 1 of 5")
    expect(page.get_by_label("Installation API token")).to_be_hidden()
    expect(page.get_by_role("button", name="Pair this Home Assistant")).to_be_hidden()
    expect(page.locator("#pairing")).to_be_hidden()
    assert (
        page.locator('meta[name="oep-api-base"]').get_attribute("content")
        == "/api/hassio_ingress/browser_test/"
    )
