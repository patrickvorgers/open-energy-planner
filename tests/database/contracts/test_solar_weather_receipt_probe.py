"""Trace one accepted weather run through original Solar evidence and Recorder replay."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine, select

from open_energy_planner import app as app_module
from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.forecast_quality import api
from open_energy_planner.forecast_quality.daily import DailyForecastArchive, forecast_context
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.solar.calculation.model import (
    SolarConfiguration,
    SolarInverter,
    SolarSource,
)
from open_energy_planner.solar.runtime import SolarRuntime
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, SCHEMA
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from open_energy_planner.storage.series import SeriesArchive
from open_energy_planner.weather import service
from open_energy_planner.weather.provider import OpenMeteoWeatherSource
from tests.app.forecast.support.solar_feedback import SOLAR_METER_ENTITY, solar_meter_catalogue
from tests.app.solar.test_forecast_weather import INITIALIZED, LatestRunSession
from tests.database.support.backends import BACKENDS
from tests.database.support.query_evidence import executed_sql

DAY = INITIALIZED.replace(hour=0) + timedelta(days=1)
SITE = SiteLocation(52, 5, "UTC")
PLAN_ID = "retargeted-solar-original"
TOKEN = "synthetic-receipt-test-0123456789"


@pytest.fixture(params=BACKENDS, ids=[name for name, _url in BACKENDS])
def archive(request, tmp_path):
    """Use the shared schema on each disposable database."""
    backend, url = request.param
    engine = archive_engine(tmp_path) if backend == "sqlite" else create_engine(url)
    SCHEMA.drop_all(engine)
    repository = SqlPlanRepository(tmp_path, engine=engine)
    try:
        yield repository
    finally:
        SCHEMA.drop_all(engine)
        engine.dispose()


async def _publish_second_run(runtime, session, clock, monkeypatch):
    """Disable and re-enable the Solar consumer before the original site deadline."""
    enabled, polls, advance = [True], asyncio.Queue(), asyncio.Queue()
    source = OpenMeteoWeatherSource(session, runtime.weather_archive)

    @asynccontextmanager
    async def factory():
        """Supply the fixture provider through the production worker context."""
        yield source

    async def wait_for_next_poll(_seconds):
        """Pause live refresh between steps and keep history polling idle."""
        if asyncio.current_task().get_coro().__name__ == "update_weather":
            polls.put_nowait(None)
            await advance.get()
        else:
            await asyncio.Event().wait()

    def receive(location, publication):
        """Accept the weather worker callback and preserve the admitted provider evidence."""
        runtime.set_weather(
            location,
            publication.rows,
            service=publication.service,
            received_at=publication.received_at,
        )

    async def receive_original_runs(_location, _runs):
        """Reject original-run publication while the fixture requests live data only."""
        pytest.fail("The live weather fixture did not request original runs")

    async def step(offset):
        """Advance the fixture clock and wait for the next live poll boundary."""
        clock[0] += offset
        advance.put_nowait(None)
        await asyncio.wait_for(polls.get(), 15)

    live = SimpleNamespace(report=SimpleNamespace(location=SITE), background_work=BackgroundWork())
    app = web.Application()
    service.register(
        app,
        live,
        asyncio.Lock(),
        runtime.weather_archive,
        service.WeatherPolling(factory=factory, oldest_history=lambda: None, poll_seconds=5),
        service.LiveWeatherRecipients(
            needs_live=lambda: enabled[0],
            receive_live=receive,
            needs_original_runs=lambda: False,
            receive_original_runs=receive_original_runs,
        ),
    )
    lifecycle = app.cleanup_ctx[0](app)
    with monkeypatch.context() as patch:
        patch.setattr(
            service,
            "asyncio",
            SimpleNamespace(
                create_task=asyncio.create_task,
                current_task=asyncio.current_task,
                sleep=wait_for_next_poll,
                CancelledError=asyncio.CancelledError,
            ),
        )
        await anext(lifecycle)
        try:
            await asyncio.wait_for(polls.get(), 15)
            assert source.current_run.initialized_at == INITIALIZED
            enabled[0] = False
            await step(timedelta(minutes=2))
            next_init = INITIALIZED + timedelta(hours=6)
            session.metadata = {
                "last_run_initialisation_time": next_init.timestamp(),
                "last_run_availability_time": (next_init + timedelta(hours=1)).timestamp(),
            }
            enabled[0] = True
            await step(timedelta(minutes=13))
            assert source.current_run.initialized_at == next_init
        finally:
            await lifecycle.aclose()


def _freeze_publication(repository, runtime, now):
    """Bind the production Solar result to a synthetic plan and the real midnight archive.

    The synthetic plan only supplies stable interval boundaries and the original
    forecast reference. It does not depend on a solver run to choose those intervals.
    """
    result = runtime.build(runtime.job(now))
    assert runtime.install(result, now)
    demand = SimpleNamespace(
        configuration=None, forecast=None, consumers=SimpleNamespace(selected=[])
    )
    context = forecast_context(demand, runtime, solar_meter_catalogue(), None)
    original = {
        **context,
        "plan_id": PLAN_ID,
        "generated_at": now.isoformat(),
        "input_snapshot": {
            **context["input_snapshot"],
            "problem": {
                "intervals": [
                    {"start": (DAY + timedelta(hours=index)).isoformat(), "duration_h": 1}
                    for index in range(24)
                ]
            },
        },
    }
    repository.state["plan"] = original
    repository.save()
    daily = DailyForecastArchive(SqlDocuments(repository.engine, "demand"))
    daily.observe(DAY - timedelta(seconds=3), "UTC", context)
    daily.observe(DAY + timedelta(seconds=2), "UTC", context)
    return runtime.forecast


def _receipt(pending, rate):
    """Supply every cumulative endpoint in the Recorder's own requested time window."""
    start, end = [datetime.fromisoformat(pending[key]) for key in ("start", "end")]
    return {
        "request_version": pending["version"],
        "entity_id": SOLAR_METER_ENTITY,
        "unit": "kWh",
        "hours": [
            [(start + timedelta(hours=index)).timestamp(), 100 + index * rate, 100 + index * rate]
            for index in range(int((end - start).total_seconds() // 3600))
        ],
    }


def _history_bytes(engine):
    """Read exact persisted Recorder pointers and retained blocks for rollback comparison."""
    with engine.connect() as connection:
        return dict(
            connection.execute(
                select(DOCUMENTS.c.name, DOCUMENTS.c.payload).where(
                    DOCUMENTS.c.namespace == "demand",
                    DOCUMENTS.c.name.like("quality-%"),
                )
            ).all()
        )


async def _json(client, method, path, *, status=200, token=TOKEN, **kwargs):
    """Send an authenticated app request and require its expected response status."""
    async with client.request(
        method, path, headers={"Authorization": "Bearer " + token}, **kwargs
    ) as response:
        assert response.status == status, await response.text()
        return await response.json() if response.content_type == "application/json" else None


async def _views(client, read_token):
    """Read the same retained source through both HTTP and both MCP projections."""
    day = DAY.date().isoformat()
    plan = await _json(client, "GET", "/v1/forecast-quality/" + PLAN_ID)
    daily = await _json(client, "GET", "/v1/forecast-quality/days/" + day)
    summary = await _mcp_quality(client, read_token, {"day": day})
    detail = await _mcp_quality(client, read_token, {"day": day, "source_id": "roof"})
    return (plan["series"][0], daily["series"][0]), (summary, detail)


def _fail_after_second_pointer(monkeypatch):
    """Inject a failure after two real pointer writes in the Recorder transaction."""
    pointers = []
    write = SqlDocuments.write

    def fail(documents, name, value):
        """Write the document before injecting the second-pointer failure."""
        write(documents, name, value)
        if name.startswith("quality-history-"):
            pointers.append(name)
            if len(pointers) == 2:
                raise OSError("synthetic quality receipt outage")

    monkeypatch.setattr(SqlDocuments, "write", fail)
    return pointers


async def _replace_receipt(client, repository, clock, monkeypatch):
    """Prove rollback and bound the read work of the accepted retry."""
    pending = (await _json(client, "GET", "/v1/ha/requests"))["forecast_quality_request"]
    assert pending["entity_id"] == SOLAR_METER_ENTITY
    await _json(client, "POST", "/v1/forecast-quality/history", json=_receipt(pending, 0.25))
    scoped = await _json(client, "POST", "/v1/mcp-access", json={})
    read_token = scoped["token"]
    before = await _views(client, read_token)
    old_payloads = _history_bytes(repository.engine)
    clock[0] += timedelta(hours=1)
    pending = (await _json(client, "GET", "/v1/ha/requests"))["forecast_quality_request"]
    body = _receipt(pending, 0.5)
    with monkeypatch.context() as patch:
        pointers = _fail_after_second_pointer(patch)
        await _json(client, "POST", "/v1/forecast-quality/history", status=500, json=body)
    assert len(pointers) == 2
    assert _history_bytes(repository.engine) == old_payloads
    assert await _views(client, read_token) == before
    with executed_sql(repository.engine) as statements:
        await _json(client, "POST", "/v1/forecast-quality/history", json=body)
    lookups = [
        statement
        for statement in statements
        if statement.lower().startswith(
            ("select oep_documents.name", "select oep_documents.payload")
        )
    ]
    assert len(lookups) <= 6, lookups
    return before, await _views(client, read_token), len(lookups)


async def _mcp_quality(client, token, arguments):
    """Read the projected Solar source over the scoped MCP endpoint."""
    compared = await _json(
        client,
        "POST",
        "/mcp",
        token=token,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_forecast_quality", "arguments": arguments},
        },
    )
    (source,) = compared["result"]["structuredContent"]["sources"]
    return source


def _verify_projections(receipt, forecast):
    """Check that the accepted correction changes measurements and keeps forecast evidence."""
    (before_http, _), (after_http, after_mcp), _lookups = receipt
    for previous, corrected in zip(before_http, after_http, strict=True):
        assert corrected["forecast_version"] == previous["forecast_version"] == forecast.version
        assert corrected["model"] == "pvwatts-v2"
        assert corrected["coverage"]["measured_hours"] == 24
        assert all(row["measured_kwh"] == 0.5 for row in corrected["rows"])
        assert [row["predicted_kwh"] for row in corrected["rows"]] == [
            row["predicted_kwh"] for row in previous["rows"]
        ]
        assert corrected["radiation"]["rows"] == previous["radiation"]["rows"]
        assert any(row["forecast_w_m2"] for row in corrected["radiation"]["rows"])
    plan, daily = after_http
    assert daily["daily"]["measured_kwh"] == 12
    assert [row["predicted_kwh"] for row in plan["rows"]] == [
        row["predicted_kwh"] for row in daily["rows"]
    ]
    for view in after_mcp:
        assert view["daily"] == daily["daily"]
        assert view["coverage"] == daily["coverage"]
    _, detail = after_mcp
    assert [row["forecast_w_m2"] for row in detail["hours"]] == [
        row["forecast_w_m2"] for row in daily["radiation"]["rows"]
    ]


def test_reenabled_weather_original_survives_recorder_rollback(
    archive, tmp_path, monkeypatch, record_property
):
    """The refreshed IFS run owns the archived Solar original across transactional Recorder corrections."""
    clock = [DAY - timedelta(minutes=45)]

    class Clock(datetime):
        """Share one controlled clock across weather, app and Forecast Quality."""

        @classmethod
        def now(cls, tz=None):
            """Return the current fixture time in the caller's timezone."""
            return clock[0].astimezone(tz)

    for module in (service, api, app_module):
        monkeypatch.setattr(module, "datetime", Clock)
    store = SolarStore(SqlDocuments(archive.engine, "solar"))
    store.save(
        SolarConfiguration(
            (SolarSource("roof", SOLAR_METER_ENTITY, "inverter", 5000, "south"),),
            (SolarInverter("inverter", 5000),),
        )
    )
    runtime = SolarRuntime(store)
    runtime.weather_archive = SeriesArchive(SqlDocuments(archive.engine, "weather"))

    async def scenario():
        """Freeze the refreshed Solar forecast and check the Recorder correction end to end."""
        await _publish_second_run(runtime, LatestRunSession(), clock, monkeypatch)
        forecast = _freeze_publication(archive, runtime, clock[0])
        name = f"forecast-{forecast.version}.json"
        frozen = store.documents.read(name)
        assert (
            frozen["forecast_weather_source"]["initialized_at"]
            == (INITIALIZED + timedelta(hours=6)).isoformat()
        )
        clock[0] = DAY + timedelta(days=1, hours=1, minutes=15)
        async with TestClient(
            TestServer(
                app_module.create_app(
                    tmp_path,
                    TOKEN,
                    source="home_assistant",
                    database_engine=archive.engine,
                )
            )
        ) as client:
            await _json(client, "POST", "/v1/ha/catalogue", json=solar_meter_catalogue())
            receipt = await _replace_receipt(client, archive, clock, monkeypatch)
            _verify_projections(receipt, forecast)
            record_property("recorder_lookups", receipt[2])
            record_property("forecast_version", forecast.version)
            record_property("weather_version", forecast.weather_version)
        assert store.documents.read(name) == frozen

    asyncio.run(scenario())
