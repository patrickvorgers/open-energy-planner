"""Exercise the token lifecycle from the authenticated Installation page."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN


def _sign_in(page):
    """Authenticate without advancing the independent physical setup wizard."""
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()


def test_installation_mcp_access_shows_each_token_once_and_revokes(app_page):
    """Create, reload, replace and revoke the credential on desktop and mobile."""
    page, url = app_page
    _sign_in(page)
    panel = page.get_by_role("region", name="MCP access")
    expect(panel).to_contain_text(
        "Let an MCP client read your planning and energy data with a dedicated token."
    )
    expect(panel.get_by_role("status")).to_have_text("MCP access is disabled.")
    expect(panel.locator("#mcp-url")).to_have_text(url + "/mcp")
    expect(panel.get_by_role("textbox")).to_have_count(0)
    instance_id = panel.locator("#mcp-installation-id").inner_text()
    panel.get_by_role("button", name="Enable and create token").click()
    token = panel.get_by_label("New read token")
    expect(token).to_be_visible()
    original = token.input_value()
    assert len(original) >= 32
    page.reload()
    _sign_in(page)
    expect(panel.locator("#mcp-installation-id")).to_have_text(instance_id)
    expect(token).to_be_hidden()
    panel.get_by_role("button", name="Replace token").click()
    expect(token).to_be_visible()
    assert token.input_value() != original
    panel.get_by_role("button", name="Revoke and disable").click()
    expect(token).to_be_hidden()
    expect(panel.get_by_role("status")).to_have_text("MCP access is disabled.")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_ingress_mcp_address_uses_the_mapped_lan_port(app_page):
    """Show no guessed address until Supervisor confirms the configurable LAN port."""
    page, app_url = app_page
    panel = page.get_by_role("region", name="MCP access")
    expect(panel).to_be_visible()
    expect(panel.locator("#mcp-address")).to_be_hidden()
    expect(panel.locator("#mcp-url-help")).to_have_text(
        "Use Home Assistant’s local hostname or IP address and the MCP port listed under Network on this app’s Home Assistant page."
    )

    def with_mapped_port(route):
        """Supply Supervisor-side port evidence while keeping the real ingress session."""
        response = route.fetch()
        assert response.ok
        route.fulfill(response=response, json={**response.json(), "host_port": 61742})

    page.route(app_url + "/v1/mcp-access", with_mapped_port)
    page.reload()
    expect(panel.locator("#mcp-url")).to_have_text("http://127.0.0.1:61742/mcp")
    expect(panel.locator("#mcp-url-help")).to_be_hidden()
