"""Own isolated app sites and responsive browser contexts, sharing only the Chromium process."""

import asyncio
import json
import shutil
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

import pytest
from aiohttp import ClientSession, web
from playwright.sync_api import sync_playwright
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from open_energy_planner.app import create_app
from open_energy_planner.pairing import PAIRING_KEY
from open_energy_planner.prices.bootstrap import price_factory as build_price_sources
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.runtime import ConfiguredPrices
from tests.frontend.browser.helpers import (
    DEFAULT_BROWSER_TIME_ZONE,
    SAVINGS_BROWSER_TIME_ZONE,
    TOKEN,
)


@pytest.fixture(scope="session")
def documentation_url():
    """Serve the compiled wiki and provisioning assets together at the production project prefix."""
    artifact = Path("_site").resolve()
    assert (artifact / "index.html").is_file(), "Build docs/site/mkdocs.yml before browser tests"
    with TemporaryDirectory(dir="results/ci") as directory:
        shutil.copytree(artifact, Path(directory) / "open-energy-planner")
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=directory)
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/open-energy-planner/"
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


@pytest.fixture
def savings_now():
    """Default to None so savings uses the wall clock unless a test overrides this fixture."""


def _seed_browser_savings_store(directory, scenario, savings_now):
    """Persist the requested original or repriced Savings example before app startup."""
    if scenario in (
        "savings",
        "savings_corrected",
        "activity_plans",
        "activity_ingress",
    ):
        from tests.frontend.browser.savings_fixture import seed

        seed(Path(directory), corrected=scenario == "savings_corrected", now=savings_now)


def _synthetic_browser_price_series(area):
    """Build offline published and forecast intervals for the exact provider windows."""
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return tuple(
        PriceSeries(
            source,
            area,
            "EUR",
            now,
            now,
            now + timedelta(hours=6),
            tuple(
                PricePoint(
                    now + timedelta(minutes=index * resolution),
                    now + timedelta(minutes=(index + 1) * resolution),
                    value,
                    kind,
                    resolution,
                )
                for index in range(hours * 60 // resolution)
            ),
        )
        for source, hours, kind, resolution, value in (
            ("nord_pool", 30, PriceKind.PUBLISHED, 60, 0.1),
            ("energy_price_forecast_eu", 48, PriceKind.FORECAST, 60, 0.1),
            ("epex_predictor", 72, PriceKind.FORECAST, 60, 0.1),
            ("jeroen_nl", 72, PriceKind.FORECAST, 15, 0.1),
        )
    )


@asynccontextmanager
async def _offline_browser_price_sources(database_engine, *, scenario):
    """Keep production source composition and writes while replacing network readings."""
    corrupt = scenario == "prices_corrupt"

    def fail_selection(_connection, _cursor, statement, _parameters, _context, _many):
        """Expose an unreadable selection table without altering the shared configuration archive."""
        if "FROM oep_price_decisions" in statement:
            raise OperationalError("fixture selection outage", None, Exception("fixture"))

    async def read_area():
        """Keep the fixture's market explicit without creating a supplier configuration."""
        return "NL", None

    @asynccontextmanager
    async def opened(area):
        """Replace network fetching only, preserving real composition, storage, selection and API writes."""
        async with build_price_sources(area)(database_engine) as service:
            service.published = service.forecast = service.alternative = None
            service.extra_forecasts = ()
            service.series = _synthetic_browser_price_series(area)
            if scenario == "prices_daily":
                from tests.frontend.browser.price_daily_fixture import seed

                seed(service, database_engine)
            await service.refresh(datetime.now(UTC))
            yield service

    if corrupt:
        event.listen(database_engine, "before_cursor_execute", fail_selection)
    runtime = ConfiguredPrices(read_area, opened)
    try:
        await runtime.configure()
        yield runtime
    finally:
        await runtime.close()
        if corrupt:
            event.remove(database_engine, "before_cursor_execute", fail_selection)


def _browser_application_factory(directory, scenario):
    """Keep measurement and storage recovery scenarios on their existing app owners."""
    application_factory = create_app
    if scenario == "measurement_ingress":
        from types import SimpleNamespace

        application_factory = partial(
            create_app, basis_source=SimpleNamespace(current=lambda *_args, **_kwargs: None)
        )
    if scenario in {"maintenance", "maintenance_interrupted"}:
        from open_energy_planner.runtime.maintenance import create_managed_app

        application_factory = partial(create_managed_app, factory=create_app)
        if scenario == "maintenance_interrupted":
            from open_energy_planner.storage.adapters.lifecycle.maintenance import (
                write_private,
            )
            from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
                SqlPlanRepository,
            )

            SqlPlanRepository(directory).close()
            write_private(
                directory,
                "database-migration.json",
                {
                    "source_url": None,
                    "target_url": "postgresql+psycopg://fixture:fixture@unavailable.invalid/oep",
                    "released": False,
                    "phase": "copying",
                    "error": None,
                },
            )
    return application_factory


