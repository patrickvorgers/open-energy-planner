"""Users compare actual stored attempts by HA day and inspect progress without activating plans."""

import json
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
    sign_in,
)


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_daily_calculation_chart_inline_details_and_day_navigation(app_page):
    """Default to HA today, preserve exact durations, show unknown first times and allow keyboard details."""
    page, url = app_page
    discover(page, url)
    assert page.request.get(url + "/v1/planning-performance").status == 401
    page.goto(url + "/planning-performance")
    sign_in(page)
    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    expect_day(page, today.isoformat())
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "2")
    expect(page.locator("#performance-summary")).to_be_hidden()
    detail = page.locator("#calculation-detail")
    expect(detail.get_by_role("heading", name="Fallback plan published")).to_be_visible()
    expect(page.get_by_role("heading", name="Solver capture", exact=True)).to_have_count(0)
    _inspect_recorded_detail(page, detail)
    page.locator("#performance-chart").focus()
    page.locator("#performance-chart").press("End")
    page.locator("#performance-chart").press("Enter")
    expect(detail.get_by_role("heading", name="Fallback plan published")).to_be_visible()
    attempts = detail.locator(".calculation-attempt")
    expect(attempts.nth(0)).to_contain_text("EV charging schedule could not be verified")
    expect(attempts.nth(0)).to_contain_text("4 s")
    expect(attempts.nth(0)).to_contain_text("120 s")
    expect(attempts.nth(1)).to_contain_text("Optimal")
    expect(attempts.nth(1)).to_contain_text("2 s")
    expect(attempts.nth(1)).to_contain_text("30 s")
    expect(detail.get_by_role("link", name="Open EV charging")).to_have_attribute("href", "/ev")
    expect(detail.locator("#calculation-cost")).to_be_hidden()
    detail.get_by_text("Technical details", exact=True).click()
    facts = detail.locator("#calculation-facts")
    expect(facts).to_be_visible()
    facts.scroll_into_view_if_needed()
    page.screenshot(
        path=f"results/ci/planning-performance/ev-retry-{page.viewport_size['width']}.png"
    )

    choose_day(page, (today - timedelta(days=1)).isoformat())
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "0")
    expect(detail.get_by_role("heading", name="No plan published")).to_be_visible()
    choose_day(page, (today - timedelta(days=13)).isoformat())
    expect(page.locator("#performance-summary")).to_contain_text("No completed calculations")
    expect(detail).to_be_hidden()
    expect(page.locator("#calculation-selection")).to_be_hidden()
    choose_today(page)
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "2")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    _assert_deep_link_and_read_failure(page, url, today, detail)


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
@pytest.mark.parametrize("completion", ["poll", "immediate"])
def test_administrator_can_schedule_cancel_and_download_a_solver_capture(app_page, completion):
    """Show the latest details and a separate, persistent one-shot recording control."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance")
    detail = page.locator("#calculation-detail")
    expect(detail.get_by_role("heading", name="No plan published", exact=True)).to_be_visible()
    expect(detail.locator("#calculation-time")).to_contain_text("23:55")
    expect(page.locator("#performance-chart")).to_have_attribute(
        "aria-valuetext", re.compile(r"23:55")
    )
    expect(
        page.get_by_role("checkbox", name="Show additional calculations between quarter hours")
    ).not_to_be_checked()
    panel = page.get_by_role("region", name="Solver capture")
    expect(panel).to_be_visible()
    assert detail.evaluate(
        "element => Boolean(element.compareDocumentPosition("
        "document.getElementById('solver-capture')) & Node.DOCUMENT_POSITION_FOLLOWING)"
    )
    expect(page.get_by_text("Solver capture available", exact=True)).to_be_visible()
    panel.get_by_role("button", name="View calculation").click()
    expect(detail.locator("#calculation-time")).to_contain_text("17:00")
    expect(detail.locator("#calculation-summary")).to_contain_text("120 s")
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#performance-status")).to_have_text("")
    expect(detail.locator("#calculation-time")).to_contain_text("17:00")
    directory = Path("results/ci/planning-performance")
    directory.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.screenshot(path=str(directory / f"solver-capture-ready-{width}.png"), full_page=True)
    panel.get_by_role("button", name="Record a calculation").click()
    dialog = page.get_by_role("dialog", name="Record a calculation")
    expect(dialog.get_by_role("radio", name=re.compile("Next failed calculation"))).to_be_checked()
    for option in dialog.locator("fieldset label").all():
        expect(option).to_have_css("font-size", "16px")
        expect(option.locator("small")).to_have_css("font-size", "14px")
    dialog.screenshot(path=str(directory / f"solver-capture-options-{width}.png"))
    dialog.get_by_role("button", name="Start recording").click()
    expect(panel).to_contain_text("Scheduled: Waiting for the next failed calculation")
    expect(panel.get_by_role("button", name="Review download")).to_have_count(0)
    page.reload()
    expect(panel).to_contain_text("Scheduled: Waiting for the next failed calculation")
    panel.scroll_into_view_if_needed()
    page.screenshot(path=str(directory / f"solver-capture-scheduled-{width}.png"), full_page=True)
    panel.get_by_role("button", name="Cancel recording").click()
    expect(panel).to_contain_text("Capture ready to download")
    panel.get_by_role("button", name="Review download").click()
    dialog = page.get_by_role("dialog", name="Review solver capture")
    expect(dialog).to_contain_text("Energy forecasts and prices")
    capture_status = page.request.get(url + "/v1/solver-capture").json()
    recorded_at = datetime.fromisoformat(capture_status["recorded_at"])
    with page.expect_download() as downloaded:
        dialog.get_by_role("button", name="Download solver capture").click()
    assert (
        downloaded.value.suggested_filename
        == f"solver-capture-{recorded_at:%Y-%m-%d_%H-%M-%SZ}.json"
    )
    payload = json.loads(downloaded.value.path().read_bytes())
    assert payload["primary_reason"] == "native_time_limit"
    assert payload["primary"]["options"]["time_limit_s"] == 120
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    _assert_new_capture_reloads_history(page, url, panel, completion)


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
@pytest.mark.parametrize(
    "status", [401, 403, 503, "incomplete", "capture_id", "sha256", "recorded_at"]
)
def test_initial_solver_capture_status_can_recover(app_page, status):
    """Show temporary errors and keep authorization denials free of capture controls."""
    page, url = app_page
    discover(page, url)
    pattern = "**/v1/solver-capture"
    available = page.request.get(url + "/v1/solver-capture").json()

    def unreadable_status(route):
        if status == "incomplete":
            route.fulfill(json={})
        elif isinstance(status, str):
            route.fulfill(json={**available, status: [available[status]]})
        else:
            route.fulfill(status=status)

    page.route(pattern, unreadable_status)
    with page.expect_response(lambda response: response.url.endswith("/v1/solver-capture")):
        page.goto(url + "/planning-performance")
    panel = page.get_by_role("region", name="Solver capture")
    feedback = page.locator("#solver-capture-feedback")
    expect(panel).to_be_hidden()
    if status not in (401, 403):
        expect(feedback).to_have_text("Solver capture status could not be refreshed. Try Refresh.")
        expect(feedback).to_be_visible()
    else:
        expect(feedback).to_be_hidden()
    page.unroute(pattern)
    expect(page.locator("#performance-status")).to_be_empty()
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(panel).to_contain_text("Capture ready to download")
    expect(feedback).to_be_hidden()


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
def test_first_ready_capture_waits_for_archive_correlation(app_page):
    """Find a capture that finished just before reload without requiring manual refresh."""
    page, url = app_page
    discover(page, url)
    history = page.request.get(url + "/v1/planning-performance").json()
    missing_capture = {
        **history,
        "calculations": [{**row, "capture_id": None} for row in history["calculations"]],
    }
    page.route(
        "**/v1/planning-performance?day=*",
        lambda route: route.fulfill(json=missing_capture),
        times=1,
    )
    page.goto(url + "/planning-performance")
    panel = page.get_by_role("region", name="Solver capture")
    expect(panel.get_by_role("button", name="View calculation")).to_be_visible()
    expect(page.get_by_text("Solver capture available", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
def test_failed_solver_status_refresh_clears_previously_available_capture(app_page):
    """Hide the old marker and lock previously offered actions until status is confirmed again."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance")
    panel = page.get_by_role("region", name="Solver capture")
    expect(panel.get_by_role("button", name="View calculation")).to_be_visible()
    pattern = "**/v1/solver-capture"
    held = []
    page.route(pattern, lambda route: held.append(route))
    with page.expect_request(pattern):
        page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.get_by_text("Solver capture available", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Refresh", exact=True).click()
    assert len(held) == 1
    held[0].fulfill(status=503)
    expect(panel).to_be_hidden()
    expect(page.locator("#solver-capture-feedback")).to_be_visible()
    page.unroute(pattern)
    previous = (datetime.now(ZoneInfo("Europe/Amsterdam")).date() - timedelta(days=1)).isoformat()
    query = f"**/v1/planning-performance?day={previous}"
    prior_day = page.request.get(f"{url}/v1/planning-performance?day={previous}").json()
    day_reads = []
    page.route(query, lambda route: day_reads.append(route))
    with page.expect_request(query):
        choose_day(page, previous)
    expect(page.locator("#performance-status")).to_contain_text("Loading")
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(panel).to_contain_text("Capture ready to download")
    expect(panel.get_by_role("button", name="View calculation")).to_be_hidden()
    assert len(day_reads) == 1
    day_reads[0].fulfill(json=prior_day)
    expect(page.locator("#performance-status")).to_be_empty()
    page.unroute(query)
    choose_today(page)
    expect(panel.get_by_role("button", name="View calculation")).to_be_visible()


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
def test_solver_capture_retry_while_joint_refresh_history_is_pending(app_page):
    """Retry a failed capture read without duplicating its still-running history refresh."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance")
    panel = page.get_by_role("region", name="Solver capture")
    view = panel.get_by_role("button", name="View calculation")
    expect(view).to_be_visible()
    history = page.request.get(url + "/v1/planning-performance").json()
    saved = page.request.get(url + "/v1/solver-capture").json()
    history_pattern = f"**/v1/planning-performance?day={history['day']}"
    status_pattern = "**/v1/solver-capture"
    day_reads = []
    status_reads = []
    page.route(history_pattern, lambda route: day_reads.append(route))
    page.route(status_pattern, lambda route: route.fulfill(status=503), times=1)
    refresh = page.get_by_role("button", name="Refresh", exact=True)
    with page.expect_request(history_pattern):
        refresh.click()
    expect(page.locator("#solver-capture-feedback")).to_be_visible()
    page.route(status_pattern, lambda route: status_reads.append(route))
    with page.expect_request(status_pattern):
        refresh.click()
    refresh.click()
    assert len(day_reads) == len(status_reads) == 1
    day_reads[0].fulfill(json=history)
    history_status = page.locator("#performance-status")
    expect(history_status).to_be_empty()
    expect(view).to_be_hidden()
    expect(page.get_by_text("Solver capture available", exact=True)).to_be_hidden()
    refresh.click()
    expect(history_status).to_be_empty()
    assert len(day_reads) == len(status_reads) == 1
    status_reads[0].fulfill(json=saved)
    expect(view).to_be_visible()
    assert len(day_reads) == len(status_reads) == 1


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
def test_stale_solver_download_and_tab_focus_revalidate_status(app_page):
    """Revalidate a rejected reviewed file and replace stale status when returning to the tab."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance")
    panel = page.get_by_role("region", name="Solver capture")
    panel.get_by_role("button", name="Review download").click()
    previous = page.request.get(url + "/v1/solver-capture").json()
    pattern = "**/v1/solver-capture"
    current = {
        "pending": None,
        "status": "not_captured",
        "capture_id": None,
        "sha256": None,
        "recorded_at": None,
    }
    page.route(pattern, lambda route: route.fulfill(json=current))
    page.route("**/v1/solver-capture/download", lambda route: route.fulfill(status=404))
    dialog = page.get_by_role("dialog", name="Review solver capture")
    with page.expect_request("**/v1/solver-capture/download") as request:
        dialog.get_by_role("button", name="Download solver capture").click()
    assert request.value.post_data_json == {
        "capture_id": previous["capture_id"],
        "sha256": previous["sha256"],
    }
    expect(panel).to_contain_text("No solver capture recorded")
    expect(page.locator("#solver-capture-feedback")).to_contain_text("no longer available")
    page.unroute(pattern)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(panel.get_by_role("button", name="View calculation")).to_be_visible()
    expect(page.get_by_text("Solver capture available", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["solver_capture_ingress"], indirect=True)
def test_download_has_a_separate_deadline_from_solver_status(app_page):
    """Allow a capture to complete even when the response takes longer than a status read."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance")
    page.get_by_role("button", name="Review download").click()
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = (...args) => {
            if (args[0].endsWith("/v1/solver-capture/download")) {
                const signal = args[1].signal;
                return new Promise((resolve, reject) => {
                    signal.addEventListener("abort", reject, {once: true});
                    setTimeout(() => resolve(new Response('{"capture":"synthetic"}')), 5200);
                });
            }
            return original.apply(window, args);
        };
    }""")
    dialog = page.get_by_role("dialog", name="Review solver capture")
    with page.expect_download(timeout=9000) as downloaded:
        dialog.get_by_role("button", name="Download solver capture").click()
    assert json.loads(downloaded.value.path().read_bytes()) == {"capture": "synthetic"}


