"""The shared calendar preserves page-owned day and range boundaries."""

from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import expect


def mount(page, url, *, day_only=False):
    """Mount the production calendar with synthetic dates and an observable selection callback."""
    page.clock.install(time=datetime(2026, 11, 18, 12, tzinfo=UTC))
    page.goto(url + "/activity")
    page.evaluate(
        """async dayOnly => {
        const {useHomeAssistantTimezone} = await import('./setup/display.js');
        useHomeAssistantTimezone('Europe/Amsterdam');
        const {createPeriodSelector} = await import('./setup/period-selector.js');
        const host = document.createElement('section'); host.id = 'calendar-test';
        document.querySelector('main').prepend(host);
        window.dateChanges = [];
        window.dateControl = createPeriodSelector(host, {dayOnly, onChange: value => window.dateChanges.push(value)});
        window.dateControl.set({start:'2026-11-18', end:'2026-11-18', min:'2026-10-01', max:'2026-11-18'});
    }""",
        day_only,
    )
    return page.locator("#calendar-test")


def test_single_day_calendar_rejects_unavailable_days_and_preserves_cancel(app_page):
    """Single-day pages offer no ranges, skip archived holes and do not apply cancelled drafts."""
    page, url = app_page
    host = mount(page, url, day_only=True)
    expect(host.locator(".period-trigger")).to_have_accessible_name("Choose day: 11/18/2026 ⌄")
    page.evaluate("window.dateControl.set({availableDays:['2026-11-16','2026-11-18']})")
    host.get_by_role("button", name="Previous day").click()
    assert page.evaluate("window.dateChanges") == [{"start": "2026-11-16", "end": "2026-11-16"}]
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose day", exact=True)
    expect(dialog.get_by_role("button", name="This week", exact=True)).to_have_count(0)
    expect(dialog.get_by_role("button", name="11/17/2026", exact=True)).to_be_disabled()
    expect(dialog.get_by_role("button", name="Yesterday", exact=True)).to_be_disabled()
    expect(dialog.get_by_label("To", exact=True)).to_be_hidden()
    dialog.get_by_label("Day", exact=True).fill("2026-10-16")
    expect(dialog.get_by_text("October 2026", exact=True)).to_be_visible()
    dialog.get_by_label("Day", exact=True).fill("2026-11-18")
    page.keyboard.press("Escape")
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-16", "end": "2026-11-16"}
    host.get_by_role("button", name="Next day").click()
    expect(host.get_by_role("button", name="Next day")).to_be_disabled()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-18", "end": "2026-11-18"}


def test_period_calendar_roundtrip_returns_to_clipped_current_month(app_page):
    """Previous month and Next return to this elapsed month, while cancelled custom drafts retain month navigation."""
    page, url = app_page
    host = mount(page, url)
    host.locator(".period-trigger").click()
    page.get_by_role("dialog", name="Choose period").get_by_role(
        "button", name="This month", exact=True
    ).click()
    host.get_by_role("button", name="Previous period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-10-01", "end": "2026-10-31"}
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose period")
    dialog.get_by_label("From", exact=True).fill("2026-10-05")
    dialog.get_by_role("button", name="Close date selector").click()
    host.get_by_role("button", name="Next period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-01", "end": "2026-11-18"}
    expect(host.get_by_role("button", name="Next period")).to_be_disabled()


def test_week_navigation_returns_from_a_clipped_first_week(app_page):
    """A first partial retained week still returns to the current Monday-based week with Next."""
    page, url = app_page
    host = mount(page, url)
    page.evaluate("window.dateControl.set({min:'2026-11-12'})")
    host.locator(".period-trigger").click()
    page.get_by_role("dialog", name="Choose period").get_by_role(
        "button", name="This week", exact=True
    ).click()
    host.get_by_role("button", name="Previous period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-12", "end": "2026-11-15"}
    host.get_by_role("button", name="Next period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-16", "end": "2026-11-18"}
    expect(host.get_by_role("button", name="Next period")).to_be_disabled()


def test_shortcuts_clip_to_available_history_and_reject_nonoverlapping_periods(app_page):
    """First-day history still supports intersecting week/month/year shortcuts without admitting expired periods."""
    page, url = app_page
    host = mount(page, url)
    page.evaluate("window.dateControl.set({min:'2026-11-18'})")
    for title in ("Last 7 days", "This week", "This month", "This year"):
        host.locator(".period-trigger").click()
        page.get_by_role("dialog", name="Choose period").get_by_role(
            "button", name=title, exact=True
        ).click()
        assert page.evaluate("window.dateControl.value") == {
            "start": "2026-11-18",
            "end": "2026-11-18",
        }
    page.evaluate("window.dateControl.set({min:'2026-10-01',max:'2026-10-31'})")
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose period")
    expect(dialog.get_by_role("button", name="This month", exact=True)).to_be_disabled()
    expect(dialog.get_by_role("button", name="This week", exact=True)).to_be_disabled()


def test_range_endpoints_keep_keyboard_focus_after_calendar_redraw(app_page):
    """Both range endpoints retain real button focus so Tab can continue to the next calendar day."""
    page, url = app_page
    host = mount(page, url)
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose period")
    first = dialog.get_by_role("button", name="11/12/2026", exact=True)
    first.focus()
    first.press("Enter")
    expect(dialog.get_by_role("button", name="11/12/2026", exact=True)).to_be_focused()
    page.keyboard.press("Tab")
    second = dialog.get_by_role("button", name="11/13/2026", exact=True)
    expect(second).to_be_focused()
    second.press("Enter")
    expect(dialog.get_by_role("button", name="11/13/2026", exact=True)).to_be_focused()
    page.keyboard.press("Tab")
    expect(dialog.get_by_role("button", name="11/14/2026", exact=True)).to_be_focused()
    dialog.get_by_role("button", name="Apply period", exact=True).click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-12", "end": "2026-11-13"}


