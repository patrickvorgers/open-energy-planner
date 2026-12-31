"""Responsive app-owned setup against real authenticated API/storage, without physical devices."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from open_energy_planner.contracts.calculation.formula import Formula
from tests.frontend.browser.helpers import (
    TOKEN,
    add_price_rule,
    assert_floating_save_bar,
    discover,
    edit_price_rule,
    sign_in,
    wait_for_product_reads,
)


@pytest.mark.parametrize("app_site", ["savings_corrected"], indirect=True)
def test_overview_retains_original_expectations_beside_successful_contract_correction(app_page):
    """Desktop/mobile identify corrected expected costs separately from original advice and measured evaluation."""
    page, url = app_page
    page.goto(url + "/overview?plan=browser-original-plan")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#expected-benefit")).to_contain_text("Contract updated")
    expect(page.locator("#expected-benefit")).to_contain_text("without re-optimization")
    expect(page.get_by_text("Original and repriced expected costs", exact=True)).to_have_count(0)
    selected = page.locator("#plan-version").input_value()
    original = page.request.get(
        url + "/v1/plans/" + selected, headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    comparison = page.request.get(
        url + "/v1/plans/" + selected + "/comparison",
        headers={"Authorization": "Bearer " + TOKEN},
    ).json()
    assert comparison["comparison"]["ems_costs"] != comparison["valuation"]["ems_costs"]
    # Two kWh consumed from storage cost 0.40 originally and 0.80 at the corrected 0.40/kWh.
    expect(page.locator("#ems-costs > dl dd").first).to_have_text("0.80 EUR")
    expect(page.locator("#self-consumption-costs > dl dd").first).to_have_text("0.80 EUR")
    for host in ("ems-costs", "self-consumption-costs"):
        card = page.locator("#" + host)
        expect(card).to_contain_text("Contract updated")
        expect(card).to_contain_text("Calculated")
        expect(card.locator("time")).to_be_visible()
        expect(card.locator("time")).to_have_attribute(
            "datetime", comparison["valuation"]["evaluated_at"]
        )
        expect(card.locator("[data-benefit-state]")).to_have_attribute(
            "data-benefit-state", "unavailable"
        )
        card.get_by_text("Cost breakdown", exact=True).click()
        expect(card.locator(".original-costs")).to_be_visible()
        expect(card.locator(".original-costs")).to_contain_text("0.40 EUR")
        expect(
            card.get_by_text("Battery value change (not cash)", exact=True).first.locator("..")
        ).to_contain_text("-0.80 EUR")
        expect(
            card.get_by_text("Net electricity cost", exact=True).first.locator("..")
        ).to_contain_text("0.00 EUR")
    expect(page.locator("#reference-costs")).to_contain_text("Original contract")
    expect(page.locator("#reference-costs > dl dd").first).to_have_text("0.60 EUR")
    expect(page.locator("#ems-costs > dl dd")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    captures = Path("results/ci/compact-planning")
    captures.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.fonts.ready")
    card = page.locator("#ems-costs").locator("..")
    card.screenshot(path=str(captures / f"repriced-costs-{page.viewport_size['width']}.png"))
    first = datetime.fromisoformat(
        comparison["plan"]["input_snapshot"]["problem"]["intervals"][0]["start"]
    )
    page.clock.set_fixed_time(first + timedelta(minutes=15))
    with page.expect_response(
        lambda response: "/comparison?start=" in response.url
    ) as period_response:
        page.locator("#plan-version").dispatch_event("change")
    period = period_response.value.json()
    assert datetime.fromisoformat(period["period"]["start"]) == first + timedelta(minutes=15)
    assert datetime.fromisoformat(period["period"]["end"]) == first + timedelta(minutes=30)
    assert period["period"]["duration_h"] == 0.25
    expect(page.locator("#ems-costs .selected-period-costs dd").first).to_have_text("0.20 EUR")
    expect(page.locator("#ems-costs .selected-period-costs dd").nth(1)).to_have_text("0.10 EUR")
    expect(page.locator("#ems-costs .selected-period-costs")).not_to_contain_text(
        "Contract updated"
    )
    expect(page.locator("#ems-costs .contract-valuation dd")).to_have_text("0.80 EUR")
    expect(card).to_contain_text("Original contract rates for this selected period")
    card.get_by_role("link", name="Open full original plan", exact=True).click()
    expect(page.locator("#ems-costs > dl dd").first).to_have_text("0.80 EUR")
    assert (
        page.request.get(
            url + "/v1/plans/" + selected,
            headers={"Authorization": "Bearer " + TOKEN},
        ).json()
        == original
    )


@pytest.mark.parametrize("app_site", ["savings_corrected"], indirect=True)
@pytest.mark.parametrize("retained_success", [False, True])
def test_contract_valuation_failure_and_late_period_response_keep_correct_basis(
    app_page, retained_success
):
    """A failed correction retains its last success. A late original-period result cannot overwrite the full valuation."""
    page, url = app_page

    def failed_correction(route):
        """Supply the canonical API failure projection while retaining real amounts and optional successful valuation."""
        response = route.fetch().json()
        response["valuation_status"] = {
            "issue": (
                "Plan repricing evidence is unavailable. Check archived inputs and contract coverage. "
                "The last successful valuation is retained."
            )
        }
        if not retained_success:
            response["valuation"] = None
        route.fulfill(json=response)

    page.route("**/comparison?view=simulations", failed_correction)
    page.goto(url + "/overview?plan=browser-original-plan")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#expected-benefit")).to_contain_text(
        "Repricing unavailable: Plan repricing evidence is unavailable. "
        "Check archived inputs and contract coverage. The last successful valuation is retained."
    )
    expected = "0.80 EUR" if retained_success else "0.40 EUR"
    expect(page.locator("#ems-costs > dl dd").first).to_have_text(expected)
    if not retained_success:
        expect(page.locator("#ems-costs")).not_to_contain_text("Contract updated")
    original = page.request.get(
        url + "/v1/plans/browser-original-plan", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    first = datetime.fromisoformat(original["input_snapshot"]["problem"]["intervals"][0]["start"])
    held = []

    def hold_period(route):
        """Signal actual route interception rather than assuming the loading label implies a queued request."""
        held.append(route)
        page.evaluate("window.periodReadHeld = true")

    page.route("**/comparison?start=**", hold_period)
    page.clock.set_fixed_time(first + timedelta(minutes=15))
    page.locator("#plan-version").dispatch_event("change")
    expect(page.locator(".scenario-period").first).to_contain_text("Loading expected costs")
    page.wait_for_function("() => window.periodReadHeld === true")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    assert held
    if retained_success:
        expect(page.locator("#ems-costs .contract-valuation")).to_be_visible()
        expect(page.locator("#ems-costs .contract-valuation dd")).to_have_text("0.80 EUR")
    page.clock.set_fixed_time(first)
    page.get_by_role("button", name="Full period", exact=False).click()
    expect(page.locator("#ems-costs > dl dd").first).to_have_text(expected)
    for route in held:
        route.fulfill(response=route.fetch())
    wait_for_product_reads(page)
    expect(page.locator("#ems-costs > dl dd").first).to_have_text(expected)
    if retained_success:
        expect(page.locator("#ems-costs")).to_contain_text("Contract updated")


def _hold_or_reject_original_cost_slice(page, slice_state):
    """Keep the original period request visibly pending or failed until the assertion."""
    held = []
    if slice_state == "loading":

        def hold_slice(route):
            """Confirm interception before releasing every pending original-period response."""
            held.append(route)
            page.evaluate("window.defaultPeriodHeld = true")

        page.route("**/comparison?start=**", hold_slice)
    elif slice_state == "failure":
        page.route(
            "**/comparison?start=**",
            lambda route: route.fulfill(status=503, body="Synthetic period unavailable"),
        )
    return held


def _assert_original_and_revalued_cost_cards(page, savings_now, slice_state):
    """Keep original period costs and whole-plan contract repricing visible independently."""
    for host in ("ems-costs", "self-consumption-costs"):
        card = page.locator("#" + host)
        expect(card.locator(".contract-valuation")).to_be_visible()
        expect(card.locator(".contract-valuation dd")).to_have_text("0.80 EUR")
        expect(card.locator(".valuation-period")).to_be_visible()
        expect(card.locator(".valuation-period")).to_contain_text("Full original plan")
        expect(card.locator(".valuation-period")).to_contain_text("11/12/2026, 12:00 AM")
        expect(card.locator(".valuation-period")).to_contain_text("11/12/2026, 12:30 AM")
        expect(card.locator(".valuation-calculated")).to_have_attribute(
            "datetime", savings_now.isoformat()
        )
        expect(card.locator(".selected-period-costs dd").first).to_have_text(
            "0.20 EUR" if slice_state == "available" else "- EUR"
        )
        expect(card.locator(".selected-period-costs dd").nth(1)).to_have_text(
            "0.10 EUR" if slice_state == "available" else "- EUR"
        )
        expect(card.locator(".selected-period-costs")).to_contain_text("Original contract")
        expect(card.get_by_text("Import cost", exact=True).first).not_to_be_visible()


def _assert_original_cost_slice_status(page, slice_state, held):
    """Verify the original cost slice or its explicit loading and failure status."""
    caption = page.locator("#ems-costs").locator("..").locator(".scenario-period")
    if slice_state == "available":
        expect(caption).to_contain_text("11/12/2026, 12:15 AM")
        expect(caption).to_contain_text("11/12/2026, 12:30 AM")
        expect(caption).not_to_contain_text("hours")
        expect(caption).to_contain_text("Original contract")
        expect(page.locator("#reference-costs > dl dd").first).to_have_text("0.30 EUR")
    elif slice_state == "loading":
        expect(caption).to_contain_text("Loading expected costs")
        page.wait_for_function("() => window.defaultPeriodHeld === true")
        for route in held:
            route.fulfill(response=route.fetch())
        wait_for_product_reads(page)
    else:
        expect(caption).to_contain_text("Expected costs for the selected period are unavailable")


@pytest.mark.parametrize("app_site", ["savings_corrected"], indirect=True)
@pytest.mark.parametrize("savings_now", [datetime(2026, 11, 13, 12, tzinfo=UTC)])
@pytest.mark.parametrize("slice_state", ["available", "loading", "failure"])
def test_latest_plan_shows_full_contract_valuation_by_default_after_first_quarter(
    app_page, savings_now, slice_state
):
    """Default ongoing advice shows the 0.80 whole-plan correction beside original remaining-quarter cost 0.20."""
    page, url = app_page
    # The teaching plan starts at yesterday's midnight and consumes two kWh at 0.20 originally or 0.40 corrected.
    first = savings_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    page.clock.set_fixed_time(first + timedelta(minutes=15))
    held = _hold_or_reject_original_cost_slice(page, slice_state)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    if slice_state != "loading":
        wait_for_product_reads(page)
    assert "plan=" not in page.url
    _assert_original_and_revalued_cost_cards(page, savings_now, slice_state)
    _assert_original_cost_slice_status(page, slice_state, held)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
def test_contract_editor_previews_saves_and_preserves_conflicting_edits(app_page):
    """Desktop/mobile and ingress edit real dated formulas, preview exact rates and retain unsaved edits on conflict."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    if "hassio_ingress" not in url:
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_label("Contract name", exact=True)).to_have_count(0)
    expect(page.get_by_label("Contract starts", exact=True)).to_be_visible()
    assert_floating_save_bar(page)
    expect(page.get_by_label("Market area", exact=True)).to_have_count(0)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_label("Import formula", exact=True).fill("(market + 0.10) * 1.21")
    page.get_by_label("Export formula", exact=True).fill("market - 0.02")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_disabled()
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.10 * max(market, 0)")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("7500")
    page.get_by_label("Paid window", exact=True).select_option("daylight")
    expect(page.locator("#contract-preview .price-preview:visible")).to_contain_text("0.24")
    expect(page.locator("#contract-preview .price-preview:visible")).to_contain_text("-0.12")
    expect(page.locator("#contract-preview .price-preview:visible")).to_contain_text("Extra bonus")
    expect(page.locator("#contract-preview .price-preview:visible")).to_contain_text("0.01")
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    expect(page.locator("#bonus-budgets")).to_contain_text("Budget unavailable")
    page.get_by_role("button", name="Edit price rule", exact=True).click()
    edit_price_rule(page)
    page.get_by_label("Import formula", exact=True).fill("market + 0.15")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_disabled()
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.route(
        "**/v1/contracts",
        lambda route: (
            route.fulfill(status=409, body="Contract changed. Reload before saving")
            if route.request.method == "PUT"
            else route.continue_()
        ),
    )
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Your edits are retained")
    expect(page.get_by_label("Import formula", exact=True)).to_have_value("market + 0.15")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    edit_price_rule(page)
    page.get_by_label("Import formula", exact=True).fill("__import__('os')")
    expect(page.locator("#contract-status")).to_contain_text(
        "Price rule 1: Correct the import formula."
    )
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_disabled()


