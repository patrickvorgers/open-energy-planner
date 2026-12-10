"""Overview initialization contains rendering faults and recovers independently from stalled reads."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.helpers import (
    TOKEN,
    choose_period,
    discover,
    open_primary_navigation,
    wait_for_product_reads,
)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_initialization_render_error_is_safe_and_explicit_retry_recovers(app_page):
    """A private initialization exception never reaches the UI. Connect retries the failed read/render step."""
    page, url = app_page
    page.add_init_script("""(() => {
      const value=Object.getOwnPropertyDescriptor(Node.prototype,'textContent');
      let fail=true;
      Object.defineProperty(Node.prototype,'textContent',{...value,set(next){
        if(this.classList?.contains('period-trigger')&&fail){fail=false;throw new Error('PRIVATE-INIT-SENTINEL');}
        value.set.call(this,next);
      }});
    })();""")
    page.goto(url + "/overview#savings")
    expect(page.locator("#overview-status")).to_have_text(
        "Cannot initialize this view: Check the connection and retry."
    )
    expect(page.locator("body")).not_to_contain_text("PRIVATE-INIT-SENTINEL")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("newer_failure", ["plan", "period"])
def test_late_savings_connection_cannot_clear_newer_view_or_period_failure(app_page, newer_failure):
    """A held successful connection cannot overwrite a later plan or Savings-period failure."""
    page, url = app_page
    held = []

    def savings_read(route):
        """Retain the first real Savings response and fail only a later selected period."""
        if not held:
            held.append(route)
            page.evaluate("window.savingsConnectionHeld = true")
        else:
            route.fulfill(status=503)

    page.route("**/v1/savings?*", savings_read)
    page.goto(url + "/overview#savings")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.wait_for_function("() => window.savingsConnectionHeld === true")
    if newer_failure == "plan":
        page.route("**/comparison?view=plan", lambda route: route.fulfill(status=503))
        open_primary_navigation(page)
        page.get_by_role("link", name="Planning", exact=True).click()
        expect(page.locator("#overview-status")).to_contain_text("503")
    else:
        page.get_by_role("button", name="Refresh overview", exact=True).click()
        expect(page.locator("#savings-status")).to_contain_text("could not be loaded")
    retained_status = page.locator("#overview-status").inner_text()
    held[0].fulfill(response=held[0].fetch())
    wait_for_product_reads(page)
    expect(page.locator("#overview-status")).to_have_text(retained_status)
    if newer_failure == "period":
        expect(page.locator("#savings-status")).to_contain_text("could not be loaded")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("stalled", [1, 2], ids=["initial", "name-refresh"])
def test_session_reads_timeout_and_retry_with_fresh_signals(app_page, stalled):
    """Both initial and metadata reads abort at five seconds, then retry with a new live deadline."""
    page, url = app_page
    page.clock.install()
    page.add_init_script(f"window.stalledSessionRead={stalled};")
    page.add_init_script("""(() => {
      const fetchOriginal=window.fetch,budgets=new WeakMap();
      window.sessionReads=[];
      AbortSignal.timeout=milliseconds=>{const controller=new AbortController();budgets.set(controller.signal,milliseconds);setTimeout(()=>controller.abort(),milliseconds);return controller.signal;};
      window.fetch=(path,options={})=>{
        if(typeof path!=='string'||!path.endsWith('setup/session'))return fetchOriginal(path,options);
        const record={signal:options.signal,budget:budgets.get(options.signal),aborted:false};
        window.sessionReads.push(record);
        if(window.sessionReads.length!==window.stalledSessionRead)return fetchOriginal(path,options).then(response=>{record.completed=true;return response;});
        return new Promise((resolve,reject)=>options.signal?.addEventListener('abort',()=>{
          record.aborted=true;reject(new DOMException('PRIVATE-SESSION-SENTINEL','AbortError'));
        },{once:true}));
      };
    })();""")
    page.goto(url + "/overview#savings")
    if stalled == 2:
        page.wait_for_function("() => window.sessionReads[0]?.completed")
        assert page.evaluate("window.sessionReads.length") == 1
        page.clock.fast_forward(30100)
    page.wait_for_function("() => window.sessionReads.length >= window.stalledSessionRead")
    page.clock.fast_forward(5100)
    page.wait_for_function(
        "() => window.sessionReads[window.stalledSessionRead-1].aborted", timeout=1500
    )
    expect(page.locator("body")).not_to_contain_text("PRIVATE-SESSION-SENTINEL")
    if stalled == 1:
        expect(page.locator("#overview-status")).to_contain_text("took too long")
        expect(page.locator("#savings-period").locator(".period-trigger")).to_be_disabled()
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    if stalled == 1:
        expect(page.locator("#savings-period").locator(".period-trigger")).to_be_enabled()
    if stalled == 2:
        page.clock.fast_forward(31000)
    page.wait_for_function("() => window.sessionReads.length > window.stalledSessionRead")
    page.wait_for_function("() => window.sessionReads.at(-1).completed")
    assert page.evaluate("window.sessionReads.every(record=>record.budget===5000)")
    assert page.evaluate(
        "new Set(window.sessionReads.map(record=>record.signal)).size===window.sessionReads.length"
    )


def overview_read_probe(page, stalled):
    """Observe full-view reads separately from financial period slices and stall one real response."""

    def expose_source_watcher(route):
        """Observe the real watcher's private revision and pending state in this test only."""
        response = route.fetch()
        source = response.text()
        header = (
            "export function watchSourceNames(readSession, refresh, revision) {\n"
            "    let busy = false;"
        )
        assert source.count(header) == 1, "Source watcher probe must attach exactly once"
        route.fulfill(
            response=response,
            body=source.replace(
                header,
                header + "\n    window.overviewSourceWatcher = {get revision() {return revision;}, "
                "get pending() {return busy;}};",
                1,
            ),
        )

    page.route("**/display.js", expose_source_watcher)
    page.add_init_script("window.stalledOverviewKind=" + repr(stalled) + ";")
    page.add_init_script("""(() => {
      const fetchOriginal=window.fetch,budgets=new WeakMap();
      window.overviewReads=[];window.overviewPeriodReads=[];window.armOverviewReads=false;let stalled=false;
      AbortSignal.timeout=milliseconds=>{const controller=new AbortController();budgets.set(controller.signal,milliseconds);setTimeout(()=>controller.abort(),milliseconds);return controller.signal;};
      window.fetch=(path,options={})=>{
        const address=new URL(path,location.href);
        const comparison=address.pathname.endsWith('/comparison');
        const start=address.searchParams.get('start'),end=address.searchParams.get('end');
        const periodSlice=comparison&&address.searchParams.size===2&&Number.isFinite(Date.parse(start))&&Date.parse(end)>Date.parse(start);
        if(periodSlice){window.overviewPeriodReads.push({start,end,budget:budgets.get(options.signal)});return fetchOriginal(path,options);}
        if(['simulations','evidence'].includes(address.searchParams.get('view')))return fetchOriginal(path,options);
        const kind=comparison?'plan':address.pathname.endsWith('/v1/savings')?'savings':null;
        if(!kind)return fetchOriginal(path,options);
        const record={kind,signal:options.signal,budget:budgets.get(options.signal),armed:window.armOverviewReads,aborted:false,completed:false};
        window.overviewReads.push(record);
        if(window.armOverviewReads&&!stalled&&kind===window.stalledOverviewKind){
          stalled=true;
          return new Promise((resolve,reject)=>options.signal?.addEventListener('abort',()=>{
            record.aborted=true;reject(new DOMException('PRIVATE-READ-SENTINEL','AbortError'));
          },{once:true}));
        }
        return fetchOriginal(path,options).then(async response=>{await response.clone().arrayBuffer();record.completed=true;return response;});
      };
    })();""")


