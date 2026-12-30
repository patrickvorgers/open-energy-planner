"""Exercise the token lifecycle from the authenticated Access page."""

import re

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import sign_in


def _sign_in(page):
    """Authenticate using the standalone installation credential."""
    sign_in(page)


def test_access_mcp_access_shows_each_token_once_and_revokes(app_page):
    """Create, reload, replace and revoke the credential on desktop and mobile."""
    page, url = app_page
    page.goto(url + "/ai-access")
    _sign_in(page)
    panel = page.get_by_role("region", name="MCP", exact=True)
    expect(panel).to_contain_text(
        "MCP (Model Context Protocol) lets a compatible AI assistant read data from Open Energy Planner."
    )
    connect = panel.get_by_role("tab", name="Connect", exact=True)
    connect.focus()
    connect.press("End")
    expect(panel.get_by_role("tab", name="Manual")).to_be_focused()
    expect(panel.get_by_role("tab", name="Manual")).to_have_attribute("aria-selected", "true")
    expect(panel.locator("#mcp-status")).to_have_text("Manual MCP access is disabled.")
    expect(panel.locator("#mcp-url")).to_have_value(url + "/mcp")
    expect(panel.get_by_label("New read token")).to_be_hidden()
    expect(panel.get_by_text("Installation ID", exact=True)).to_have_count(0)
    panel.get_by_role("button", name="Enable and create token").click()
    token = panel.get_by_label("New read token")
    expect(token).to_be_visible()
    original = token.input_value()
    assert len(original) >= 32
    page.evaluate("""Object.defineProperty(navigator, "clipboard", {value: {
        writeText: async () => { throw new DOMException("Clipboard unavailable"); }
    }})""")
    panel.get_by_role("button", name="Copy setup prompt").click()
    prompt = panel.get_by_label("MCP setup prompt", exact=True)
    expect(prompt).to_be_visible()
    assert url + "/mcp" in prompt.input_value()
    assert original not in prompt.input_value()
    expect(panel.locator("#mcp-copy-status")).to_have_text("Copy the selected Setup prompt.")
    page.reload()
    _sign_in(page)
    panel.get_by_role("tab", name="Manual").click()
    expect(token).to_be_hidden()
    panel.get_by_role("button", name="Replace token").click()
    expect(token).to_be_visible()
    assert token.input_value() != original
    panel.get_by_role("button", name="Revoke and disable").click()
    expect(token).to_be_hidden()
    expect(panel.locator("#mcp-status")).to_have_text("Manual MCP access is disabled.")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_ingress_mcp_address_uses_the_mapped_lan_port(app_page):
    """Prefill the host and use only the Supervisor-confirmed, read-only port."""
    page, app_url = app_page
    page.goto(app_url + "/ai-access")
    panel = page.get_by_role("region", name="MCP", exact=True)
    expect(panel).to_be_visible()
    panel.get_by_role("tab", name="Manual").click()
    expect(panel.locator("#mcp-address")).to_be_hidden()
    expect(panel.get_by_label("Local hostname or IP address")).to_be_hidden()

    def with_mapped_port(route):
        """Supply Supervisor-side port evidence while keeping the real ingress session."""
        response = route.fetch()
        assert response.ok
        route.fulfill(response=response, json={**response.json(), "host_port": 61742})

    page.route(app_url + "/v1/mcp-access", with_mapped_port)
    page.reload()
    panel.get_by_role("tab", name="Manual").click()
    host = panel.get_by_label("Local hostname or IP address")
    url = panel.get_by_label("Local MCP server URL")
    expect(host).to_have_value("127.0.0.1")
    expect(panel.locator("#mcp-port")).to_have_text("61742")
    expect(url).to_have_value("http://127.0.0.1:61742/mcp")
    expect(url).not_to_be_editable()
    assert panel.get_by_role("spinbutton").count() == 0
    host.fill("homeassistant.local")
    expect(url).to_have_value("http://homeassistant.local:61742/mcp")
    expect(panel.get_by_role("button", name="Copy URL", exact=True)).to_be_visible()
    expect(panel.get_by_role("button", name="Copy setup prompt", exact=True)).to_be_visible()
    host.fill("[2001:db8::1]")
    expect(url).to_have_value("http://[2001:db8::1]:61742/mcp")
    host.fill("malformed/address")
    expect(url).to_be_hidden()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_https_access_requires_this_installation_and_keeps_manual_host_editable(
    app_page, monkeypatch
):
    """Offer OAuth only on a verified HTTPS resource, retaining a prefilled manual URL."""
    from urllib.parse import urlsplit

    from open_energy_planner.mcp import network_settings

    async def primary_addresses():
        """Return synthetic primary-interface data in Supervisor's address format."""
        return ["192.168.10.31/24", "192.168.10.32/24", "fe80::31/64", "fd12:3456::31/64"]

    monkeypatch.setenv("SUPERVISOR_TOKEN", "synthetic-supervisor-token")
    monkeypatch.setattr(network_settings, "primary_network_addresses", primary_addresses)
    page, app_url = app_page
    origin = "https://home.example.test"
    resource = "/api/open_energy_planner/mcp"
    metadata = "/.well-known/oauth-protected-resource" + resource
    issuer = "/api/open_energy_planner/oauth"
    ingress = urlsplit(app_url).path
    app_origin = app_url.removesuffix(ingress)
    state = {
        "proof": None,
        "matches": False,
        "decision": None,
        "clients": [
            {
                "client_id": "d" * 43,
                "name": "Example assistant",
                "authorized_at": "2026-12-13T13:15:00+00:00",
            },
            {"client_id": "t" * 43, "name": "Example assistant", "authorized_at": None},
        ],
        "share_solver_capture": False,
    }
    handle_id = "n" * 43
    consent = ingress + "/v1/mcp-oauth/consent"
    sharing = ingress + "/v1/mcp-oauth/solver-sharing"
    callback = "http://127.0.0.1:4625/callback"

    def handle(route):
        """Map synthetic browser TLS to trusted ingress and controlled discovery responses."""
        path = urlsplit(route.request.url).path
        if path == metadata:
            route.fulfill(
                json={
                    "installation_proof": state["proof"]
                    if state["matches"]
                    else "not-this-installation",
                    "resource": origin + resource,
                    "authorization_servers": [origin + issuer],
                }
            )
        elif path == resource:
            route.fulfill(
                status=401,
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{origin + metadata}"'},
            )
        elif path == "/.well-known/oauth-authorization-server" + issuer:
            route.fulfill(
                json={"issuer": origin + issuer, "code_challenge_methods_supported": ["S256"]}
            )
        elif path == sharing:
            if route.request.method == "PUT":
                state["share_solver_capture"] = route.request.post_data_json["enabled"]
            route.fulfill(json={"enabled": state["share_solver_capture"]})
        elif path == ingress + "/setup/session":
            route.fulfill(json={"ingress": True, "timezone": "Europe/Amsterdam"})
        elif path == consent:
            if route.request.method == "POST":
                state["decision"] = route.request.post_data_json
                route.fulfill(json={"redirect": callback + "?code=synthetic-code"})
            elif route.request.method == "DELETE":
                client_id = route.request.post_data_json["client_id"]
                state["clients"] = [
                    row for row in state["clients"] if row["client_id"] != client_id
                ]
                route.fulfill(
                    json={"has_grants": bool(state["clients"]), "clients": state["clients"]}
                )
            elif urlsplit(route.request.url).query:
                route.fulfill(json={"client_name": "Example AI client", "redirect_uri": callback})
            else:
                route.fulfill(
                    json={"has_grants": bool(state["clients"]), "clients": state["clients"]}
                )
        elif path == ingress + "/v1/events":
            route.fulfill(status=204)
        elif path == ingress + "/v1/mcp-access":
            response = route.fetch(url=app_origin + path)
            body = {**response.json(), "host_port": 61531}
            state["proof"] = body["https_proof"]
            route.fulfill(response=response, json=body)
        else:
            route.fulfill(
                response=route.fetch(url=route.request.url.replace(origin, app_origin, 1))
            )

    page.route(origin + "/**", handle)
    page.add_init_script("""(() => {
      const originalFetch = window.fetch.bind(window);
      window.fetch = (input, ...options) => {
        const path = new URL(input.url ?? input, location.origin).pathname;
        if (path.startsWith('/.well-known/oauth-protected-resource/') &&
            !sessionStorage.getItem('oep-test-discovery-delayed')) {
          sessionStorage.setItem('oep-test-discovery-delayed', 'true');
          return new Promise(resolve => {
            window.releaseOepDiscovery = () => resolve(originalFetch(input, ...options));
          });
        }
        return originalFetch(input, ...options);
      };
    })();""")
    page.goto(origin + ingress + "/ai-access")
    panel = page.get_by_role("region", name="MCP", exact=True)
    connect = page.locator("#connect button")
    panel.get_by_role("tab", name="Manual").click()
    expect(panel.get_by_label("Local MCP server URL")).to_have_value(
        "http://home.example.test:61531/mcp"
    )
    page.wait_for_function("typeof window.releaseOepDiscovery === 'function'")
    expect(connect).to_be_disabled()
    page.evaluate("window.releaseOepDiscovery()")
    expect(connect).to_be_enabled()
    assert connect.evaluate("button => button.form.hidden")
    panel.get_by_role("tab", name="Connect", exact=True).click()
    expect(panel.get_by_role("region", name="Connect with HTTPS")).to_contain_text(
        "MCP is not reachable over HTTPS at this address."
    )
    expect(panel.get_by_role("button", name="Copy HTTPS URL")).to_be_hidden()
    manage = panel.get_by_role("tab", name="Manage")
    manage.click()
    clients = panel.get_by_role("region", name="Authorized clients")
    expect(clients.get_by_role("listitem").first).to_contain_text("Example assistant")
    date = clients.locator("time")
    expect(date).to_have_attribute("datetime", "2026-12-13T13:15:00+00:00")
    expect(date).to_have_text(re.compile(r"(?:2:15\s*PM|14:15)", re.IGNORECASE))
    revoke = clients.get_by_role("button", name="Disconnect Example assistant").first
    revoke.click()
    dialog = page.get_by_role("alertdialog", name="Disconnect Example assistant?")
    dialog.get_by_role("button", name="Cancel").click()
    expect(revoke).to_be_focused()
    assert len(state["clients"]) == 2

    revoke.click()
    dialog.get_by_role("button", name="Disconnect", exact=True).click()
    expect(clients.get_by_role("listitem")).to_have_count(1)
    expect(clients.get_by_role("status")).to_have_text("Example assistant disconnected.")
    assert [row["client_id"] for row in state["clients"]] == ["t" * 43]
    expect(panel.locator("#mcp-summary-clients")).to_have_text("1")
    panel.get_by_role("tab", name="Manual").click()
    host = panel.get_by_label("Local hostname or IP address")
    local = panel.get_by_label("Local MCP server URL")
    expect(host).to_have_value("home.example.test")
    expect(local).to_have_value("http://home.example.test:61531/mcp")
    host.fill("homeassistant.local")
    expect(local).to_have_value("http://homeassistant.local:61531/mcp")

    state["matches"] = True
    page.reload()
    https_url = panel.get_by_label("MCP server URL", exact=True)
    expect(https_url).to_have_value(origin + resource)
    manage.click()
    sharing_switch = panel.get_by_role("switch", name="Share exact solver inputs via MCP")
    expect(sharing_switch).not_to_be_checked()
    sharing_switch.check()
    expect(panel.locator("#mcp-solver-sharing-status")).to_have_text("Solver input sharing is on.")
    assert state["share_solver_capture"]
    page.reload()
    manage.click()
    expect(sharing_switch).to_be_checked()
    sharing_switch.uncheck()
    expect(panel.locator("#mcp-solver-sharing-status")).to_have_text("Solver input sharing is off.")
    assert not state["share_solver_capture"]
    expect(clients.get_by_role("listitem")).to_have_count(1)
    panel.get_by_role("tab", name="Connect", exact=True).click()
    assert https_url.evaluate("(field) => field.scrollWidth <= field.clientWidth")
    page.evaluate("""Object.defineProperty(navigator, "clipboard", {value: {
        writeText: async value => { window.copiedMcpValue = value; }
    }})""")
    panel.get_by_role("button", name="Copy HTTPS URL").click()
    assert page.evaluate("window.copiedMcpValue") == origin + resource
    panel.get_by_role("button", name="Copy HTTPS setup prompt").click()
    prompt = page.evaluate("window.copiedMcpValue")
    assert origin + resource in prompt and "OAuth sign-in" in prompt
    assert "token" not in prompt
    https_feedback = panel.locator("#mcp-https-copy-status")
    expect(https_feedback).to_have_text("HTTPS setup prompt copied to clipboard.")
    panel.get_by_role("tab", name="Manual").click()
    manual = panel.get_by_role("region", name="Connect manually with HTTP")
    manual.get_by_role("button", name="Copy setup prompt", exact=True).click()
    expect(manual.locator("#mcp-copy-status")).to_have_text("Setup prompt copied to clipboard.")
    assert "http://home.example.test:61531/mcp" in page.evaluate("window.copiedMcpValue")
    panel.get_by_role("tab", name="Connect", exact=True).click()
    expect(https_feedback).to_have_text("HTTPS setup prompt copied to clipboard.")

    manage.click()
    scope = panel.get_by_label("HTTPS network access")
    expect(scope).to_have_value("any")
    scope.select_option("local")
    allowed = panel.get_by_label("Allowed local networks")
    expect(allowed).to_be_visible()
    expect(allowed).to_have_value("192.168.10.0/24, fd12:3456::/64")
    expect(panel.get_by_text("Review the networks detected by Home Assistant.")).to_be_visible()
    expect(panel.get_by_text("Separate private subnets with commas", exact=False)).to_be_visible()
    allowed.fill("192.168.11.0/24,10.20.0.0/24")
    panel.get_by_role("button", name="Save network access").click()
    expect(panel.locator("#mcp-network-status")).to_have_text("Network access saved.")
    allowed.fill("0.0.0.0/0")
    panel.get_by_role("button", name="Save network access").click()
    expect(panel.locator("#mcp-network-status")).to_contain_text("Network access was not saved.")
    expect(allowed).to_have_value("0.0.0.0/0")
    expect(allowed).to_have_attribute("aria-invalid", "true")
    expect(allowed).to_be_focused()
    assert allowed.evaluate("(field) => field.validationMessage").startswith(
        "Network access was not saved."
    )
    allowed.fill("192.168.11.0/24")
    assert allowed.evaluate("(field) => field.validationMessage") == ""
    page.reload()
    manage.click()
    expect(scope).to_have_value("local")
    expect(allowed).to_have_value("192.168.11.0/24, 10.20.0.0/24")
    _recover_network_access(page, panel, origin + resource)
    page.evaluate(
        "handle => sessionStorage.setItem('open-energy-planner:mcp-consent', handle)", handle_id
    )
    page.reload()
    approval = panel.get_by_role("region", name="Approve MCP access")
    expect(approval).to_contain_text("Example AI client requests read-only access.")
    expect(approval).to_contain_text(callback)
    expect(approval.get_by_role("link", name="Return to client")).to_be_hidden()
    approval.get_by_role("button", name="Allow read-only access").click()
    expect(approval.get_by_role("link", name="Return to client")).to_have_attribute(
        "href", callback + "?code=synthetic-code"
    )
    assert state["decision"] == {"request": handle_id, "allow": True}
    assert page.evaluate("sessionStorage.getItem('open-energy-planner:mcp-consent')") is None
    page.unroute_all(behavior="ignoreErrors")


def _recover_network_access(page, panel, resource):
    """Test the policy recovery and uncertain-durability feedback from Access."""
    network_path = "**/v1/mcp-oauth/network"

    def recover(route):
        """Feed an unavailable load followed by a confirmed active replacement."""
        if route.request.method == "GET":
            route.fulfill(status=503)
        else:
            assert route.request.post_data_json == {
                "local_only": True,
                "networks": ["192.168.11.0/24"],
            }
            route.fulfill(json={**route.request.post_data_json, "durability_uncertain": True})

    page.route(network_path, recover)
    page.reload()
    panel.get_by_role("tab", name="Manage").click()
    scope = panel.get_by_label("HTTPS network access")
    expect(scope).to_have_value("")
    replace = panel.get_by_role("button", name="Replace network access")
    expect(replace).to_be_disabled()
    scope.select_option("local")
    panel.get_by_label("Allowed local networks").fill("192.168.11.0/24")
    replace.click()
    expect(panel.locator("#mcp-network-status")).to_contain_text(
        "The new network access is active."
    )
    expect(panel.get_by_label("MCP server URL", exact=True)).to_have_value(resource)
    page.unroute(network_path, recover)