def test_contract_delayed_preview_cannot_validate_newer_edits(app_page):
    """A response for an older formula cannot enable saving or show stale rates after the user edits again."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_label("Market area", exact=True)).to_have_count(0)
    pending = []
    page.route("**/v1/contracts/preview", lambda route: pending.append(route))
    edit_price_rule(page)
    formula = page.get_by_label("Import formula", exact=True)
    with page.expect_request("**/v1/contracts/preview"):
        formula.fill("market + 0.19")
    formula.fill("market + 0.20")
    assert len(pending) == 1
    pending[0].fulfill(json={"preview": [[{"market": 0, "buy_price": 999, "sell_price": 0}]]})
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_disabled()
    expect(page.locator("#contract-preview")).to_be_empty()


def prepare_preview_order_draft(app_page):
    """Prepare a valid browser draft while keeping automatic preview timers paused."""
    page, url = app_page
    discover(page, url)
    now = datetime.now(UTC)
    page.clock.install(time=now)
    page.clock.pause_at(now + timedelta(seconds=1))
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_label("Import formula", exact=True).fill("market + 0.20")
    page.get_by_label("Export formula", exact=True).fill("market")
    return page


@pytest.mark.parametrize("latest_success", [True, False], ids=["latest-success", "latest-error"])
def test_contract_ignores_out_of_order_previews_for_same_draft(app_page, latest_success):
    """The newer response owns prices, save eligibility, and feedback for an identical draft."""
    page = prepare_preview_order_draft(app_page)
    pending = []
    formula = page.get_by_label("Import formula", exact=True)
    save = page.get_by_role("button", name="Save contract", exact=True)
    response_table = page.locator("#contract-preview .price-preview:visible")
    status = page.locator("#contract-status")

    def hold_preview(route):
        """Publish the held count so the test waits for interception before replying."""
        pending.append(route)
        page.locator("body").evaluate(
            "(body, count) => body.dataset.heldPreviews = count", str(len(pending))
        )

    page.route("**/v1/contracts/preview", hold_preview)
    for count in (1, 2):
        formula.dispatch_event("input")
        page.clock.run_for(650)
        expect(page.locator("body")).to_have_attribute("data-held-previews", str(count))
    assert pending[0].request.post_data_json == pending[1].request.post_data_json

    success = {"preview": [[{"market": 0.1, "buy_price": 0.3, "sell_price": 0.1}]]}
    if latest_success:
        pending[1].fulfill(json=success)
        expect(save).to_be_enabled()
        pending[0].fulfill(status=503, body="Older preview unavailable")
        wait_for_product_reads(page)
        expect(save).to_be_enabled()
        expect(response_table).to_contain_text("0.30")
        expect(status).to_contain_text("Rates validated")
    else:
        pending[1].fulfill(status=503, body="Newest preview unavailable")
        expect(status).to_contain_text("Newest preview unavailable")
        pending[0].fulfill(json=success)
        wait_for_product_reads(page)
        expect(save).to_be_disabled()
        expect(response_table).to_have_count(0)
        expect(status).to_contain_text("Newest preview unavailable")


def test_automatic_contract_preview_times_out_and_can_retry(app_page):
    """A missing response leaves the draft intact and exposes an explicit retry."""
    page = prepare_preview_order_draft(app_page)
    retry = page.get_by_role("button", name="Retry rate check", exact=True)
    save = page.get_by_role("button", name="Save contract", exact=True)
    expect(retry).to_be_hidden()
    page.evaluate("""() => {
        const fetchNormally = window.fetch;
        AbortSignal.timeout = milliseconds => {
            const controller = new AbortController();
            setTimeout(() => controller.abort(new DOMException("Test timeout", "TimeoutError")), milliseconds);
            return controller.signal;
        };
        window.fetch = (url, options) => {
            if (!String(url).endsWith("/v1/contracts/preview")) {
                return fetchNormally(url, options);
            }
            window.fetch = fetchNormally;
            return new Promise((resolve, reject) => {
                options.signal.addEventListener("abort", () => reject(options.signal.reason));
            });
        };
    }""")
    page.clock.run_for(650)
    expect(save).to_be_disabled()
    page.clock.run_for(10_000)
    expect(page.locator("#contract-status")).to_contain_text("The rate check timed out")
    expect(page.get_by_label("Import formula", exact=True)).to_have_value("market + 0.20")

    retry.click()
    expect(save).to_be_enabled()
    expect(retry).to_be_hidden()
    expect(page.locator("#contract-preview .price-preview")).to_be_visible()


def preview_with_pending_history(route):
    """Keep the real rate preview and request one later bonus-history refresh."""
    response = route.fetch()
    route.fulfill(response=response, json={**response.json(), "bonus_history_pending": True})


def test_contract_pending_preview_cannot_overwrite_saved_result(app_page):
    """A successful write stays authoritative after a pending preview fails."""
    page = prepare_preview_order_draft(app_page)
    save = page.get_by_role("button", name="Save contract", exact=True)
    save_bar = page.locator("#contract-save-bar")
    status = page.locator("#contract-status")
    page.route("**/v1/contracts/preview", preview_with_pending_history, times=1)
    with page.expect_response("**/v1/contracts/preview") as validation:
        page.clock.run_for(650)
    assert validation.value.ok
    expect(save).to_be_enabled()

    pending = []
    page.route("**/v1/contracts/preview", lambda route: pending.append(route))
    with page.expect_request("**/v1/contracts/preview"):
        page.clock.run_for(3000)
    with page.expect_response(
        lambda response: response.request.method == "PUT" and response.url.endswith("/v1/contracts")
    ) as write:
        save.click()
    assert write.value.ok
    expect(status).to_contain_text("Contract saved")
    expect(save_bar).to_have_attribute("data-save-state", "saved")

    assert len(pending) == 1
    pending[0].fulfill(status=503, body="Previous preview unavailable")
    wait_for_product_reads(page)
    expect(status).to_contain_text("Contract saved")
    expect(save_bar).not_to_contain_text("Changes remain unsaved")


def test_bonus_checkbox_only_edit_requires_fresh_preview_before_save(app_page):
    """A saved bonus cannot reuse an older preview when only its battery restriction changes."""
    from tests.app.contract.support.settings import settings

    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = settings()
    body["bonuses"] = [
        {
            "rule_id": "saved-bonus",
            "effective_from": body["periods"][0]["effective_from"],
            "rate_formula": "0.03",
            "cap_kwh": 5000,
            "timezone": "UTC",
        }
    ]
    response = page.request.put(url + "/v1/contracts", headers=headers, data=body)
    assert response.ok, f"Contract setup failed (HTTP {response.status})"
    page.goto(url + "/contract")
    sign_in(page)
    edit_price_rule(page)
    expect(page.locator("#contract-preview .price-preview")).to_be_visible()
    restriction = page.get_by_role(
        "checkbox", name="Prevent battery export during paid window", exact=True
    )
    expect(restriction).not_to_be_checked()
    save = page.get_by_role("button", name="Save contract", exact=True)
    pending = []
    page.route("**/v1/contracts/preview", lambda route: pending.append(route))
    with page.expect_request("**/v1/contracts/preview"):
        restriction.dispatch_event("change")
    with page.expect_request("**/v1/contracts/preview", timeout=5000) as changed_preview:
        restriction.check()
    expect(save).to_be_disabled()
    assert changed_preview.value.post_data_json["bonuses"][0]["prevent_battery_export"] is True
    assert len(pending) == 2
    previous_preview = pending[0].request.post_data_json
    previous_preview["bonuses"][0]["prevent_battery_export"] = True
    assert changed_preview.value.post_data_json == previous_preview
    with page.expect_request_finished(predicate=lambda request: request == pending[0].request):
        pending[0].continue_()
    page.evaluate("() => new Promise(requestAnimationFrame)")
    expect(save).to_be_disabled()
    expect(page.locator("#contract-preview")).to_be_empty()
    pending[1].continue_()
    expect(save).to_be_enabled()
    save.click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert saved["bonuses"][0]["prevent_battery_export"] is True
    page.reload()
    sign_in(page)
    edit_price_rule(page)
    expect(restriction).to_be_checked()
    with page.expect_request("**/v1/contracts/preview", timeout=5000):
        restriction.uncheck()
    expect(save).to_be_disabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("button", name="Edit price rule", exact=True)).to_be_visible()
    pending[-1].abort()
    assert (
        page.request.get(url + "/v1/contracts", headers=headers).json()["version"]
        == saved["version"]
    )
    edit_price_rule(page)
    expect(restriction).to_be_checked()


def test_contract_calendar_controls_have_readable_choices_and_no_timezone_setting(app_page):
    """New price/bonus dates use HA-local midnight. Calendar/anniversary choices replace editable reset parts and timezone."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    start = page.get_by_label("Price rule starts", exact=True)
    expect(start).to_have_attribute("type", "date")
    start.fill("2026-05-12")
    edit_price_rule(page)
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    expect(page.get_by_label("Bonus starts", exact=True)).to_have_count(0)
    expect(page.get_by_label("Bonus rule ID", exact=True)).to_have_count(0)
    expect(page.get_by_label("Bonus timezone", exact=True)).to_have_count(0)
    expect(page.get_by_label("Annual reset month", exact=True)).to_have_count(0)
    expect(page.get_by_label("Annual reset", exact=True).locator("option")).to_have_text(
        ["Calendar year (1 January)", "Contract anniversary"]
    )
    expect(page.get_by_label("Paid window", exact=True).locator("option")).to_have_text(
        ["Always", "Clock", "Daylight", "Monthly schedule"]
    )


def test_contract_anniversary_is_derived_from_contract_start_not_bonus_start(app_page):
    """A May contract with an August complete price rule resets its bonus in May, independently of the replacement date."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_label("Market area", exact=True)).to_have_count(0)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-05-12")
    page.get_by_label("Price rule starts", exact=True).fill("2026-08-20")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("1000")
    page.get_by_label("Annual reset", exact=True).select_option("contract_anniversary")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    result = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert result["periods"][0]["contract_start"] == "2026-05-11T22:00:00+00:00"
    assert result["periods"][0]["effective_from"] == "2026-08-19T22:00:00+00:00"
    assert result["bonuses"][0]["effective_from"] == "2026-08-19T22:00:00+00:00"
    assert (result["bonuses"][0]["reset_month"], result["bonuses"][0]["reset_day"]) == (5, 12)


@pytest.mark.parametrize(
    "app_page",
    [{"width": width, "height": 2400} for width in (1440, 768, 390)],
    indirect=True,
)
def test_export_bonus_panel_groups_all_controls_and_preserves_toggle_values(app_page):
    """The bonus panel contains only bonus controls and keeps drafts when its keyboard toggle changes."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_price_rule(page)
    bonus_toggle = page.get_by_role("checkbox", name="Include export bonus", exact=True)
    bonus_toggle.check()
    page.get_by_label("Extra export rate", exact=True).fill("0.50 * market")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("6000")
    page.get_by_label("Paid window", exact=True).select_option("clock")
    page.get_by_label("Window start", exact=True).fill("06:00")
    page.get_by_label("Window end", exact=True).fill("22:00")
    page.get_by_role("checkbox", name="Enable price condition", exact=True).check()
    directory = Path("results/ci/bonus-settings")
    directory.mkdir(parents=True, exist_ok=True)
    page.locator("#contract-periods").screenshot(
        path=str(directory / f"editor-{page.viewport_size['width']}.png")
    )
    panel = page.get_by_role("region", name="Export bonus settings", exact=True)
    expect(panel).to_be_visible()
    expect(panel.get_by_role("checkbox", name="Include export bonus", exact=True)).to_be_checked()
    for label in (
        "Extra export rate",
        "Annual export cap (kWh)",
        "Price expression",
        "Comparison",
        "Threshold (€/kWh)",
        "Annual reset",
        "Paid window",
        "Window start",
        "Window end",
    ):
        expect(panel.get_by_label(label, exact=True)).to_be_visible()
    expect(panel.get_by_label("Export formula", exact=True)).to_have_count(0)
    expect(panel.get_by_label("Import formula", exact=True)).to_have_count(0)
    expect(
        panel.get_by_role("checkbox", name="Prevent battery export during paid window", exact=True)
    ).to_be_visible()
    assert panel.evaluate("element => parseFloat(getComputedStyle(element).borderLeftWidth) >= 1")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    panel.screenshot(path=str(directory / f"panel-{page.viewport_size['width']}.png"))
    bonus_toggle.focus()
    page.keyboard.press("Space")
    expect(panel.get_by_label("Extra export rate", exact=True)).not_to_be_visible()
    expect(bonus_toggle).to_be_enabled()
    page.keyboard.press("Space")
    expect(panel.get_by_label("Extra export rate", exact=True)).to_have_value("0.50 * market")
    expect(panel.get_by_label("Annual export cap (kWh)", exact=True)).to_have_value("6000")
    expect(panel.get_by_role("checkbox", name="Enable price condition", exact=True)).to_be_checked()
    assert (
        page.request.get(
            url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
        ).json()["version"]
        is None
    )


def _open_unsaved_export_bonus(page, url):
    """Set the ordinary bonus in the editor and prevent an implicit contract save."""
    expect(page.get_by_label("Market area", exact=True)).to_have_count(0)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.03")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("1000")
    expect(page.locator("#contract-save-state")).to_contain_text("Unsaved changes")
    before_save = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert before_save["status"] == "not_configured"
    save_bounds = page.get_by_role("button", name="Save contract", exact=True).bounding_box()
    assert save_bounds and 0 <= save_bounds["y"] < page.viewport_size["height"]


def _assert_price_condition_group_layout(page):
    """Keep condition fields, help and preview bounded as a distinct control group."""
    condition = page.get_by_role("group", name="Price condition", exact=True)
    bounds = condition.bounding_box()
    labels = condition.locator("label").all()
    field_bounds = [label.bounding_box() for label in labels]
    assert bounds and len(field_bounds) == 3
    for field_box in field_bounds:
        assert field_box and field_box["x"] >= bounds["x"] + 12
        assert field_box["x"] + field_box["width"] <= bounds["x"] + bounds["width"] - 12
    previous_bottom = max(box["y"] + box["height"] for box in field_bounds[:2])
    assert 12 <= field_bounds[2]["y"] - previous_bottom <= 24
    preview_bounds = condition.get_by_role("status").bounding_box()
    assert preview_bounds
    assert preview_bounds["y"] + preview_bounds["height"] <= bounds["y"] + bounds["height"] - 12
    condition.screenshot(
        path=f"results/ci/price-condition-{page.viewport_size['width']}.png",
        style=".settings-toolbar { visibility:hidden; }",
    )


def _save_and_read_back_price_condition(page, expression, toggle):
    """Preview, persist and reopen the exact decimal condition."""
    expression.fill("market + 0.02")
    comparison = page.get_by_label("Comparison", exact=True)
    assert comparison.locator("option").all_text_contents() == [
        "Greater than",
        "Greater than or equal to",
        "Less than",
        "Less than or equal to",
        "Equal to",
        "Not equal to",
    ]
    comparison.select_option("less_than_or_equal")
    page.get_by_label("Threshold (€/kWh)", exact=True).fill("0.0200000000000000000000000001")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    page.reload()
    sign_in(page)
    edit_price_rule(page)
    expect(toggle).to_be_checked()
    expect(expression).to_have_value("market + 0.02")
    expect(comparison).to_have_value("less_than_or_equal")
    expect(page.get_by_label("Threshold (€/kWh)", exact=True)).to_have_value(
        "0.0200000000000000000000000001"
    )