def test_overview_probe_retains_unexpected_comparison_queries(app_page):
    """Only a valid start/end period slice is separate from full-plan refresh evidence."""
    page, url = app_page
    overview_read_probe(page, "none")
    page.goto(url + "/setup")
    page.evaluate("""async () => {
      const path='/v1/plans/browser-original-plan/comparison';
      await Promise.all([
        '?start=2026-11-10T12:00:00Z&end=2026-11-10T12:15:00Z',
        '?unexpected=1',
        '?start=2026-11-10T12:00:00Z',
        '?start=invalid&end=2026-11-10T12:15:00Z',
        '?start=2026-11-10T12:00:00Z&end=2026-11-10T12:15:00Z&unexpected=1',
      ].map(query=>fetch(path+query)));
    }""")
    assert page.evaluate("window.overviewReads.map(record=>record.kind)") == ["plan"] * 4
    assert page.evaluate("window.overviewPeriodReads.length") == 1


def assert_source_reads_time_out_independently(page, stalled):
    """Complete the healthy view before the stalled view reports its own safe timeout."""
    open_primary_navigation(page)
    page.get_by_role(
        "link", name="Savings" if stalled == "plan" else "Planning", exact=True
    ).click()
    expect(page.locator("#savings-view" if stalled == "plan" else "#planning-view")).to_be_visible()
    page.wait_for_function("() => window.overviewReads.filter(record=>record.armed).length>=2")
    assert page.evaluate(
        "window.overviewReads.filter(record=>record.armed).every(record=>record.budget===5000&&!record.signal.aborted)"
    )
    page.wait_for_function(
        "() => window.overviewReads.some(record=>record.armed&&record.kind!==window.stalledOverviewKind&&record.completed)"
    )
    if stalled == "savings":
        # Finish Planning's independent simulation read before timing out Savings.
        expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.clock.fast_forward(5100)
    page.wait_for_function("() => window.overviewReads.some(record=>record.aborted)", timeout=1500)
    expect(
        page.locator("#overview-status" if stalled == "plan" else "#savings-status")
    ).to_contain_text("took too long" if stalled == "plan" else "could not be loaded")
    expect(page.locator("body")).not_to_contain_text("PRIVATE-READ-SENTINEL")


