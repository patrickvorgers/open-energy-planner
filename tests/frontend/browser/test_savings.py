"""Responsive app-owned setup against real authenticated API/storage, without physical devices."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    discover,
    open_chart_series,
    open_primary_navigation,
    wait_for_product_reads,
)


def named_archive_battery(page, url):
    """Match the synthetic catalogue to the archived battery's frozen metering binding."""
    metadata = discover(page, url, devices=True)
    metadata["suggestions"]["batteries"][0]["energy_entity"] = "sensor.discharge"
    for term in metadata["suggestions"]["terms"]:
        if term["entity_id"] == "sensor.discharge0":
            term["entity_id"] = "sensor.discharge"
    for row in metadata["entities"]:
        if row["entity_id"] == "sensor.discharge0":
            row["entity_id"] = "sensor.discharge"
            row.update(energy_name="Garage battery", device_name="Deye")
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=metadata).ok
    return metadata


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("initially_hidden", [False, True])
def test_archived_plan_uses_current_energy_name_without_rewriting_archive(
    app_page, initially_hidden
):
    """Desktop/mobile update a selected historical plan automatically while raw plan content and chart data stay frozen."""
    page, url = app_page
    metadata = named_archive_battery(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    path = url + "/v1/plans/browser-original-plan"
    original = page.request.get(path, headers=headers).json()
    page.clock.install()
    page.add_init_script(
        f"window.forceHidden = {str(initially_hidden).lower()}; Object.defineProperty(document, 'hidden', {{get: () => window.forceHidden}});"
    )
    page.goto(url + "/overview#planning")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#plan-version option:checked")).to_contain_text("Minimize cost")
    expect(page.locator("#plan-chart-legend")).to_contain_text("Garage battery")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    selected = page.locator("#plan-version").input_value()
    before = page.evaluate(
        "Chart.getChart(document.getElementById('energy-chart')).data.datasets.map(row => row.data)"
    )
    for row in metadata["entities"]:
        if row["entity_id"] == "sensor.discharge":
            row["energy_name"] = "Yixiang MB56 32kWh"
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=metadata).ok
    page.evaluate("window.forceHidden = false")
    page.clock.fast_forward(31000)
    expect(page.locator("#plan-chart-legend")).to_contain_text("Yixiang MB56 32kWh")
    expect(page.locator("#plan-version")).to_have_value(selected)
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    assert (
        page.evaluate(
            "Chart.getChart(document.getElementById('energy-chart')).data.datasets.map(row => row.data)"
        )
        == before
    )
    assert page.request.get(path, headers=headers).json() == original
    metadata["suggestions"]["batteries"] = metadata["suggestions"]["batteries"][1:]
    metadata["suggestions"]["terms"] = [
        row
        for row in metadata["suggestions"]["terms"]
        if row["entity_id"] not in ("sensor.discharge", "sensor.charge0")
    ]
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=metadata).ok
    page.clock.fast_forward(31000)
    expect(page.locator("#plan-chart-legend")).to_contain_text("Original battery")
    assert page.request.get(path, headers=headers).json() == original


def _open_savings_with_cash_response(page):
    """Confirm Savings has fetched its own daily report before switching back to Planning."""
    open_primary_navigation(page)
    with page.expect_response("**/v1/savings?*") as cash_read:
        page.get_by_role("link", name="Savings", exact=True).click()
    cash_read.value.finished()
    wait_for_product_reads(page)


def _pin_archive_chart_selection(page, entry_view):
    """Start from either tab and retain the original plan and the user's hidden series."""
    if entry_view == "planning":
        expect(page.locator("#overview-status")).to_contain_text("Connected")
        open_primary_navigation(page)
        page.get_by_role("link", name="Savings", exact=True).click()
    open_primary_navigation(page)
    page.get_by_role("link", name="Planning", exact=True).click()
    page.locator("#plan-version").select_option("browser-original-plan")
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#plan-chart-legend")).to_contain_text("Garage battery")
    open_chart_series(page, "plan-chart")
    page.locator("#plan-chart-legend").get_by_label("Grid import: AC", exact=True).uncheck()
    page.locator("#plan-chart-legend").get_by_label("Garage battery: SoC", exact=True).uncheck()
    for chart in ("reference-chart", "self-consumption-chart"):
        open_chart_series(page, chart).get_by_label("Grid import: AC", exact=True).uncheck()
    _open_savings_with_cash_response(page)