def test_optional_price_comparison_previews_saves_reloads_and_disables(app_page):
    """Desktop/mobile edit an explicit gate using native controls. Save/reload preserves it and disabling removes it."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    sign_in(page)
    _open_unsaved_export_bonus(page, url)
    expression = page.get_by_label("Price expression", exact=True)
    expect(expression).to_be_hidden()
    toggle = page.get_by_role("checkbox", name="Enable price condition", exact=True)
    toggle.focus()
    page.keyboard.press("Space")
    expect(expression).to_have_value("market")
    _assert_price_condition_group_layout(page)
    _save_and_read_back_price_condition(page, expression, toggle)
    edit_price_rule(page)
    toggle.uncheck()
    expect(expression).to_be_hidden()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    result = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert result["bonuses"][0]["price_condition"] is None
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_contract_editor_waits_for_home_assistant_timezone(app_page):
    """Before HA discovery, date-only contract editing stays unavailable instead of assuming UTC."""
    page, url = app_page
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("installation timezone is required")
    expect(page.get_by_label("Price rule starts", exact=True)).to_have_count(0)


def test_price_rules_replace_at_next_start_without_editable_end_dates(app_page):
    """Desktop/mobile save consecutive rules using starts only. The latest rule remains open-ended and removal reconnects coverage."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_label("Market area", exact=True)).to_have_count(0)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    expect(page.get_by_label("Price rule ends", exact=True)).to_have_count(0)
    add_price_rule(page)
    page.get_by_label("Price rule starts", exact=True).nth(1).fill("2026-07-01")
    page.get_by_label("Import formula", exact=True).nth(1).fill("market + 0.20")
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    body = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert (
        body["periods"][0]["effective_until"]
        == body["periods"][1]["effective_from"]
        == "2026-06-30T22:00:00+00:00"
    )
    assert body["periods"][1]["effective_until"] is None
    page.locator("#price-rule-select").select_option("1")
    page.locator("#contract-more summary").click()
    page.get_by_role("button", name="Delete selected price rule", exact=True).click()
    page.get_by_role("alertdialog").get_by_role(
        "button", name="Delete price rule", exact=True
    ).click()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    body = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert len(body["periods"]) == 1 and body["periods"][0]["effective_until"] is None


def _seed_duplicate_price_rules(page, url, latest_year):
    """Store two dated price rules with a bonus on the older one."""
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    response = page.request.put(
        url + "/v1/contracts",
        headers=headers,
        data={
            "contract_id": "duplicate-example",
            "market_area": "NL",
            "currency": "EUR",
            "expected_version": None,
            "periods": [
                {
                    "contract_start": "2026-05-11T22:00:00+00:00",
                    "effective_from": "2026-05-31T22:00:00+00:00",
                    "effective_until": f"{latest_year}-09-30T22:00:00+00:00",
                    "import_formula": "market + 0.11",
                    "export_formula": "market - 0.02",
                },
                {
                    "contract_start": "2026-05-11T22:00:00+00:00",
                    "effective_from": f"{latest_year}-09-30T22:00:00+00:00",
                    "import_formula": "market + 0.30",
                    "export_formula": "market",
                    "effective_until": None,
                },
            ],
            "bonuses": [
                {
                    "rule_id": "annual-bonus",
                    "effective_from": "2026-05-31T22:00:00+00:00",
                    "rate_formula": "0.03",
                    "cap_kwh": 1000,
                    "timezone": "Europe/Amsterdam",
                },
            ],
        },
    )
    assert response.ok, response.text()
    return headers, page.request.get(url + "/v1/contracts", headers=headers).json()


def _confirm_duplicate_price_rule_menu(page, selector, latest_year):
    """Check spacing, confirmation and keyboard dismissal before reopening the dialog."""
    more = page.get_by_label("More price rule actions", exact=True)
    duplicate = page.get_by_role("button", name="Duplicate price rule", exact=True)
    delete = page.get_by_role("button", name="Delete selected price rule", exact=True)
    more.click()
    expect(duplicate).to_be_visible()
    expect(delete).to_be_visible()
    duplicate_box = duplicate.bounding_box()
    delete_box = delete.bounding_box()
    assert duplicate_box is not None and delete_box is not None
    assert delete_box["y"] - (duplicate_box["y"] + duplicate_box["height"]) >= 6
    if latest_year == 2026:
        captures = Path("results/ci/duplicate-price-rule")
        captures.mkdir(parents=True, exist_ok=True)
        page.evaluate("document.fonts.ready")
        page.screenshot(path=str(captures / f"menu-{page.viewport_size['width']}.png"))
    duplicate.click()
    dialog = page.get_by_role("alertdialog", name="Duplicate price rule?")
    expect(dialog).to_contain_text(f"1/1/{latest_year + 1}")
    expect(dialog).to_contain_text("export bonus settings")
    if latest_year == 2026:
        captures = Path("results/ci/duplicate-price-rule")
        captures.mkdir(parents=True, exist_ok=True)
        page.evaluate("document.fonts.ready")
        page.screenshot(path=str(captures / f"confirmation-{page.viewport_size['width']}.png"))
    page.keyboard.press("Escape")
    expect(more).to_be_focused()
    expect(selector.locator("option")).to_have_count(2)

    more.click()
    duplicate.click()
    return dialog


def _save_and_check_copied_price_rule(page, url, headers, draft):
    """Verify the saved copy preserves inherited terms and adjacent rule boundaries."""
    draft.get_by_label("Price rule starts", exact=True).fill("2026-09-01")
    draft.get_by_label("Import formula", exact=True).fill("market + 0.12")
    save = page.get_by_role("button", name="Save contract", exact=True)
    expect(save).to_be_enabled()
    save.click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    first, copied, later = saved["periods"]
    assert first["import_formula"] == "market + 0.11"
    assert first["effective_until"] == copied["effective_from"] == "2026-08-31T22:00:00+00:00"
    assert copied["effective_until"] == later["effective_from"]
    assert copied["import_formula"] == "market + 0.12"
    assert copied["export_formula"] == first["export_formula"]
    assert copied["contract_start"] == first["contract_start"]
    assert saved["bonuses"][0]["rule_id"] == saved["bonuses"][1]["rule_id"]
    assert saved["bonuses"][1]["cap_kwh"] == 1000


@pytest.mark.parametrize("latest_year", [2026, 2027])
def test_duplicate_price_rule_confirms_and_saves_selected_terms(app_page, latest_year):
    """Copy the selected saved rule into an editable, unsaved draft on both viewports."""
    page, url = app_page
    headers, before = _seed_duplicate_price_rules(page, url, latest_year)
    page.clock.set_fixed_time(datetime(2026, 12, 20, tzinfo=UTC))
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    selector = page.locator("#price-rule-select")
    selector.select_option("0")
    expect(page.locator("#selected-rule-until")).to_have_text(f"Until 10/1/{latest_year}")

    dialog = _confirm_duplicate_price_rule_menu(page, selector, latest_year)
    dialog.get_by_role("button", name="Create copy", exact=True).click()
    draft = page.locator("#contract-periods > details:not([hidden])")
    start = draft.get_by_label("Price rule starts", exact=True)
    expect(start).to_have_value(f"{latest_year + 1}-01-01")
    expect(start).to_be_focused()
    expect(draft.get_by_label("Contract starts", exact=True)).to_have_value("2026-05-12")
    expect(draft.get_by_label("Import formula", exact=True)).to_have_value("market + 0.11")
    expect(draft.get_by_label("Export formula", exact=True)).to_have_value("market - 0.02")
    expect(draft.get_by_role("checkbox", name="Include export bonus", exact=True)).to_be_checked()
    expect(draft.get_by_label("Extra export rate", exact=True)).to_have_value("0.03")
    assert page.request.get(url + "/v1/contracts", headers=headers).json() == before

    _save_and_check_copied_price_rule(page, url, headers, draft)


def test_cancel_restored_contract_edit_allows_selecting_another_rule(app_page):
    """Exit an unchanged edit without writing and reopen another saved price rule."""
    page, url = app_page
    headers, before = _seed_duplicate_price_rules(page, url, 2026)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()

    selector = page.locator("#price-rule-select")
    selector.select_option("0")
    page.get_by_role("button", name="Edit price rule", exact=True).click()
    formula = page.locator("#contract-periods > details:not([hidden])").get_by_label(
        "Import formula", exact=True
    )
    original = formula.input_value()
    formula.fill("market +")
    expect(page.locator("#contract-save-state")).to_have_text(
        "Unsaved changes. Price rule 1: Correct the import formula. Changes remain unsaved."
    )
    formula.fill(original)
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_disabled()
    cancel = page.get_by_role("button", name="Cancel", exact=True)
    expect(cancel).to_be_enabled()
    cancel.click()
    expect(page.locator("#contract-summary")).to_contain_text(original)
    selector.select_option("1")
    expect(selector).to_have_value("1")
    assert page.request.get(url + "/v1/contracts", headers=headers).json() == before


def _save_three_price_rule_periods(page, url):
    """Record historical, active and scheduled rule choices against the real contract store."""
    discover(page, url)
    now = datetime.now(UTC)
    starts = [now - timedelta(days=400), now - timedelta(days=1), now + timedelta(days=1)]
    body = {
        "contract_id": "rule-list",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "effective_from": start.isoformat(),
                "effective_until": starts[index + 1].isoformat() if index < 2 else None,
                "import_formula": "market",
                "export_formula": "market",
            }
            for index, start in enumerate(starts)
        ],
        "bonuses": [
            {
                "rule_id": identity,
                "effective_from": start.isoformat(),
                "rate_formula": "0.03",
                "cap_kwh": 1000,
                "timezone": "Europe/Amsterdam",
            }
            for identity, start in zip(["old-bonus", "current-bonus", "future-bonus"], starts)
        ],
    }
    headers = {"Authorization": "Bearer " + TOKEN}
    response = page.request.put(url + "/v1/contracts", headers=headers, data=body)
    assert response.status == 200, response.text()
    return headers, starts


def _assert_saved_price_rule_context(page, starts):
    """Keep the active summary selected while independently checking all dated choices."""
    rows = page.locator("#contract-periods > details")
    expect(rows).to_have_count(3)
    expect(rows.nth(0)).to_be_hidden()
    expect(rows.nth(1)).to_be_hidden()
    expect(rows.nth(2)).to_be_hidden()
    expect(page.locator("#contract-summary")).to_be_visible()
    expect(page.locator("#price-rule-select")).to_have_value("1")
    days = [start.astimezone(ZoneInfo("Europe/Amsterdam")).date() for start in starts]
    dates = [f"{day.month}/{day.day}/{day.year}" for day in days]
    for index, status in enumerate(("Superseded", "Active", "Scheduled")):
        expect(rows.nth(index).locator(":scope > summary")).to_have_text(
            f"Price rule: {dates[index]}: {status}"
        )
    expect(rows.nth(1).get_by_label("Import formula", exact=True)).to_be_disabled()
    return dates[0]


def _assert_older_price_rule_edits_stay_unsaved(page, url, headers, older_start):
    """Open only the older rule, then discard changes without rewriting the active rule."""
    page.locator("#price-rule-select").select_option("0")
    rows = page.locator("#contract-periods > details")
    older = rows.nth(0)
    expect(older).to_be_hidden()
    edit_price_rule(page)
    expect(older).to_be_visible()
    expect(rows.nth(1)).to_be_hidden()
    older.get_by_label("Extra export rate", exact=True).fill("0.04")
    expect(older.locator(":scope > summary")).to_have_text(
        f"Price rule: {older_start}: Superseded: Unsaved changes"
    )
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert saved["bonuses"][0]["rate_formula"] == "0.03"
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("button", name="Edit price rule", exact=True)).to_be_visible()
    edit_price_rule(page)
    page.get_by_label("Price rule starts", exact=True).nth(1).fill("2030-01-01")
    assert page.request.get(url + "/v1/contracts", headers=headers).json() == saved