def assert_source_read_recovery(page, stalled):
    """Retry the stalled view and keep its selected period and independent read signals."""
    open_primary_navigation(page)
    page.get_by_role(
        "link", name="Planning" if stalled == "plan" else "Savings", exact=True
    ).click()
    expect(page.locator("#planning-view" if stalled == "plan" else "#savings-view")).to_be_visible()
    wait_for_product_reads(page)
    if stalled == "plan":
        expect(page.locator("#overview-status")).to_contain_text("Connected")
    page.clock.fast_forward(31000)
    page.wait_for_function(
        "() => window.overviewReads.filter(record=>record.armed&&record.completed).length>=3"
    )
    wait_for_product_reads(page)
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    expect(page.locator("#savings-status")).to_contain_text(
        "No savings estimate is available for this period."
    )
    expect(page.locator("#savings-status")).not_to_contain_text("could not be loaded")
    expect(page.locator("#savings-period .period-trigger")).to_contain_text(
        "10/1/2026 – 10/30/2026"
    )
    assert page.evaluate(
        "() => {const reads=window.overviewReads.filter(record=>record.armed);return new Set(reads.map(record=>record.signal)).size===reads.length;}"
    )
    if stalled == "savings":
        open_primary_navigation(page)
        page.get_by_role("link", name="Planning", exact=True).click()
        expect(page.locator("#planning-view")).to_be_visible()
        expect(page.locator("#overview-status")).to_contain_text("Connected")
        wait_for_product_reads(page)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("stalled", ["plan", "savings"])