def _seed_browser_appliance_quality(directory, scenario):
    """Admit the requested learned, observed or legacy evidence before app creation."""
    if scenario in (
        "appliance_followed",
        "appliance_quality_observed",
        "appliance_quality_statistics",
        "appliance_quality_legacy",
    ):
        from tests.frontend.browser.appliance_quality_fixture import seed

        seed(
            Path(directory),
            representative=scenario != "appliance_followed",
            statistical=scenario == "appliance_quality_statistics",
            legacy=scenario == "appliance_quality_legacy",
        )


def _register_browser_startup_evidence(application, directory, scenario):
    """Register runtime Planning and Activity evidence before app startup."""
    if scenario in ("planning_performance", "solver_capture_ingress"):
        from tests.frontend.browser.performance_fixture import seed

        seed(Path(directory), saved_capture=scenario == "solver_capture_ingress")
    if scenario in (
        "activity",
        "activity_plans",
        "activity_ingress",
    ):
        from tests.frontend.browser.activity_fixture import register as register_activity

        register_activity(application)


async def _configure_browser_peer(application, scenario, ingress):
    """Use the same native pairing requests for ingress and pending pairing scenarios."""
    if ingress:
        pairing = application[PAIRING_KEY]
        pairing.supervisor_secret = "browser-supervisor-private-proof"
        await pairing.supervisor_pair(
            {
                "peer_id": "browser-home-assistant",
                "name": "Browser Home Assistant",
                "secret": pairing.supervisor_secret,
            }
        )
    if scenario == "pairing":
        pairing = application[PAIRING_KEY]
        pairing.fingerprint = "a" * 64
        pairing.request(
            {
                "peer_id": "browser-test-ha-0123456789",
                "name": "Browser test Home Assistant",
                "secret": "browser-claim-only-0123456789",
            }
        )


async def _start_browser_fixture_http(application, scenario):
    """Start the application and its live Activity state before choosing an HTTP port."""
    runner = web.AppRunner(application)
    await runner.setup()
    if scenario in (
        "activity",
        "activity_plans",
        "activity_ingress",
    ):
        from tests.frontend.browser.activity_fixture import seed as seed_activity

        await seed_activity(application)
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


async def _start_browser_ingress_proxy(session, upstream, *, administrator=False):
    """Mount the ordinary app below a real HTTP ingress path."""
    prefix = "/api/hassio_ingress/browser_test"

    async def forward(request):
        """Use a real HTTP proxy to prove HTML, CSS, JS and API calls retain the ingress prefix."""
        async with session.request(
            request.method,
            upstream + str(request.rel_url)[len(prefix) :],
            data=await request.read(),
            headers={
                "X-Ingress-Path": prefix,
                **(
                    {"X-Remote-User-Id": "c" * 32, "X-Remote-User-Groups": "system-admin"}
                    if administrator
                    else {}
                ),
                "Content-Type": request.headers.get("Content-Type", "application/json"),
                **{
                    name: request.headers[name]
                    for name in ("X-OEP-Release", "X-OEP-Build", "X-OEP-View")
                    if name in request.headers
                },
            },
        ) as response:
            return web.Response(
                body=await response.read(),
                status=response.status,
                headers={"Content-Type": response.headers.get("Content-Type", "application/json")},
            )

    proxy = web.Application()
    proxy.router.add_route("*", prefix + "/{path:.*}", forward)
    proxy_runner = web.AppRunner(proxy)
    await proxy_runner.setup()
    await web.TCPSite(proxy_runner, "127.0.0.1", 0).start()
    return proxy_runner, f"http://127.0.0.1:{proxy_runner.addresses[0][1]}{prefix}"


_FLEXIBLE_EXAMPLES = {
    "unoptimized_loads": {},
    "ere_planning": {"ere": True},
    "ere_planning_with_idle_point": {"ere": True, "idle_charge_point": True},
    "zonneplan_ere_planning": {"ere": True, "zonneplan": True},
}


def _seed_flexible_example(directory, scenario):
    """Prepare an archived flexible-device plan for a named browser scenario."""
    options = _FLEXIBLE_EXAMPLES.get(scenario)
    if options is not None:
        from tests.frontend.browser.flexible_reference_fixture import seed

        seed(Path(directory), **options)