def _assert_new_capture_reloads_history(page, url, panel, completion):
    """Correlate a new download even when its history row commits one read later."""
    state = page.request.get(url + "/v1/solver-capture").json()
    history = page.request.get(url + "/v1/planning-performance").json()
    capture_id = "d" * 32
    new_state = {**state, "pending": None, "capture_id": capture_id}
    linked_row = {**history["calculations"][-2], "capture_id": capture_id}
    reads = []

    def delayed_archive(route):
        """Keep the saved capture downloadable before the new archive link appears."""
        reads.append(route.request.url)
        page.evaluate("count => window.solverCaptureArchiveReads = count", len(reads))
        linked = [*history["calculations"][:-2], linked_row, history["calculations"][-1]]
        route.fulfill(
            json={**history, "calculations": linked if len(reads) > 1 else history["calculations"]}
        )

    page.route("**/v1/planning-performance?day=*", delayed_archive)
    panel.get_by_role("button", name="Record a calculation").click()
    dialog = page.get_by_role("dialog", name="Record a calculation")
    dialog.get_by_role("radio", name="Next calculation").check()
    if completion == "immediate":
        page.route("**/v1/solver-capture", lambda route: route.fulfill(json=new_state))
    dialog.get_by_role("button", name="Start recording").click()
    if completion == "poll":
        expect(panel).to_contain_text("Scheduled: Waiting for the next calculation")
        page.route("**/v1/solver-capture", lambda route: route.fulfill(json=new_state))
    page.wait_for_function("() => window.solverCaptureArchiveReads >= 2", timeout=12000)
    expect(panel).to_contain_text("Capture ready to download")
    expect(panel.get_by_role("button", name="Review download")).to_be_visible()
    view = panel.get_by_role("button", name="View calculation")
    expect(view).to_be_visible()
    view.click()
    expect(page.locator("#calculation-time")).to_contain_text("23:45")
    expect(page.get_by_text("Solver capture available", exact=True)).to_be_visible()
    _assert_capture_view_is_hidden_during_day_change(page, history, view)


