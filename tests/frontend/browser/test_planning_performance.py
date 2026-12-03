"""Users compare actual stored attempts by HA day and inspect progress without activating plans."""

import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    choose_day,
    choose_today,
    discover,
    expect_day,
)


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_daily_calculation_chart_dialog_and_day_navigation(app_page):
    """Default to HA today, preserve exact durations, show unknown first times and allow keyboard details."""
    page, url = app_page
    discover(page, url)
    assert page.request.get(url + "/v1/planning-performance").status == 401
    page.goto(url + "/planning-performance")
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    expect_day(page, today.isoformat())
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "2")
    expect(page.locator("#performance-summary")).to_contain_text("3 completed calculations")
    dialog = page.get_by_role("dialog")
    _inspect_recorded_detail(page, dialog)
    page.locator("#performance-chart").focus()
    page.locator("#performance-chart").press("End")
    page.locator("#performance-chart").press("Enter")
    expect(dialog.locator("#calculation-summary")).to_contain_text("not recorded")
    expect(dialog.locator("#calculation-facts")).to_contain_text(
        "4 s elapsed · 120 s solver budget"
    )
    expect(dialog.locator("#calculation-facts")).to_contain_text(
        "EV charging schedule could not be verified"
    )
    expect(dialog.locator("#calculation-facts")).to_contain_text("2 s elapsed · 20 s solver budget")
    expect(dialog.locator("#calculation-facts")).to_contain_text("Optimal")
    dialog.get_by_text("Calculation details", exact=True).click()
    facts = dialog.locator("#calculation-facts")
    expect(facts).to_be_visible()
    facts.scroll_into_view_if_needed()
    page.screenshot(
        path=f"results/ci/planning-performance/ev-retry-{page.viewport_size['width']}.png"
    )

    page.get_by_role("button", name="Close", exact=True).click()
    choose_day(page, (today - timedelta(days=1)).isoformat())
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "0")
    choose_day(page, (today - timedelta(days=13)).isoformat())
    expect(page.locator("#performance-summary")).to_contain_text("No completed calculations")
    choose_today(page)
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "2")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    _assert_deep_link_and_read_failure(page, url, today, dialog)


def _inspect_recorded_detail(page, dialog):
    """Check timed progress, the mobile layout and the focus restored by Escape."""
    action = page.locator("#performance-chart")
    action.focus()
    page.keyboard.press("Enter")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#calculation-summary")).to_contain_text("4 s")
    expect(dialog.locator("#calculation-cost-note")).to_contain_text(re.compile(r"0[.,]06 EUR"))
    expect(dialog.locator("#calculation-proof")).to_contain_text(re.compile(r"2[.,]0%"))
    time_bounds = page.locator("#improvement-chart").evaluate("""canvas => {
        const chart = Chart.getChart(canvas), x = chart.scales.x;
        return [x.min, x.max, x.getPixelForValue(22) - chart.chartArea.right];
    }""")
    assert time_bounds == pytest.approx([0, 22, 0])
    box = dialog.bounding_box()
    if page.viewport_size["width"] < 500:
        assert box["y"] == 0 and box["height"] == page.viewport_size["height"]
    capture = Path("results/ci/planning-performance")
    capture.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.screenshot(path=str(capture / f"detail-{width}.png"), full_page=False)
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(action).to_be_focused()
    page.screenshot(path=str(capture / f"overview-{width}.png"), full_page=True)