def test_saved_rule_selector_shows_active_summary_and_edits_only_selected_rule(app_page):
    """Desktop/mobile summarize the active rule. Editing an older selected rule stays an unsaved draft."""
    page, url = app_page
    headers, starts = _save_three_price_rule_periods(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    older_start = _assert_saved_price_rule_context(page, starts)
    _assert_older_price_rule_edits_stay_unsaved(page, url, headers, older_start)


def test_optional_price_rule_name_is_saved_and_cleared(app_page):
    """A name identifies the saved rule across reloads. Clearing it restores the date label."""
    page, url = app_page
    headers, _ = _save_three_price_rule_periods(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    selector = page.locator("#price-rule-select")
    expect(selector.locator("option:checked")).to_contain_text("Price rule")
    edit_price_rule(page)
    name = page.locator("#contract-periods > details:not([hidden])").get_by_label(
        "Rule name (optional)", exact=True
    )
    expect(name).to_have_value("")
    name.fill("A" * 79)
    page.keyboard.insert_text("\U0001f7e2")
    expect(name).to_have_value("A" * 79 + "\U0001f7e2")
    name.fill("Winter rates")
    captures = Path("results/ci/contract-rule-name")
    captures.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    name.locator("..").screenshot(path=str(captures / f"editor-{width}.png"))
    save = page.get_by_role("button", name="Save contract", exact=True)
    expect(save).to_be_enabled()
    save.click()
    expect(selector.locator("option:checked")).to_contain_text("Winter rates")
    summary = page.locator("#contract-summary")
    expect(summary).to_contain_text("Winter rates")
    summary.screenshot(path=str(captures / f"saved-{width}.png"))
    result = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert result["periods"][1]["name"] == "Winter rates"

    page.reload()
    expect(selector.locator("option:checked")).to_contain_text("Winter rates")
    edit_price_rule(page)
    expect(name).to_have_value("Winter rates")
    name.fill("")
    expect(save).to_be_enabled()
    save.click()
    expect(selector.locator("option:checked")).to_contain_text("Price rule")
    result = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert "name" not in result["periods"][1]


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("missing", [False, True])
def test_price_chart_shows_total_export_with_bonus_before_exhausted_cap(app_page, missing):
    """A frozen .08 base plus .03/.07 bonus plots .11/.15 despite zero quota. Absent bonus evidence stays null."""
    page, url = app_page

    def frozen_bonus(route):
        """Supply known compiled display evidence. No current contract lookup or invoice recalculation is involved."""
        body = route.fetch().json()
        snapshot = body["plan"]["input_snapshot"]
        for step in snapshot["problem"]["intervals"]:
            step["sell_price"] = 0.08
        for tariff in snapshot["tariff_evidence"]:
            tariff["sell_price"] = 0.08
        snapshot["problem"]["export_bonuses"] = [
            {
                "rule_id": "display-example",
                "rates": [0.03, None if missing else 0.07],
                "caps_kwh": [0, 0],
                "initial_kwh": 100,
            }
        ]
        route.fulfill(json=body)

    page.route("**/v1/plans/*/comparison?view=plan", frozen_bonus)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#price-chart-legend")).to_contain_text("Export rate incl. bonus")
    values = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).data.datasets.at(-1).data.map(point => point.y)"
    )
    assert values[:2] == pytest.approx([0.11, 0.11])
    assert values[2:] == ([None, None] if missing else pytest.approx([0.15, 0.15]))
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    assert page.evaluate(
        "(() => {const x=Chart.getChart(document.getElementById('price-chart')).options.scales.x; return x.max-x.min===21600000;})()"
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize(
    "language, label, status",
    [
        ("en", "Market area", "Enter your contract rates and market area."),
        ("nl", "Marktgebied", "Vul je contracttarieven en marktgebied in."),
    ],
)
def test_contract_market_area_terminology_is_localized(app_page, language, label, status):
    """Desktop/mobile Contract settings use localized market area wording without obsolete labels."""
    page, url = app_page
    discover(page, url, country="NL")
    page.add_init_script(f"localStorage.setItem('oep.app-language.standalone', '{language}')")
    page.goto(url + "/contract")
    expect(page.locator(".contract-market")).to_contain_text(f"{label}: NL")
    expect(page.locator("#contract-identity")).to_contain_text(f"{label}: NL")
    expect(page.locator("#contract-status")).to_contain_text(status)
    expect(page.locator("body")).not_to_contain_text("Bidding area")
    expect(page.locator("body")).not_to_contain_text("Biedzone")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    captures = Path("results/ci/market-area-terminology")
    captures.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.fonts.ready")
    page.screenshot(
        path=str(captures / f"contract-{language}-{page.viewport_size['width']}.png"),
        full_page=True,
    )


@pytest.mark.parametrize(
    "country, choices",
    [
        ("DK", ["DK1", "DK2"]),
        ("SE", ["SE1", "SE2", "SE3", "SE4"]),
        ("NO", ["NO1", "NO2", "NO3", "NO4", "NO5"]),
    ],
)
def test_contract_market_area_choice_is_limited_to_ha_country(app_page, country, choices):
    """Desktop/mobile offer only the discovered country's zones, require a choice and reject a foreign zone at both API boundaries."""
    page, url = app_page
    discover(page, url, country=country)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    area = page.get_by_role("combobox", name="Market area", exact=True)
    expect(area).to_have_value("")
    expect(area.locator("option").first).to_have_text("Choose market area")
    if country == "DK":
        captures = Path("results/ci/market-area-terminology")
        captures.mkdir(parents=True, exist_ok=True)
        page.evaluate("document.fonts.ready")
        page.screenshot(
            path=str(captures / f"choice-en-{page.viewport_size['width']}.png"),
            full_page=True,
        )
    assert area.locator("option").evaluate_all(
        "options => options.map(option => option.value)"
    ) == ["", *choices]
    expect(area.locator("..")).to_contain_text("grid operator or energy supplier")
    area.select_option(choices[0])
    edit_price_rule(page)
    page.get_by_label("Import formula", exact=True).fill("market + 0.10")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    foreign = {
        "contract_id": "foreign-area",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "effective_from": "2026-01-01",
                "effective_until": None,
                "import_formula": "market",
                "export_formula": "market",
            }
        ],
        "bonuses": [],
    }
    headers = {"Authorization": "Bearer " + TOKEN}
    for method, path in [("post", "/v1/contracts/preview"), ("put", "/v1/contracts")]:
        response = getattr(page.request, method)(url + path, headers=headers, data=foreign)
        assert response.status == 400
        assert response.text() == "Choose a market area belonging to the Home Assistant country"