def _assert_capture_view_is_hidden_during_day_change(page, history, view):
    """Never expose the old capture action while a different day's history is loading."""
    previous = (datetime.fromisoformat(history["day"]) - timedelta(days=1)).date().isoformat()
    held = []
    pattern = f"**/v1/planning-performance?day={previous}"
    page.route(pattern, lambda route: held.append(route))
    with page.expect_request(pattern):
        choose_day(page, previous)
    expect(page.locator("#performance-status")).to_contain_text("Loading")
    expect(view).to_have_count(0)
    expect(page.locator("#calculation-detail")).to_be_hidden()
    assert len(held) == 1
    held[0].fulfill(json={**history, "day": previous, "calculations": []})
    expect(page.locator("#performance-status")).to_be_empty()


def _inspect_recorded_detail(page, detail):
    """Check inline placement, selected time, and disclosure of measured progress."""
    action = page.locator("#performance-chart")
    action.focus()
    page.keyboard.press("Home")
    page.keyboard.press("Enter")
    expect(detail).to_be_visible()
    expect(detail.locator("#calculation-summary")).to_contain_text("22 s")
    expect(page.locator("#calculation-selection")).to_contain_text("08:00")
    expect(detail.locator("#calculation-time")).to_contain_text("08:00")
    expect(detail.locator("#improvement-chart")).to_be_hidden()
    detail.get_by_text("Cost optimization", exact=True).click()
    expect(detail.locator("#calculation-cost-note")).to_contain_text(re.compile(r"0[.,]06 EUR"))
    expect(detail.locator("#calculation-proof")).to_contain_text(re.compile(r"2[.,]0%"))
    page.wait_for_function(
        "() => Boolean(Chart.getChart(document.getElementById('improvement-chart')))"
    )
    time_bounds = page.locator("#improvement-chart").evaluate("""canvas => {
        const chart = Chart.getChart(canvas), x = chart.scales.x;
        return [x.min, x.max, x.getPixelForValue(22) - chart.chartArea.right];
    }""")
    assert time_bounds == pytest.approx([0, 22, 0])
    assert detail.evaluate(
        'element => Boolean(document.querySelector("#performance-chart").compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING)'
    )
    capture = Path("results/ci/planning-performance")
    capture.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.screenshot(path=str(capture / f"detail-{width}.png"), full_page=False)
    page.screenshot(path=str(capture / f"overview-{width}.png"), full_page=True)


