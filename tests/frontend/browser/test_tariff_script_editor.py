"""Verify the tariff-source editor through desktop and mobile Chromium."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, discover, edit_price_rule, sign_in


def tariff_peer(page, url):
    """Install the fixture responses around the real contract UI."""
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    current = page.request.get(url + "/v1/contracts", headers=headers).json()
    if current["status"] != "configured":
        saved = page.request.put(
            url + "/v1/contracts",
            headers=headers,
            data={
                "expected_version": current["version"],
                "contract_id": current["contract_id"],
                "market_area": "NL",
                "currency": "EUR",
                "periods": [
                    {
                        "effective_from": "2026-01-01",
                        "effective_until": None,
                        "import_formula": "market + 0.1",
                        "export_formula": "market",
                    }
                ],
            },
        )
        assert saved.ok, saved.text()
    state = {"saved": None, "tested": None, "elapsed": timedelta()}
    examples = [
        {"entity_id": "script.night_tariff", "name": "Night and day tariffs"},
        {"entity_id": "script.incomplete_tariff", "name": "Incomplete tariff"},
    ]

    def contract(route):
        """Add a synthetic catalogue and retain the validated browser selection."""
        if route.request.method == "PUT":
            state["saved"] = route.request.post_data_json["tariff_script"]
            body = {
                key: value
                for key, value in route.request.post_data_json.items()
                if key != "tariff_script"
            }
            response = route.fetch(post_data=body)
        else:
            response = route.fetch()
        assert response.ok
        data = response.json()
        data["tariff_scripts"] = examples
        data["home_assistant_currency"] = "EUR"
        if state["saved"]:
            data["tariff_script"] = state["saved"]
        route.fulfill(response=response, json=data)

    def start(route):
        """Correlate the simulated HA result to the selected script."""
        state["tested"] = route.request.post_data_json["entity_id"]
        route.fulfill(json={"request_id": "fixture"})

    def review(route):
        """Supply the validated pairs or a specific missing interval."""
        if state["tested"] == "script.incomplete_tariff":
            route.fulfill(json={"error": "Missing script prices for 2027-01-08T06:00:00+01:00"})
            return
        route.fulfill(
            json={
                "available_until": "2027-01-08T06:15:00+01:00",
                "valid_until": (
                    datetime.now(UTC) + state["elapsed"] + timedelta(minutes=15)
                ).isoformat(),
                "prices": [
                    {
                        "start": "2027-01-08T05:45:00+01:00",
                        "end": "2027-01-08T06:00:00+01:00",
                        "import": 0.18,
                        "export": 0.08,
                    },
                    {
                        "start": "2027-01-08T06:00:00+01:00",
                        "end": "2027-01-08T06:15:00+01:00",
                        "import": 0.27,
                        "export": 0.08,
                    },
                ],
            }
        )

    def preview_contract(route):
        """Use real price-rule validation with a synthetic peer in the browser fixture."""
        body = dict(route.request.post_data_json)
        body.pop("tariff_script", None)
        route.fulfill(response=route.fetch(post_data=body))

    page.route("**/v1/contracts", contract)
    page.route("**/v1/contracts/preview", preview_contract)
    page.route("**/v1/contracts/script-test", start)
    page.route("**/v1/contracts/script-test/fixture", review)
    return state


@pytest.mark.parametrize("app_site", ["prices"], indirect=True)
def test_script_tariff_editor_keeps_saved_source_until_validated(app_page):
    """Use a simulated peer response while exercising the real contract UI."""
    page, url = app_page
    state = tariff_peer(page, url)
    page.clock.install()
    page.goto(url + "/contract")
    sign_in(page)
    source = page.locator("#tariff-source")
    script = page.locator("#tariff-script")
    save = page.get_by_role("button", name="Save contract", exact=True)
    test = page.get_by_role("button", name="Test script", exact=True)
    expect(source).to_be_hidden()
    edit_price_rule(page)
    rule_name = page.get_by_label("Rule name (optional)", exact=True).locator("..")
    assert rule_name.evaluate("name => name.nextElementSibling.id === 'tariff-source-settings'")
    bonus = page.get_by_label("Include export bonus", exact=True)
    bonus.check()
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("")
    source.select_option("script")
    expect(source).to_have_value("market")
    expect(page.locator("#contract-status")).to_contain_text("Enter the bonus export cap")
    bonus.uncheck()
    source.select_option("script")
    script.select_option("script.incomplete_tariff")
    expect(save).to_be_disabled()
    test.click()
    expect(page.locator("#script-rate-status")).to_contain_text("Missing script prices")
    expect(save).to_be_disabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(source).to_be_hidden()
    edit_price_rule(page)
    expect(source).to_have_value("market")
    expect(page.get_by_label("Include export bonus", exact=True)).to_be_visible()
    expect(page.get_by_label("Price rule starts", exact=True)).to_be_visible()
    rule_name = page.get_by_label("Rule name (optional)", exact=True).locator("..")
    assert rule_name.evaluate("name => name.nextElementSibling.id === 'tariff-source-settings'")
    with page.expect_request(
        lambda request: (
            request.url.endswith("/v1/contracts/preview")
            and request.post_data_json["tariff_script"] == "script.night_tariff"
        )
    ):
        source.select_option("script")
        script.select_option("script.night_tariff")
    test.click()
    expect(page.locator("#tariff-currency")).to_have_text("EUR")
    expect(page.locator("#script-rate-status")).to_contain_text("Rates available until")
    expect(page.locator("#script-rate-table tbody tr")).to_have_count(2)
    expect(page.locator("#script-rate-table")).to_contain_text("0.27")
    expect(page.locator("#script-rate-table")).to_contain_text("0.08")
    preview = page.locator("#script-rate-table .table-scroll")
    assert preview.evaluate("node => node.scrollWidth <= node.clientWidth")
    expect(page.get_by_label("Import formula", exact=True)).to_be_hidden()
    expect(page.get_by_role("heading", name="Effective dates", exact=True)).to_be_hidden()
    expect(page.get_by_label("Include export bonus", exact=True)).to_be_hidden()
    expect(page.get_by_role("heading", name="Current bonus budget", exact=True)).to_be_hidden()
    expect(save).to_be_enabled()
    state["elapsed"] = timedelta(minutes=15, seconds=1)
    page.clock.fast_forward(15 * 60 * 1000 + 1000)
    expect(save).to_be_disabled()
    test.click()
    expect(save).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    captures = Path("results/ci/tariff-source")
    captures.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.fonts.ready.then(() => window.scrollTo(0, 0))")
    page.screenshot(
        path=str(captures / f"script-tariffs-{page.viewport_size['width']}.png"), full_page=True
    )
    save.click()
    expect(source).to_be_hidden()
    expect(page.locator("#contract-summary")).to_contain_text("Night and day tariffs")
    expect(page.get_by_role("heading", name="Current bonus budget", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Add price rule", exact=True).click()
    expect(source).to_have_value("script")
    expect(page.get_by_role("heading", name="Effective dates", exact=True)).to_be_visible()