def _assert_deep_link_and_read_failure(page, url, today, dialog):
    """Keep summary reads lightweight, honor one detail deep link and sanitize failed detail reads."""
    response = page.request.get(
        url + "/v1/planning-performance", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    summaries = response.json()["calculations"]
    assert all("progress" not in row and "ev_fallback_attempt" not in row for row in summaries)
    assert summaries[-1]["time_limit_seconds"] == 120
    identity = summaries[0]["id"]
    assert page.request.get(url + "/v1/planning-performance/" + identity).status == 401
    page.goto(
        url
        + f"/planning-performance?day={today.isoformat()}&calculation={identity}&keep=1#selection"
    )
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(dialog).to_be_visible()
    expect(dialog.locator("#calculation-summary")).to_contain_text("4 s")
    assert (
        "calculation=" not in page.url and "keep=1" in page.url and page.url.endswith("#selection")
    )
    page.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#performance-status")).to_have_text("")
    expect(dialog).not_to_be_visible()
    page.route(
        "**/v1/planning-performance/" + identity,
        lambda route: route.fulfill(status=503, body="private details"),
    )
    page.locator("#performance-chart").focus()
    page.locator("#performance-chart").press("Home")
    page.locator("#performance-chart").press("Enter")
    expect(dialog.locator("#calculation-summary")).to_contain_text("could not be loaded")
    expect(dialog).not_to_contain_text("private details")


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_rejected_candidates_do_not_report_timeout_as_the_publication_cause(app_page):
    """Rejected candidates retain their rejection outcome, while genuine no-candidate timeouts stay visible."""
    page, url = app_page
    discover(page, url)
    _route_rejected_calculation_evidence(page, url)
    page.goto(url + "/planning-performance")
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    selection = page.locator("#performance-chart")
    expect(selection).to_have_attribute("aria-valuemax", "2")
    selection.focus()
    dialog = page.get_by_role("dialog")
    for index in range(3):
        selection.press("Home")
        for _ in range(index):
            selection.press("ArrowRight")
        _assert_rejection_outcome(page.locator("#performance-selected"), index == 2)
        selection.press("Enter")
        _assert_rejection_outcome(dialog.locator("#calculation-summary"), index == 2)
        if index == 0:
            captures = Path("results/ci/planning-performance")
            captures.mkdir(parents=True, exist_ok=True)
            width = page.viewport_size["width"]
            page.screenshot(path=str(captures / f"rejected-detail-{width}.png"), full_page=False)
        page.get_by_role("button", name="Close", exact=True).click()
        if index == 0:
            page.evaluate("window.scrollTo({top: 0, left: 0, behavior: 'instant'})")
            page.screenshot(path=str(captures / f"rejected-overview-{width}.png"), full_page=True)


def _route_rejected_calculation_evidence(page, url):
    """Provide observed termination evidence for rejected candidates and genuine timeouts."""
    response = page.request.get(
        url + "/v1/planning-performance", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert response.status == 200
    evidence = response.json()
    reasons = ("candidate_rejected", "consumption_objective_rejected", "time_limit")
    for row, reason in zip(evidence["calculations"], reasons, strict=True):
        row.update(reason=reason, stop_reason="time_limit", plan_id=None)
    details = {}
    for row in evidence["calculations"]:
        detail = page.request.get(
            url + "/v1/planning-performance/" + row["id"],
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert detail.status == 200
        details[row["id"]] = {**detail.json(), **row}

    def respond(route):
        """Supply explicit presentation evidence through the same daily and detail wire contracts."""
        identity = route.request.url.rsplit("/", 1)[-1].split("?", 1)[0]
        route.fulfill(json=details.get(identity, evidence))

    page.route("**/v1/planning-performance**", respond)


def _assert_rejection_outcome(label, timed_out):
    """Require the same cause in selection and detail, even when the solver stop reason matches."""
    expect(label).to_contain_text("No plan published")
    if timed_out:
        expect(label).to_contain_text("Time budget reached")
    else:
        expect(label).not_to_contain_text("Time budget reached")


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
@pytest.mark.parametrize("status", [404, 410])
def test_expired_calculation_details_offer_safe_recovery(app_page, status):
    """A calculation removed after daily loading explains how to recover without exposing server text."""
    page, url = app_page
    discover(page, url)
    page.route(
        "**/v1/planning-performance/*",
        lambda route: route.fulfill(status=status, body="private details"),
    )
    page.goto(url + "/planning-performance")
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    selection = page.locator("#performance-chart")
    expect(selection).to_have_attribute("aria-valuemax", "2")
    selection.focus()
    selection.press("Enter")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#calculation-summary")).to_contain_text(
        "These calculation details are no longer available. Refresh history and choose a recent day."
    )
    expect(dialog).not_to_contain_text("private details")


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_invalid_day_link_recovers_to_the_backend_day(app_page):
    """An invalid URL date behaves like an empty native date field and cannot break calendar initialization."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance?day=not-a-calendar-day")
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#performance-summary")).to_contain_text("3 completed calculations")
    expect_day(page, datetime.now(ZoneInfo("Europe/Amsterdam")).date().isoformat())