def _seed_browser_battery(directory, scenario):
    """Populate real battery settings for the legacy and calibration browser cases."""
    if scenario not in ("calibration_overdue_hold", "legacy_battery_limits"):
        return
    from open_energy_planner.installation.model import Installation, InstalledBattery
    from open_energy_planner.installation.soc_limits import SocPowerLimit
    from open_energy_planner.installation.storage import InstallationStore
    from open_energy_planner.solar.calculation.model import SolarInverter
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    legacy = scenario == "legacy_battery_limits"
    battery = InstalledBattery(
        "battery",
        "inv",
        "sensor.battery_00_soc_entity",
        "sensor.battery_00_power_entity",
        10,
        4000,
        4000,
        energy_entity=None if legacy else "sensor.battery_00_energy_entity",
        charge_energy_entity=None if legacy else "sensor.battery_00_charge_energy_entity",
        calibration_enabled=not legacy,
        charge_soc_limits=(SocPowerLimit(90.01, 1500), SocPowerLimit(90.04, 1000))
        if legacy
        else (),
    )
    settings = Installation("sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (battery,))
    with closing(SqlPlanRepository(Path(directory))) as repository:
        store = InstallationStore(SqlDocuments(repository.engine, "installation"))
        store.save(settings)
        if battery.calibration_enabled:
            now = datetime.now(UTC)
            rows = store.calibration.configured(settings, now)
            rows[battery.device_id].update(
                enabled_at=(now - timedelta(days=15)).isoformat(),
                hold_started_at=now.isoformat(),
                observed_at=now.isoformat(),
            )
            store.calibration.write(rows)


@pytest.fixture
def app_site(request, savings_now):
    """Run a fresh real HA-mode app on a background loop. Browser tests configure actual stores, not route mocks."""
    ready, shutdown = Event(), Event()
    result = {}
    with TemporaryDirectory() as directory:
        _seed_browser_battery(directory, getattr(request, "param", None))
        if getattr(request, "param", None) in (
            "solar_feedback_quality",
            "solar_feedback_quality_hybrid",
        ):
            from tests.app.forecast.support.solar_feedback import seed

            hybrid = request.param == "solar_feedback_quality_hybrid"
            seed(Path(directory), hybrid=hybrid, feedback=not hybrid)
        if getattr(request, "param", None) == "consumers_unreadable":
            from open_energy_planner.storage.adapters.documents import SqlDocuments
            from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

            repository = SqlPlanRepository(directory)
            try:
                SqlDocuments(repository.engine, "demand").write(
                    "consumer-settings.json", ["invalid"]
                )
            finally:
                repository.close()
        if getattr(request, "param", None) == "island_plan":
            from tests.frontend.browser.island_plan_fixture import seed as seed_island

            seed_island(Path(directory))
        if getattr(request, "param", None) == "solar_boundaries":
            from tests.frontend.browser.solar_balance_fixture import seed as seed_solar

            seed_solar(Path(directory))
        if getattr(request, "param", None) in (
            "documentation",
            "documentation_with_plan_history",
            "documentation_connected_vehicle",
            "battery_planning",
            "battery_calibration_planning",
            "battery_reserve_recovery",
            "battery_time_limits",
            "battery_time_limits_override",
        ):
            from tests.frontend.browser.documentation_fixture import seed

            seed(
                Path(directory),
                two_batteries=request.param.startswith("battery_"),
                include_inactive_plan=request.param
                in ("documentation_with_plan_history", "documentation_connected_vehicle"),
                connected_vehicle=request.param == "documentation_connected_vehicle",
                calibration=request.param == "battery_calibration_planning",
                reserve_recovery=request.param == "battery_reserve_recovery",
                battery_power_windows=(False, request.param == "battery_time_limits_override")
                if request.param.startswith("battery_time_limits")
                else (),
            )
        _seed_flexible_example(directory, getattr(request, "param", None))
        if getattr(request, "param", None) in (
            "device_planning",
            "device_planning_precision",
            "device_planning_legend",
        ):
            from tests.frontend.browser.device_planning_fixture import seed as seed_devices

            seed_devices(
                Path(directory),
                fractional_boundaries=request.param == "device_planning_precision",
                legend_devices=request.param == "device_planning_legend",
            )

        async def serve():
            """Own one real app, optional ingress proxy and ordered shutdown."""
            scenario = getattr(request, "param", None)
            ingress = scenario in (
                "ingress",
                "activity_ingress",
                "measurement_ingress",
                "solver_capture_ingress",
            )
            _seed_browser_savings_store(directory, scenario, savings_now)
            application_factory = _browser_application_factory(directory, scenario)
            _seed_browser_appliance_quality(directory, scenario)
            price_factory = (
                partial(_offline_browser_price_sources, scenario=scenario)
                if str(scenario).startswith("prices")
                else None
            )
            application = application_factory(
                Path(directory),
                TOKEN,
                source="home_assistant",
                ingress_peer="127.0.0.1" if ingress else None,
                price_factory=price_factory,
            )
            _register_browser_startup_evidence(application, directory, scenario)
            await _configure_browser_peer(application, scenario, ingress)
            runner, url = await _start_browser_fixture_http(application, scenario)
            proxy_runner = None
            session = ClientSession()
            if ingress:
                proxy_runner, url = await _start_browser_ingress_proxy(
                    session, url, administrator=scenario == "solver_capture_ingress"
                )
            result["url"] = url
            ready.set()
            try:
                while not shutdown.is_set():
                    await asyncio.sleep(0.02)
            finally:
                await runner.cleanup()
                if proxy_runner:
                    await proxy_runner.cleanup()
                await session.close()

        thread = Thread(target=lambda: asyncio.run(serve()), daemon=True)
        thread.start()
        assert ready.wait(15), "App failed to start"
        try:
            yield result["url"]
        finally:
            shutdown.set()
            thread.join(timeout=15)
            assert not thread.is_alive()


def pytest_addoption(parser):
    """Register the opt-in Chromium execution coverage output directory."""
    parser.addoption(
        "--oep-js-coverage",
        metavar="DIRECTORY",
        type=Path,
        help="Write first-party Chromium JavaScript execution coverage per browser test.",
    )


@pytest.fixture(params=[{"width": 1280, "height": 900}, {"width": 390, "height": 844}])
def app_page(app_site, request, browser):
    """Open /setup in a fresh desktop or touch-sized mobile context of the shared browser.

    Each case owns its page and context. The app_site fixture owns a temporary
    store, removed after this context closes. The savings and savings_corrected
    cases use SAVINGS_BROWSER_TIME_ZONE. Others use DEFAULT_BROWSER_TIME_ZONE.
    """
    zone = (
        SAVINGS_BROWSER_TIME_ZONE
        if request.node.callspec.params.get("app_site") in ("savings", "savings_corrected")
        else DEFAULT_BROWSER_TIME_ZONE
    )
    with browser.new_context(
        viewport=request.param,
        has_touch=request.param["width"] < 500,
        timezone_id=zone,
        locale="en-US",
    ) as context:
        page = context.new_page()
        page.add_init_script("""(() => {
            const original = window.fetch;
            let pending = 0, waiters = [];
            window.__oepProductReadsIdle = () => new Promise(resolve => {
                if (!pending) resolve(); else waiters.push(resolve);
            });
            window.fetch = function(input, options) {
                const result = original.call(this, input, options);
                const url = new URL(input instanceof Request ? input.url : input, location.href);
                if (url.pathname.endsWith('/v1/events')) return result;
                pending++;
                result.then(response => response.clone().arrayBuffer()).catch(() => {}).finally(() => {
                    pending--;
                    if (!pending) {const ready = waiters; waiters = []; ready.forEach(resolve => resolve());}
                });
                return result;
            };
        })();""")
        coverage_directory = request.config.getoption("--oep-js-coverage")
        if coverage_directory is None:
            page.goto(app_site + "/setup")
            yield page, app_site
            return

        coverage_directory.mkdir(parents=True, exist_ok=True)
        session = context.new_cdp_session(page)
        session.send("Profiler.enable")
        session.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True})
        try:
            page.goto(app_site + "/setup")
            yield page, app_site
        finally:
            scripts = session.send("Profiler.takePreciseCoverage")["result"]
            session.send("Profiler.stopPreciseCoverage")
            asset_prefix = app_site + "/setup/static/"
            coverage = [
                {
                    "asset": script["url"].removeprefix(asset_prefix),
                    "functions": script["functions"],
                }
                for script in scripts
                if script["url"].startswith(asset_prefix)
                and script["url"].endswith(".js")
                and not script["url"].endswith("/chart.umd.min.js")
            ]
            test_id = request.node.nodeid
            filename = sha256(test_id.encode()).hexdigest() + ".json"
            (coverage_directory / filename).write_text(
                json.dumps({"test": test_id, "scripts": coverage}, indent=2) + "\n",
                encoding="utf-8",
            )


@pytest.fixture(scope="session")
def browser():
    """Launch Chromium once per suite and close it even if a browser test fails."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            yield browser
        finally:
            browser.close()