def test_contract_automatic_validation_is_local_to_rule_and_never_saves(app_page):
    """Typing a valid formula enables explicit save and shows .20 beside its rule. Invalid input revokes save without creating a revision."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_label("Market area", exact=True)).to_have_count(0)
    expect(page.locator("#contract-identity")).to_contain_text("Market area: NL")
    expect(page.locator("#budget-status")).to_contain_text(
        "No active saved bonus. Save a price rule"
    )
    edit_price_rule(page)
    page.get_by_label("Import formula", exact=True).fill("market + 0.20")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    expect(page.locator("#contract-preview .price-preview:visible")).to_contain_text("0.20")
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.get(url + "/v1/contracts", headers=headers).json()["version"] is None
    page.get_by_label("Import formula", exact=True).fill("market / 0")
    expect(page.locator("#contract-status")).to_contain_text("Changes remain unsaved")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_disabled()
    expect(page.locator(".rule-preview")).to_have_count(0)


def test_contract_saved_date_replaces_original_timestamp_preservation(app_page):
    """Saving a changed calendar start replaces the prior timestamp. Returning to the old date must use HA midnight rather than revive an old 01:00 time."""
    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "date-baseline",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "effective_from": "2026-01-01T00:00:00+00:00",
                "effective_until": None,
                "import_formula": "market",
                "export_formula": "market",
            }
        ],
        "bonuses": [],
    }
    assert page.request.put(url + "/v1/contracts", headers=headers, data=body).status == 200
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-02-01")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert saved["periods"][0]["effective_from"] == "2025-12-31T23:00:00+00:00"


@pytest.mark.parametrize("country", [None, "SE"])
def test_contract_country_problem_preserves_saved_area_without_guessing(app_page, country):
    """Missing HA country or a saved NL area outside Sweden blocks editing without rewriting the existing contract."""
    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "retained",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "effective_from": "2026-01-01",
                "effective_until": None,
                "import_formula": "market",
                "export_formula": "market",
            }
        ],
        "bonuses": [],
    }
    response = page.request.put(url + "/v1/contracts", headers=headers, data=body)
    assert response.status == 200
    saved = response.json()
    discover(page, url, country=country)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    if country is None:
        expect(page.locator("#contract-status")).to_contain_text(
            "No market areas are available because the Home Assistant country is missing."
        )
    else:
        expect(page.locator("#contract-status")).to_contain_text(
            "Saved market area NL does not belong to the Home Assistant country."
        )
    expect(page.locator("body")).not_to_contain_text("Bidding area")
    expect(page.locator("#contract-editor")).to_be_hidden()
    assert (
        page.request.get(url + "/v1/contracts", headers=headers).json()["version"]
        == saved["version"]
    )


def test_contract_missing_country_links_to_home_assistant_general_settings(app_page):
    """When HA has no country, Contract settings name the missing setting and link to HA general settings."""
    page, url = app_page
    discover(page, url, country=None)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text(
        "No market areas are available because the Home Assistant country is missing."
    )
    expect(page.locator("body")).not_to_contain_text("Bidding area")
    link = page.get_by_role("link", name="Open Home Assistant general settings", exact=True)
    expect(link).to_have_attribute("href", "https://my.home-assistant.io/redirect/general/")
    expect(link).to_have_attribute("target", "_blank")
    expect(page.locator("#contract-editor")).to_be_hidden()


def test_draft_bonus_budget_appears_inline_and_refreshes_after_history(app_page):
    """Desktop/mobile show history acquisition beside the draft, then measured 5 kWh and remaining 95/45 kWh as its cap changes. Nothing is saved."""
    page, url = app_page
    discover(page, url)
    requests = []

    def measured_preview(route):
        """Supply explicit display evidence after one pending response. Real history arithmetic is tested through the API separately."""
        result = route.fetch().json()
        rule = route.request.post_data_json["bonuses"][0]
        requests.append(rule)
        pending = len(requests) == 1
        result["bonus_budget_preview"] = [
            {
                "rule_id": result["bonuses"][0]["rule_id"],
                "period_start": "2025-12-31T23:00:00+00:00",
                "cap_kwh": rule["cap_kwh"],
                "used_kwh": None if pending else 5,
                "remaining_kwh": None if pending else max(0, rule["cap_kwh"] - 5),
                "measured_at": None if pending else datetime.now(UTC).isoformat(),
                "issue": "bonus_counter_baseline_required" if pending else None,
            }
        ]
        result["bonus_history_pending"] = pending
        route.fulfill(json=result)

    page.route("**/v1/contracts/preview", measured_preview)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_price_rule(page)
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("100")
    block = page.locator("#contract-preview .bonus-preview:visible")
    expect(block).to_contain_text("Reading Home Assistant history")
    expect(block).to_contain_text("Measured export: 5.00 kWh: Remaining: 95.00 kWh:")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("50")
    expect(block).to_contain_text("Remaining: 45.00 kWh:")
    saved = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert saved["version"] is None


def test_replacement_retains_absolute_supplier_start_instead_of_reinterpreting_its_date(app_page):
    """An API contract beginning at 09:00 UTC keeps that exact instant and bonus identity when copied in an Amsterdam browser editor."""
    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "retained-absolute-start",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "contract_start": "2026-05-01T09:00:00+00:00",
                "effective_from": "2026-05-01T12:30:00+00:00",
                "effective_until": None,
                "import_formula": "market",
                "export_formula": "market",
            }
        ],
        "bonuses": [
            {
                "rule_id": "retained-counter",
                "effective_from": "2026-05-01T12:30:00+00:00",
                "rate_formula": "0.03",
                "cap_kwh": 1000,
                "timezone": "Europe/Amsterdam",
            }
        ],
    }
    assert page.request.put(url + "/v1/contracts", headers=headers, data=body).status == 200
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    add_price_rule(page)
    replacement = page.locator("#contract-periods > details").nth(1)
    replacement.get_by_label("Price rule starts", exact=True).fill("2027-01-01")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert [period["contract_start"] for period in saved["periods"]] == [
        "2026-05-01T09:00:00+00:00"
    ] * 2
    assert [rule["rule_id"] for rule in saved["bonuses"]] == ["retained-counter"] * 2


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 768, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
)
def test_contract_information_dialogs_explain_zonneplan_without_changing_the_draft(app_page):
    """Desktop/mobile supplier tabs keep values above their explanations, support keyboard navigation and preserve the draft."""

    def check_layout(panel):
        """Each visible field has a monospace value above a separate prose block, even on mobile."""
        fields = panel.locator("dd").evaluate_all("""elements => elements.map(element => {
            const value = element.querySelector('.example-value'), explanation = element.querySelector('p');
            return {separate: value.getBoundingClientRect().bottom <= explanation.getBoundingClientRect().top,
                    font: getComputedStyle(value).fontFamily, explanation: explanation.textContent.trim()};
        })""")
        assert fields and all(
            field["separate"] and "monospace" in field["font"] and field["explanation"]
            for field in fields
        )
        for group in panel.locator(".example-settings").all():
            bounds = group.locator(":scope > .example-setting").evaluate_all(
                "elements => elements.map(element => ({top: element.getBoundingClientRect().top, bottom: element.getBoundingClientRect().bottom}))"
            )
            assert all(
                current["bottom"] <= following["top"] for current, following in pairwise(bounds)
            )

    page, url = app_page
    discover(page, url)
    page.goto(url + "/quality")
    tab_style = """element => {const style = getComputedStyle(element); return Object.fromEntries(['fontFamily', 'fontSize', 'lineHeight', 'fontWeight', 'color', 'borderBottomWidth', 'borderBottomColor', 'backgroundColor', 'paddingTop', 'paddingBottom', 'marginTop', 'marginRight', 'marginBottom'].map(key => [key, style[key]]));}"""
    reference = page.get_by_role("button", name="Household", exact=True).evaluate(tab_style)
    inactive_reference = page.get_by_role("button", name="Solar", exact=True).evaluate(tab_style)

    def check_tabs(dialog, active, kind, keyboard=False):
        """Supplier tabs match the forecast row and keep normal selection separate from keyboard focus."""
        assert active.evaluate(tab_style) == reference
        for tab in dialog.get_by_role("tab").all():
            expected = (
                reference if tab.get_attribute("aria-selected") == "true" else inactive_reference
            )
            assert tab.evaluate(tab_style) == expected
        assert (
            active.evaluate("element => getComputedStyle(element).outlineStyle") != "none"
        ) is keyboard
        assert active.evaluate("element => element.getBoundingClientRect().height") >= 44
        assert dialog.get_by_role("tablist").evaluate(
            "element => {const style = getComputedStyle(element); return style.borderTopWidth === '0px' && style.borderRightWidth === '0px' && style.backgroundColor === 'rgba(0, 0, 0, 0)' && style.columnGap === '24px';}"
        )
        directory = Path("results/ci")
        directory.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(directory / f"section-tabs-contract-{kind}-{page.viewport_size['width']}.png"),
            full_page=False,
        )

    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    before = page.get_by_label("Import formula", exact=True).input_value()
    before_export = page.get_by_label("Export formula", exact=True).input_value()
    information = page.get_by_role("button", name="Price rule example", exact=True)
    information.focus()
    information.press("Enter")
    dialog = page.get_by_role("dialog", name="Price rule examples", exact=True)
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("2027-01-01")
    expect(dialog).to_contain_text("€0.1065/kWh including VAT")
    expect(dialog.get_by_role("link")).to_have_count(0)
    expect(dialog).to_contain_text("must be on or after Contract starts")
    expect(dialog.get_by_role("button", name="Close", exact=True)).to_be_focused()
    zonneplan = dialog.get_by_role("tabpanel", name="Zonneplan", exact=True)
    expect(zonneplan.get_by_role("heading")).to_have_count(0)
    base_export = zonneplan.locator("dd .example-value").last
    import_rate = zonneplan.locator("dd").filter(has_text="0.088").locator(".example-value")
    expect(import_rate).to_have_text("(market + 0.088) * 1.21 + 0.02")
    assert Formula(import_rate.inner_text()).evaluate(0.10) == pytest.approx(0.24748)
    expect(base_export).to_have_text("market")
    assert Formula(base_export.inner_text()).evaluate(0.06) == pytest.approx(0.06)
    assert Formula(base_export.inner_text()).evaluate(-0.03) == pytest.approx(-0.03)
    expect(zonneplan).to_contain_text("base export income is €0.06/kWh")
    check_layout(zonneplan)
    page.screenshot(path=f"results/ci/zonneplan-2027-price-{page.viewport_size['width']}.png")
    nextenergy = dialog.get_by_role("tab", name="NextEnergy", exact=True)
    nextenergy.click()
    expect(nextenergy).to_have_attribute("aria-selected", "true")
    expect(zonneplan).not_to_be_visible()
    panel = dialog.get_by_role("tabpanel", name="NextEnergy", exact=True)
    expect(panel.get_by_role("heading")).to_have_count(0)
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("(market + 0.09161) * 1.21 + 0.0219")
    base_export = panel.locator("dd .example-value").last
    expect(base_export).to_have_text("market")
    assert Formula(base_export.inner_text()).evaluate(0.06) == pytest.approx(0.06)
    assert Formula(base_export.inner_text()).evaluate(-0.03) == pytest.approx(-0.03)
    expect(panel).to_contain_text("base export income is €0.06/kWh")
    expect(panel).to_contain_text("purchase fee above is not automatically an export fee")
    check_layout(panel)
    check_tabs(dialog, nextenergy, "price")
    nextenergy.press("Home")
    expect(dialog.get_by_role("tab", name="Zonneplan", exact=True)).to_be_focused()
    assert (
        dialog.get_by_role("tab", name="Zonneplan", exact=True).evaluate(
            "element => getComputedStyle(element).outlineStyle"
        )
        != "none"
    )
    expect(zonneplan).to_be_visible()
    dialog.get_by_role("tab", name="Zonneplan", exact=True).press("ArrowLeft")
    price_budget = dialog.get_by_role("tab", name="Budget Energie", exact=True)
    expect(price_budget).to_be_focused()
    price_budget_panel = dialog.get_by_role("tabpanel", name="Budget Energie", exact=True)
    expect(price_budget_panel).to_be_visible()
    expect(price_budget_panel.get_by_role("heading")).to_have_count(0)
    expect(price_budget_panel).to_contain_text("not a verified Budget Energie tariff")
    expect(price_budget_panel.locator("dt")).to_have_text(
        [
            "Contract starts",
            "Price rule starts",
            "Import formula: Illustrative 2026 calculation",
            "Export formula",
        ]
    )
    check_layout(price_budget_panel)
    page.screenshot(path=f"results/ci/contract-price-budget-{page.viewport_size['width']}.png")
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(information).to_be_focused()
    edit_price_rule(page)
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    bonus_information = page.get_by_role("button", name="Export bonus example", exact=True)
    bonus_information.click()
    dialog = page.get_by_role("dialog", name="Export bonus examples", exact=True)
    expect(dialog).to_be_visible()
    expect(dialog).not_to_contain_text("Base export formula")
    expect(dialog.locator("dt").first).to_have_text("Extra export rate")
    expect(dialog).not_to_contain_text("Alternative:")
    expect(dialog.get_by_role("link")).to_have_count(0)
    expect(dialog.get_by_text("Worked example and supplier limits", exact=True)).to_have_count(0)
    expect(dialog).to_contain_text("Source exclusions are unsupported")
    zonneplan_bonus = dialog.get_by_role("tabpanel", name="Zonneplan", exact=True)
    extra_rate = zonneplan_bonus.locator(".example-value").first
    expect(extra_rate).to_have_text("0.02 + 0.10 * max(market + 0.02, 0)")
    assert Formula(extra_rate.inner_text()).evaluate(-0.03) == pytest.approx(0.02)
    assert Formula(extra_rate.inner_text()).evaluate(0.06) == pytest.approx(0.028)
    expect(zonneplan_bonus).to_contain_text("7,500 kWh calendar-year cap")
    expect(zonneplan_bonus).to_contain_text("At night or after the cap")
    expect(zonneplan_bonus).to_contain_text("De Bilt")
    expect(
        zonneplan_bonus.get_by_text("Prevent battery export during paid window", exact=True)
    ).to_be_visible()
    expect(
        zonneplan_bonus.locator(".example-setting")
        .filter(has_text="Prevent battery export during paid window")
        .locator(".example-value")
    ).to_have_text("Enabled")
    expect(zonneplan_bonus).to_contain_text("This example assumes battery export is excluded")
    protection_help = zonneplan_bonus.get_by_role(
        "button", name="How battery export protection works", exact=True
    )
    protection_help.focus()
    protection_help.press("Enter")
    help_dialog = page.get_by_role("dialog", name="How battery export protection works", exact=True)
    expect(help_dialog).to_be_visible()
    expect(help_dialog).to_contain_text("planning restriction applies to all batteries")
    expect(help_dialog).to_contain_text("does not control your equipment")
    page.screenshot(path=f"results/ci/contract-battery-help-{page.viewport_size['width']}.png")
    page.keyboard.press("Escape")
    expect(protection_help).to_be_focused()
    expect(dialog).to_be_visible()
    assert zonneplan_bonus.locator("dt").evaluate_all(
        "elements => elements.map(element => element.firstChild.textContent)"
    ) == (
        [
            "Extra export rate",
            "Annual export cap",
            "Prevent battery export during paid window",
            "Enable price condition",
            "Annual reset",
            "Paid window",
        ]
    )
    condition = zonneplan_bonus.get_by_role("group", name="Price condition", exact=True)
    expect(condition.locator(".example-value")).to_have_text("Disabled")
    check_layout(zonneplan_bonus)
    page.screenshot(path=f"results/ci/zonneplan-2027-bonus-{page.viewport_size['width']}.png")
    nextenergy = dialog.get_by_role("tab", name="NextEnergy", exact=True)
    nextenergy.click()
    panel = dialog.get_by_role("tabpanel", name="NextEnergy", exact=True)
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("0.50 * market")
    expect(panel).to_contain_text("Contract anniversary")
    expect(panel).to_contain_text("06:00")
    expect(panel).to_contain_text("22:00")
    expect(
        panel.get_by_text("Prevent battery export during paid window", exact=True)
    ).to_be_visible()
    expect(
        panel.locator(".example-setting")
        .filter(has_text="Prevent battery export during paid window")
        .locator(".example-value")
    ).to_have_text("Enabled")
    panel.get_by_role("button", name="How battery export protection works", exact=True).click()
    expect(help_dialog).to_contain_text("does not identify the source of actual export")
    help_dialog.get_by_role("button", name="Close", exact=True).click()
    protection = panel.get_by_text("Prevent battery export during paid window", exact=True)
    protection.scroll_into_view_if_needed()
    page.screenshot(
        path=str(Path("results/ci") / f"bonus-battery-protection-{page.viewport_size['width']}.png")
    )
    check_layout(panel)
    check_tabs(dialog, nextenergy, "bonus")
    nextenergy.press("ArrowRight")
    budget = dialog.get_by_role("tab", name="Budget Energie", exact=True)
    expect(budget).to_be_focused()
    budget_panel = dialog.get_by_role("tabpanel", name="Budget Energie", exact=True)
    expect(budget_panel).to_be_visible()
    expect(budget_panel).to_contain_text("0.30 * min(max(market, 0), 0.20)")
    expect(budget_panel).to_contain_text("Contract anniversary")
    expect(budget_panel).to_contain_text("1 January 2027")
    expect(budget_panel).to_contain_text("The planner counts all grid export")
    expect(budget_panel).to_contain_text("including unpaid hours and battery export")
    expect(budget_panel).to_contain_text("Supplier source exclusions are not reproduced")
    expect(
        budget_panel.get_by_text("Prevent battery export during paid window", exact=True)
    ).to_be_visible()
    expect(
        budget_panel.locator(".example-setting")
        .filter(has_text="Prevent battery export during paid window")
        .locator(".example-value")
    ).to_have_text("Enabled")
    check_layout(budget_panel)
    check_tabs(dialog, budget, "budget", keyboard=True)
    month_tables = budget_panel.get_by_role("group", name="Monthly paid hours", exact=True)
    expect(month_tables).to_be_visible()
    expect(month_tables.get_by_role("table")).to_have_count(2)
    expect(month_tables.get_by_role("row")).to_have_count(14)
    expect(month_tables.get_by_role("row").first.get_by_role("columnheader")).to_have_text(
        ["Month", "Start", "End"]
    )
    expect(month_tables.get_by_role("row").last.get_by_role("cell")).to_have_text(
        ["December", "09:00", "17:00"]
    )
    month_tables.get_by_role("row").last.scroll_into_view_if_needed()
    page.screenshot(
        path=str(Path("results/ci") / f"budget-monthly-windows-{page.viewport_size['width']}.png")
    )
    budget.press("ArrowRight")
    expect(dialog.get_by_role("tab", name="Zonneplan", exact=True)).to_be_focused()
    assert dialog.evaluate("element => element.scrollWidth <= element.clientWidth")
    assert dialog.evaluate("element => element.getBoundingClientRect().width <= innerWidth")
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(bonus_information).to_be_focused()
    expect(page.get_by_label("Import formula", exact=True)).to_have_value(before)
    expect(page.get_by_label("Export formula", exact=True)).to_have_value(before_export)
    response = page.request.get(url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN})
    assert response.json()["version"] is None


def test_replacement_price_rule_copies_bonus_and_keeps_contract_anniversary(app_page):
    """Changed terms retain May's counter and disabling emits a zero rate. A March supplier change creates a new contract budget."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    sign_in(page)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-05-12")
    page.get_by_label("Price rule starts", exact=True).fill("2026-08-20")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.03")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("1000")
    page.get_by_label("Annual reset", exact=True).select_option("contract_anniversary")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    add_price_rule(page)
    replacement = page.locator("#contract-periods > details:not([hidden])")
    expect(page.locator("#contract-status")).to_contain_text("Enter Price rule starts")
    expect(
        replacement.get_by_role("checkbox", name="Include export bonus", exact=True)
    ).to_be_checked()
    expect(replacement.get_by_label("Extra export rate", exact=True)).to_have_value("0.03")
    replacement.get_by_label("Price rule starts", exact=True).fill("2027-01-01")
    replacement.get_by_label("Contract starts", exact=True).fill("")
    expect(page.locator("#contract-status")).to_contain_text("Enter Contract starts")
    replacement.get_by_label("Contract starts", exact=True).fill("2026-05-12")
    expect(replacement.get_by_label("Price rule starts", exact=True)).to_have_attribute(
        "min", "2026-05-12"
    )
    replacement.get_by_label("Price rule starts", exact=True).fill("2026-05-11")
    expect(page.locator("#contract-status")).to_contain_text(
        "Price rule starts must be on or after Contract starts"
    )
    replacement.get_by_label("Price rule starts", exact=True).fill("2027-01-01")
    replacement.get_by_label("Import formula", exact=True).fill("market + 0.20")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    headers = {"Authorization": "Bearer " + TOKEN}
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert [period["contract_start"] for period in saved["periods"]] == [
        "2026-05-11T22:00:00+00:00"
    ] * 2
    assert UUID(saved["contract_id"]).version == 4
    assert saved["bonuses"][0]["rule_id"] == saved["bonuses"][1]["rule_id"]
    assert [rule["effective_from"] for rule in saved["bonuses"]] == [
        rule["effective_from"] for rule in saved["periods"]
    ]
    assert [(rule["reset_month"], rule["reset_day"]) for rule in saved["bonuses"]] == [
        (5, 12),
        (5, 12),
    ]
    edit_price_rule(page)
    replacement.get_by_role("checkbox", name="Include export bonus", exact=True).uncheck()
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert saved["bonuses"][1]["rate_formula"] == "0"
    assert saved["bonuses"][1]["rule_id"] == saved["bonuses"][0]["rule_id"]
    add_price_rule(page)
    supplier = page.locator("#contract-periods > details").nth(2)
    expect(supplier.get_by_label("Contract starts", exact=True)).to_have_value("2026-05-12")
    supplier.get_by_label("Contract starts", exact=True).fill("2027-03-01")
    supplier.get_by_label("Price rule starts", exact=True).fill("2027-03-01")
    supplier.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    supplier.get_by_label("Extra export rate", exact=True).fill("0.04")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert [period["contract_start"] for period in saved["periods"]] == [
        "2026-05-11T22:00:00+00:00",
        "2026-05-11T22:00:00+00:00",
        "2027-02-28T23:00:00+00:00",
    ]
    assert saved["bonuses"][2]["rule_id"] != saved["bonuses"][0]["rule_id"]
    assert (saved["bonuses"][2]["reset_month"], saved["bonuses"][2]["reset_day"]) == (3, 1)
    expect(
        page.locator("#reload-contract")
        if page.locator(".settings-toolbar").count()
        else page.get_by_role("button", name="Discard changes", exact=True)
    ).to_be_disabled()
    page.reload()
    sign_in(page)
    expect(page.locator("#contract-periods > details")).to_have_count(3)
    edit_price_rule(page)
    expect(supplier.get_by_label("Contract starts", exact=True)).to_have_value("2027-03-01")


def test_independently_dated_saved_bonus_joins_rule_boundary_only_on_save(app_page):
    """An old Jan price and July bonus render as complete dated rows. Loading never rewrites them, and explicit save aligns their equivalent boundaries."""
    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "old-boundaries",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "effective_from": "2026-01-01T00:00:00+00:00",
                "effective_until": None,
                "import_formula": "market + 0.10",
                "export_formula": "market",
            }
        ],
        "bonuses": [
            {
                "rule_id": "retained-counter",
                "effective_from": "2026-07-01T00:00:00+00:00",
                "rate_formula": "0.03",
                "cap_kwh": 1000,
                "timezone": "Europe/Amsterdam",
            }
        ],
    }
    response = page.request.put(url + "/v1/contracts", headers=headers, data=body)
    assert response.status == 200
    original = response.json()
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#contract-periods > details")).to_have_count(2)
    assert (
        page.request.get(url + "/v1/contracts", headers=headers).json()["version"]
        == original["version"]
    )
    expect(page.get_by_label("Bonus rule ID", exact=True)).to_have_count(0)
    expect(page.locator("#save-contract")).to_be_hidden()
    page.locator("#price-rule-select").select_option("1")
    edit_price_rule(page)
    page.locator("#contract-periods > details").nth(1).get_by_label(
        "Annual export cap (kWh)", exact=True
    ).fill("1001")
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert len(saved["periods"]) == 2
    assert saved["contract_id"] == "old-boundaries"
    assert (
        saved["periods"][0]["import_formula"]
        == saved["periods"][1]["import_formula"]
        == "market + 0.10"
    )
    assert (
        saved["bonuses"][0]["effective_from"]
        == saved["periods"][1]["effective_from"]
        == original["bonuses"][0]["effective_from"]
    )
    assert saved["bonuses"][0]["rule_id"] == "retained-counter"
    assert saved["bonuses"][0]["cap_kwh"] == 1001


