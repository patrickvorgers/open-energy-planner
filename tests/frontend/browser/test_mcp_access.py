"""Exercise the token lifecycle from the authenticated Installation page."""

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
    expect(panel.get_by_role("status")).to_have_text("MCP access is disabled.")
    expect(panel.get_by_label("MCP server URL")).to_have_value(url + "/mcp")
    instance_id = panel.get_by_label("Installation ID").input_value()
    panel.get_by_role("button", name="Enable and create token").click()
    token = panel.get_by_label("New read token")
    expect(token).to_be_visible()
    original = token.input_value()
    assert len(original) >= 32
    page.reload()
    _sign_in(page)
    expect(panel.get_by_label("Installation ID")).to_have_value(instance_id)
    expect(token).to_be_hidden()
    panel.get_by_role("button", name="Replace token").click()
    expect(token).to_be_visible()
    assert token.input_value() != original
    panel.get_by_role("button", name="Revoke and disable").click()
    expect(token).to_be_hidden()
    expect(panel.get_by_role("status")).to_have_text("MCP access is disabled.")