def _restore_planning_view(page, failed_refresh, reads):
    """Verify a rejected name refresh keeps the prior view and retry from Savings."""
    before_return = len(reads)
    if failed_refresh:
        page.route("**/comparison?view=plan", lambda route: route.fulfill(status=503))
    open_primary_navigation(page)
    page.get_by_role("link", name="Planning", exact=True).click()
    if failed_refresh:
        expect(page.locator("#overview-status")).to_contain_text("503")
        expect(page.locator("#plan-chart-legend")).to_contain_text("Garage battery")
        assert len(reads) == before_return
        page.unroute("**/comparison?view=plan")
        _open_savings_with_cash_response(page)
        before_return = len(reads)
        open_primary_navigation(page)
        page.get_by_role("link", name="Planning", exact=True).click()
    return before_return


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("failed_refresh", [False, True])
@pytest.mark.parametrize("entry_view", ["planning", "savings"])
@pytest.mark.parametrize(
    "savings_now",
    [datetime(2026, 11, 12, 12, 30, tzinfo=UTC), datetime(2026, 11, 12, 23, 30, tzinfo=UTC)],
    ids=["normal-utc", "late-utc"],
)
def test_source_rename_on_savings_refreshes_the_pinned_plan_when_reopened(
    app_page, failed_refresh, entry_view, savings_now
):
    """An explicit seeded day preserves pinned-plan names and chart choices across the HA midnight boundary."""
    page, url = app_page
    metadata = named_archive_battery(page, url)
    headers = {"Authorization": "Bearer " + TOKEN}
    path = url + "/v1/plans/browser-original-plan"
    original = page.request.get(path, headers=headers).json()
    reads = []
    page.on(
        "request",
        lambda request: reads.append(request.url) if "/v1/savings?" in request.url else None,
    )
    page.clock.install(time=savings_now)
    page.goto(url + "/overview#" + entry_view)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    _pin_archive_chart_selection(page, entry_view)
    for row in metadata["entities"]:
        if row["entity_id"] == "sensor.discharge":
            row["energy_name"] = "Renamed archive battery"
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=metadata).ok
    page.clock.fast_forward(31000)
    wait_for_product_reads(page)
    before_return = _restore_planning_view(page, failed_refresh, reads)
    expect(page.locator("#plan-chart-legend")).to_contain_text("Renamed archive battery")
    wait_for_product_reads(page)
    expect(page.locator("#plan-version")).to_have_value("browser-original-plan")
    expect(
        page.locator("#plan-chart-legend").get_by_label("Grid import: AC", exact=True)
    ).not_to_be_checked()
    expect(
        page.locator("#plan-chart-legend").get_by_label("Renamed archive battery: SoC", exact=True)
    ).not_to_be_checked()
    for chart in ("reference-chart", "self-consumption-chart"):
        expect(
            page.locator(f"#{chart}-legend").get_by_label("Grid import: AC", exact=True)
        ).not_to_be_checked()
    assert len(reads) == before_return
    assert page.request.get(path, headers=headers).json() == original


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_savings_overview_uses_the_real_matched_cash_route(app_page):
    """Two import-only quarters cost .60 on both sides and show a real zero saving without simulation detail."""
    from tests.frontend.browser.helpers import choose_period

    page, url = app_page
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    choose_period(page, yesterday, yesterday, host="#savings-period")
    expect(page.locator("#savings-total")).to_have_text("0.00 EUR")
    expect(page.locator("#savings-actual")).to_have_text("0.60 EUR")
    expect(page.locator("#savings-without")).to_have_text("0.60 EUR")
    expect(page.locator("#savings-status")).to_contain_text("Partial period")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