def test_contract_budget_wait_preserves_edits_and_locks_reloaded_controls(app_page):
    """A delayed budget read cannot baseline user edits. Discard keeps replacement form controls locked until its read finishes."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    expect(page.locator("#contract-save-bar")).to_be_hidden()
    sign_in(page)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_label("Import formula", exact=True).fill("market + 0.10")
    invalid = page.locator("#contract-editor").evaluate(
        "form => [...form.elements].filter(input => input.willValidate && !input.validity.valid).map(input => ({label: input.getAttribute('aria-label'), value: input.value, issue: input.validationMessage}))"
    )
    assert not invalid, invalid
    page.get_by_role("button", name="Save contract", exact=True).click()

    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    page.reload()
    pending = []
    page.route("**/v1/contracts/budgets", lambda route: pending.append(route))
    sign_in(page)
    formula = page.get_by_label("Import formula", exact=True)
    expect(formula).to_have_value("market + 0.10")
    edit_price_rule(page)
    formula.fill("market + 0.22")
    expect(page.locator("#contract-save-state")).to_contain_text("Unsaved changes")
    assert len(pending) == 1
    pending.pop().fulfill(status=200, json={"budgets": []})
    expect(page.locator("#budget-status")).to_contain_text("No active saved bonus")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    expect(formula).to_have_value("market + 0.22")
    page.get_by_role(
        "button",
        name="Cancel" if page.locator(".settings-toolbar").count() else "Discard changes",
        exact=True,
    ).click()
    expect(formula).to_have_value("market + 0.10")
    expect(formula).to_be_disabled()
    assert len(pending) == 1
    pending.pop().fulfill(status=200, json={"budgets": []})
    expect(formula).to_be_disabled()
    expect(page.locator("#contract-save-state")).to_contain_text("All changes saved")


@pytest.mark.parametrize("app_site", ["prices"], indirect=True)
def test_current_price_chart_shows_saved_bonus_without_any_plan_or_volume_history(app_page):
    """No plan exists. Cached .10 market gives .08 export and .11 including bonus, then .12 immediately after a saved rule change."""
    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "price-preview",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_until": None,
                "import_formula": "market + 0.10",
                "export_formula": "market - 0.02",
            }
        ],
        "bonuses": [
            {
                "rule_id": "preview",
                "effective_from": "2026-01-01T00:00:00Z",
                "rate_formula": "0.03",
                "cap_kwh": 7500,
                "timezone": "Europe/Amsterdam",
            }
        ],
    }
    response = page.request.put(url + "/v1/contracts", headers=headers, data=body)
    assert response.ok
    saved = response.json()
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.get_by_role("heading", name="Price inputs", exact=True)).to_be_visible()
    expect(page.locator("#price-chart-legend")).to_contain_text("Export rate incl. bonus")
    expect(page.locator("#current-price-status")).to_contain_text("Bonus volume is not applied")
    values = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).data.datasets.at(-1).data.map(point => point.y)"
    )
    assert values and all(value == pytest.approx(0.11) for value in values)
    assert page.request.get(url + "/v1/plans", headers=headers).json()["plans"] == []
    page.get_by_role("button", name="Next 6 hours", exact=True).click()
    assert page.evaluate(
        "(() => {const axis=Chart.getChart(document.getElementById('price-chart')).options.scales.x;return axis.min%900000===0 && axis.max-axis.min===21600000;})()"
    )
    body["expected_version"] = saved["version"]
    body["bonuses"][0]["rate_formula"] = "0.04"
    assert page.request.put(url + "/v1/contracts", headers=headers, data=body).ok
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    page.wait_for_function(
        "() => Chart.getChart(document.getElementById('price-chart')).data.datasets.at(-1).data.every(point => Math.abs(point.y-0.12)<1e-12)"
    )
    page.route("**/v1/prices/inputs", lambda route: route.abort())
    page.get_by_role("button", name="Refresh overview", exact=True).click()
    expect(page.locator("#current-price-status")).to_contain_text(
        "Cannot read this view: Check the connection and retry."
    )
    assert (
        page.evaluate("Chart.getChart(document.getElementById('price-chart')).data.datasets.length")
        == 0
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_bonus_chart_preserves_microsecond_daylight_edges_without_false_gaps(app_page):
    """Exact daylight eligibility remains in prices and inspection while the hour renders four quarter balance bars."""
    page, url = app_page

    def daylight_edge(route):
        """Give the frozen two-interval chart exact authoritative endpoints and independent .08/.11 expected rates."""
        body = route.fetch().json()
        plan = body["plan"]
        intervals = plan["input_snapshot"]["problem"]["intervals"]
        start = datetime(2026, 10, 27, 6, tzinfo=UTC)
        edge = datetime(2026, 10, 27, 6, 19, 27, 14508, tzinfo=UTC)
        end = datetime(2026, 10, 27, 7, tzinfo=UTC)
        for index, (left, right) in enumerate(((start, edge), (edge, end))):
            intervals[index].update(
                start=left.isoformat(),
                duration_h=(right - left).total_seconds() / 3600,
                sell_price=0.08,
            )
            plan["steps"][index].update(start=left.isoformat(), end=right.isoformat())
        # One unchanged device command can span several independent billing intervals.
        plan["steps"] = [{**plan["steps"][0], "end": end.isoformat()}]
        plan["input_snapshot"]["tariff_evidence"] = [
            {"start": left.isoformat(), "end": right.isoformat(), "market_price": 0.10}
            for left, right in ((start, edge), (edge, end))
        ]
        plan["input_snapshot"]["problem"]["export_bonuses"] = [
            {
                "rule_id": "daylight",
                "rates": [0, 0.03],
                "caps_kwh": [7500, 7500],
                "initial_kwh": 4000,
            }
        ]
        route.fulfill(json=body)

    page.route("**/v1/plans/*/comparison?view=plan", daylight_edge)
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#price-chart-legend")).to_contain_text("Export rate incl. bonus")
    values = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).data.datasets.at(-1).data.map(point => point.y)"
    )
    assert values == pytest.approx([0.08, 0.08, 0.11, 0.11])
    x_values = page.evaluate(
        "Chart.getChart(document.getElementById('price-chart')).data.datasets.at(-1).data.map(point => point.x)"
    )
    assert x_values == [1793080800000, 1793081967014, 1793081967014, 1793084400000]
    bars = page.evaluate(
        "Chart.getChart(document.getElementById('plan-chart')).data.datasets[0].data.map(point => [point.start,point.end])"
    )
    assert bars == [
        [1793080800000 + index * 900000, 1793080800000 + (index + 1) * 900000] for index in range(4)
    ]
    assert page.locator("#inspect-time").get_attribute("max") == "1"


@pytest.mark.parametrize("origin", ["automatic", "manual", "roundoff", "concurrent"])
def test_central_bonus_budget_shows_opening_origin_and_preserves_price_draft(app_page, origin):
    """Exercise desktop/mobile opening origins and preserve drafts across refreshes.

    Ordinary hours add 2 kWh across two statistics series. Live physical meter
    updates add nothing. A late reference asks only for the missing prefix
    and adds the two measured kWh that follow it. Recorder roundoff adds no export.
    Refreshes preserve newer drafts. Rejected confirmations keep the opening
    draft, while accepted writes remove it even if the follow-up read fails.
    Refresh failures preserve the price draft and leave refresh available.
    A concurrent contract save retains its newer budget-read status and keeps
    Refresh available.
    The next reset month uses the discovered HA timezone to avoid the annual
    reset boundary and retain usable historical data.
    """
    page, url = app_page
    now, history_hours = _seed_central_bonus_budget(app_page, origin)
    if origin == "concurrent":
        # Only the manual refresh, confirmation and save should drive this race.
        page.clock.install(time=now)
        page.clock.pause_at(now + timedelta(seconds=1))
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    panel = page.locator("#contract-budget")
    expect(panel.get_by_role("heading", name="Current bonus budget", exact=True)).to_be_visible()
    if origin != "automatic":
        _assert_invalid_budget_openings(page, panel)
        refreshed_budget = _assert_opening_reference_refresh(app_page, panel)
        _assert_rejected_budget_opening(page, panel, origin)
        if origin == "concurrent":
            refreshed_budget = _prepare_concurrent_budget_save(app_page, panel)
        _assert_confirmed_opening_survives_failed_read(app_page, panel, refreshed_budget, origin)
    else:
        expect(panel).to_contain_text("Automatically derived from Home Assistant history")
    _assert_budget_opening_provenance(panel, origin, history_hours)
    _assert_budget_refresh_preserves_price_draft(app_page, panel)


def _seed_central_bonus_budget(app_page, origin):
    """Establish a real two-meter saved rule and Recorder basis before opening its budget."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    bindings, revision, now = _configure_central_bonus(app_page)
    request = page.request.get(url + "/v1/snapshot", headers=headers).json()["bonus_history"][
        "request"
    ]
    first, end = (datetime.fromisoformat(request[key]) for key in ("start", "end"))
    count = int((end - first).total_seconds() / 3600)
    hours = [
        [(first + timedelta(hours=index)).timestamp(), 100 + 2 * index, 100 + 2 * index]
        for index in range(count)
    ]
    endpoint = hours[-1][2]
    report = _budget_meter_report(bindings, revision, now, endpoint)
    assert page.request.post(url + "/v1/observations", headers=headers, data=report).ok
    selected = hours if origin == "automatic" else hours[-2:]
    history_body = _opening_statistics(request, selected, origin)
    assert page.request.post(url + "/v1/history", headers=headers, data=history_body).ok
    return now, len(hours)