@pytest.mark.parametrize(
    "savings_now,browser_now,quarter_start,quarter_end",
    [
        (
            datetime(2026, 11, 11, tzinfo=UTC),
            datetime(2026, 11, 10, 12, 13, 30, tzinfo=UTC),
            "2026-11-10T12:15:00.000Z",
            "2026-11-10T12:30:00.000Z",
        ),
        (
            datetime(2026, 11, 12, tzinfo=UTC),
            datetime(2026, 11, 11, 12, 13, 30, tzinfo=UTC),
            "2026-11-11T12:15:00.000Z",
            "2026-11-11T12:30:00.000Z",
        ),
    ],
    ids=["before-midnight", "after-midnight"],
)
def test_source_name_refresh_bounds_both_views_and_retries_the_revision(
    app_page, stalled, savings_now, browser_now, quarter_start, quarter_end
):
    """Explicitly visit both views, abort either at five seconds and retry names across a UTC-quarter cost refresh."""
    page, url = app_page
    page.clock.install(time=browser_now)
    metadata = discover(page, url)
    overview_read_probe(page, stalled)
    page.goto(url + "/overview#planning")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    wait_for_product_reads(page)
    open_primary_navigation(page)
    with page.expect_response("**/v1/savings?*"):
        page.get_by_role("link", name="Savings", exact=True).click()
    expect(page.locator("#savings-view")).to_be_visible()
    wait_for_product_reads(page)
    assert page.evaluate(
        "window.overviewReads.filter(record=>!record.armed).every(record=>record.budget===5000)"
    )
    assert page.evaluate("window.overviewReads[0].signal!==window.overviewReads[1].signal")
    choose_period(page, "2026-10-01", "2026-10-30", host="#savings-period")
    wait_for_product_reads(page)
    if stalled == "plan":
        open_primary_navigation(page)
        page.get_by_role("link", name="Planning", exact=True).click()
        expect(page.locator("#planning-view")).to_be_visible()
    source_revision = page.evaluate("window.overviewSourceWatcher.revision")
    page.evaluate("window.armOverviewReads=true")
    next(entry for entry in metadata["entities"] if entry["entity_id"] == "sensor.incoming")[
        "energy_name"
    ] = "Renamed synthetic source"
    assert page.request.post(
        url + "/v1/ha/catalogue", headers={"Authorization": "Bearer " + TOKEN}, data=metadata
    ).ok
    page.clock.fast_forward(31000)
    page.wait_for_function("() => window.overviewReads.some(record=>record.armed)")
    assert page.evaluate("window.overviewReads.filter(record=>record.armed).length") == 1
    assert_source_reads_time_out_independently(page, stalled)
    assert_source_read_recovery(page, stalled)
    page.wait_for_function(
        "previous => !window.overviewSourceWatcher.pending "
        "&& window.overviewSourceWatcher.revision !== previous",
        arg=source_revision,
    )
    count = page.evaluate("window.overviewReads.length")
    page.clock.fast_forward(31000)
    assert page.evaluate("window.overviewReads.length") == count
    assert page.evaluate(
        """expected => window.overviewPeriodReads.some(record=>
          record.start===expected.start&&record.end===expected.end&&record.budget===5000
        )""",
        {"start": quarter_start, "end": quarter_end},
    )


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_manual_plan_selection_has_a_fresh_read_deadline(app_page):
    """A manually selected archived plan times out safely and the same selection can be retried."""
    page, url = app_page
    page.clock.install()
    overview_read_probe(page, "plan")
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    wait_for_product_reads(page)
    page.evaluate("window.armOverviewReads=true")
    page.locator("#plan-version").select_option("browser-original-plan")
    page.wait_for_function("() => window.overviewReads.some(record=>record.armed)")
    assert page.evaluate("window.overviewReads.at(-1).budget===5000")
    page.clock.fast_forward(5100)
    page.wait_for_function("() => window.overviewReads.at(-1).aborted", timeout=1500)
    expect(page.locator("#overview-status")).to_contain_text("took too long")
    page.locator("#plan-version").select_option("browser-original-plan")
    page.wait_for_function(
        "() => window.overviewReads.at(-1).armed&&window.overviewReads.at(-1).completed"
    )
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    assert page.evaluate("window.overviewReads.at(-1).signal!==window.overviewReads.at(-2).signal")