def test_single_calendar_day_closes_the_dialog_and_returns_focus(app_page):
    """Choosing a day commits exactly that day and returns keyboard focus to the compact trigger."""
    page, url = app_page
    host = mount(page, url, day_only=True)
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose day", exact=True)
    dialog.get_by_role("button", name="11/12/2026", exact=True).click()
    expect(dialog).not_to_be_visible()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-12", "end": "2026-11-12"}
    expect(host.locator(".period-trigger")).to_be_focused()


def test_updated_available_days_restore_calendar_focus_without_committing(app_page):
    """Refresh an open day calendar without submitting a filter or leaving focus on a retired day."""
    page, url = app_page
    host = mount(page, url, day_only=True)
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose day")
    previous_focus = dialog.get_by_role("button", name="11/18/2026", exact=True)
    previous_focus.focus()
    expect(previous_focus).to_be_focused()
    directory = Path("results/ci/period-selector")
    directory.mkdir(parents=True, exist_ok=True)
    dialog.screenshot(path=str(directory / f"calendar-{page.viewport_size['width']}.png"))

    page.evaluate("window.dateControl.set({availableDays:['2026-11-13','2026-11-15']})")
    expect(previous_focus).to_be_disabled()
    expect(dialog.get_by_role("button", name="11/13/2026", exact=True)).to_be_focused()
    expect(dialog.get_by_label("Day", exact=True)).to_have_value("2026-11-15")
    assert page.evaluate("window.dateChanges") == []
    page.keyboard.press("Escape")
    expect(host.locator(".period-trigger")).to_be_focused()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-11-15", "end": "2026-11-15"}


def test_updated_day_bounds_preserve_an_edited_draft_and_validate_it_on_apply(app_page):
    """Keep the typed day visible and enforce new bounds without committing it."""
    page, url = app_page
    host = mount(page, url, day_only=True)
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose day", exact=True)
    day = dialog.get_by_label("Day", exact=True)
    day.fill("2026-11-12")

    page.evaluate("window.dateControl.set({start:'2026-11-17',min:'2026-11-13'})")

    expect(day).to_have_value("2026-11-12")
    expect(day).to_have_attribute("min", "2026-11-13")
    expect(day).to_be_focused()
    apply = dialog.get_by_role("button", name="Apply day", exact=True)
    apply.click()
    expect(dialog).to_be_visible()
    assert day.evaluate("element => element.validity.rangeUnderflow")
    assert page.evaluate("window.dateChanges") == []
    assert page.evaluate("window.dateControl.value.start") == "2026-11-17"

    day.fill("2026-11-14")
    apply.click()
    expect(dialog).not_to_be_visible()
    assert page.evaluate("window.dateChanges") == [{"start": "2026-11-14", "end": "2026-11-14"}]


def test_updated_range_keeps_the_first_calendar_endpoint_while_editing(app_page):
    """An accepted server range can update while the user is still choosing both endpoints."""
    page, url = app_page
    host = mount(page, url)
    host.locator(".period-trigger").click()
    dialog = page.get_by_role("dialog", name="Choose period")
    first = dialog.get_by_role("button", name="11/12/2026", exact=True)
    first.focus()
    first.press("Enter")

    page.evaluate("window.dateControl.set({start:'2026-11-14',end:'2026-11-15',max:'2026-11-17'})")

    expect(first).to_be_focused()
    expect(dialog.get_by_label("From", exact=True)).to_have_value("2026-11-12")
    expect(dialog.get_by_label("To", exact=True)).to_have_value("2026-11-12")
    expect(dialog.get_by_role("button", name="11/18/2026", exact=True)).to_be_disabled()
    assert page.evaluate("window.dateChanges") == []

    dialog.get_by_role("button", name="11/16/2026", exact=True).click()
    dialog.get_by_role("button", name="Apply period", exact=True).click()
    assert page.evaluate("window.dateChanges") == [{"start": "2026-11-12", "end": "2026-11-16"}]


def test_custom_day_range_keeps_its_length_across_home_assistant_dst(app_page):
    """A custom range spanning the Amsterdam fall-back moves in whole calendar days."""
    page, url = app_page
    host = mount(page, url)
    page.evaluate("window.dateControl.set({start:'2026-10-24',end:'2026-10-26'})")
    host.get_by_role("button", name="Next period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-10-27", "end": "2026-10-29"}
    host.get_by_role("button", name="Previous period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-10-24", "end": "2026-10-26"}


def test_year_navigation_clips_complete_calendar_years_to_page_bounds(app_page):
    """Year shortcuts and navigation keep complete calendar years clipped to retained bounds."""
    page, url = app_page
    host = mount(page, url)
    page.evaluate("window.dateControl.set({min:'2025-12-15',max:'2026-11-18'})")
    host.locator(".period-trigger").click()
    page.get_by_role("dialog", name="Choose period").get_by_role(
        "button", name="This year", exact=True
    ).click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-01-01", "end": "2026-11-18"}
    host.get_by_role("button", name="Previous period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2025-12-15", "end": "2025-12-31"}
    host.get_by_role("button", name="Next period").click()
    assert page.evaluate("window.dateControl.value") == {"start": "2026-01-01", "end": "2026-11-18"}