def _configure_central_bonus(app_page):
    """Save a dated allowance for two active export meters through the authenticated API."""
    page, url = app_page
    catalogue = discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    bindings = [
        {"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"},
        {"key": "grid.export_energy", "entity_id": "sensor.export", "quantity": "energy"},
        {"key": "grid.export_energy.second", "entity_id": "sensor.export2", "quantity": "energy"},
    ]
    response = page.request.put(url + "/v1/sources", headers=headers, data={"bindings": bindings})
    assert response.ok
    revision = response.json()["config_revision"]
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    now = datetime.now(UTC)
    supplier_start = (
        (now - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    )
    contract = {
        "contract_id": saved["contract_id"],
        "expected_version": saved["version"],
        "market_area": "NL",
        "currency": "EUR",
        "periods": [
            {
                "effective_from": supplier_start,
                "effective_until": None,
                "contract_start": supplier_start,
                "import_formula": "market + 0.1",
                "export_formula": "market",
            }
        ],
        "bonuses": [
            {
                "rule_id": "solar",
                "effective_from": supplier_start,
                "rate_formula": "0.04",
                "cap_kwh": 100000,
                "reset_month": now.astimezone(ZoneInfo(catalogue["timezone"])).month % 12 + 1,
                "reset_day": 1,
                "timezone": "UTC",
            }
        ],
    }
    assert page.request.put(url + "/v1/contracts", headers=headers, data=contract).ok
    return bindings, revision, now


def _budget_meter_report(bindings, revision, now, endpoint):
    """Supply physical readings newer than the historical reference without altering sums."""
    values = (0, endpoint * 0.6 + 1, endpoint * 0.4 + 2)
    return {
        "config_revision": revision,
        "captured_at": now.isoformat(),
        "issues": [],
        "readings": [
            {
                "key": spec["key"],
                "entity_id": spec["entity_id"],
                "value": value,
                "unit": "W" if spec["quantity"] == "power" else "kWh",
                "timestamp_kind": "ha_report",
                "observed_at": now.isoformat(),
                "reported_at": now.isoformat(),
            }
            for spec, value in zip(bindings, values, strict=True)
        ],
    }


def _opening_statistics(request, selected, origin):
    """Build matching Recorder series, with a roundoff case for the confirmed opening."""
    history_body = {
        "request_version": request["version"],
        "statistics": [
            {
                "statistic_id": entity,
                "metadata_id": index + 1,
                "source": "recorder",
                "unit": "kWh",
                "hours": [[row[0], row[1] * factor, row[2] * factor] for row in selected],
            }
            for index, (entity, factor) in enumerate(
                (("sensor.export", 0.6), ("sensor.export2", 0.4))
            )
        ],
    }
    if origin == "roundoff":
        for channel in history_body["statistics"]:
            channel["hours"][0][1] = 0
            channel["hours"][1][1] = -1.225398591486737e-7
    return history_body


def _assert_invalid_budget_openings(page, panel):
    """Reject missing and negative opening amounts locally and retain edit focus."""
    expect(panel).to_contain_text("Only export before that endpoint", ignore_case=True)
    invalid_requests = []

    def record_invalid_confirmation_request(request):
        """A purely local invalid value must not read or write the saved budget."""
        if request.url.endswith("/v1/contracts/budgets"):
            invalid_requests.append(request.method)

    page.on("request", record_invalid_confirmation_request)
    for invalid_value in ("", "-1"):
        used = panel.get_by_label("Export before reference (kWh)", exact=True)
        used.fill(invalid_value)
        panel.get_by_role("button", name="Confirm opening volume", exact=True).click()
        expect(page.locator("#budget-status")).to_have_text(
            "Enter a nonnegative confirmed used volume."
        )
        expect(used).to_be_focused()
        expect(used).to_have_value(invalid_value)
        expect(page.get_by_role("button", name="Refresh budget", exact=True)).to_be_enabled()
        assert invalid_requests == []
    page.remove_listener("request", record_invalid_confirmation_request)


def _assert_opening_reference_refresh(app_page, panel):
    """Retain the latest draft for its exact reference, including temporary loss of evidence."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    panel.get_by_label("Export before reference (kWh)", exact=True).fill("25")
    refreshed_budget = page.request.get(url + "/v1/contracts/budgets", headers=headers).json()

    def refresh_after_edit(route):
        """Hold the actual request while checking loading and typing a newer draft."""
        expect(page.locator("#budget-status")).to_have_text("Reading the latest bonus budget...")
        expect(page.get_by_role("button", name="Refresh budget", exact=True)).to_be_disabled()
        panel.get_by_label("Export before reference (kWh)", exact=True).fill("26")
        route.fulfill(status=200, json=refreshed_budget)

    page.route("**/v1/contracts/budgets", refresh_after_edit)
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("Budget refreshed")
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_value("26")
    page.unroute("**/v1/contracts/budgets")
    interrupted = deepcopy(refreshed_budget)
    interrupted["budgets"][0].update(
        issue="bonus_statistics_revalidation_required", confirmation=None
    )
    page.route(
        "**/v1/contracts/budgets",
        lambda route: route.fulfill(status=200, json=interrupted),
        times=1,
    )
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("Budget refreshed")
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_value("26")
    changed = deepcopy(refreshed_budget)
    changed["budgets"][0]["confirmation"]["reference_version"] = "different-reference"
    page.route(
        "**/v1/contracts/budgets",
        lambda route: route.fulfill(status=200, json=changed),
        times=1,
    )
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_value("")
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("Budget refreshed")
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_value("26")
    panel.get_by_label("Export before reference (kWh)", exact=True).fill("25")
    return refreshed_budget


def _assert_rejected_budget_opening(page, panel, origin):
    """A rejected write and an optional failed recovery read keep the draft available."""

    def reject_confirmation(route):
        """A rejected write and optionally failed recovery read keep the draft and retry controls."""
        if route.request.method == "POST":
            route.fulfill(status=409, json={"error": "Reference changed"})
        elif origin == "roundoff":
            route.fulfill(status=503, json={"error": "Budget temporarily unavailable"})
        else:
            route.fallback()

    page.route("**/v1/contracts/budgets", reject_confirmation)
    panel.get_by_role("button", name="Confirm opening volume", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("409")
    if origin == "roundoff":
        expect(page.locator("#budget-status")).to_contain_text("Budget refresh failed")
    expect(panel.get_by_role("button", name="Confirm opening volume", exact=True)).to_be_enabled()
    expect(page.get_by_role("button", name="Refresh budget", exact=True)).to_be_enabled()
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_value("25")
    page.unroute("**/v1/contracts/budgets")


def _prepare_concurrent_budget_save(app_page, panel):
    """Reject a confirmation across a concurrent cap save and prepare a newer price draft."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    edit_price_rule(page)
    page.get_by_label("Annual export cap (kWh)", exact=True).first.fill("90000")
    page.clock.run_for(650)
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()

    def reject_confirmation_after_save(route):
        """Save a changed cap while POST is pending, then reject that old confirmation."""
        if route.request.method == "POST":
            page.get_by_role("button", name="Save contract", exact=True).click()
            expect(page.locator("#contract-status")).to_contain_text("Contract saved")
            route.fulfill(status=409, json={"error": "Contract changed"})
        else:
            route.fallback()

    page.route("**/v1/contracts/budgets", reject_confirmation_after_save)
    panel.get_by_role("button", name="Confirm opening volume", exact=True).click()
    expect(panel.locator("dl > div").filter(has_text="Annual cap").locator("dd")).to_have_text(
        "90,000.00 kWh"
    )
    expect(page.locator("#budget-status")).to_contain_text("409")
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_value("25")
    expect(page.get_by_role("button", name="Refresh budget", exact=True)).to_be_enabled()
    page.unroute("**/v1/contracts/budgets")
    refreshed_budget = page.request.get(url + "/v1/contracts/budgets", headers=headers).json()

    edit_price_rule(page)
    page.get_by_label("Import formula", exact=True).first.fill("market + 0.04")
    page.clock.run_for(650)
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    panel.get_by_role("button", name="Confirm opening volume", exact=True).evaluate(
        """button => {
            const confirm = button.onclick;
            button.onclick = event => {
                window.confirmationFinished = confirm.call(button, event);
                return window.confirmationFinished;
            };
        }"""
    )
    return refreshed_budget


def _assert_confirmed_opening_survives_failed_read(app_page, panel, refreshed_budget, origin):
    """Accept the POST while its read fails, and leave the newer read authoritative."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    held_read = None
    superseded_read = None
    superseded_status = None
    newer_read_started = False

    def fail_confirmation_read(route):
        """Invalidate an accepted write's read while preserving an optional newer read."""
        nonlocal held_read, superseded_read, superseded_status, newer_read_started
        if route.request.method == "POST":
            held_read.fulfill(status=200, json=refreshed_budget)
            expect(
                panel.get_by_role("button", name="Confirm opening volume", exact=True)
            ).to_be_disabled()
            route.fallback()
            return
        if held_read is None:
            held_read = route
            panel.get_by_role("button", name="Confirm opening volume", exact=True).click()
            return
        if origin != "concurrent":
            route.fulfill(status=503, json={"error": "Budget temporarily unavailable"})
            return
        if superseded_read is None:
            superseded_read = route
            page.get_by_role("button", name="Save contract", exact=True).click()
            return
        if newer_read_started:
            route.fallback()
            return
        newer_read_started = True
        superseded_read.fulfill(status=503, json={"error": "Older read failed"})
        try:
            page.evaluate("() => window.confirmationFinished")
            superseded_status = page.locator("#budget-status").inner_text()
        finally:
            current = page.request.get(url + "/v1/contracts/budgets", headers=headers)
            assert current.ok
            route.fulfill(status=200, json=current.json())

    page.route("**/v1/contracts/budgets", fail_confirmation_read)
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    if origin == "concurrent":
        expect(page.locator("#budget-status")).to_have_text(
            "Measured export volumes are independent of proposed plans."
        )
        assert superseded_status == "Reading the latest bonus budget..."
    else:
        expect(page.locator("#budget-status")).to_contain_text(
            "Opening volume saved. Budget refresh failed"
        )
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_count(0)
    expect(panel.get_by_role("button", name="Confirm opening volume", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Refresh budget", exact=True)).to_be_enabled()
    accepted = page.request.get(url + "/v1/contracts/budgets", headers=headers).json()
    assert accepted["budgets"][0]["opening"]["used_kwh"] == 25
    page.unroute("**/v1/contracts/budgets")
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(panel).to_contain_text("Manually confirmed")
    expect(panel.locator("dl > div").filter(has_text="Used export").locator("dd")).to_have_text(
        "25.00 kWh" if origin == "roundoff" else "27.00 kWh"
    )


def _assert_budget_opening_provenance(panel, origin, history_hours):
    """Distinguish measured, manual and rounded opening amounts without hiding physical meter evidence."""
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_count(0)
    expect(
        panel.locator("dl > div").filter(has_text="Export since opening").locator("dd")
    ).to_have_text(
        f"{2 * (history_hours - 1):,.2f} kWh"
        if origin == "automatic"
        else "0.00 kWh"
        if origin == "roundoff"
        else "2.00 kWh"
    )
    panel.get_by_text("Opening evidence and grid export meters", exact=True).click()
    expect(panel).to_contain_text("sensor.export")
    expect(panel).to_contain_text("sensor.export2")
    expect(panel).to_contain_text("Total used = opening")
    if origin == "automatic":
        expected = 2 * (history_hours - 1)
        expect(panel).to_contain_text(f"= {expected:,.2f} kWh")
        expect(panel).to_contain_text("History digest")
    else:
        expect(panel).to_contain_text("25.00 kWh")


def _assert_budget_refresh_preserves_price_draft(app_page, panel):
    """Keep unsaved rates through unavailable evidence, transport failure and recovery."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    edit_price_rule(page)
    field = page.get_by_label("Import formula", exact=True).first
    field.fill("market + 0.05")
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("Budget refreshed")
    expect(field).to_have_value("market + 0.05")
    expect(page.locator("#contract-save-state")).to_contain_text("Unsaved")
    unavailable = page.request.get(url + "/v1/contracts/budgets", headers=headers).json()
    unavailable["budgets"][0].update(
        issue="bonus_counter_baseline_required",
        confirmation=None,
        statistics=None,
        opening=None,
        used_kwh=None,
        remaining_kwh=None,
    )
    page.route("**/v1/contracts/budgets", lambda route: route.fulfill(status=200, json=unavailable))
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(panel).to_contain_text("Opening confirmation needs a validated history reference first")
    expect(panel.get_by_label("Export before reference (kWh)", exact=True)).to_have_count(0)
    expect(field).to_be_editable()
    expect(field).to_have_value("market + 0.05")
    page.route(
        "**/v1/contracts/budgets",
        lambda route: route.fulfill(status=503, json={"error": "History temporarily unavailable"}),
    )
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("Budget refresh failed")
    expect(field).to_have_value("market + 0.05")
    expect(page.get_by_role("button", name="Refresh budget", exact=True)).to_be_enabled()
    page.unroute("**/v1/contracts/budgets")
    page.get_by_role("button", name="Refresh budget", exact=True).click()
    expect(page.locator("#budget-status")).to_contain_text("Budget refreshed")
    expect(panel).not_to_contain_text(
        "Opening confirmation needs a validated history reference first"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize(
    "timezone, reset",
    [
        ("Europe/Amsterdam", "2025-12-31T23:00:00+00:00"),
        ("America/New_York", "2026-01-01T05:00:00+00:00"),
    ],
)
def test_contract_prototype_summary_combined_rates_and_annual_budget(app_page, timezone, reset):
    """Saved terms stay a summary until Edit. Five combined rate samples and a 95-of-100-kWh allowance remain beside it."""
    page, url = app_page
    discover(page, url, timezone=timezone)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "prototype-parity",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "contract_start": "2026-01-01",
                "effective_from": "2026-01-01",
                "effective_until": None,
                "import_formula": "(market + 0.10) * 1.21",
                "export_formula": "market - 0.02",
            }
        ],
        "bonuses": [
            {
                "effective_from": "2026-01-01",
                "rate_formula": "0.10 * max(market, 0)",
                "cap_kwh": 100,
                "reset_month": 1,
                "reset_day": 1,
                "timezone": timezone,
                "window": "always",
            }
        ],
    }
    response = page.request.put(url + "/v1/contracts", headers=headers, data=body)
    assert response.ok
    version = response.json()["version"]
    actual = page.request.get(url + "/v1/contracts/budgets", headers=headers).json()["budgets"][0]
    assert "T" in actual["period_start"] and actual["period_start"].endswith("+00:00")
    page.route(
        "**/v1/contracts/budgets",
        lambda route: route.fulfill(
            json={
                "budgets": [
                    {
                        "active": True,
                        "period_start": reset,
                        "cap_kwh": 100,
                        "used_kwh": 5,
                        "remaining_kwh": 95,
                        "measured_at": "2026-10-26T10:00:00+00:00",
                        "issue": None,
                        "meters": [],
                    }
                ]
            }
        ),
    )
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    summary = page.locator("#contract-summary")
    expect(summary).to_be_visible()
    expect(summary).to_contain_text("(market + 0.10) * 1.21")
    expect(page.get_by_text("How saved rules affect your plans", exact=True)).to_have_count(0)
    expect(page.locator("#contract-periods")).to_be_hidden()
    expect(page.get_by_role("button", name="Retry rate check", exact=True)).to_be_hidden()
    rows = page.locator("#contract-preview .price-preview tbody tr")
    expect(rows).to_have_count(5)
    expect(page.locator("#contract-preview th")).to_have_text(
        ["Spot", "Import cost", "Base export", "Extra bonus"]
    )
    expect(rows.nth(3).locator("td").nth(3)).to_have_text("0.01")
    expect(page.locator("#bonus-budgets meter")).to_have_attribute("max", "100")
    expect(page.locator("#bonus-budgets meter")).to_have_attribute("value", "5")
    expect(page.locator(".budget-remaining strong")).to_have_text("95.00")
    expect(page.locator(".budget-period")).to_have_text("Current annual period: 1/1/2026")
    page.get_by_role("button", name="Edit price rule", exact=True).click()
    expect(summary).to_be_hidden()
    start = page.get_by_label("Contract starts", exact=True).bounding_box()
    effective = page.get_by_label("Price rule starts", exact=True).bounding_box()
    if page.viewport_size["width"] > 700:
        assert abs(start["y"] - effective["y"]) <= 1
    else:
        assert effective["y"] > start["y"] + start["height"]
    page.get_by_label("Import formula", exact=True).fill("market + 0.20")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(summary).to_be_visible()
    expect(summary).to_contain_text("(market + 0.10) * 1.21")
    assert page.request.get(url + "/v1/contracts", headers=headers).json()["version"] == version
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_contract_selector_inserts_and_moves_rules_in_date_order_without_stale_labels(app_page):
    """An April rule inserted between January and July stays selected and can move past July without corrupting coverage."""
    page, url = app_page
    discover(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    body = {
        "contract_id": "sorted-layout",
        "market_area": "NL",
        "currency": "EUR",
        "expected_version": None,
        "periods": [
            {
                "contract_start": "2026-01-01T00:00:00+00:00",
                "effective_from": "2026-01-01T00:00:00+00:00",
                "effective_until": "2026-07-01T00:00:00+00:00",
                "import_formula": "market + 0.01",
                "export_formula": "market",
            },
            {
                "contract_start": "2026-01-01T00:00:00+00:00",
                "effective_from": "2026-07-01T00:00:00+00:00",
                "effective_until": None,
                "import_formula": "market + 0.07",
                "export_formula": "market",
            },
        ],
        "bonuses": [],
    }
    assert page.request.put(url + "/v1/contracts", headers=headers, data=body).ok
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#price-rule-select")).to_be_enabled()
    page.locator("#price-rule-select").select_option("0")
    add_price_rule(page)
    selected = page.locator("#contract-periods > details:not([hidden])")
    expect(selected.get_by_label("Import formula", exact=True)).to_have_value("market + 0.01")
    selected.get_by_label("Price rule starts", exact=True).fill("2026-04-01")
    selected.get_by_label("Import formula", exact=True).fill("market + 0.04")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    expect(page.locator("#price-rule-select option:checked")).to_contain_text("4/1/2026")
    expect(page.locator("#price-rule-select option:checked")).not_to_contain_text("Unsaved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert [period["import_formula"] for period in saved["periods"]] == [
        "market + 0.01",
        "market + 0.04",
        "market + 0.07",
    ]
    assert (
        saved["periods"][0]["effective_until"]
        == saved["periods"][1]["effective_from"]
        == "2026-03-31T22:00:00+00:00"
    )
    assert (
        saved["periods"][1]["effective_until"]
        == saved["periods"][2]["effective_from"]
        == "2026-07-01T00:00:00+00:00"
    )
    edit_price_rule(page)
    selected.get_by_label("Price rule starts", exact=True).fill("2026-08-01")
    expect(selected.get_by_label("Import formula", exact=True)).to_have_value("market + 0.04")
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    saved = page.request.get(url + "/v1/contracts", headers=headers).json()
    assert [period["import_formula"] for period in saved["periods"]] == [
        "market + 0.01",
        "market + 0.07",
        "market + 0.04",
    ]
    assert (
        saved["periods"][1]["effective_until"]
        == saved["periods"][2]["effective_from"]
        == "2026-07-31T22:00:00+00:00"
    )
    expect(page.locator("#price-rule-select option:checked")).to_contain_text("8/1/2026")


@pytest.mark.parametrize(
    "app_page",
    [{"width": 1280, "height": 900}, {"width": 768, "height": 1024}, {"width": 390, "height": 844}],
    indirect=True,
    ids=["desktop", "tablet", "mobile"],
)
def test_monthly_bonus_editor_saves_reloads_and_switches_strategy(app_page):
    """Desktop/tablet/mobile save exact month ranges and disabled months. Inactive fields never block saving."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    sign_in(page)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_label("Import formula", exact=True).fill("market + 0.10")
    page.get_by_label("Export formula", exact=True).fill("market")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.04")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("7500")
    page.get_by_label("Paid window", exact=True).select_option("monthly_schedule")
    expect(page.get_by_label("Window start", exact=True)).to_be_hidden()
    page.get_by_text("Monthly hours", exact=True).click()
    expect(page.get_by_label("January start", exact=True)).not_to_have_attribute(
        "inputmode", "numeric"
    )
    expect(page.get_by_label("January end", exact=True)).not_to_have_attribute(
        "inputmode", "numeric"
    )
    page.get_by_label("January start", exact=True).fill("")
    page.get_by_label("January end", exact=True).fill("")
    for title in ("January start", "January end"):
        assert page.get_by_label(title, exact=True).evaluate("input => input.validity.valueMissing")
    page.get_by_label("January start", exact=True).fill("22:00")
    page.get_by_label("January end", exact=True).fill("06:00")
    page.get_by_label("February enabled", exact=True).uncheck()
    expect(page.get_by_label("February start", exact=True)).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator(".monthly-window").screenshot(
        path=f"results/ci/bonus-monthly-{page.viewport_size['width']}.png"
    )
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_have_text(
        "Contract saved. New planning and affected cost evaluations use this revision. "
        "Original plans are preserved."
    )
    body = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    months = body["bonuses"][0]["monthly_schedule"]
    assert months[0] == {"start_time": "22:00", "end_time": "06:00"}
    assert months[1] is None
    assert len(months) == 12
    page.reload()
    sign_in(page)
    edit_price_rule(page)
    expect(page.get_by_label("Paid window", exact=True)).to_have_value("monthly_schedule")
    page.get_by_text("Monthly hours", exact=True).click()
    expect(page.get_by_label("January start", exact=True)).to_have_value("22:00")
    expect(page.get_by_label("February enabled", exact=True)).not_to_be_checked()
    page.get_by_label("January start", exact=True).fill("invalid")
    page.get_by_label("Paid window", exact=True).select_option("always")
    expect(page.get_by_label("January start", exact=True)).to_be_disabled()
    expect(page.get_by_text("Monthly hours", exact=True)).to_be_hidden()
    expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Save contract", exact=True).click()
    expect(page.locator("#contract-status")).to_have_text(
        "Contract saved. New planning and affected cost evaluations use this revision. "
        "Original plans are preserved."
    )
    saved = page.request.get(
        url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN}
    ).json()
    assert "monthly_schedule" not in saved["bonuses"][0]


def test_bonus_battery_export_option_round_trips_without_creating_a_second_date(app_page):
    """Desktop/mobile save and reload the generic export restriction while retaining the supplier anniversary."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    sign_in(page)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-06-01")
    page.get_by_label("Price rule starts", exact=True).fill("2027-01-01")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.30 * min(max(market, 0), 0.20)")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("5000")
    page.get_by_label("Annual reset", exact=True).select_option("contract_anniversary")
    restriction = page.get_by_role(
        "checkbox", name="Prevent battery export during paid window", exact=True
    )
    restriction.check()
    expect(
        page.get_by_text("Once the allowance is used, battery export is allowed", exact=False)
    ).to_be_visible()
    save = page.get_by_role("button", name="Save contract", exact=True)
    expect(save).to_be_enabled()
    save.click()
    expect(page.locator("#contract-summary")).to_contain_text("Prevented in planning")
    response = page.request.get(url + "/v1/contracts", headers={"Authorization": "Bearer " + TOKEN})
    bonus = response.json()["bonuses"][0]
    assert bonus["prevent_battery_export"] is True
    assert (bonus["reset_month"], bonus["reset_day"]) == (6, 1)
    assert "count_from" not in bonus
    page.reload()
    sign_in(page)
    edit_price_rule(page)
    expect(
        page.get_by_role("checkbox", name="Prevent battery export during paid window", exact=True)
    ).to_be_checked()
    directory = Path("results/ci")
    directory.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(directory / f"bonus-export-protection-{page.viewport_size['width']}.png"),
        full_page=True,
    )


def test_daylight_search_adds_regions_only_to_repeated_place_names(app_page):
    """Distinguish matching names and display a unique place without its region or country."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_price_rule(page)
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Paid window", exact=True).select_option("daylight")
    place = {"country": "NL", "timezone": "Europe/Amsterdam"}
    results = [
        {
            **place,
            "name": "Bergen",
            "region": "North Holland",
            "latitude": 52.67,
            "longitude": 4.70,
        },
        {
            **place,
            "name": "Bergen",
            "region": "Limburg",
            "district": "Bergen Municipality",
            "latitude": 51.60,
            "longitude": 6.03,
        },
        {
            **place,
            "name": "Bergen",
            "region": "Limburg",
            "district": "Horst aan de Maas",
            "latitude": 51.57,
            "longitude": 6.09,
        },
        {
            **place,
            "name": "Bergen",
            "region": "Limburg",
            "district": "Bergen Municipality",
            "latitude": 51.59,
            "longitude": 6.04,
        },
        {
            **place,
            "name": "Bergen aan Zee",
            "region": "North Holland",
            "latitude": 52.66,
            "longitude": 4.63,
        },
    ]
    page.route("**/v1/locations/search?*", lambda route: route.fulfill(json={"places": results}))
    page.get_by_role("button", name="Change location", exact=True).click()
    dialog = page.get_by_role("dialog", name="Change location", exact=True)
    dialog.get_by_role("searchbox", name="Search for a place").fill("Bergen")
    expect(dialog.locator("ul button")).to_have_text(
        [
            "Bergen (North Holland)",
            "Bergen (Limburg, Bergen Municipality)",
            "Bergen (Limburg, Horst aan de Maas)",
            "Bergen aan Zee",
        ]
    )
    dialog.screenshot(path=f"results/ci/daylight-ambiguous-{page.viewport_size['width']}.png")


def test_daylight_reference_defaults_to_installation_and_round_trips(app_page):
    """Desktop and mobile change a fixed place, save it and return to the installation."""
    page, url = app_page
    discover(page, url)
    place = {
        "name": "De Bilt",
        "country": "NL",
        "region": "Utrecht",
        "latitude": 52.11,
        "longitude": 5.18056,
        "timezone": "Europe/Amsterdam",
    }
    page.route(
        "**/v1/locations/search?q=De%20Bi",
        lambda route: route.fulfill(
            json={"places": [{**place, "district": "De Bilt Municipality"}]}
        ),
    )
    page.goto(url + "/contract")
    sign_in(page)
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_label("Import formula", exact=True).fill("market + 0.10")
    page.get_by_label("Export formula", exact=True).fill("market")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.04")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("7500")
    change = page.get_by_role("button", name="Change location", exact=True)
    expect(change).to_be_hidden()
    page.get_by_label("Paid window", exact=True).select_option("daylight")
    expect(page.get_by_text("Installation location", exact=True)).to_be_visible()
    change.click()
    dialog = page.get_by_role("dialog", name="Change location", exact=True)
    dialog.get_by_role("searchbox", name="Search for a place").fill("De Bi")
    option = dialog.get_by_role("button", name="De Bilt", exact=True)
    expect(option).to_be_visible()
    dialog.screenshot(path=f"results/ci/daylight-location-{page.viewport_size['width']}.png")
    option.click()
    expect(change).to_be_focused()
    save = page.get_by_role("button", name="Save contract", exact=True)
    expect(save).to_be_enabled()
    save.click()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    assert (
        page.request.get(url + "/v1/contracts", headers=headers).json()["bonuses"][0][
            "daylight_location"
        ]
        == place
    )
    page.reload()
    sign_in(page)
    edit_price_rule(page)
    bonus = page.get_by_role("region", name="Export bonus settings")
    expect(bonus.get_by_text("De Bilt", exact=True)).to_be_visible()
    change.click()
    dialog.get_by_role("button", name="Use installation location").click()
    expect(save).to_be_enabled()
    save.click()
    expect(page.locator("#contract-status")).to_contain_text("Contract saved")
    assert (
        "daylight_location"
        not in page.request.get(url + "/v1/contracts", headers=headers).json()["bonuses"][0]
    )


@pytest.mark.parametrize(
    "app_page", [{"width": 1280, "height": 900}, {"width": 390, "height": 844}], indirect=True
)
def test_saved_bonus_history_refreshes_without_manual_reload(app_page):
    """First and subsequent saves show the arriving measured budget without clicking Refresh budget."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    edit_price_rule(page)
    page.get_by_label("Contract starts", exact=True).fill("2026-01-01")
    page.get_by_label("Price rule starts", exact=True).fill("2026-01-01")
    page.get_by_label("Import formula", exact=True).fill("market + 0.10")
    page.get_by_label("Export formula", exact=True).fill("market")
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.02")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("7500")
    reads = []

    def arriving_budget(route):
        """Deliver pending history once per saved contract, then its measured result."""
        response = route.fetch()
        result = response.json()
        reads.append(result["contract_version"])
        result["history_pending"] = reads.count(result["contract_version"]) == 1
        if not result["history_pending"]:
            for budget in result["budgets"]:
                budget.update(issue=None, used_kwh=100, remaining_kwh=budget["cap_kwh"] - 100)
        route.fulfill(response=response, json=result)

    page.route("**/v1/contracts/budgets", arriving_budget)
    for cap, remaining in (("7500", "7,400.00"), ("8000", "7,900.00")):
        if cap == "8000":
            page.get_by_role("button", name="Edit price rule", exact=True).click()
            page.get_by_label("Annual export cap (kWh)", exact=True).fill(cap)
        expect(page.get_by_role("button", name="Save contract", exact=True)).to_be_enabled()
        page.get_by_role("button", name="Save contract", exact=True).click()
        expect(page.locator("#budget-status")).to_contain_text("updates automatically")
        expect(page.locator("#bonus-budgets")).to_contain_text(remaining, timeout=10000)
        expect(page.locator("#budget-status")).not_to_contain_text("updates automatically")
    assert len(set(reads)) == 2


@pytest.mark.parametrize("app_site", ["prices"], indirect=True)
def test_daylight_place_preview_owns_saved_pricing(app_page):
    """Choose a reference, settle its preview, ignore the old reply and price the saved rule."""
    page = prepare_preview_order_draft(app_page)
    url = app_page[1]
    day = page.get_by_label("Paid window", exact=True)
    page.get_by_role("checkbox", name="Include export bonus", exact=True).check()
    page.get_by_label("Extra export rate", exact=True).fill("0.04")
    page.get_by_label("Annual export cap (kWh)", exact=True).fill("7500")
    day.select_option("daylight")
    place = {
        "name": "De Bilt",
        "country": "NL",
        "region": "Utrecht",
        "latitude": 52.11,
        "longitude": 5.18056,
        "timezone": "Europe/Amsterdam",
    }
    page.route("**/v1/locations/search?*", lambda route: route.fulfill(json={"places": [place]}))
    held = []
    preview_path = "**/v1/contracts/preview"

    def hold_default_preview(route):
        """Hold the older request while forwarding the selected place to the real app."""
        if route.request.post_data_json["bonuses"][0].get("daylight_location"):
            route.fallback()
        else:
            held.append(route)
            page.locator("body").evaluate("body => body.dataset.heldDaylightPreview = 'true'")

    page.route(preview_path, hold_default_preview)
    page.clock.run_for(650)
    expect(page.locator("body")).to_have_attribute("data-held-daylight-preview", "true")
    page.get_by_role("button", name="Change location", exact=True).click()
    dialog = page.get_by_role("dialog", name="Change location", exact=True)
    dialog.get_by_role("searchbox", name="Search for a place").fill("De Bilt")
    page.clock.fast_forward(250)
    dialog.get_by_role("button", name="De Bilt", exact=True).click()
    with page.expect_response(preview_path) as validated:
        page.clock.run_for(650)
    assert validated.value.ok
    assert validated.value.json()["bonuses"][0]["daylight_location"] == place
    save = page.get_by_role("button", name="Save contract", exact=True)
    expect(save).to_be_enabled()
    held[0].fulfill(status=503, body="Previous installation-location preview failed")
    wait_for_product_reads(page)
    expect(page.locator("#contract-status")).to_contain_text("Rates validated")
    expect(save).to_be_enabled()
    with page.expect_response(
        lambda response: response.request.method == "PUT" and response.url.endswith("/v1/contracts")
    ) as saved:
        save.click()
    assert saved.value.ok
    contract = saved.value.json()
    assert contract["bonuses"][0]["daylight_location"] == place
    prices = page.request.get(
        url + "/v1/prices/inputs", headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()
    assert prices["contract_version"] == contract["version"]
    assert prices["issue"] is None
    assert all(row["bonus_issue"] is None for row in prices["intervals"])
    assert {
        round(row["total_export_price"] - row["sell_price"], 2) for row in prices["intervals"]
    } == {0, 0.04}