def test_planning_readiness_updates_above_plan_controls(app_page):
    """Show live progress and timeout recovery on both desktop and touch-sized Planning."""
    page, url = app_page
    page.clock.install()
    message = {
        "phase": "waiting",
        "title": "Waiting for Home Assistant measurements",
        "detail": "A battery state of charge reading is required.",
        "active_plan": False,
    }
    published = []

    def read_plans(route):
        route.fulfill(json={"plans": published, "next_before": None})

    page.route("**/v1/plans?limit=*", read_plans)
    page.route("**/v1/planning-readiness", lambda route: route.fulfill(json={"message": message}))
    page.goto(url + "/overview")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    notice = page.locator("#planning-readiness")
    expect(notice).to_contain_text("Waiting for Home Assistant measurements")
    expect(notice).to_contain_text("No active plan.")
    history = notice.get_by_role("link", name="View calculation history")
    expect(history).to_be_hidden()
    assert notice.evaluate("(node) => node.scrollWidth <= node.clientWidth")
    evidence = Path("results/ci/planning-startup")
    evidence.mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"]
    page.screenshot(path=str(evidence / f"waiting-{width}.png"))

    for phase, title in (
        ("calculating", "Calculating the first plan"),
        ("retry", "Planning timed out during battery reserve recovery"),
        ("confirming", "Waiting for Home Assistant to confirm the plan"),
        ("confirmed", "Plan confirmed by Home Assistant"),
    ):
        active = phase in ("confirming", "confirmed")
        if phase == "confirming":
            published.append(
                {
                    "plan_id": "original",
                    "generated_at": datetime.now(UTC).isoformat(),
                    "strategy": "minimize cost",
                }
            )
        message.update(
            phase=phase,
            title=title,
            detail="",
            active_plan=active,
            plan_id="original" if active else None,
        )
        page.get_by_role("button", name="Refresh overview", exact=True).click()
        expect(notice).to_contain_text(title)
        if phase == "retry":
            expect(history).to_be_visible()
            expect(history).to_have_attribute("href", "/planning-performance")
            page.screenshot(path=str(evidence / f"timeout-{width}.png"))
        else:
            expect(history).to_be_hidden()
    expect(notice).to_have_text("Plan confirmed by Home Assistant", use_inner_text=True)

    wait_for_product_reads(page)
    published.insert(0, {**published[0], "plan_id": "replacement"})
    page.clock.fast_forward(15_100)
    expect(page.locator("#plan-version")).to_have_value("replacement")
    wait_for_product_reads(page)
    expect(notice).to_be_hidden()

    message.update(
        phase="confirming",
        title="Waiting for Home Assistant to confirm the plan",
        plan_id="replacement",
    )
    page.clock.fast_forward(15_100)
    expect(notice).to_have_text(
        "Waiting for Home Assistant to confirm the plan", use_inner_text=True
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_planning_retry_history_keeps_the_workspace_sidebar(app_page):
    """Open calculation history inside the existing workspace after a timeout."""
    page, url = app_page
    message = {
        "phase": "retry",
        "title": "Planning calculation timed out",
        "detail": "The calculation did not finish within its time budget.",
        "active_plan": False,
    }
    page.route("**/v1/planning-readiness", lambda route: route.fulfill(json={"message": message}))
    page.goto(url + "/workspace?page=/overview")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#planning-readiness")).to_contain_text(message["title"])
    page.evaluate("window.originalWorkspaceSidebar = document.querySelector('.sidebar')")

    content.get_by_role("link", name="View calculation history").click()

    expect(content.get_by_role("heading", name="Planning performance", exact=True)).to_be_visible()
    expect(content.locator("body.embedded-workspace")).to_have_count(1)
    assert page.evaluate("window.originalWorkspaceSidebar === document.querySelector('.sidebar')")
