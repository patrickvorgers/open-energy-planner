"""Verify shared actionable notices, authentication, recovery and stale-data handling."""

import re
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from open_energy_planner.home_assistant.observations import SourceSpec
from open_energy_planner.runtime.diagnostics.input_expiry import expired_input_notice
from open_energy_planner.runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    planning_notifications,
)
from open_energy_planner.synthetic import capture
from tests.app.notifications.support import measurement_evidence, notification_document
from tests.frontend.browser.helpers import (
    TOKEN,
    discover,
    installation_area,
    open_primary_navigation,
    sign_in,
)


def _text_line_count(locator):
    """Count rendered text lines by grouping client rectangles that share a top edge."""
    return locator.evaluate(
        """element => {
            const range = document.createRange();
            range.selectNodeContents(element);
            return new Set([...range.getClientRects()].map(rect => Math.round(rect.top))).size;
        }"""
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_notification_center_fits_long_preparation_progress_lines(app_page):
    """Keep long progress lines readable on one desktop line while fitting the mobile viewport."""
    from open_energy_planner.background_work import WorkProgress
    from open_energy_planner.runtime.initial_preparation import preparation_notice

    page, url = app_page
    stages = {
        "Historical outdoor temperatures": WorkProgress(1, 1),
        "Original weather downloads": WorkProgress(),
    }
    result = {
        "notifications": [
            preparation_notice(stages.items(), first_install=False).document("initial-preparation")
        ]
    }
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    progress_lines = (
        popup.get_by_text("Historical outdoor temperatures: 1 of 1 complete.", exact=True),
        popup.get_by_text("Solar model weather data: checking stored weather data.", exact=True),
    )
    for line in progress_lines:
        expect(line).to_be_visible()
    popup.screenshot(path=f"results/ci/notification-popup-width-{page.viewport_size['width']}.png")
    assert popup.evaluate(
        "element => { const box = element.getBoundingClientRect(); return box.left >= 0 && box.right <= innerWidth; }"
    )
    if page.viewport_size["width"] > 640:
        assert [_text_line_count(line) for line in progress_lines] == [1, 1]


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("first_install", [True, False])
def test_initial_preparation_notification_updates_and_clears(app_page, first_install):
    """Show exact per-domain progress with a first plan and clear it after the initial backlog."""
    from open_energy_planner.background_work import WorkProgress
    from open_energy_planner.runtime.initial_preparation import preparation_notice

    page, url = app_page
    page.clock.install()
    stages = {
        "Household meter history": WorkProgress(3, 5),
        "Solar meter history": WorkProgress(1, 2),
        "Device model comparisons": WorkProgress(),
    }
    if first_install:
        stages["Solar model weather data"] = WorkProgress(21, 64)
        stages["First published plan"] = WorkProgress(1, 1)
    else:
        stages["Original weather downloads"] = WorkProgress()
        stages["Original weather retries"] = WorkProgress(0, 0)
    result = {
        "notifications": [
            preparation_notice(stages.items(), first_install=first_install).document(
                "initial-preparation"
            )
        ]
    }
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    bell = page.get_by_role("button", name="Notifications: 1 active", exact=True)
    bell.click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    title = "Preparing your installation" if first_install else "Checking history and forecasts"
    expect(popup).to_contain_text(title)
    expect(popup).to_contain_text("may temporarily take longer")
    expect(popup).to_contain_text("Household meter history: 3 of 5 complete.")
    expect(popup).to_contain_text("Device model comparisons: determining workload.")
    if first_install:
        expect(popup).to_contain_text("First published plan: 1 of 1 complete.")
    else:
        expect(popup).to_contain_text("reuses available data")
        expect(popup).not_to_contain_text("First published plan")
        expect(popup).not_to_contain_text("First usable forecasts")
        expect(popup).to_contain_text("Solar model weather data: checking stored weather data.")
    stage = "initial-preparation" if first_install else "startup-history-check"
    popup.screenshot(path=f"results/ci/{stage}-{page.viewport_size['width']}.png")

    if first_install:
        stages["Solar model weather data"] = WorkProgress(48, 64)
    else:
        stages["Original weather downloads"] = WorkProgress(0, 3)
    result["notifications"] = [
        preparation_notice(stages.items(), first_install=first_install).document(
            "initial-preparation"
        )
    ]
    page.clock.fast_forward(16000)
    if first_install:
        expect(popup).to_contain_text("Solar model weather data: 48 of 64 complete.")
    else:
        expect(popup).to_contain_text("Solar model weather data: 3 to retrieve.")
        expect(popup).not_to_contain_text("1009")
        popup.screenshot(
            path=f"results/ci/startup-weather-missing-{page.viewport_size['width']}.png"
        )
        stages["Original weather downloads"] = WorkProgress(0, 0)
        result["notifications"] = [
            preparation_notice(stages.items(), first_install=False).document("initial-preparation")
        ]
        page.clock.fast_forward(16000)
        expect(popup).not_to_contain_text("Solar model weather data")
    result["notifications"] = []
    page.clock.fast_forward(16000)
    expect(bell).to_be_hidden()
    expect(popup).to_be_hidden()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_dutch_startup_weather_counts_only_remaining_downloads_and_retries(app_page):
    """Translate the existing-installation weather rows and keep retained dates out of the notice."""
    from open_energy_planner.background_work import WorkProgress
    from open_energy_planner.runtime.initial_preparation import preparation_notice

    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    stages = {
        "Original weather downloads": WorkProgress(0, 3),
        "Original weather retries": WorkProgress(0, 2),
    }
    result = {
        "notifications": [
            preparation_notice(stages.items(), first_install=False).document("initial-preparation")
        ]
    }
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_contain_text("Historie en prognoses controleren")
    expect(popup).to_contain_text("Weerdata voor zonnemodel: nog 3 op te halen.")
    expect(popup).to_contain_text("Weerdata voor zonnemodel: 2 in afwachting van herhaalpoging.")
    expect(popup).not_to_contain_text("1009")
    popup.screenshot(
        path=f"results/ci/startup-weather-missing-nl-{page.viewport_size['width']}.png"
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_market_price_stale_and_prolonged_outage_notices_in_dutch(app_page):
    """Render a stale planning fallback separately from an unavailable comparison provider."""
    from types import SimpleNamespace

    from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
    from open_energy_planner.prices.service import PriceService

    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    old = PriceSeries(
        "energy_price_forecast_eu",
        "NL",
        "EUR",
        now - timedelta(hours=2),
        None,
        now - timedelta(minutes=10),
        (PricePoint(now, now + timedelta(hours=1), 0.21, PriceKind.FORECAST, 60),),
    )
    unavailable = replace(
        old,
        source_id="epex_predictor",
        expires_at=now - timedelta(hours=25),
        received_at=now - timedelta(hours=27),
    )
    price_sources = PriceService(
        "NL",
        None,
        SimpleNamespace(SOURCE_ID=old.source_id),
        SimpleNamespace(load=lambda: (old, unavailable)),
        alternative=SimpleNamespace(SOURCE_ID=unavailable.source_id),
    )
    notices = [
        notice.document("market-price-forecasts") for notice in price_sources.forecast_notices(now)
    ]
    page, url = app_page
    page.clock.install(time=now)
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.route("**/v1/notifications", lambda route: route.fulfill(json={"notifications": notices}))
    page.goto(url + "/overview")
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_contain_text("Planning met oudere prijsvoorspellingen")
    expect(popup).to_contain_text("Bron van prijsvoorspelling niet beschikbaar")
    expect(popup).to_contain_text("oudere prijzen van energy_price_forecast_eu")
    expect(popup).to_contain_text("geen actuele prijsvoorspelling van epex_predictor")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    width = page.viewport_size["width"]
    popup.screenshot(path=f"results/ci/market-price-forecast-notices-{width}.png")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_ev_wait_notice_shows_whether_the_energy_plan_is_active(app_page):
    """Keep the wait message actionable, with or without a currently authorized fallback."""
    page, url = app_page
    page.clock.install()
    result = notification_document(
        "ready",
        "ev_control_deferred",
        None,
        ev_fallback_active=True,
        ev_fallback_reason="ev_service_unproven",
    )
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text("Energy plan active without EV charging control")
    expect(popup).to_contain_text("includes expected charging consumption")
    expect(popup).to_contain_text("The solver could not verify the EV charging schedule.")
    expect(popup).to_contain_text("sends no new charging commands")
    expect(popup).to_contain_text("Charging optimization retries at the next planning round.")
    width = page.viewport_size["width"]
    popup.screenshot(path=f"results/ci/ev-control-deferred-{width}.png")
    result.update(notification_document("failed", "ev_service_unproven", datetime.now(UTC)))
    page.clock.fast_forward(16000)
    expect(popup).to_contain_text("Waiting for a new energy plan")
    expect(popup).to_contain_text("retries automatically")
    expect(popup).not_to_contain_text("Energy plan active")
    popup.screenshot(path=f"results/ci/ev-waiting-for-plan-{width}.png")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_release_mismatch_explains_how_to_refresh_marketplace(app_page):
    """Show the recovery steps from a real mismatched Home Assistant handshake."""
    page, url = app_page
    response = page.request.get(
        url + "/v1/version",
        headers={"Authorization": "Bearer " + TOKEN, "X-OEP-Release": "0.0.1"},
    )
    assert response.status == 409
    page.goto(url + "/setup")
    page.get_by_role("button", name=re.compile(r"^Notifications: [1-9]")).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text("App and integration versions do not match")
    expect(popup).to_contain_text(
        f"Install Home Assistant integration version {response.json()['app']['version']}"
    )
    expect(popup).to_contain_text("restart Home Assistant to load it")
    expect(popup).to_contain_text("Settings > Marketplace")
    expect(popup).to_contain_text("Refresh information")
    expect(popup).to_contain_text("administrator-managed installation")
    link = popup.get_by_role("link", name="App and integration versions do not match")
    expect(link).to_have_attribute("href", url + "/setup#planning-notifications")
    width = page.viewport_size["width"]
    popup.screenshot(path=f"results/ci/release-mismatch-marketplace-{width}.png")


@pytest.mark.parametrize("app_site", ["calibration_overdue_hold"], indirect=True)
@pytest.mark.parametrize("workspace", [False, True])
def test_installation_report_delay_links_to_connection_check(app_page, workspace):
    """Open the connection area from the post-save warning on desktop and mobile."""
    from open_energy_planner.home_assistant.notifications import _installation_report_notice
    from open_energy_planner.notifications.model import Notification

    page, url = app_page
    discover(page, url)
    sign_in(page)
    notice = Notification(
        "planning:waiting_for_measurements",
        "waiting_for_measurements",
        _installation_report_notice(timedelta(seconds=31)),
    )
    page.route(
        "**/v1/notifications",
        lambda route: route.fulfill(json={"notifications": [notice.document("planning")]}),
    )
    page.goto(url + ("/workspace?page=%2Fsetup" if workspace else "/setup"))
    content = page.frame_locator("#workspace-content") if workspace else page
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    link = popup.get_by_role(
        "link", name="Home Assistant has not confirmed the updated measurements"
    )
    destination = "/setup?embedded=1" if workspace else "/setup"
    expect(link).to_have_attribute("href", url + destination + "#connection-check")
    expect(popup).to_contain_text("Your installation settings are saved")
    expect(popup).to_contain_text(
        "Planning retries automatically. If this message persists, the connection check can help."
    )
    if not workspace:
        popup.screenshot(
            path=f"results/ci/installation-report-delay-{page.viewport_size['width']}.png"
        )
    link.click()
    check = content.get_by_role("heading", name="Home Assistant connection check")
    expect(check).to_be_visible()
    installation_area(content, 2)
    expect(check).to_be_hidden()
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    link.click()
    expect(check).to_be_visible()
    installation_area(content, 0)
    original_import = content.locator("#import").input_value()
    content.get_by_role("button", name="Edit installation", exact=True).click()
    draft = content.get_by_label("Maximum grid import (kW)", exact=True)
    draft.fill("6" if original_import != "6" else "7")
    draft_value = draft.input_value()
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    link.click()
    confirmation = content.get_by_role("alertdialog", name="Leave without saving?")
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(draft).to_have_value(draft_value)
    expect(check).to_be_hidden()
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    link.click()
    confirmation.get_by_role("button", name="Discard and leave", exact=True).click()
    expect(check).to_be_visible()
    installation_area(content, 0)
    expect(content.locator("#import")).to_have_value(original_import)
    expect(content.get_by_role("button", name="Edit installation", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["measurement_ingress"], indirect=True)
def test_real_lifecycle_and_sensor_notices_are_short_and_actionable(app_page):
    """Display authenticated synthetic lifecycle and observation evidence on desktop and mobile."""
    from open_energy_planner.home_assistant.observation_wire import configuration_document

    page, url = app_page
    page.clock.install()
    config, report = measurement_evidence(datetime.now(UTC))
    reply = page.request.put(url + "/v1/sources", data=configuration_document(config))
    assert reply.ok
    revision = reply.json()["measurement_config"]["revision"]
    reply = page.request.post(
        url + "/v1/observations",
        data={
            "config_revision": revision,
            "captured_at": report.captured_at.isoformat(),
            "readings": [],
            "issues": [asdict(issue) for issue in report.issues],
        },
    )
    assert reply.ok
    assert page.request.post(url + "/v1/ha/lifecycle", data={"state": "restarting"}).ok
    page.goto(url + "/overview")
    bell = page.get_by_role("button", name=re.compile(r"^Notifications: "))
    bell.click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text("Home Assistant is restarting")
    expect(popup).not_to_contain_text("sensor.grid")
    width = page.viewport_size["width"]
    popup.screenshot(path=f"results/ci/planning-ha-restart-{width}.png")

    assert page.request.post(url + "/v1/ha/lifecycle", data={"state": "started"}).ok
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(popup).to_contain_text("sensor.grid: The configured sensor does not exist")
    expect(popup).not_to_contain_text("sensor.soc")
    expect(popup).not_to_contain_text("Home Assistant is restarting")
    popup.screenshot(path=f"results/ci/planning-required-sensor-{width}.png")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize(
    "expired,limit,seconds,expected,destination",
    [
        ("sensor", 60, 61, "Battery state of charge (sensor.example_soc)", "setup"),
        ("interval", 1800, 901, "Planning interval elapsed", "planning-performance"),
    ],
)
def test_expired_input_notice_shows_the_source_and_deadline(
    app_page, expired, limit, seconds, expected, destination
):
    """Show the actual planning diagnosis and its local recovery link in the notification center."""
    page, url = app_page
    measured = datetime(2026, 11, 19, 9, tzinfo=UTC)
    blocked_since = measured + timedelta(seconds=seconds)
    snapshot = replace(
        capture(measured),
        source="home_assistant",
        maximum_input_age_s=limit,
        source_configuration=(
            SourceSpec("battery.example.soc", "sensor.example_soc", "soc", True, 1, 60, None),
        ),
    )
    state = PlanningStatus(
        "failed",
        "input_expired_during_solve",
        blocked_since,
        block_text=expired_input_notice(snapshot, blocked_since),
        interval_misses=2 if expired == "interval" else 0,
    )
    (notice,) = planning_notifications(state, lambda _reason: None)
    page.route(
        "**/v1/notifications",
        lambda route: route.fulfill(json={"notifications": [notice.document("planning")]}),
    )
    page.goto(url + "/quality")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text(expected)
    expect(popup).to_contain_text("Expired at:")
    expect(popup).to_contain_text("Planning retries automatically")
    if expired == "interval":
        expect(popup).to_contain_text("using a later interval")
        expect(popup).not_to_contain_text("while this condition remains")
    expect(popup.get_by_role("link", name=notice.text.title, exact=True)).to_have_attribute(
        "href", re.compile(re.escape(url) + rf"/{destination}(?:[?#]|$)")
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    width = page.viewport_size["width"]
    popup.screenshot(path=f"results/ci/planning-expiry-{expired}-{width}.png")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize(
    "reason,title,explanation",
    [
        (
            "configuration_changed",
            "Waiting for inputs for the updated settings",
            "installation configuration or planning strategy changed",
        ),
        (
            "report_configuration_mismatch",
            "Waiting for a matching measurement report",
            "measurement report refers to a different installation configuration",
        ),
        (
            "planning_work_changed",
            "Waiting for an updated energy plan",
            "Inputs for scheduling your devices changed",
        ),
        (
            "battery_dispatch_unavailable",
            "Waiting to recheck battery limits",
            "latest battery measurements",
        ),
        (
            "thermal_dispatch_window_elapsed",
            "Heating start passed during calculation",
            "scheduled heating start passed",
        ),
        (
            "worker_timeout",
            "Planning calculation timed out",
            "did not return a result within its time budget",
        ),
        (
            "reserve_recovery_time_limit",
            "Battery reserve calculation timed out",
            "checking how to restore the battery reserve",
        ),
        (
            "future_unknown_condition",
            "Planning is blocked",
            "no specific explanation yet",
        ),
    ],
)
def test_publication_notice_explains_retry_and_only_clears_after_publication(
    app_page, reason, title, explanation
):
    """Real desktop/mobile popups distinguish temporary rejections from unknowns and retain recovery until publication."""
    page, url = app_page
    page.clock.install()
    since = datetime(2026, 11, 19, 9, tzinfo=UTC)
    result = notification_document("not_ready", reason, since)
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.locator("#notification-center-panel")
    expect(popup.get_by_role("link", name=title, exact=True)).to_be_visible()
    expect(popup).to_contain_text(explanation)
    expect(popup).not_to_contain_text("saved settings are unusable")
    if reason == "future_unknown_condition":
        expect(popup).not_to_contain_text("automatically")
        expect(popup.get_by_role("link", name="Planning is blocked", exact=True)).to_have_attribute(
            "href",
            re.compile(re.escape(url) + r"/activity(?:\?embedded=1)?#planning-notifications$"),
        )
    else:
        expect(popup).to_contain_text("automatically")
        if reason in ("battery_dispatch_unavailable", "thermal_dispatch_window_elapsed"):
            expect(popup).to_contain_text("usually temporary")
    if reason in ("worker_timeout", "reserve_recovery_time_limit"):
        expect(popup).to_contain_text("Planning retries automatically.")
        expect(popup.get_by_role("link", name=title, exact=True)).to_have_attribute(
            "href",
            re.compile(
                re.escape(url) + r"/planning-performance(?:\?embedded=1)?#planning-notifications$"
            ),
        )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    popup.screenshot(path=f"results/ci/planning-notice-{reason}-{page.viewport_size['width']}.png")
    result.update(notification_document("calculating", None, since, block_reason=reason))
    page.clock.fast_forward(16000)
    expect(popup).to_contain_text("Calculating a new energy plan")
    expect(popup).to_contain_text("not yet completed successfully")
    result.update(notification_document("ready", "validated", None))
    page.clock.fast_forward(16000)
    expect(popup).not_to_contain_text("Calculating a new energy plan")
    expect(popup).not_to_contain_text(title)


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_task_change_popup_names_the_affected_device(app_page):
    """Show the configured device whose EV scheduling inputs changed and the automatic retry."""
    from open_energy_planner.runtime.diagnostics.planning_notifications import (
        PlanningTask,
        PlanningTaskChange,
        changed_planning_tasks_notice,
    )

    page, url = app_page
    state = PlanningStatus(
        "not_ready",
        "planning_work_changed",
        datetime(2026, 11, 19, 9, tzinfo=UTC),
        block_text=changed_planning_tasks_notice(
            (PlanningTaskChange(PlanningTask.EV, ("sensor.ev_charger_energy",)),)
        ),
    )
    [notice] = planning_notifications(state, lambda _reason: None)
    result = {
        "notifications": [notice.document("planning", stale=False, fallback=True)],
        "unavailable_sources": [],
    }
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup.get_by_role("link", name="Waiting for an updated energy plan")).to_be_visible()
    expect(popup).to_contain_text(
        "Inputs for EV charging (sensor.ev_charger_energy) changed before the new energy plan "
        "was ready."
    )
    expect(popup).to_contain_text(
        "The result was discarded and will be recalculated automatically."
    )
    expect(popup).not_to_contain_text("while this condition remains")
    width = page.viewport_size["width"]
    popup.screenshot(path=f"results/ci/planning-task-change-{width}.png")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize(
    "reason,title,advice,destination",
    [
        (
            "ev_forecast_boundary_unavailable",
            "Waiting for the charge-point forecast",
            "Wait for the automatic retry",
            "/appliance-settings",
        ),
        (
            "ev_energy_meter_missing",
            "Charge-point meter missing from Home Assistant Energy",
            "Add it to Home Assistant Energy",
            "/appliance-settings/ev",
        ),
    ],
)
def test_ev_notice_shows_the_right_recovery_action(app_page, reason, title, advice, destination):
    """The shared popup presents the EV-specific next step and links to the relevant settings."""
    from open_energy_planner.appliances.ev.notifications import explain_problem
    from open_energy_planner.notifications.model import Notification

    page, url = app_page
    notice = Notification(
        f"planning:{reason}", reason, explain_problem(reason), blocks=("planning",)
    )
    result = {"notifications": [notice.document("planning")], "unavailable_sources": []}
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.locator("#notification-center-panel")
    action = popup.get_by_role("link", name=title, exact=True)
    expect(action).to_be_visible()
    expect(action).to_have_attribute(
        "href",
        re.compile(re.escape(url + destination) + r"(?:\?embedded=1)?#planning-notifications$"),
    )
    expect(popup).to_contain_text(advice)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    popup.screenshot(path=f"results/ci/planning-notice-{reason}-{page.viewport_size['width']}.png")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize(
    ("issue", "expected"),
    [
        ("solar_weather_unavailable", "Usable weather data"),
        ("solar_forecast_updating", "The forecast is being recalculated"),
        ("solar_forecast_unusable", "The solar forecast update failed"),
    ],
)
def test_solar_notice_distinguishes_missing_inputs_update_and_failure(app_page, issue, expected):
    """Desktop/mobile notices distinguish data outages from recalculation without claiming readiness."""
    from open_energy_planner.notifications.model import Notification
    from open_energy_planner.solar.notifications import explain_solar_problem

    page, url = app_page
    discover(page, url)
    notice = Notification(
        "planning:solar_forecast_unavailable",
        "solar_forecast_unavailable",
        explain_solar_problem("solar_forecast_unavailable", issue),
        blocks=("planning",),
        detail=issue,
    )
    result = {"notifications": [notice.document("solar")], "unavailable_sources": []}
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_contain_text(expected)
    if issue == "solar_forecast_updating":
        expect(banner).not_to_contain_text("weather data")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_be_visible()
    expect(popup).to_contain_text(expected)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(
        path=f"results/ci/solar-notice-{issue}-{page.viewport_size['width']}.png", full_page=True
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("named", [False, True])
def test_sensor_identity_and_remedy_are_visible_in_both_notification_views(app_page, named):
    """Desktop and mobile show one concrete blocking sensor in both notification views."""
    from open_energy_planner.home_assistant.notifications import explain_measurement_problem
    from open_energy_planner.runtime.diagnostics.planning_notifications import (
        PlanningStatus,
        planning_notice,
    )

    page, url = app_page
    now = datetime(2026, 11, 1, 9, tzinfo=UTC)
    config, report = measurement_evidence(now)
    identity = "Grid meter (sensor.grid)" if named else "sensor.grid"
    names = {"sensor.grid": "Grid meter"} if named else None
    text = explain_measurement_problem(
        "required_measurement_unavailable", config, report, now, names
    )
    notice = planning_notice(
        PlanningStatus("not_ready", "required_measurement_unavailable", now), text
    )
    result = {"notifications": [notice.document("planning")], "unavailable_sources": []}
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/setup")
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_contain_text(f"{identity}: The configured sensor does not exist")
    expect(banner).not_to_contain_text("sensor.soc")
    expect(banner.get_by_text("Technical details", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_be_visible()
    expect(popup).to_contain_text(f"{identity}: The configured sensor does not exist")
    expect(popup).not_to_contain_text("sensor.soc")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(
        path=f"results/ci/actionable-sensors-{page.viewport_size['width']}.png", full_page=True
    )


def _finish_delayed_notice_read(page, banner, pending_notice, refresh_case):
    """Complete an overlapping request after verifying focus and the previous notice."""
    expect(page.get_by_label("Export before reference (kWh)", exact=True)).to_have_count(0)
    page.wait_for_function("window.notificationReadHeld === true")
    assert len(pending_notice) == 1
    page.locator("#integration-version-status").evaluate(
        "element => element.removeAttribute('title')"
    )
    with page.expect_response("**/setup/session"):
        page.clock.fast_forward(1100)
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    expect(banner.get_by_role("heading", name="Confirm earlier export", exact=True)).to_be_visible()
    expect(banner).not_to_be_focused()
    if refresh_case == "failed_read":
        pending_notice[0][0].fulfill(status=503)
        expect(banner).to_contain_text("last known notifications")
        page.clock.fast_forward(16000)
    else:
        pending_notice[0][0].fulfill(json=pending_notice[0][1])


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("after_confirmation", ["calculating", "not_ready"])
@pytest.mark.parametrize("refresh_case", ["ordinary", "overlap", "failed_read"])
def test_opening_confirmation_immediately_shows_actual_planning_status(
    app_page, after_confirmation, refresh_case
):
    """An acknowledged prefix refreshes the real notice reader without waiting for polling or inventing readiness."""
    page, url = app_page
    discover(page, url)
    page.clock.install()
    phase = ["prefix"]
    pending_notice = []
    since = datetime(2026, 10, 30, tzinfo=UTC)
    budget = {
        "rule_id": "solar",
        "active": True,
        "period_start": "2026-01-01T00:00:00+00:00",
        "cap_kwh": 7500,
        "used_kwh": None,
        "remaining_kwh": None,
        "issue": "bonus_statistics_prefix_required",
        "confirmation": {"reference_version": "fixed-reference", "config_revision": "config"},
        "statistics": {"reference_at": "2026-09-27T01:00:00+00:00", "series": []},
    }

    def notifications(route):
        """Return authoritative blocked, calculating and completed projections independently of budget reads."""
        status, reason = {
            "prefix": ("not_ready", "bonus_statistics_prefix_required"),
            "calculating": ("calculating", None),
            "not_ready": ("not_ready", "tariff_coverage_gap"),
            "ready": ("ready", "validated"),
        }[phase[0]]
        document = notification_document(
            status,
            reason,
            None if phase[0] == "ready" else since,
            block_reason="bonus_statistics_prefix_required",
        )
        if refresh_case != "ordinary" and phase[0] != "prefix" and not pending_notice:
            pending_notice.append((route, document))
            page.evaluate("() => { window.notificationReadHeld = true; }")
            return
        route.fulfill(json=document)

    def budgets(route):
        """Acknowledge exactly one explicit prefix and expose the separately controlled planning result."""
        if route.request.method == "POST":
            assert route.request.post_data_json["used_kwh"] == 25
            phase[0] = after_confirmation
            budget.update(issue=None, confirmation=None, used_kwh=25, remaining_kwh=7475)
        route.fulfill(json={"contract_version": "contract", "budgets": [budget]})

    page.route("**/v1/notifications", notifications)
    page.route("**/v1/contracts/budgets", budgets)
    page.goto(url + "/contract")
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_contain_text("Confirm earlier export")
    if refresh_case != "ordinary":
        page.wait_for_function(
            "document.getElementById('integration-version-status').hasAttribute('title')"
        )
        page.clock.fast_forward(14000)
    page.get_by_label("Export before reference (kWh)", exact=True).fill("25")
    page.get_by_role("button", name="Confirm opening volume", exact=True).click()
    if refresh_case != "ordinary":
        _finish_delayed_notice_read(page, banner, pending_notice, refresh_case)
    expected_title = (
        "Calculating a new energy plan"
        if after_confirmation == "calculating"
        else "Prices or contract need attention"
    )
    expect(banner.get_by_role("heading", name=expected_title, exact=True)).to_be_visible()
    if refresh_case == "failed_read":
        expect(banner).not_to_be_focused()
    else:
        expect(banner).to_be_focused()
    expect(banner).not_to_contain_text("Confirm earlier export")
    expect(banner.get_by_text("Technical details", exact=True)).to_have_count(0)
    if after_confirmation == "calculating":
        expect(
            banner.get_by_text(
                "The inputs are usable again. A new energy plan is being calculated and checked. "
                "This can take a few minutes. Planning has not yet completed successfully.",
                exact=True,
            )
        ).to_be_visible()
        page.screenshot(
            path=f"results/ci/notification-calculating-{page.viewport_size['width']}.png"
        )
        phase[0] = "ready"
        page.clock.fast_forward(16000)
        expect(banner).to_be_hidden()
    else:
        expect(banner).not_to_contain_text("Calculating a new energy plan")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_negative_export_advisory_is_readable_and_clears_without_confirmation(app_page):
    """Render the real advisory on desktop/mobile and remove it after a successful fresh read."""
    page, url = app_page
    page.clock.install()
    result = notification_document(
        "ready", "validated", None, negative_export_meters=("sensor.export",)
    )
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/contract")
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_contain_text("Export statistics are below the period reference")
    expect(banner).to_contain_text("intentional statistics correction or incorrect meter data")
    expect(banner).to_contain_text("Further export can make the difference positive again")
    expect(banner.get_by_text("Technical details", exact=True)).to_have_count(0)
    expect(banner).to_contain_text("sensor.export")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    result["notifications"] = []
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(banner).to_be_hidden()


def blocked():
    """Declare an independent annual-history problem and its existing recovery page."""
    return {
        "notifications": [
            {
                "code": "bonus_counter_baseline_required",
                "level": "warning",
                "title": "Export bonus needs attention",
                "message": "Export history is incomplete. Check Recorder and export meters. No new plan can be published.",
                "action_label": "Review contract",
                "action_path": "/contract",
                "since": "2026-10-30T12:45:00+00:00",
                "detail": "incomplete_or_invalid_history",
            }
        ]
    }


def _check_export_details(page, url, path, banner, result):
    """Show the full blocker and its timestamp only on its recovery page."""
    if path == "/contract":
        expect(banner.get_by_role("heading", name="Export bonus needs attention")).to_be_visible()
        expect(banner).to_contain_text(result["notifications"][0]["message"])
        expect(banner).to_contain_text("Blocked since:")
        expect(banner.get_by_text("Technical details", exact=True)).to_have_count(0)
        expect(banner).not_to_contain_text("bonus_counter_baseline_required")
        expect(banner).not_to_contain_text("incomplete_or_invalid_history")
        assert banner.get_by_role("article").count() == 1
        access = "ingress" if "/api/hassio_ingress/" in url else "direct"
        page.screenshot(
            path=f"results/ci/notification-detail-{page.viewport_size['width']}-{access}.png"
        )
    else:
        expect(banner).to_be_hidden()


@pytest.mark.parametrize("app_site", [None, "ingress"], indirect=True)
@pytest.mark.parametrize(
    "path",
    [
        "/setup",
        "/overview",
        "/contract",
        "/quality",
        "/ev",
        "/thermal",
        "/appliances",
        "/appliance-settings",
        "/appliance-settings/ev",
        "/appliance-settings/thermal",
        "/data-storage",
    ],
)
def test_center_is_available_on_every_page_and_details_only_on_the_recovery_page(app_page, path):
    """Desktop/mobile and direct/ingress clear active notices with no write beyond standalone sign-in."""
    page, url = app_page
    standalone = "/api/hassio_ingress/" not in url
    if path == "/contract":
        discover(page, url)
    page.clock.install()
    result = blocked()
    requests = []
    writes = []

    def respond(route):
        """Check the real request authority while returning controlled changing server status."""
        if standalone:
            headers = route.request.all_headers()
            assert "authorization" not in headers
            if "oep_session=" not in headers.get("cookie", ""):
                route.fulfill(status=401)
                return
        requests.append(route.request.url)
        route.fulfill(json=result)

    page.route("**/v1/notifications", respond)
    page.on(
        "request",
        lambda request: (
            writes.append((request.method, request.url))
            if request.method in {"POST", "PUT", "DELETE"}
            and not request.url.endswith("/v1/contracts/preview")
            else None
        ),
    )
    page.goto(url + path)
    banner = page.get_by_role("region", name="Notifications")
    bell = page.get_by_role("button", name="Notifications: 1 active", exact=True)
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    if standalone:
        expect(banner).to_be_hidden()
        expect(bell).to_be_hidden()
        page.get_by_label("Installation API token", exact=True).fill(TOKEN)
        page.get_by_role("button", name="Connect", exact=True).click()
    expect(bell).to_be_visible()
    _check_export_details(page, url, path, banner, result)
    bell.click()
    expect(popup).to_be_visible()
    assert (
        popup.get_by_role("link", name="Export bonus needs attention").get_attribute("href")
        == url + "/contract#planning-notifications"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if path == "/overview":
        page.evaluate("document.fonts.ready")
        access = "ingress" if "/api/hassio_ingress/" in url else "direct"
        page.screenshot(
            path=f"results/ci/notification-center-{page.viewport_size['width']}-{access}.png"
        )
    initial = len(requests)
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(popup.get_by_role("link")).to_have_count(1)
    expect(popup).to_be_visible()
    result["notifications"] = []
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(banner).to_be_hidden()
    expect(bell).to_be_hidden()
    expect(popup).to_be_hidden()
    assert len(requests) > initial
    assert writes == ([("POST", url + "/setup/sign-in")] if standalone else [])


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_status_outage_preserves_last_known_blocker_and_recovery_link_prefix(app_page):
    """Lost reads retain notices without a lifetime promise. Fresh reads restore badges or confirm recovery."""
    page, url = app_page
    page.clock.install()
    result = blocked()
    notice = result["notifications"][0]
    notice.update(key="contract:bonus", owner="contract", auto_clear_minutes=5)
    mode = ["ok"]

    def respond(route):
        """Exercise transport failure, renewed success and revoked authorization without source writes."""
        if mode[0] == "offline":
            route.abort()
        elif mode[0] == "unauthorized":
            route.fulfill(status=401)
        else:
            route.fulfill(json=result)

    page.route("**/v1/notifications", respond)
    page.goto(url + "/contract")
    banner = page.get_by_role("region", name="Notifications")
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(banner).to_contain_text("Export bonus needs attention")
    expect(banner.locator(".notification-expiry")).to_have_count(1)
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    mode[0] = "offline"
    page.clock.fast_forward(16000)
    expect(banner).to_contain_text("last known notifications")
    expect(banner).to_contain_text("Export bonus needs attention")
    expect(banner.locator(".notification-expiry")).to_have_count(0)
    page.locator(".notification-toggle").click()
    expect(popup.locator(".notification-expiry")).to_have_count(0)
    popup.get_by_role("button", name="Close notifications", exact=True).click()
    mode[0] = "ok"
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(banner.locator(".notification-expiry")).to_have_count(1)

    result["unavailable_sources"] = ["contract"]
    result["notifications"] = [
        {**notice, "owner": "planning", "title": "Fallback planning cause", "fallback": True}
    ]
    page.clock.fast_forward(16000)
    expect(banner).to_contain_text("last known notifications")
    expect(banner).to_contain_text("Export bonus needs attention")
    expect(banner).not_to_contain_text("Fallback planning cause")
    expect(banner.locator(".notification-expiry")).to_have_count(0)

    result["unavailable_sources"] = []
    result["notifications"] = []
    page.clock.fast_forward(16000)
    expect(banner).to_be_hidden()
    result.update(blocked())
    page.clock.fast_forward(16000)
    expect(banner).to_contain_text("Export bonus needs attention")
    mode[0] = "unauthorized"
    page.clock.fast_forward(16000)
    expect(banner).to_be_hidden()
    page.get_by_role("button", name="Notifications: Status unavailable", exact=True).click()
    expect(popup).not_to_contain_text("Export bonus needs attention")
    expect(popup).to_contain_text("Sign in again")
    page.clock.fast_forward(16000)
    expect(popup).to_contain_text("Sign in again")
    expect(popup).not_to_contain_text("Export bonus needs attention")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_notification_text_is_inert_and_embedded_recovery_keeps_the_workspace(app_page):
    """Provider text cannot become HTML and embedded recovery links keep the same application shell."""
    page, url = app_page
    result = deepcopy(blocked())
    result["notifications"][0]["title"] = '<img src=x onerror="alert(1)">'
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/workspace?page=/overview")
    frame = page.frame_locator("#workspace-content")
    banner = frame.get_by_role("region", name="Notifications")
    expect(banner).to_be_hidden()
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text('<img src=x onerror="alert(1)">')
    assert popup.locator("img").count() == 0
    link = popup.get_by_role("link", name='<img src=x onerror="alert(1)">')
    assert link.get_attribute("href") == url + "/contract?embedded=1#planning-notifications"
    link.click()
    expect(frame.get_by_role("heading", name="Contract settings", exact=True)).to_be_visible()
    expect(banner).to_contain_text('<img src=x onerror="alert(1)">')
    expect(banner).to_be_focused()
    assert frame.get_by_role("button", name="Notifications: 1 active", exact=True).count() == 0
    assert page.locator("#workspace-content").count() == 1


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_malformed_status_cannot_clear_last_known_notice_or_follow_external_actions(app_page):
    """Unsafe links stay inert and invalid fresh payloads are shown as stale, never as recovery."""
    page, url = app_page
    page.clock.install()
    result = blocked()
    result["notifications"][0]["action_path"] = "https://example.invalid/contract"
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/overview")
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_be_hidden()
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text("Export bonus needs attention")
    assert popup.get_by_role("link").count() == 0
    expect(popup.locator(".notification-expiry")).to_have_count(0)
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    notice = result["notifications"][0]
    for field, malformed in (
        ("auto_clear_minutes", "5"),
        ("auto_clear_minutes", 9007199254740992),
        ("level", "unexpected"),
        ("state", "unexpected"),
        ("blocks", [" "]),
        ("stale", "true"),
        ("fallback", "true"),
        ("since", "invalid"),
        ("expired_at", "invalid"),
        ("expired_at", 42),
    ):
        old_value = notice.get(field)
        notice[field] = malformed
        with page.expect_response("**/v1/notifications"):
            page.clock.fast_forward(16000)
        expect(popup).to_contain_text("last known notifications")
        expect(popup.locator(".notification-expiry")).to_have_count(0)
        if old_value is None:
            del notice[field]
        else:
            notice[field] = old_value
    notice["key"] = "contract:bonus"
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(popup).not_to_contain_text("last known notifications")
    result["notifications"].append({**notice, "title": "Conflicting bonus notice"})
    with page.expect_response("**/v1/notifications"):
        page.clock.fast_forward(16000)
    expect(popup).to_contain_text("last known notifications")
    expect(popup).not_to_contain_text("Conflicting bonus notice")
    result["notifications"] = None
    page.clock.fast_forward(16000)
    expect(popup).to_contain_text("last known notifications")
    expect(popup).to_contain_text("Export bonus needs attention")
    assert errors == []


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_notice_time_follows_newly_discovered_home_assistant_timezone(app_page):
    """Before discovery label UTC explicitly, then reformat the same incident using HA's timezone."""
    page, url = app_page
    page.clock.install()
    metadata = {"ingress": True, "timezone": None}
    page.route("**/setup/session", lambda route: route.fulfill(json=metadata))
    result = blocked()
    result["notifications"][0]["expired_at"] = "2026-10-30T12:43:00+00:00"
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/contract")
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_contain_text("Blocked since: 10/30/2026, 12:45 PM UTC")
    expect(banner).to_contain_text("Expired at: 10/30/2026, 12:43 PM UTC")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_contain_text("Expired at: 10/30/2026, 12:43 PM UTC")
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    metadata["timezone"] = "Europe/Amsterdam"
    page.clock.fast_forward(16000)
    expect(banner).to_contain_text("1:45 PM")
    expect(banner).to_contain_text("1:43 PM")
    expect(popup).to_contain_text("1:43 PM")
    expect(banner).not_to_contain_text("12:45 UTC")


@pytest.mark.parametrize(
    ("notification_timezone", "notification_time"),
    [
        (None, "10/30/2026, 12:45 PM UTC"),
        ("Europe/Amsterdam", "1:45 PM"),
        ("Pacific/Auckland", "1:45 AM"),
    ],
)
def test_notification_timezone_does_not_change_saved_ev_departure(
    app_page, notification_timezone, notification_time
):
    """Notification metadata formats its own incident without changing an existing EV editor's timezone."""
    page, url = app_page
    page.clock.install()
    charging_request = {
        "id": "00000000-0000-4000-8000-000000000301",
        "version": "original",
        "status": "planned",
        "target_soc": 80,
        "departure": "2026-10-25T01:30:42+00:00",
        "repeat_weekdays": [],
    }
    vehicle = {
        "id": "00000000-0000-4000-8000-000000000201",
        "name": "Family car",
        "actual": {"soc": 50},
        "target_soc": 80,
        "departure_time": "07:00",
        "default_departure": "2026-10-25T06:00:00+00:00",
        "charging_request": charging_request,
    }
    document = {"timezone": "Europe/Amsterdam", "vehicles": [vehicle], "points": [], "issue": None}
    notices = blocked()
    notices["notifications"][0]["action_path"] = "/ev"
    requests = []
    page.route(
        "**/setup/session",
        lambda route: route.fulfill(json={"ingress": False, "timezone": "Europe/Amsterdam"}),
    )
    page.route("**/v1/ev", lambda route: route.fulfill(json=document))
    page.route("**/v1/notifications", lambda route: route.fulfill(json=notices))

    def request_route(route):
        """Serve retained history and accept an atomic edit only for the saved request version."""
        if route.request.method == "POST":
            body = route.request.post_data_json
            requests.append(body)
            assert body["expected_version"] == charging_request["version"]
            charging_request.update(
                target_soc=body["target_soc"], departure=body["departure"], version="updated"
            )
            route.fulfill(json=document)
        else:
            route.fulfill(
                json={
                    "requests": [{**charging_request, "vehicle_name": vehicle["name"]}],
                    "next_cursor": None,
                }
            )

    page.route("**/v1/ev/requests", request_route)
    page.goto(url + "/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.get_by_role("button", name="Edit charging request", exact=True).click()
    departure = page.get_by_label("Ready by", exact=True)
    expect(departure).to_have_value("2026-10-25T02:30")
    page.evaluate(
        """async timezone => {
            const pageModule = document.querySelector('script[type="module"][src]').src;
            const notifications = await import(new URL('./notifications.js', pageModule).href);
            await notifications.refreshNotifications({ingress: true, timezone}, true);
        }""",
        notification_timezone,
    )
    expect(page.get_by_role("region", name="Notifications")).to_contain_text(notification_time)
    expect(departure).to_have_value("2026-10-25T02:30")
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(page.get_by_role("button", name="Edit charging request", exact=True)).to_be_enabled()
    assert requests == [
        {
            "request_id": charging_request["id"],
            "vehicle_id": vehicle["id"],
            "target_soc": 80,
            "departure": "2026-10-25T01:30:42+00:00",
            "repeat_weekdays": [],
            "expected_version": "original",
        }
    ]


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_empty_center_appears_for_a_new_notice_and_both_views_disappear_after_recovery(app_page):
    """A healthy read shows no bell, a later issue appears, and confirmed recovery clears both views."""
    page, url = app_page
    discover(page, url)
    page.clock.install()
    result = {"notifications": []}
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/contract")
    bell = page.locator(".notification-toggle")
    banner = page.get_by_role("region", name="Notifications")
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    page.wait_for_function(
        "document.getElementById('integration-version-status').hasAttribute('title')"
    )
    expect(bell).to_be_hidden()
    expect(banner).to_be_hidden()
    page.screenshot(path=f"results/ci/notification-empty-{page.viewport_size['width']}.png")
    result.update(blocked())
    page.clock.fast_forward(16000)
    expect(bell).to_have_accessible_name("Notifications: 1 active")
    expect(banner).to_contain_text("Export bonus needs attention")
    bell.click()
    expect(popup).to_be_visible()
    result["notifications"][0].update(
        code="planning_resuming", title="Planning is resuming", level="info"
    )
    page.clock.fast_forward(16000)
    expect(banner).to_contain_text("Planning is resuming")
    expect(popup).to_contain_text("Planning is resuming")
    result["notifications"] = []
    page.clock.fast_forward(16000)
    expect(bell).to_be_hidden()
    expect(popup).to_be_hidden()
    expect(banner).to_be_hidden()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_center_keyboard_dismissal_layout_and_multiple_recovery_destinations(app_page):
    """The bell stays in desktop/mobile navigation, supports Escape and routes each issue independently."""
    page, url = app_page
    result = blocked()
    second = deepcopy(result["notifications"][0])
    second.update(
        code="required_measurement_unavailable",
        title="Required measurements are unavailable",
        action_path="/setup",
        action_label="Check installation",
    )
    result["notifications"].append(second)
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/contract")
    bell = page.get_by_role("button", name="Notifications: 2 active", exact=True)
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(bell).to_be_visible()
    container = ".settings-mobilebar" if page.viewport_size["width"] <= 640 else ".sidebar"
    assert (
        bell.locator("xpath=..")
        .locator("xpath=..")
        .evaluate("(element, selector) => element.matches(selector)", container)
    )
    colors = bell.locator(".notification-count").evaluate(
        "element => { const style = getComputedStyle(element); return [style.color, style.backgroundColor]; }"
    )

    def luminance(color):
        """Apply the WCAG sRGB transfer function to the actual rendered badge colors."""
        channels = [
            float(channel) / 255 for channel in color.split("(")[1].split(")")[0].split(",")[:3]
        ]
        linear = [
            channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
            for channel in channels
        ]
        return sum(
            channel * weight
            for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True)
        )

    light, dark = sorted((luminance(color) for color in colors), reverse=True)
    assert (light + 0.05) / (dark + 0.05) >= 4.5
    bell.focus()
    bell.press("Enter")
    expect(popup).to_be_visible()
    expect(popup.get_by_role("button", name="Close notifications")).to_be_focused()
    assert popup.get_by_role("link").count() == 2
    assert popup.evaluate(
        "element => { const box = element.getBoundingClientRect(); return box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight; }"
    )
    popup.press("Escape")
    expect(popup).to_be_hidden()
    expect(bell).to_be_focused()
    bell.click()
    popup.get_by_role("link", name="Required measurements are unavailable").click()
    banner = page.get_by_role("region", name="Notifications")
    expect(banner).to_contain_text("Required measurements are unavailable")
    expect(banner).not_to_contain_text("Export bonus needs attention")
    expect(banner).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    expect(page.get_by_role("button", name="Notifications: 2 active", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("failure", ["offline", 401, 403])
def test_first_read_failure_shows_unknown_status_instead_of_a_healthy_empty_center(
    app_page, failure
):
    """An initial network failure has a visible unknown-status indicator without inventing a blocker."""
    page, url = app_page
    page.route(
        "**/v1/notifications",
        lambda route: route.abort() if failure == "offline" else route.fulfill(status=failure),
    )
    page.goto(url + "/overview")
    page.get_by_role("button", name="Notifications: Status unavailable", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text(
        "Notification status is unavailable" if failure == "offline" else "Sign in again"
    )
    assert popup.get_by_role("link").count() == 0
    expect(page.get_by_role("region", name="Notifications")).to_be_hidden()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("workspace", [False, True])
def test_center_navigation_keeps_unsaved_drafts_when_custom_confirmation_is_cancelled(
    app_page, workspace
):
    """Selecting a recovery destination cannot silently discard a direct or embedded configuration draft."""
    page, url = app_page
    discover(page, url)
    page.route("**/v1/notifications", lambda route: route.fulfill(json=blocked()))
    page.goto(url + ("/workspace?page=%2Fsetup" if workspace else "/setup"))
    content = page.frame_locator("#workspace-content") if workspace else page
    expect(content.locator("#installation-shell")).to_be_visible()
    content.get_by_role("button", name="Continue", exact=True).click()
    limit = content.get_by_label("Maximum grid import (kW)", exact=True)
    limit.fill("6.3")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    dialogs = []

    def keep_draft(dialog):
        """Record unexpected browser prompts without allowing them to discard the draft."""
        dialogs.append(dialog.type)
        dialog.dismiss()

    page.once("dialog", keep_draft)
    page.get_by_role("dialog", name="Notifications", exact=True).get_by_role(
        "link", name="Export bonus needs attention"
    ).click(no_wait_after=True)
    content.get_by_role("alertdialog", name="Leave without saving?", exact=True).get_by_role(
        "button", name="Cancel", exact=True
    ).click()
    expect(limit).to_have_value("6.3")
    assert dialogs == []


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_shell_drops_private_notices_when_a_recovery_document_cannot_initialize(app_page):
    """A navigation error clears the old document's private center instead of retaining its notices."""
    page, url = app_page
    page.route("**/v1/notifications", lambda route: route.fulfill(json=blocked()))
    page.route("**/contract?embedded=1", lambda route: route.fulfill(status=401, body="Sign in"))
    page.goto(url + "/workspace?page=/overview")
    page.get_by_role("button", name="Notifications: 1 active", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    popup.get_by_role("link", name="Export bonus needs attention").click()
    page.get_by_role("button", name="Notifications: Status unavailable", exact=True).click()
    expect(popup).to_contain_text("Notification status is unavailable")
    expect(popup).not_to_contain_text("Export bonus needs attention")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("previous_active", [False, True])
@pytest.mark.parametrize("read_fails", [False, True])
def test_workspace_navigation_does_not_turn_notification_loading_into_a_warning(
    app_page, previous_active, read_fails
):
    """Keep the center stable while a new page reads status, then show recovery or a genuine failure."""
    page, url = app_page
    beginning = datetime(2026, 11, 8, tzinfo=UTC)
    page.clock.install(time=beginning)
    page.clock.pause_at(beginning + timedelta(minutes=1))
    held_reads = []
    reading_next_page = False

    def notifications(route):
        """Hold the next document's real read independently of its load event."""
        if reading_next_page and urlsplit(route.request.frame.url).path.endswith("/contract"):
            held_reads.append(route)
            page.evaluate("window.notificationReadPending = true")
        else:
            route.fulfill(json=blocked() if previous_active else {"notifications": []})

    page.route("**/v1/notifications", notifications)
    with page.expect_response("**/v1/notifications"):
        page.goto(url + "/workspace?page=/overview")
    center = page.locator(".notification-center")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#planning-notifications")).to_be_attached()
    if previous_active:
        expect(
            page.get_by_role("button", name="Notifications: 1 active", exact=True)
        ).to_be_visible()
    else:
        expect(center).to_be_hidden()
    reading_next_page = True
    open_primary_navigation(page)
    page.get_by_role("navigation", name="Primary navigation").get_by_role(
        "link", name="Contract", exact=True
    ).click()
    page.wait_for_function("window.notificationReadPending === true")
    page.wait_for_function(
        """() => {
            const content = document.querySelector('#workspace-content').contentDocument;
            return new URL(content.URL).pathname.endsWith('/contract') && content.readyState === 'complete';
        }"""
    )
    if previous_active:
        expect(
            page.get_by_role("button", name="Notifications: 1 active", exact=True)
        ).to_be_visible()
    else:
        expect(center).to_be_hidden()
        if not read_fails:
            page.screenshot(
                path=f"results/ci/notification-navigation-{page.viewport_size['width']}.png"
            )
    for route in held_reads:
        if read_fails:
            route.abort()
        else:
            route.fulfill(json={"notifications": []})
    if read_fails:
        page.get_by_role("button", name="Notifications: Status unavailable", exact=True).click()
        expect(page.get_by_role("dialog", name="Notifications", exact=True)).to_contain_text(
            "Notification status is unavailable"
        )
    else:
        expect(center).to_be_hidden()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("previous_active", [False, True])
def test_workspace_notification_read_deadline_replaces_loading_with_private_safe_recovery(
    app_page, previous_active
):
    """Keep loading at 4,999 ms and withdraw private prior notices at 5,000 ms.

    The literal expectations independently verify the client's native read
    deadline, NOTIFICATION_READ_TIMEOUT_MILLISECONDS, without importing that
    production constant as the expected value.
    """
    page, url = app_page
    beginning = datetime(2026, 11, 8, tzinfo=UTC)
    page.clock.install(time=beginning)
    page.clock.pause_at(beginning + timedelta(minutes=1))
    page.add_init_script("""(() => {
        const nativeFetch=window.fetch;
        window.fetch=(requestTarget,fetchOptions)=>{
            if(String(requestTarget).includes('/v1/notifications'))
                window.notificationDeadlineRead={started:Date.now(),signal:fetchOptions?.signal};
            return nativeFetch(requestTarget,fetchOptions);
        };
    })();""")
    held_reads = []
    reading_next_page = False

    def notifications(route):
        """Hold only the new document's actual read, preserving the supplied native deadline."""
        if reading_next_page and urlsplit(route.request.frame.url).path.endswith("/contract"):
            held_reads.append(route)
            page.evaluate("window.notificationReadPending = true")
        else:
            route.fulfill(json=blocked() if previous_active else {"notifications": []})

    page.route("**/v1/notifications", notifications)
    with page.expect_response("**/v1/notifications"):
        page.goto(url + "/workspace?page=/overview")
    center = page.locator(".notification-center")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#planning-notifications")).to_be_attached()
    if previous_active:
        expect(
            page.get_by_role("button", name="Notifications: 1 active", exact=True)
        ).to_be_visible()
    else:
        expect(center).to_be_hidden()
    reading_next_page = True
    open_primary_navigation(page)
    page.get_by_role("navigation", name="Primary navigation").get_by_role(
        "link", name="Contract", exact=True
    ).click()
    page.wait_for_function("window.notificationReadPending === true")
    page.wait_for_function("""() => {
        const content=document.querySelector('#workspace-content').contentDocument;
        return new URL(content.URL).pathname.endsWith('/contract')&&content.readyState==='complete';
    }""")
    read = content.locator("body")
    assert read.evaluate("() => Date.now()-window.notificationDeadlineRead.started") == 0
    page.clock.fast_forward(4999)
    assert read.evaluate("() => Date.now()-window.notificationDeadlineRead.started") == 4999
    assert read.evaluate("() => window.notificationDeadlineRead.signal.aborted") is False
    if previous_active:
        expect(
            page.get_by_role("button", name="Notifications: 1 active", exact=True)
        ).to_be_visible()
    else:
        expect(center).to_be_hidden()
    page.clock.fast_forward(1)
    assert read.evaluate("() => Date.now()-window.notificationDeadlineRead.started") == 5000
    assert read.evaluate("() => window.notificationDeadlineRead.signal.aborted") is True
    assert (
        read.evaluate("() => window.notificationDeadlineRead.signal.reason.name") == "TimeoutError"
    )
    page.get_by_role("button", name="Notifications: Status unavailable", exact=True).click()
    popup = page.get_by_role("dialog", name="Notifications", exact=True)
    expect(popup).to_contain_text("Notification status is unavailable")
    expect(popup).not_to_contain_text("Export bonus needs attention")
    assert popup.get_by_role("link").count() == 0
    expect(content.get_by_role("region", name="Notifications")).to_be_hidden()
    for route in held_reads:
        route.abort()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_expired_household_forecast_names_the_input_and_links_to_forecast_quality(app_page):
    """Show the specific planning blocker and recovery guidance on desktop and mobile."""
    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    captured = datetime(2026, 11, 19, 9, tzinfo=UTC)
    deadline = captured + timedelta(minutes=1)
    snapshot = replace(
        capture(captured),
        source="home_assistant",
        maximum_input_age_s=60,
        future_valid_until=deadline,
        future_expiry_source="Household demand forecast",
    )
    now = deadline + timedelta(seconds=1)
    status = PlanningStatus(
        "failed",
        "input_expired_during_solve",
        now,
        block_text=expired_input_notice(snapshot, now),
    )
    (notice,) = planning_notifications(status, lambda _reason: None)
    page.route(
        "**/v1/notifications",
        lambda route: route.fulfill(json={"notifications": [notice.document("planning")]}),
    )

    page.goto(url + "/planning-performance")
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_contain_text("Voorspelling huishoudelijk verbruik verlopen")
    expect(popup).to_contain_text("laatste update bij Activiteit")
    expect(popup).to_contain_text("Verlopen om:")
    expect(
        popup.get_by_role("link", name="Voorspelling huishoudelijk verbruik verlopen", exact=True)
    ).to_have_attribute("href", re.compile(re.escape(url) + r"/quality(?:[?#]|$)"))
    popup.screenshot(path=f"results/ci/household-forecast-expiry-{page.viewport_size['width']}.png")