def _assert_deep_link_and_read_failure(page, url, today, detail):
    """Keep summary reads lightweight, honor one detail deep link and sanitize failed detail reads."""
    response = page.request.get(
        url + "/v1/planning-performance", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    summaries = response.json()["calculations"]
    assert all("progress" not in row and "ev_fallback_attempt" not in row for row in summaries)
    assert summaries[-1]["time_limit_seconds"] == 120
    identity = summaries[0]["id"]
    page.context.clear_cookies(name="oep_session")
    assert page.request.get(url + "/v1/planning-performance/" + identity).status == 401
    page.goto(
        url
        + f"/planning-performance?day={today.isoformat()}&calculation={identity}&keep=1#selection"
    )
    sign_in(page)
    expect(detail).to_be_visible()
    expect(detail.locator("#calculation-summary")).to_contain_text("22 s")
    assert (
        "calculation=" not in page.url and "keep=1" in page.url and page.url.endswith("#selection")
    )
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#performance-status")).to_have_text("")
    expect(detail).to_be_visible()
    expect(page.locator("#calculation-selection")).to_contain_text("08:00")
    page.route(
        "**/v1/planning-performance/" + identity,
        lambda route: route.fulfill(status=503, body="private details"),
    )
    page.locator("#performance-chart").focus()
    page.locator("#performance-chart").press("Home")
    page.locator("#performance-chart").press("Enter")
    expect(detail.locator("#calculation-summary")).to_contain_text("could not be loaded")
    expect(detail).not_to_contain_text("private details")
    expect(detail.get_by_role("button", name="Retry details")).to_be_visible()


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
    detail = page.locator("#calculation-detail")
    for index in range(3):
        selection.press("Home")
        for _ in range(index):
            selection.press("ArrowRight")
        _assert_rejection_outcome(page.locator("#performance-selected"), index == 2)
        selection.press("Enter")
        _assert_rejection_outcome(detail, index == 2)
        if index == 0:
            captures = Path("results/ci/planning-performance")
            captures.mkdir(parents=True, exist_ok=True)
            width = page.viewport_size["width"]
            page.screenshot(path=str(captures / f"rejected-detail-{width}.png"), full_page=False)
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
    detail = page.locator("#calculation-detail")
    expect(detail).to_be_visible()
    expect(detail.locator("#calculation-summary")).to_contain_text(
        "These calculation details are no longer available. Refresh history and choose a recent day."
    )
    expect(detail).not_to_contain_text("private details")


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_invalid_day_link_recovers_to_the_backend_day(app_page):
    """An invalid URL date behaves like an empty native date field and cannot break calendar initialization."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/planning-performance?day=not-a-calendar-day")
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "2")
    expect_day(page, datetime.now(ZoneInfo("Europe/Amsterdam")).date().isoformat())


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_chart_click_selects_inline_timeout_from_a_full_synthetic_day(app_page):
    """Render a representative day and keep the selected timeout linked to its bar."""
    page, url = app_page
    discover(page, url)
    target_index = 36
    _route_full_day(page, url, target_index)
    page.goto(url + "/planning-performance")
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#performance-chart")).to_have_attribute("aria-valuemax", "95")
    expect(page.locator("#performance-chart")).to_have_attribute(
        "aria-valuetext", re.compile(r"23:50")
    )
    expect(page.locator("#calculation-selection")).to_have_text("Selected calculation 23:50")
    width = page.viewport_size["width"]
    capture = Path("results/ci/planning-performance")
    capture.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(capture / f"default-calculation-{width}.png"), full_page=True)

    canvas = page.locator("#performance-chart")
    late_position = canvas.evaluate(
        """canvas => {
            const bar = Chart.getChart(canvas).getDatasetMeta(0).data[74];
            return {x: bar.x, y: (bar.y + bar.base) / 2};
        }"""
    )
    canvas.hover(position=late_position)
    assert canvas.evaluate(
        """canvas => Chart.getChart(canvas).tooltip.afterBody.includes(
            "Started after the quarter-hour boundary")"""
    )
    page.locator('section[aria-labelledby="duration-heading"]').screenshot(
        path=str(capture / f"late-quarter-{width}.png")
    )
    coordinates = canvas.evaluate(
        """(canvas, index) => {
            const bar = Chart.getChart(canvas).getDatasetMeta(2).data[index];
            return {x: bar.x, y: (bar.y + bar.base) / 2};
        }""",
        target_index,
    )
    canvas.click(position=coordinates)
    expect(page.locator("#calculation-selection")).to_have_text("Selected calculation 09:00")
    detail = page.locator("#calculation-detail")
    expect(detail.get_by_role("heading", name="No plan published")).to_be_visible()
    expect(detail.locator("#calculation-attempts")).to_contain_text(
        "Battery reserve time limit reached"
    )
    expect(detail.locator("#calculation-attempts")).to_contain_text(
        "Last reported phase was EV charging"
    )
    expect(detail.locator("#calculation-cost")).to_be_hidden()
    reserve_evidence = detail.locator("#calculation-facts")
    expect(reserve_evidence).to_be_hidden()
    detail.get_by_text("Technical details", exact=True).click()
    expect(reserve_evidence).to_contain_text("Primary reserve checks")
    expect(reserve_evidence).to_contain_text("Reached check 2. Solver proved 1. Reused 1.")
    expect(reserve_evidence).to_contain_text("Fallback reserve checks")
    expect(reserve_evidence).to_contain_text("Reached check 1. Solver proved 0. Reused 0.")
    detail.get_by_text("Technical details", exact=True).click()
    detail.get_by_text("Check settings if this keeps happening").click()
    expect(detail.locator("#calculation-checks")).to_contain_text("battery charge")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    page.evaluate("window.scrollTo(0,0)")
    page.screenshot(path=str(capture / f"full-day-inline-{width}.png"), full_page=True)


def _route_full_day(page, url, target_index):
    """Supply synthetic timing records and their own complete detail for one day."""
    response = page.request.get(
        url + "/v1/planning-performance", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    evidence = response.json()
    start = datetime.fromisoformat(evidence["day"]).replace(tzinfo=ZoneInfo(evidence["timezone"]))
    rows = []
    for index in range(96):
        started = start + timedelta(minutes=15 * index)
        duration = 22 + (index * 37 + index // 4 * 3) % 103
        rows.append(
            {
                **evidence["calculations"][0],
                "id": f"synthetic-{index}",
                "started_at": started.isoformat(),
                "duration_seconds": duration,
                "first_candidate_seconds": None if index % 9 == 0 else duration * 0.6,
            }
        )
    crossing = rows[72]
    crossing["started_at"] = (start + timedelta(hours=17, minutes=59, seconds=39)).isoformat()
    crossing["finished_at"] = (start + timedelta(hours=18, seconds=22)).isoformat()
    crossing["duration_seconds"] = 43
    late_start = start + timedelta(hours=18, minutes=32, seconds=7)
    rows[74].update(
        started_at=late_start.isoformat(),
        finished_at=(late_start + timedelta(seconds=28)).isoformat(),
        duration_seconds=28,
        first_candidate_seconds=18,
        reason="input_expired_during_solve",
        plan_id=None,
        stop_reason=None,
    )
    newest = rows[-1]
    newest["started_at"] = (start + timedelta(hours=23, minutes=50)).isoformat()
    target = rows[target_index]
    target.update(
        reason="time_limit",
        stop_reason="ev_service_time_limit",
        plan_id=None,
        duration_seconds=121.8,
        first_candidate_seconds=None,
    )
    evidence["calculations"] = rows
    detail = {
        **target,
        "progress": [],
        "ev_fallback_attempt": {
            "primary_reason": "worker_timeout",
            "primary_timeout_progress": {"phase": "ev", "financial_candidate_seen": False},
            "primary_reserve_proof": {"checkpoint": 2, "native_proved": 1, "reused": 1},
            "primary_seconds": 121.8,
            "primary_budget_seconds": 120,
            "fallback_reason": "reserve_recovery_time_limit",
            "fallback_reserve_proof": {"checkpoint": 1, "native_proved": 0, "reused": 0},
            "fallback_seconds": 32,
            "fallback_budget_seconds": 30,
            "used": False,
        },
    }

    def respond(route):
        """Keep archive detail and day records aligned."""
        identity = route.request.url.rsplit("/", 1)[-1].split("?", 1)[0]
        if identity == newest["id"]:
            route.fulfill(json={**newest, "progress": []})
            return
        route.fulfill(json=detail if identity == target["id"] else evidence)

    page.route("**/v1/planning-performance**", respond)


@pytest.mark.parametrize("app_site", ["planning_performance"], indirect=True)
def test_quarter_chart_marks_early_and_late_starts(app_page):
    """Keep the first actual attempt, including a failure, when marking a missed boundary."""
    page, url = app_page
    discover(page, url)
    evidence = page.request.get(
        url + "/v1/planning-performance", headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()
    day = datetime.fromisoformat(evidence["day"]).replace(tzinfo=ZoneInfo(evidence["timezone"]))
    rows = {}
    for minute, second, duration in [
        (0, 0, 20),
        (14, 39, 25),
        (20, 0, 20),
        (29, 55, 10),
        (30, 8, 24),
        (44, 35, 18),
        (47, 7, 28),
        (52, 0, 18),
        (60, 0, 20),
    ]:
        start = day + timedelta(hours=17, minutes=minute, seconds=second)
        identity = f"synthetic-{minute}"
        rows[identity] = {
            **evidence["calculations"][0],
            "id": identity,
            "started_at": start.isoformat(),
            "finished_at": (start + timedelta(seconds=duration)).isoformat(),
            "duration_seconds": duration,
            "first_candidate_seconds": 5,
        }

    rows["synthetic-47"].update(reason="input_expired_during_solve", plan_id=None, stop_reason=None)
    rows["synthetic-52"].update(reason="published", stop_reason="optimal")

    preceding = {
        **rows["synthetic-14"],
        "id": "synthetic-midnight",
        "started_at": (day - timedelta(seconds=20)).isoformat(),
        "finished_at": (day + timedelta(seconds=5)).isoformat(),
    }

    midnight_reads = 0
    midnight_row = {
        **rows["synthetic-0"],
        "id": "synthetic-regular-midnight",
        "started_at": day.isoformat(),
        "finished_at": (day + timedelta(seconds=20)).isoformat(),
    }
    midnight_available = False
    previous_day = day - timedelta(days=1)
    held_day_reads = []

    def respond(route):
        """Return a temporary detail failure for the first midnight request."""
        nonlocal midnight_reads
        address = route.request.url
        if address.endswith(f"day={previous_day.date().isoformat()}"):
            held_day_reads.append(route)
            return
        identity = address.rsplit("/", 1)[-1].split("?", 1)[0]
        if identity in rows:
            route.fulfill(json={**rows[identity], "progress": []})
        elif identity == preceding["id"]:
            midnight_reads += 1
            if midnight_reads == 1:
                route.fulfill(status=503, body="Unavailable")
            else:
                route.fulfill(json={**preceding, "progress": []})
        else:
            calculations = list(rows.values())
            if midnight_available:
                calculations.insert(0, midnight_row)
            route.fulfill(
                json={**evidence, "calculations": calculations, "preceding_calculation": preceding}
            )

    page.route("**/v1/planning-performance**", respond)
    page.goto(url + "/planning-performance")
    sign_in(page)
    canvas = page.locator("#performance-chart")
    expect(canvas).to_have_attribute("aria-valuemax", "5")
    marker = canvas.evaluate("""canvas => {
        const chart = Chart.getChart(canvas);
        return [0, 2, 4].map(index => [
            chart.data.datasets[0].data[index].x,
            chart.getDatasetMeta(0).data[index].options.backgroundColor instanceof CanvasPattern
        ]);
    }""")
    assert marker == [
        [int(day.timestamp() * 1000), True],
        [int((day + timedelta(hours=17, minutes=15)).timestamp() * 1000), True],
        [int((day + timedelta(hours=17, minutes=45)).timestamp() * 1000), True],
    ]

    canvas.press("Home")
    canvas.press("Enter")
    expect(page.locator("#calculation-selection")).to_have_text("Selected calculation 23:59")
    expect(page.locator("#calculation-time")).to_contain_text(
        f"{previous_day.month}/{previous_day.day}/{previous_day.year}"
    )
    retry = page.get_by_role("button", name="Retry details")
    expect(retry).to_be_visible()
    retry.click()
    expect(retry).to_be_hidden()
    assert midnight_reads == 2

    midnight_available = True
    page.locator("#performance-refresh").click()
    expect(page.locator("#performance-status")).to_have_text("")
    expect(page.locator("#calculation-selection")).to_have_text("Selected calculation 23:59")
    assert not canvas.evaluate("""canvas => Chart.getChart(canvas).getDatasetMeta(0)
        .data[0].options.backgroundColor instanceof CanvasPattern""")
    midnight_available = False
    page.locator("#performance-refresh").click()
    expect(page.locator("#performance-status")).to_have_text("")
    canvas.press("Home")
    canvas.press("ArrowRight")
    canvas.press("ArrowRight")
    tooltip = canvas.evaluate("""canvas => {
        const tooltip = Chart.getChart(canvas).tooltip;
        return [...tooltip.title, ...tooltip.afterBody];
    }""")
    assert any("14:39" in line for line in tooltip)
    assert "Started before the quarter-hour boundary" in tooltip
    assert any("Total calculation: 25 s" in line for line in tooltip)
    canvas.press("Enter")
    expect(page.locator("#calculation-selection")).to_have_text("Selected calculation 17:14")

    canvas.press("ArrowRight")
    canvas.press("ArrowRight")
    late = canvas.evaluate("""canvas => {
        const tooltip = Chart.getChart(canvas).tooltip;
        return [...tooltip.title, ...tooltip.afterBody];
    }""")
    assert any("47:07" in line for line in late)
    assert "Started after the quarter-hour boundary" in late
    assert "Not published: Inputs changed or became unavailable" in late
    assert "Total calculation: 28 s" in late
    canvas.press("Enter")
    expect(page.locator("#calculation-selection")).to_have_text("Selected calculation 17:47")

    page.get_by_role("checkbox", name="Show additional calculations between quarter hours").check()
    expect(canvas).to_have_attribute("aria-valuemax", "8")
    actual = canvas.evaluate("""canvas => {
        const chart = Chart.getChart(canvas);
        return chart.data.datasets[0].data.map((point, index) => [
            point.x, chart.getDatasetMeta(0).data[index].options.backgroundColor instanceof CanvasPattern
        ]);
    }""")
    assert actual == [
        [int(datetime.fromisoformat(row["started_at"]).timestamp() * 1000), False]
        for row in rows.values()
    ]

    choose_day(page, previous_day.date().isoformat())
    expect(page.locator("#performance-status")).to_contain_text("Loading calculation history")
    page.get_by_role(
        "checkbox", name="Show additional calculations between quarter hours"
    ).uncheck()
    assert canvas.evaluate("canvas => Chart.getChart(canvas).scales.x.min") == int(
        day.timestamp() * 1000
    )
    assert len(held_day_reads) == 1
    held_day_reads[0].fulfill(
        json={**evidence, "day": previous_day.date().isoformat(), "calculations": []}
    )
    expect(page.locator("#performance-summary")).to_contain_text("No completed calculations")
