"""Independent original-forecast and Recorder-evidence regressions on every supported backend."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event

from open_energy_planner.forecast_quality.calculation.metrics import ForecastComparison, series
from open_energy_planner.forecast_quality.daily import (
    DailyForecastArchive,
    controlled_consumers,
    daily_evidence,
    day_window,
    forecast_context,
)
from open_energy_planner.forecast_quality.evidence import (
    ForecastEvidenceArchives,
    _measured_balance,
    evidence,
    measured,
)
from open_energy_planner.forecast_quality.history import HistoryArchive
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine
from tests.app.forecast.support.quality import START, prediction
from tests.database.support.backends import BACKENDS

SOURCE = {"entity_id": "sensor.house", "device_id": "meter", "unit": "kWh", "version": "a" * 64}


@pytest.fixture(params=BACKENDS, ids=[name for name, _url in BACKENDS])
def archive(request, tmp_path):
    """Own a disposable real backend. All durable evidence uses the shared document table."""
    backend, url = request.param
    engine = archive_engine(tmp_path) if backend == "sqlite" else create_engine(url)
    SCHEMA.drop_all(engine)
    SCHEMA.create_all(engine)
    try:
        yield HistoryArchive(SqlDocuments(engine, "demand"))
    finally:
        SCHEMA.drop_all(engine)
        engine.dispose()


def receipt(archive, values, *, source=SOURCE, now=START + timedelta(hours=4)):
    """Submit cumulative endpoints through normal bounded admission, never treat them as interval energy."""
    pending = archive.request(now, [source])
    assert pending is not None
    body = {
        "request_version": pending["version"],
        "entity_id": source["entity_id"],
        "unit": "kWh",
        "hours": [
            [(START + timedelta(hours=offset)).timestamp(), total, max(0, total)]
            for offset, total in values
        ],
    }
    archive.receive(pending, body, now)
    return pending


def test_midnight_context_uses_current_archived_refs_without_mutating_original_plan():
    """Freeze the cached house reference and explicitly missing PV/component identities. Updating labels must not alter an original plan."""
    from types import SimpleNamespace

    household = SimpleNamespace(
        configuration_version="house",
        version="house-original",
        model="weekday-hour-v2",
        issued_at=START,
    )
    demand = SimpleNamespace(
        configuration=SimpleNamespace(version="house", entities=("sensor.house",)),
        forecast=household,
        consumers=SimpleNamespace(selected=[{"entity_id": "sensor.heat"}]),
    )
    solar = SimpleNamespace(
        configuration=SimpleNamespace(
            version="solar", sources=(SimpleNamespace(source_id="roof", entity_id="sensor.pv"),)
        ),
        forecast=None,
    )
    catalogue = {
        "entities": [
            {"entity_id": identity, "unit": "kWh", "device_id": identity, "name": title}
            for identity, title in (
                ("sensor.house", "House"),
                ("sensor.heat", "Heat pump"),
                ("sensor.pv", "South roof"),
            )
        ]
    }
    original = {
        "comparison_names": {"roof": "Old roof label"},
        "forecast_quality_controlled": ["sensor.heat"],
    }
    retained = deepcopy(original)
    context = forecast_context(demand, solar, catalogue, original)
    assert context["input_snapshot"]["demand_evidence"][0]["forecast_version"] == "house-original"
    assert context["input_snapshot"]["solar_evidence"] == []
    assert context["comparison_names"]["roof"] == "South roof"
    assert {source["id"] for source in context["expected_sources"]} == {
        "household",
        "sensor.heat",
        "roof",
    }
    context["forecast_quality_controlled"].clear()
    assert original == retained


def _evidence_archives(archive, solar=None, *, measurements=None):
    """Reuse the test's retained sources while allowing an explicitly reopened measurement reader."""
    return ForecastEvidenceArchives(
        measurements if measurements is not None else archive,
        archive.documents,
        solar if solar is not None else SqlDocuments(archive.documents.engine, "solar"),
    )


def daily_fixture(archive, day="2026-10-26", timezone="Europe/Amsterdam", *, missing=False):
    """Freeze .25-kWh quarters before midnight and retain independent 1.25-kWh hourly actuals over the local day."""
    start, end = day_window(day, timezone)
    hours = int((end - start).total_seconds() / 3600)
    forecast = {
        "model": "weekday-hour-v2",
        "version": "daily-original",
        "issued_at": (start - timedelta(minutes=5)).isoformat(),
        "steps": [
            {
                "start": (start + timedelta(minutes=15 * interval_index)).isoformat(),
                "duration_h": 0.25,
                "kwh": 0.25,
            }
            for interval_index in range(hours * 4)
        ],
    }
    archive.documents.write("forecast-daily-original.json", {"forecast": forecast})
    archive.documents.write(
        "configuration-daily-house.json",
        {"terms": [{"entity_id": "sensor.house", "sign": 1}], "exclusions": []},
    )
    context = {
        "forecast_quality_sources": [SOURCE],
        "input_snapshot": {
            "demand_evidence": [
                {
                    "forecast_version": "daily-original",
                    "configuration_version": "daily-house",
                    "model": "weekday-hour-v2",
                    "issued_at": forecast["issued_at"],
                }
            ],
            "solar_evidence": [],
        },
    }
    daily = DailyForecastArchive(archive.documents)
    daily.observe(start - timedelta(seconds=3), timezone, context)
    daily.observe(start + timedelta(seconds=2), timezone, context)
    now = end + timedelta(minutes=10)
    pending = archive.request(now, [SOURCE])
    archive.receive(
        pending,
        {
            "request_version": pending["version"],
            "entity_id": SOURCE["entity_id"],
            "unit": "kWh",
            "hours": [
                [
                    (start + timedelta(hours=hour_index - 1)).timestamp(),
                    100 + 1.25 * hour_index,
                    100 + 1.25 * hour_index,
                ]
                for hour_index in range(hours + 1)
                if not (missing and hour_index == 5)
            ],
        },
        now,
    )
    return daily, daily.read(day, timezone), now, context


@pytest.mark.parametrize("day, hours", [("2026-03-29", 23), ("2026-10-25", 25), ("2026-10-26", 24)])
def test_daily_baseline_uses_complete_local_calendar_day_and_independent_totals(
    archive, day, hours
):
    """A 1-kWh/h prediction versus 1.25-kWh/h actual gives 20 percent daily error over 23, 25 or 24 hours."""
    daily, record, now, _context = daily_fixture(archive, day)
    result = daily_evidence(
        record,
        _evidence_archives(archive),
        now,
    )
    (source,) = result["series"]
    assert source["coverage"] == {"hours": hours, "measured_hours": hours, "paired_hours": hours}
    assert source["daily"] == {
        "predicted_kwh": hours,
        "measured_kwh": hours * 1.25,
        "error_kwh": -hours * 0.25,
        "absolute_error_kwh": hours * 0.25,
        "relative_error_percent": 20,
        "evaluation_issue": None,
    }
    assert DailyForecastArchive(archive.documents).read(day, "Europe/Amsterdam") == record
    assert daily.page(now, "Europe/Amsterdam")["days"][-1] == day


def test_daily_quality_waits_for_whole_day_and_recorder_delay(archive):
    """Even retained actuals cannot score a day before its final measurement becomes eligible after the ten-minute delay."""
    _daily, record, now, _context = daily_fixture(archive)
    result = daily_evidence(
        record,
        _evidence_archives(archive),
        now - timedelta(seconds=1),
    )
    (source,) = result["series"]
    assert source["daily"]["error_kwh"] is None
    assert "waits" in source["daily"]["evaluation_issue"]
    assert all(value is None for value in source["metrics"].values())
    assert all(row["error_kwh"] is None for row in source["rows"])


def test_daily_missing_actuals_do_not_become_zero_or_a_partial_day_score(archive):
    """Removing one cumulative endpoint leaves two unavailable hours and prevents a fabricated full-day total."""
    _daily, record, now, _context = daily_fixture(archive, missing=True)
    (source,) = daily_evidence(
        record,
        _evidence_archives(archive),
        now,
    )["series"]
    assert source["daily"]["predicted_kwh"] == 24
    assert source["daily"]["measured_kwh"] is None
    assert source["daily"]["error_kwh"] is None
    assert all(value is None for value in source["metrics"].values())


def test_intraday_forecasts_and_plans_do_not_replace_midnight_baseline(archive):
    """New midday references and controls leave the frozen version unchanged. Controlled consumption still withholds accuracy."""
    daily, record, now, context = daily_fixture(archive)
    later = deepcopy(context)
    later["input_snapshot"]["demand_evidence"][0]["forecast_version"] = "later-forecast"
    daily.observe(
        datetime.fromisoformat(record["start"]) + timedelta(hours=12), record["timezone"], later
    )
    assert daily.read(record["day"], record["timezone"]) == record
    (source,) = daily_evidence(
        record,
        _evidence_archives(archive),
        now,
        ["sensor.house"],
    )["series"]
    assert source["forecast_version"] == "daily-original"
    assert source["daily"]["error_kwh"] is None
    assert "Controlled" in source["daily"]["evaluation_issue"]


def test_daily_controls_use_atomic_publication_time_and_survive_restart(
    archive, tmp_path, monkeypatch
):
    """A pre-midnight calculation published next day excludes only that day. Failed publication grants no controls."""
    from open_energy_planner.storage.adapters.lifecycle import sqlalchemy as repository_module
    from tests.database.contracts.test_plan_archive_backends import plan

    cutoff = datetime(2026, 10, 26, tzinfo=UTC)

    class PublicationClock(datetime):
        """Fix the real repository activation timestamp just after midnight."""

        instant = cutoff - timedelta(hours=1)

        @classmethod
        def now(cls, tz=None):
            """Return the publication instant in the requested zone."""
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(repository_module, "datetime", PublicationClock)
    repository = repository_module.SqlPlanRepository(tmp_path, engine=archive.documents.engine)
    PublicationClock.instant = cutoff + timedelta(seconds=2)
    document = plan()
    document["generated_at"] = (cutoff - timedelta(minutes=1)).isoformat()
    document["forecast_quality_controlled"] = ["sensor.house"]
    repository.state["plan"] = document
    write_plan = repository._write_plan

    def fail_write(*args):
        """Simulate failed publication before any activation can commit."""
        raise OSError("Unavailable archive")

    monkeypatch.setattr(repository, "_write_plan", fail_write)
    with pytest.raises(OSError):
        repository.save()
    assert controlled_consumers(repository, cutoff, cutoff + timedelta(days=1)) == []
    monkeypatch.setattr(repository, "_write_plan", write_plan)
    repository.state["plan"] = document
    repository.save()
    restored = repository_module.SqlPlanRepository(tmp_path, engine=archive.documents.engine)
    assert controlled_consumers(restored, cutoff - timedelta(days=1), cutoff) == []
    assert controlled_consumers(restored, cutoff, cutoff + timedelta(days=1)) == ["sensor.house"]
    assert controlled_consumers(
        restored, cutoff + timedelta(days=1), cutoff + timedelta(days=2)
    ) == ["sensor.house"]


@pytest.mark.parametrize("day", ["20261026", "2026-W44-1", "not-a-day"])
def test_daily_pagination_rejects_noncanonical_dates(archive, day):
    """Lexicographic day pagination rejects compact ISO and week dates as well as invalid text."""
    with pytest.raises(ValueError):
        DailyForecastArchive(archive.documents).page(START, "UTC", before=day)


def test_restart_after_midnight_does_not_invent_an_original_daily_prediction(archive):
    """Starting at noon leaves midnight unavailable instead of backdating today's current forecast."""
    daily = DailyForecastArchive(archive.documents)
    daily.observe(START, "Europe/Amsterdam", {"input_snapshot": {}})
    missing = daily.read("2026-10-26", "Europe/Amsterdam")
    assert missing["context"] is None and missing["captured_at"] is None
    assert not archive.documents.exists("quality-day-2026-10-26.json")


def test_missing_midnight_observation_cannot_use_a_later_forecast(archive):
    """A two-minute observation gap crosses midnight without sufficient capture evidence. Keep the day explicitly unavailable."""
    daily = DailyForecastArchive(archive.documents)
    midnight = START.replace(hour=0)
    context = {
        "forecast_quality_sources": [],
        "input_snapshot": {"demand_evidence": [], "solar_evidence": []},
    }
    daily.observe(midnight - timedelta(seconds=3), "UTC", context)
    daily.observe(midnight + timedelta(minutes=2), "UTC", context)
    assert daily.read("2026-10-26", "UTC")["context"] is None


def test_midnight_capture_rejects_a_forecast_with_a_future_issue_time(archive):
    """Even a cached reference cannot enter the midnight baseline if its declared issue time is after the cutoff."""
    daily = DailyForecastArchive(archive.documents)
    midnight = START.replace(hour=0)
    context = {
        "forecast_quality_sources": [],
        "input_snapshot": {
            "demand_evidence": [
                {
                    "forecast_version": "future",
                    "issued_at": (midnight + timedelta(seconds=1)).isoformat(),
                }
            ],
            "solar_evidence": [],
        },
    }
    daily.observe(midnight - timedelta(seconds=3), "UTC", context)
    daily.observe(midnight + timedelta(seconds=2), "UTC", context)
    assert daily.read("2026-10-26", "UTC")["context"]["input_snapshot"]["demand_evidence"] == []


def test_configured_source_without_midnight_forecast_remains_explicit(archive):
    """A missing roof forecast must remain visible as unavailable alongside a valid household comparison."""
    _daily, record, now, _context = daily_fixture(archive)
    record["context"]["expected_sources"] = [
        {"id": "household", "title": "Household consumption"},
        {"id": "roof", "title": "South roof"},
    ]
    result = daily_evidence(
        record,
        _evidence_archives(archive),
        now,
    )
    assert [source["id"] for source in result["series"]] == ["household"]
    assert result["issues"] == ["Midnight forecast unavailable for South roof"]


def test_quality_daily_api_uses_frozen_day_without_a_successful_plan(tmp_path):
    """The authenticated day API reports 24 predicted versus 30 measured kWh from a retained baseline without needing any planning round."""
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.app import create_app
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from tests.ha_contract.support.metadata import setup_metadata

    repository = SqlPlanRepository(tmp_path)
    history = HistoryArchive(SqlDocuments(repository.engine, "demand"))
    _daily, record, _now, _context = daily_fixture(history, "2026-10-23")
    repository.close()

    async def scenario():
        """Use the real HTTP middleware, date validation and day evidence lookup."""
        token = "daily-quality-test-0123456789"
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            path = "/v1/forecast-quality/days/2026-10-23"
            assert (await client.get(path)).status == 401
            assert (await client.get("/v1/forecast-quality/days")).status == 401
            headers = {"Authorization": "Bearer " + token}
            assert (
                await client.post("/v1/ha/catalogue", headers=headers, json=setup_metadata())
            ).status == 200
            index = await (await client.get("/v1/forecast-quality/days", headers=headers)).json()
            assert "2026-10-23" in index["days"]
            assert set(index["current_models"]) == {"household", "solar", "consumers"}
            response = await client.get(path, headers=headers)
            assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
            result = await response.json()
            assert result["version"] == record["version"]
            assert result["series"][0]["daily"]["predicted_kwh"] == 24
            assert result["series"][0]["daily"]["measured_kwh"] == 30
            assert result["series"][0]["daily"]["relative_error_percent"] == 20
            async with client.post("/v1/mcp-access", headers=headers, json={}) as response:
                assert response.status == 200
                read_token = (await response.json())["token"]
            credential = {"Authorization": f"Bearer {read_token}"}
            async with client.post(
                "/mcp",
                headers=credential,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_forecast_quality", "arguments": {"day": "2026-10-23"}},
                },
            ) as response:
                assert response.status == 200
                quality = (await response.json())["result"]["structuredContent"]
            assert quality["sources"][0]["daily"] == result["series"][0]["daily"]
            assert "rows" not in quality["sources"][0]
            assert (
                await client.get("/v1/forecast-quality/days/2026-02-30", headers=headers)
            ).status == 400

    asyncio.run(scenario())


def test_daily_zero_actual_energy_has_no_relative_percentage_error(archive):
    """A complete measured zero day is valid evidence. The 24-kWh absolute error exists but division by zero does not."""
    _daily, record, now, _context = daily_fixture(archive)
    corrected = HistoryArchive(archive.documents)
    start = datetime.fromisoformat(record["start"])
    pending = corrected.request(now, [SOURCE])
    corrected.receive(
        pending,
        {
            "request_version": pending["version"],
            "entity_id": SOURCE["entity_id"],
            "unit": "kWh",
            "hours": [
                [(start + timedelta(hours=hour_index - 1)).timestamp(), 100, 100]
                for hour_index in range(25)
            ],
        },
        now,
    )
    (source,) = daily_evidence(
        record,
        _evidence_archives(archive, measurements=corrected),
        now,
    )["series"]
    assert source["daily"]["measured_kwh"] == 0
    assert source["daily"]["absolute_error_kwh"] == 24
    assert source["daily"]["relative_error_percent"] is None


def test_failed_midnight_write_retries_same_frozen_context(archive, monkeypatch):
    """A transient day-index write failure rolls back both documents. Retry retains the pre-midnight prediction after the capture window."""
    daily = DailyForecastArchive(archive.documents)
    cutoff = datetime(2026, 10, 26, tzinfo=UTC)
    context = {
        "forecast_quality_sources": [],
        "input_snapshot": {"demand_evidence": [], "solar_evidence": []},
    }
    daily.observe(cutoff - timedelta(seconds=3), "UTC", context)
    write = archive.documents.write

    def fail_index(name, value, *, references=()):
        """Fail after the baseline write to exercise transaction rollback and retry identity."""
        if name == "quality-days.json":
            raise OSError("Transient write failure")
        return write(name, value, references=references)

    monkeypatch.setattr(archive.documents, "write", fail_index)
    with pytest.raises(OSError):
        daily.observe(cutoff + timedelta(seconds=2), "UTC", context)
    assert not archive.documents.exists("quality-day-2026-10-26.json")
    original = deepcopy(daily.pending)
    monkeypatch.setattr(archive.documents, "write", write)
    daily.observe(cutoff + timedelta(minutes=2), "UTC", {"input_snapshot": {}})
    assert daily.read("2026-10-26", "UTC") == original


def test_original_quarter_predictions_hourly_actuals_gaps_and_independent_error_metrics(archive):
    """Actual hourly deltas are .5, missing and 2 kWh. Only two pairs score, giving MAE .75, bias -.25 and WAPE 60%."""
    receipt(archive, [(-1, 10), (0, 10.5), (2, 13), (3, 15)], now=START + timedelta(hours=5))
    actual, last_received = archive.read(SOURCE, START, START + timedelta(hours=4))
    assert actual == {START: 0.5, START + timedelta(hours=3): 2}
    forecast = prediction()
    forecast["steps"].extend(
        [
            {
                **row,
                "start": (datetime.fromisoformat(row["start"]) + timedelta(hours=3)).isoformat(),
            }
            for row in forecast["steps"][:4]
        ]
    )
    original = deepcopy(forecast)
    comparison = ForecastComparison(
        "house",
        "House",
        actual,
        (START, START + timedelta(hours=4)),
        START + timedelta(hours=5),
        receipt=last_received,
    )
    view = series(forecast, forecast["steps"], comparison)
    assert [row["measured_kwh"] for row in view["rows"]] == [0.5, None, None, 2]
    assert view["coverage"] == {"hours": 4, "measured_hours": 2, "paired_hours": 2}
    assert view["metrics"]["mae_kwh"] == 0.75
    assert view["metrics"]["bias_kwh"] == -0.25
    assert view["metrics"]["wape_percent"] == 60
    assert forecast == original


def test_hourly_archive_restart_corrections_and_removed_samples_preserve_old_blocks(archive):
    """A corrected cumulative endpoint changes latest actuals, retains the old block and never fills a deleted hour."""
    receipt(archive, [(-1, 10), (0, 11), (1, 13)])
    assert not list(archive.documents.iter_prefix("quality-receipt-"))
    name = archive._pointer(SOURCE["version"], START.date().isoformat())
    old = archive.documents.read(name)
    restored = HistoryArchive(SqlDocuments(archive.documents.engine, "demand"))
    assert restored.read(SOURCE, START, START + timedelta(hours=2))[0] == {
        START: 1,
        START + timedelta(hours=1): 2,
    }
    receipt(restored, [(-1, 10), (0, 12)], now=START + timedelta(hours=5))
    assert restored.read(SOURCE, START, START + timedelta(hours=2))[0] == {START: 2}
    assert archive.documents.read(old["block"])["hours"][-1][1] == 13


def test_failed_source_does_not_starve_other_sources_and_stale_requests_do_not_write(archive):
    """A missing house meter advances to the next meter, while an obsolete receipt changes no retained data."""
    other = {**SOURCE, "entity_id": "sensor.pv", "version": "b" * 64}
    now = START + timedelta(hours=4)
    pending = archive.request(now, [SOURCE, other])
    with pytest.raises(ValueError, match="request changed"):
        archive.receive(
            pending, {"request_version": "obsolete", "error": "history_unavailable"}, now
        )
    assert archive.request(now, [SOURCE, other]) == pending
    archive.receive(
        pending, {"request_version": pending["version"], "error": "history_unavailable"}, now
    )
    assert archive.request(now, [SOURCE, other])["entity_id"] == "sensor.pv"
    assert archive.service_request(now, [SOURCE]) == (None, True)
    assert archive.service_request(now, []) == (None, False)
    retry_at = now + timedelta(hours=1)
    receipt(archive, [(-1, 10), (0, 11)], now=retry_at)
    assert archive.service_request(retry_at, [SOURCE]) == (None, False)


def test_replaced_ha_device_and_missing_channel_cannot_borrow_history(archive):
    """The same entity on a replacement physical device has a different source version and no inherited measurements."""
    receipt(archive, [(-1, 10), (0, 11)])
    replacement = {**SOURCE, "device_id": "other", "version": "b" * 64}
    assert archive.read(replacement, START, START + timedelta(hours=1)) == ({}, None)
    assert measured(
        archive,
        [SOURCE],
        [{"entity_id": "sensor.absent", "sign": 1}],
        (START, START + timedelta(hours=1)),
    ) == ({}, None)


def test_signed_household_balance_requires_every_meter_and_rejects_negative_reconstruction(archive):
    """1 kWh import minus .25 export gives .75 household demand. A missing export cannot imply zero export."""
    export = {**SOURCE, "entity_id": "sensor.export", "version": "b" * 64}
    receipt(archive, [(-1, 10), (0, 11)])
    receipt(archive, [(-1, 20), (0, 20.25)], source=export)
    terms = [{"entity_id": "sensor.house", "sign": 1}, {"entity_id": "sensor.export", "sign": -1}]
    actual, _received = measured(
        archive, [SOURCE, export], terms, (START, START + timedelta(hours=1))
    )
    assert actual == {START: 0.75}
    assert measured(archive, [SOURCE], terms, (START, START + timedelta(hours=1)))[0] == {}


@pytest.mark.parametrize("power_after", [-120, -14400, None])
def test_late_charge_uses_supported_boundaries_without_rewriting_measurements(archive, power_after):
    """A 1.2 kWh step with 0.01 kWh of new charge can move 1.19 kWh across an hour boundary."""
    charge = {**SOURCE, "entity_id": "sensor.battery_charge", "version": "b" * 64}
    battery = SimpleNamespace(
        charge_energy_entity=charge["entity_id"],
        power_entity="sensor.battery_power",
        power_inverted=False,
    )
    now = START + timedelta(hours=4)
    receipt(archive, [(-2, 10), (-1, 11.6), (0, 12.1)])
    pending, _queued = archive.service_request(now, [charge], batteries=[battery])
    assert pending["charge_power_entity"] == "sensor.battery_power"
    archive.receive(
        pending,
        {
            "request_version": pending["version"],
            "entity_id": charge["entity_id"],
            "unit": "kWh",
            "hours": [
                [(START + timedelta(hours=offset)).timestamp(), total, total]
                for offset, total in [(-2, 20), (-1, 20), (0, 21.3)]
            ],
            "charge_boundary_rows": [
                [START.timestamp(), 20, 21.2, 50, 51.2, -7200, -7200, power_after]
            ],
        },
        now,
    )
    restored = HistoryArchive(archive.documents)
    end = START + timedelta(hours=1)
    terms = [
        {"entity_id": SOURCE["entity_id"], "sign": 1},
        {"entity_id": charge["entity_id"], "sign": -1},
    ]
    assert restored.read(charge, START, end)[0][START] == pytest.approx(1.3)
    actual, _receipt, adjusted = _measured_balance(
        restored, [SOURCE, charge], terms, (START, end), align_charge=True
    )
    if power_after == -120:
        assert actual == {START: pytest.approx(0.39)}
        assert adjusted == {START - timedelta(hours=1), START}
        prior, _receipt, _adjusted = _measured_balance(
            restored,
            [SOURCE, charge],
            terms,
            (START - timedelta(hours=1), START),
            align_charge=True,
        )
        assert prior[START - timedelta(hours=1)] == pytest.approx(0.41)
        assert sum(actual.values()) + sum(prior.values()) == pytest.approx(0.8)
        from open_energy_planner.mcp.reports import _hourly_source

        forecast = prediction()
        comparison = ForecastComparison(
            "household", "Household", actual, (START, end), now, charge_timing_adjusted=adjusted
        )
        projected = _hourly_source(series(forecast, forecast["steps"], comparison))
        assert projected["coverage"]["estimated_measurement_hours"] == 1
        assert projected["hours"][0]["measurement_basis"] == "estimated_battery_charge_timing"
        assert projected["hours"][0]["measured_kwh"] == pytest.approx(0.39)

        _assert_timing_survives_unavailable_refresh(restored, charge, pending, now)
    else:
        assert actual == {}
        assert not adjusted


def _assert_timing_survives_unavailable_refresh(archive, charge, original, now):
    """The rolling request can lose its preceding endpoint without losing corroborated timing."""
    end = START + timedelta(hours=1)
    first_hour = {**original, "start": START.isoformat()}
    body = {
        "request_version": first_hour["version"],
        "entity_id": charge["entity_id"],
        "unit": "kWh",
        "hours": [[START.timestamp(), 21.3, 21.3]],
    }
    archive.receive(first_hour, body, now + timedelta(hours=1))
    assert archive.read_with_charge_timing(charge, START, end)[2][START] == pytest.approx(1.19)
    body["hours"][0][1:] = [21.4, 21.4]
    archive.receive(first_hour, body, now + timedelta(hours=2))
    assert archive.read_with_charge_timing(charge, START, end)[2] == {}


def test_adjacent_day_receipt_does_not_change_selected_household_receipt(archive):
    """The look-ahead used for timing keeps its separate receipt outside the reported window."""
    midnight = START.replace(hour=0) + timedelta(days=1)
    ending_hour = midnight - timedelta(hours=1)
    original_receipt = midnight + timedelta(minutes=10)
    receipt(archive, [(10, 10), (11, 11)], now=original_receipt)
    later = midnight + timedelta(hours=2)
    pending = archive.request(later, [SOURCE])
    pending["start"] = midnight.isoformat()
    archive.receive(
        pending,
        {
            "request_version": pending["version"],
            "entity_id": SOURCE["entity_id"],
            "unit": "kWh",
            "hours": [[midnight.timestamp(), 12, 12]],
        },
        later,
    )
    terms = [{"entity_id": SOURCE["entity_id"], "sign": 1}]
    actual, stamp, estimated = _measured_balance(
        archive, [SOURCE], terms, (ending_hour, midnight), align_charge=True
    )
    assert actual == {ending_hour: 1.0}
    assert stamp == original_receipt.isoformat()
    assert not estimated


def frozen_plan(archive):
    """Retain a 1-kWh house, .4-kWh heat-pump and 1-kWh PV forecast, independently of later current models."""
    demand = archive.documents
    solar = SqlDocuments(demand.engine, "solar")
    forecast = prediction()
    forecast["steps"] = forecast["steps"][:4]
    forecast.update(configuration_version="house-definition", excluded_devices=[])
    demand.write("forecast-original.json", {"forecast": forecast})
    demand.write(
        "configuration-house-definition.json",
        {"terms": [{"entity_id": "sensor.house", "sign": 1}], "exclusions": []},
    )
    component = {
        **forecast,
        "version": "heat-original",
        "steps": [{**row, "kwh": 0.1} for row in forecast["steps"]],
    }
    demand.write(
        "consumer-forecast-composite-original.json",
        {
            "forecast": {**forecast, "version": "composite-original"},
            "components": {
                "devices": [
                    {
                        "entity_id": "sensor.heat",
                        "weather_sensitive": True,
                        "weather_features_used": True,
                        "forecast": component,
                    }
                ]
            },
        },
    )
    demand.write(
        "quality-components-original.json", {"version": "composite-original", "selected": False}
    )
    solar.write(
        "configuration-solar-definition.json",
        {
            "sources": [
                {
                    "source_id": "roof",
                    "entity_id": "sensor.pv",
                    "inverter_id": "roof-converter",
                    "measurement_boundary": "ac",
                    "can_curtail": False,
                }
            ],
            "inverters": [{"inverter_id": "roof-converter", "hybrid": False, "ac_limit_w": 5000}],
        },
    )
    solar.write(
        "forecast-pv-original.json",
        {
            "forecast": {
                "version": "pv-original",
                "issued_at": forecast["issued_at"],
                "model": "pvwatts-v2",
                "energies": [
                    {
                        "source_id": "roof",
                        "start": row["start"],
                        "duration_h": 0.25,
                        "ac_kwh": 0.25,
                        "dc_kwh": 0.3,
                    }
                    for row in forecast["steps"]
                ],
            }
        },
    )
    heat = {**SOURCE, "entity_id": "sensor.heat", "version": "b" * 64}
    pv = {**SOURCE, "entity_id": "sensor.pv", "version": "c" * 64}
    receipt(archive, [(-1, 10), (0, 12)])
    receipt(archive, [(-1, 10), (0, 10.5)], source=heat)
    receipt(archive, [(-1, 10), (0, 11)], source=pv)
    plan = {
        "plan_id": "original-plan",
        "generated_at": forecast["issued_at"],
        "forecast_quality_sources": [SOURCE, heat, pv],
        "forecast_quality_names": {"sensor.heat": "Heat pump"},
        "comparison_names": {"roof": "South roof"},
        "input_snapshot": {
            "problem": {
                "intervals": [
                    {"start": row["start"], "duration_h": 0.25} for row in forecast["steps"]
                ]
            },
            "demand_evidence": [
                {
                    "forecast_version": "original",
                    "configuration_version": "house-definition",
                    "model": "weekday-hour-v2",
                }
            ],
            "solar_evidence": [
                {
                    "forecast_version": "pv-original",
                    "configuration_version": "solar-definition",
                    "source_ids": ["roof"],
                }
            ],
        },
    }
    return plan, solar


def _prepare_solar_guard(plan, solar, guard):
    """Retain the original and alternative forecasts on this topology and issue time."""
    definition = solar.read("configuration-solar-definition.json")
    definition["sources"][0]["curtailment_entity_id"] = "binary_sensor.roof"
    definition["sources"][0].update(capacity_w=5000, orientation="south")
    if guard == "hybrid":
        definition["inverters"][0]["hybrid"] = True
    if guard == "shared":
        definition["sources"].append(
            {**definition["sources"][0], "source_id": "roof2", "entity_id": "sensor.other_pv"}
        )
    solar.write("configuration-solar-definition.json", definition)
    original = solar.read("forecast-pv-original.json")["forecast"]
    original["configuration_version"] = "solar-definition"
    if guard == "late":
        original["issued_at"] = (START + timedelta(minutes=30)).isoformat()
    original["energies"] = [
        {
            "source_id": "roof",
            "start": (START + timedelta(hours=index)).isoformat(),
            "duration_h": 1,
            "ac_kwh": 2,
            "dc_kwh": 2.1,
        }
        for index in range(5)
    ]
    solar.write("forecast-pv-original.json", {"forecast": original})
    alternative = {
        **original,
        "version": "pv-alternative",
        "model": "solar-xgboost-production-v2",
        "energies": [{**row, "ac_kwh": 1.5} for row in original["energies"]],
    }
    solar.write("forecast-pv-alternative.json", {"forecast": alternative})
    solar.write("quality-candidates-pv-original.json", {"forecasts": ["pv-alternative"]})
    plan["input_snapshot"]["problem"]["intervals"] = [
        {"start": row["start"], "duration_h": 1} for row in original["energies"]
    ]


def _record_guard_measurements(archive, plan, guard):
    """Record the selected source's meter data and any inverter sibling."""
    pv = next(
        source for source in plan["forecast_quality_sources"] if source["entity_id"] == "sensor.pv"
    )
    values = (
        [(-1, 10), (0, 11), (1, 12), (2, 17), (3, 18), (4, 19)]
        if guard == "clipping"
        else [(-1, 10)] + [(index, 11 + index) for index in range(5)]
    )
    receipt(
        archive,
        values,
        source=pv,
        now=START + timedelta(hours=6),
    )
    if guard == "shared":
        sibling_meter = {**pv, "entity_id": "sensor.other_pv", "version": "d" * 64}
        plan["forecast_quality_sources"].append(sibling_meter)
        receipt(
            archive,
            [(-1, 20)] + [(index, 21 + index) for index in range(5)],
            source=sibling_meter,
            now=START + timedelta(hours=6),
        )


def _assert_guarded_solar_score(row, expected_mae, eligible):
    """Check that the original and alternative scores use the same eligible hours."""
    assert row["coverage"] == {"hours": 5, "measured_hours": 5, "paired_hours": len(eligible)}
    assert row["metrics"]["mae_kwh"] == (expected_mae if eligible else None)
    assert [hour["error_kwh"] for hour in row["rows"]] == [
        expected_mae if index in eligible else None for index in range(5)
    ]
    assert all(row["rows"][index]["evaluation_issue"] for index in (1, 3, 4))


@pytest.mark.parametrize("guard", ["none", "hybrid", "shared", "clipping", "late", "unavailable"])
def test_solar_feedback_excludes_only_affected_plan_hours_and_alternatives(archive, guard):
    """Only two checked unrestricted hours score. Their original/alternative MAEs are independently 1/.5 kWh."""
    from open_energy_planner.solar.curtailment import CurtailmentHistory, save_feedback
    from open_energy_planner.solar.storage import SolarStore

    plan, solar = frozen_plan(archive)
    _prepare_solar_guard(plan, solar, guard)
    _record_guard_measurements(archive, plan, guard)
    save_feedback(
        SolarStore(solar),
        None,
        CurtailmentHistory(
            "binary_sensor.roof",
            START + timedelta(hours=4),
            (
                (START, False),
                (START + timedelta(hours=1), True),
                (START + timedelta(hours=2), False),
                (START + timedelta(hours=3), None),
            ),
        ),
        START - timedelta(hours=1),
    )
    unavailable = {("roof", "sensor.pv", "binary_sensor.roof"): None}
    result = evidence(
        plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=6),
        solar_feedback=unavailable if guard == "unavailable" else None,
    )
    source = next(row for row in result["series"] if row["scope"] == "solar")
    eligible = {
        "none": [0, 2],
        "hybrid": [0, 2],
        "shared": [0, 2],
        "clipping": [0],
        "late": [2],
        "unavailable": [],
    }[guard]
    for row, expected_mae in [(source, 1), (source["alternatives"][0], 0.5)]:
        _assert_guarded_solar_score(row, expected_mae, eligible)


@pytest.mark.parametrize("partial_components", [False, True])
def test_frozen_household_device_and_pv_evidence_survives_restart_without_hindsight(
    archive, partial_components
):
    """Original 1/.4/1-kWh predictions meet later 2/.5/1-kWh readings. Their independent MAEs are 1/.1/0 kWh."""
    plan, solar = frozen_plan(archive)
    if partial_components:
        components = archive.documents.read("consumer-forecast-composite-original.json")[
            "components"
        ]
        archive.documents.write(
            "quality-components-original.json", {"selected": False, "components": components}
        )
    old_plan = deepcopy(plan)
    result = evidence(
        plan,
        _evidence_archives(
            archive,
            solar,
            measurements=HistoryArchive(SqlDocuments(archive.documents.engine, "demand")),
        ),
        START + timedelta(hours=4),
    )
    assert result["issues"] == []
    household, heat, pv = result["series"]
    assert [row["title"] for row in result["series"]] == [
        "Household consumption",
        "Heat pump",
        "South roof",
    ]
    assert household["metrics"]["mae_kwh"] == 1
    assert heat["metrics"]["mae_kwh"] == pytest.approx(0.1)
    assert pv["metrics"]["mae_kwh"] == 0
    assert heat["weather_features_used"] is True and heat["composition_selected"] is False
    assert [row["forecast_version"] for row in result["series"]] == [
        "original",
        "heat-original",
        "pv-original",
    ]
    assert plan == old_plan
    renamed = evidence(
        plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=4),
        names={"sensor.pv": "Garden extension", "sensor.heat": "Living room heat pump"},
    )
    assert [row["title"] for row in renamed["series"]] == [
        "Household consumption",
        "Living room heat pump",
        "Garden extension",
    ]
    for before, after in zip(result["series"], renamed["series"], strict=True):
        assert {key: value for key, value in before.items() if key != "title"} == {
            key: value for key, value in after.items() if key != "title"
        }
    assert plan == old_plan

    missing_solar_plan = deepcopy(plan)
    missing_solar_plan["input_snapshot"]["solar_evidence"][0]["forecast_version"] = "absent"
    missing_solar = evidence(
        missing_solar_plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=4),
    )
    assert missing_solar["series"] == [household, heat]
    assert missing_solar["issues"] == ["Original solar forecast evidence unavailable"]

    archive.documents.write("quality-components-original.json", {"selected": False})
    missing_components = evidence(
        plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=4),
    )
    assert missing_components["series"] == [household, pv]
    assert missing_components["issues"] == [
        "Original household or component forecast evidence unavailable"
    ]


def _archive_demand_refinement_evidence(archive, tasks, entity):
    """Retain original, component and residual forecasts before the operational refinement."""
    from dataclasses import replace

    from open_energy_planner.demand.calculation.model import DemandForecast, ForecastStep
    from open_energy_planner.demand.storage import DemandStore
    from open_energy_planner.demand.wire import forecast_document

    forecast = DemandForecast(
        "house-definition",
        "historical-fit",
        START - timedelta(minutes=5),
        "weekday-hour-v2",
        tuple(
            ForecastStep(START + timedelta(minutes=15 * interval_index), 0.25, 0.25)
            for interval_index in range(24)
        ),
        (),
    )
    component = replace(forecast, steps=tuple(replace(step, kwh=0.175) for step in forecast.steps))
    device = {
        "entity_id": entity,
        "weather_sensitive": False,
        "weather_features_used": False,
        "forecast": forecast_document(component),
        "baseline_forecast": forecast_document(component),
    }
    residual = replace(forecast, steps=tuple(replace(step, kwh=0.075) for step in forecast.steps))
    tasks.consumers.result = {"devices": [device], "residual_baseline": forecast_document(residual)}
    store = DemandStore(archive.documents)
    store.archive(forecast)
    archive.documents.write(
        "configuration-house-definition.json",
        {"terms": [{"entity_id": "sensor.house", "sign": 1}], "exclusions": []},
    )
    composite = replace(forecast, model="consumer-composite-v1")
    archive.documents.write(
        "consumer-forecast-" + composite.version + ".json",
        {"forecast": forecast_document(composite), "components": {"devices": [device]}},
    )
    store.archive_components(forecast, composite)
    return forecast, component


def _demand_refinement_snapshot(forecast):
    """Use the accepted original forecast version in the independent six-hour planning input."""
    from open_energy_planner.demand.basis import DemandEvidence
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    original_evidence = DemandEvidence(
        forecast.version,
        forecast.configuration_version,
        forecast.training_version,
        forecast.model,
        forecast.quality,
        forecast.excluded_devices,
    )
    problem = InstallationProblem(
        tuple(
            Interval(START + timedelta(hours=interval_index), 1, 0.2, 0, 1)
            for interval_index in range(6)
        ),
        (),
        (),
        (),
        3000,
        3000,
    )
    snapshot = InputSnapshot(
        "snapshot",
        "configuration",
        START,
        "measurement",
        "forecast",
        "prices",
        problem,
        demand_evidence=(original_evidence,),
    )
    return snapshot, original_evidence


@pytest.mark.parametrize(
    "scheduled_task", [False, True], ids=["baseline-exclusion", "appliance-task"]
)
def test_refinement_retains_original_household_and_component_archives(archive, scheduled_task):
    """Keep original 1/.7-kWh forecasts. A .83-kWh task leaves 5.17 expected kWh, while full exclusion leaves 1.8. Controlled hours stay unscored."""
    from types import SimpleNamespace

    from tests.app.appliance.test_appliances import ENTITY, service, task

    tasks = service(archive.documents.engine)
    if scheduled_task:
        task(tasks, now=START)
    forecast, component = _archive_demand_refinement_evidence(archive, tasks, ENTITY)
    snapshot, original_evidence = _demand_refinement_snapshot(forecast)
    refined_snapshot = tasks.prepare(
        snapshot,
        SimpleNamespace(),
        START,
        excluded_entities=() if scheduled_task else (ENTITY,),
    )
    assert tasks.issue is None
    assert sum(step.load_kwh for step in refined_snapshot.problem.intervals) == pytest.approx(
        5.17 if scheduled_task else 1.8
    )
    device_source = {**SOURCE, "entity_id": ENTITY, "version": "b" * 64}
    receipt(archive, [(-1, 10), (0, 12)])
    receipt(archive, [(-1, 10), (0, 10.5)], source=device_source)
    plan = {
        "plan_id": "refined-original",
        "generated_at": START.isoformat(),
        "input_snapshot": refined_snapshot.record(),
        "forecast_quality_sources": [SOURCE, device_source],
        "forecast_quality_names": {ENTITY: "Dishwasher"},
        "forecast_quality_controlled": [ENTITY],
    }
    result = evidence(
        plan,
        _evidence_archives(archive),
        START + timedelta(hours=7),
    )
    assert result["issues"] == []
    household, appliance = result["series"]
    assert refined_snapshot.demand_evidence == (original_evidence,)
    assert household["forecast_version"] == forecast.version
    assert household["rows"][0]["predicted_kwh"] == 1
    assert appliance["forecast_version"] == component.version
    assert appliance["rows"][0]["predicted_kwh"] == pytest.approx(0.7)
    assert household["rows"][0]["measured_kwh"] == 2
    assert appliance["rows"][0]["measured_kwh"] == 0.5
    assert household["metrics"]["mae_kwh"] is None
    assert appliance["metrics"]["mae_kwh"] is None


@pytest.mark.parametrize("boundary", ["hybrid", "shared", "curtailed", "clipped"])
def test_pv_meter_scores_ignore_topology_and_preserve_actual_limitations(archive, boundary):
    """Pure PV's 1-kWh prediction and actual score on hybrid/shared topology, but not curtailment or clipping."""
    plan, solar = frozen_plan(archive)
    definition = solar.read("configuration-solar-definition.json")
    if boundary == "hybrid":
        definition["inverters"][0]["hybrid"] = True
    elif boundary == "shared":
        definition["sources"].append(
            {**definition["sources"][0], "source_id": "garage", "entity_id": "sensor.garage_pv"}
        )
        sibling_meter = {
            **plan["forecast_quality_sources"][-1],
            "entity_id": "sensor.garage_pv",
            "version": "d" * 64,
        }
        plan["forecast_quality_sources"].append(sibling_meter)
        receipt(archive, [(-1, 20), (0, 21)], source=sibling_meter)
    elif boundary == "curtailed":
        from open_energy_planner.solar.curtailment import CurtailmentHistory, save_feedback
        from open_energy_planner.solar.storage import SolarStore

        definition["sources"][0].update(
            can_curtail=True,
            curtailment_entity_id="binary_sensor.confirmed",
            capacity_w=5000,
            orientation="south",
        )
        save_feedback(
            SolarStore(solar),
            None,
            CurtailmentHistory(
                "binary_sensor.confirmed", START + timedelta(hours=1), ((START, True),)
            ),
            START - timedelta(hours=1),
        )
    else:
        definition["inverters"][0]["ac_limit_w"] = 1000
    solar.write("configuration-solar-definition.json", definition)
    result = evidence(
        plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=4),
    )
    pv = next(row for row in result["series"] if row["id"] == "roof")
    assert pv["rows"][0]["measured_kwh"] == 1
    comparable = boundary in ("hybrid", "shared")
    assert pv["coverage"]["paired_hours"] == (1 if comparable else 0)
    assert pv["metrics"]["mae_kwh"] == (0 if comparable else None)


@pytest.mark.parametrize(
    "case,expected_pairs",
    [
        ("shared_limit", 0),
        ("shared_below", 1),
        ("missing_sibling", 0),
        ("dc", 1),
        ("independent", 1),
    ],
)
def test_shared_ac_clipping_limits_original_and_alternative_accuracy(archive, case, expected_pairs):
    """Two disjoint AC meters totaling 5 kWh fill 5 kW. Their individual 2.5-kWh readings stay visible but cannot prove accuracy."""
    plan, solar = frozen_plan(archive)
    definition = solar.read("configuration-solar-definition.json")
    sibling = {**definition["sources"][0], "source_id": "other", "entity_id": "sensor.pv_other"}
    if case == "independent":
        sibling["inverter_id"] = "other-inverter"
        definition["inverters"].append(
            {"inverter_id": "other-inverter", "ac_limit_w": 5000, "hybrid": False}
        )
    if case == "dc":
        definition["sources"][0]["measurement_boundary"] = "dc"
    definition["sources"].append(sibling)
    solar.write("configuration-solar-definition.json", definition)
    actual_kwh = 2.4 if case == "shared_below" else 2.5
    source = plan["forecast_quality_sources"][-1]
    receipt(
        archive, [(-1, 10), (0, 10 + actual_kwh)], source=source, now=START + timedelta(hours=5)
    )
    if case != "missing_sibling":
        sibling_meter = {**source, "entity_id": "sensor.pv_other", "version": "d" * 64}
        plan["forecast_quality_sources"].append(sibling_meter)
        receipt(archive, [(-1, 10), (0, 10 + actual_kwh)], source=sibling_meter)
    original = solar.read("forecast-pv-original.json")["forecast"]
    original["configuration_version"] = "solar-definition"
    solar.write("forecast-pv-original.json", {"forecast": original})
    alternative = {**original, "version": "pv-alternative", "model": "solar-xgboost-production-v2"}
    solar.write("forecast-pv-alternative.json", {"forecast": alternative})
    solar.write("quality-candidates-pv-original.json", {"forecasts": ["pv-alternative"]})
    result = evidence(
        plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=4),
    )
    source_view = next(row for row in result["series"] if row["id"] == "roof")
    for candidate in (source_view, source_view["alternatives"][0]):
        assert candidate["coverage"]["paired_hours"] == expected_pairs
        assert candidate["rows"][0]["measured_kwh"] == pytest.approx(actual_kwh)
        assert (candidate["metrics"]["mae_kwh"] is not None) == bool(expected_pairs)
        if not expected_pairs:
            assert candidate["rows"][0]["evaluation_issue"]


@pytest.mark.parametrize("wrong_version", [False, True])
def test_solar_candidate_archive_is_shared_and_bound_to_its_reference(archive, wrong_version):
    """One archived candidate must keep each panel's own model and measurement boundary."""
    plan, solar = frozen_plan(archive)
    configuration = solar.read("configuration-solar-definition.json")
    configuration["sources"].append(
        {
            **configuration["sources"][0],
            "source_id": "garage",
            "entity_id": "sensor.garage_pv",
            "measurement_boundary": "dc",
        }
    )
    solar.write("configuration-solar-definition.json", configuration)
    source = {
        **plan["forecast_quality_sources"][-1],
        "entity_id": "sensor.garage_pv",
        "version": "d" * 64,
    }
    plan["forecast_quality_sources"].append(source)
    receipt(archive, [(-1, 10), (0, 10.8)], source=source)
    plan["input_snapshot"]["solar_evidence"][0]["source_ids"].append("garage")
    original = solar.read("forecast-pv-original.json")["forecast"]
    original["configuration_version"] = "solar-definition"
    original["energies"] += [{**row, "source_id": "garage"} for row in original["energies"]]
    solar.write("forecast-pv-original.json", {"forecast": original})
    candidate = {
        **original,
        "version": "different-archive-version" if wrong_version else "pv-candidate",
        "model": "retained-fallback-model",
        "energies": [{**row, "ac_kwh": 0.125, "dc_kwh": 0.2} for row in original["energies"]],
    }
    paths = {
        "quality-candidates-pv-original.json": {"forecasts": [{"version": "pv-candidate"}]},
        "forecast-pv-candidate.json": {"forecast": candidate},
        "quality-source-models-pv-candidate.json": {
            "roof": "retained-roof-model",
            "garage": "retained-garage-model",
        },
    }
    for name, body in paths.items():
        solar.write(name, body)

    reads = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        """Measure reads of the shared retained candidates, excluding other documents."""
        if not statement.lstrip().upper().startswith("SELECT"):
            return
        values = parameters.values() if isinstance(parameters, dict) else parameters
        reads.extend(value for value in values if isinstance(value, str) and value in paths)

    event.listen(solar.engine, "before_cursor_execute", capture)
    try:
        result = evidence(
            plan,
            _evidence_archives(archive, solar),
            START + timedelta(hours=4),
        )
    finally:
        event.remove(solar.engine, "before_cursor_execute", capture)

    roof, garage = [row for row in result["series"] if row["scope"] == "solar"]
    assert result["issues"] == []
    assert [roof["forecast_version"], garage["forecast_version"]] == ["pv-original"] * 2
    if wrong_version:
        assert roof["alternatives"] == garage["alternatives"] == []
    else:
        (ac,), (dc,) = roof["alternatives"], garage["alternatives"]
        assert (ac["model"], dc["model"]) == ("retained-roof-model", "retained-garage-model")
        assert ac["rows"][0]["predicted_kwh"] == pytest.approx(0.5)
        assert dc["rows"][0]["predicted_kwh"] == pytest.approx(0.8)
        assert ac["rows"][0]["measured_kwh"] == pytest.approx(1.0)
        assert dc["rows"][0]["measured_kwh"] == pytest.approx(0.8)
        assert sorted(reads) == sorted(paths)


def test_controlled_load_timing_never_claims_forecast_error_or_measured_savings(archive):
    """EMS-controlled heat-pump timing cannot score a historical behaviour forecast. Independent PV accuracy remains valid."""
    plan, solar = frozen_plan(archive)
    plan["forecast_quality_controlled"] = ["sensor.heat"]
    result = evidence(
        plan,
        _evidence_archives(archive, solar),
        START + timedelta(hours=4),
    )
    assert [row["coverage"]["paired_hours"] for row in result["series"]] == [0, 0, 1]
    assert "savings" not in result


def test_failed_daily_pointer_rolls_back_new_block_and_keeps_retry_pending(archive, monkeypatch):
    """A pointer-write outage retains old 1-kWh actuals and does not acknowledge the replacement 2-kWh receipt."""
    receipt(archive, [(-1, 10), (0, 11)])
    now = START + timedelta(hours=5)
    pending = archive.request(now, [SOURCE])
    original_write = archive.documents.write

    def reject_pointer(name, value):
        """Fail after immutable inserts but before activating the source/day pointer."""
        if name.startswith("quality-history-"):
            raise OSError("fixture pointer outage")
        original_write(name, value)

    monkeypatch.setattr(archive.documents, "write", reject_pointer)
    with pytest.raises(OSError):
        archive.receive(
            pending,
            {
                "request_version": pending["version"],
                "entity_id": "sensor.house",
                "unit": "kWh",
                "hours": [
                    [(START - timedelta(hours=1)).timestamp(), 10, 10],
                    [START.timestamp(), 12, 12],
                ],
            },
            now,
        )
    assert archive.read(SOURCE, START, START + timedelta(hours=1))[0] == {START: 1}
    assert archive.request(now, [SOURCE]) == pending


def _complete_history_body(pending, energy_per_hour):
    """Build a bounded complete Recorder response with an independent hourly delta."""
    start, end = (datetime.fromisoformat(pending[key]) for key in ("start", "end"))
    count = int((end - start).total_seconds() // 3600)
    return {
        "request_version": pending["version"],
        "entity_id": SOURCE["entity_id"],
        "unit": "kWh",
        "hours": [
            [
                (start + timedelta(hours=index)).timestamp(),
                100 + energy_per_hour * index,
                100 + energy_per_hour * index,
            ]
            for index in range(count)
        ],
    }


def _quality_payloads(archive):
    """Read the actual stored payload bytes without reserializing retained evidence."""
    from sqlalchemy import select

    from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS

    with archive.documents.engine.connect() as connection:
        return dict(
            connection.execute(
                select(DOCUMENTS.c.name, DOCUMENTS.c.payload).where(
                    DOCUMENTS.c.namespace == "demand", DOCUMENTS.c.name.like("quality-%")
                )
            ).all()
        )


def test_replacing_history_batches_day_reads_and_rolls_back_every_pointer(archive, monkeypatch):
    """A four-day correction reads bounded evidence and never partially changes the visible series."""
    from tests.database.support.query_evidence import executed_sql

    now = START + timedelta(minutes=10)
    original = archive.request(now, [SOURCE])
    archive.receive(original, _complete_history_body(original, 1), now)
    retained = _quality_payloads(archive)
    assert sum(name.startswith("quality-history-") for name in retained) == 4
    next_now = now + timedelta(hours=1)
    pending = archive.request(next_now, [SOURCE])
    corrected = _complete_history_body(pending, 2)
    assert len(corrected["hours"]) == 73
    writes = []
    write = archive.documents.write

    def fail_after_two_pointers(name, value):
        """Install two pointers inside the transaction before forcing its rollback."""
        write(name, value)
        if name.startswith("quality-history-"):
            writes.append(name)
            if len(writes) == 2:
                raise OSError("fixture correction outage")

    with monkeypatch.context() as patch:
        patch.setattr(archive.documents, "write", fail_after_two_pointers)
        with pytest.raises(OSError, match="fixture correction outage"):
            archive.receive(pending, corrected, next_now)
    assert len(writes) == 2
    assert _quality_payloads(archive) == retained
    assert archive.request(next_now, [SOURCE]) == pending

    with executed_sql(archive.documents.engine) as statements:
        archive.receive(pending, corrected, next_now)
    lookups = [
        statement
        for statement in statements
        if statement.lower().startswith(
            ("select oep_documents.name", "select oep_documents.payload")
        )
    ]
    assert len(lookups) <= 6  # Prior pointers, prior blocks and at most one new block per day.
    updated = _quality_payloads(archive)
    assert all(
        updated[name] == value
        for name, value in retained.items()
        if not name.startswith("quality-history-")
    )
    assert archive.read(SOURCE, START, START + timedelta(hours=1))[0] == {START: 2}


def test_old_plans_without_frozen_source_bindings_are_explicitly_unavailable(archive):
    """Existing history is preserved. Newly configured sources must never be attached to an older plan retroactively."""
    result = evidence(
        {"plan_id": "old", "generated_at": START.isoformat()},
        _evidence_archives(archive),
        START,
    )
    assert result["series"] == []
    assert "predates" in result["issues"][0]


def test_quality_api_requires_authentication_and_preserves_original_plan(tmp_path):
    """Reading a legacy original plan reports unavailable evidence without rewriting it or allowing anonymous access."""
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.app import create_app
    from tests.frontend.browser.savings_fixture import seed

    seed(tmp_path)

    async def scenario():
        """Use actual app authorization and immutable archive reads, without activating a solver or a new model."""
        token = "forecast-quality-test-0123456789"
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            headers = {"Authorization": "Bearer " + token}
            path = "/v1/forecast-quality/browser-original-plan"
            assert (await client.get(path)).status == 401
            assert (await client.post("/v1/forecast-quality/history", json=[])).status == 401
            original = await (
                await client.get("/v1/plans/browser-original-plan", headers=headers)
            ).json()
            response = await client.get(path, headers=headers)
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            result = await response.json()
            assert result["series"] == []
            assert result["issues"]
            assert result["current_models"]
            assert (await client.get("/v1/forecast-quality/missing", headers=headers)).status == 404
            assert (
                await client.post("/v1/forecast-quality/history", json=[], headers=headers)
            ).status == 400
            assert (
                await client.post("/v1/forecast-quality/history", json={}, headers=headers)
            ).status == 409
            assert (
                await (await client.get("/v1/plans/browser-original-plan", headers=headers)).json()
                == original
            )

    asyncio.run(scenario())


def test_original_component_reference_is_immutable_and_per_source_active_model_is_specific(
    tmp_path,
):
    """A household issue cannot acquire a later device forecast. A calibrated roof must not relabel a physical garage."""
    from types import SimpleNamespace

    from open_energy_planner.demand.storage import DemandStore
    from open_energy_planner.solar.runtime import SolarRuntime
    from open_energy_planner.solar.storage import SolarStore

    engine = create_engine("sqlite://")
    SCHEMA.create_all(engine)
    try:
        store = DemandStore(SqlDocuments(engine, "demand"))
        household = SimpleNamespace(version="a" * 64, model="weekday-hour-v2")
        composite = SimpleNamespace(version="b" * 64)
        store.archive_components(household, composite)
        store.archive_components(household, composite)
        with pytest.raises(ValueError, match="archive differs"):
            store.archive_components(household, SimpleNamespace(version="c" * 64))
        assert store.documents.read(f"quality-components-{household.version}.json") == {
            "version": composite.version,
            "selected": False,
        }
        runtime = SolarRuntime(SolarStore(SqlDocuments(engine, "solar")))
        runtime.baseline = SimpleNamespace(model="pvwatts-v1")
        runtime.source_selection = {"roof": {"model": "pvwatts-calibrated-v2"}}
        assert runtime.active_model("roof") == "pvwatts-calibrated-v2"
        assert runtime.active_model("garage") == "pvwatts-v1"
    finally:
        engine.dispose()


def test_midnight_correction_cannot_mix_old_and_new_cumulative_pointer_versions(
    archive, monkeypatch
):
    """A +100 kWh cumulative-baseline correction between block reads must keep all three hourly deltas at 1 kWh, never 101."""
    original = [(10, 10), (11, 11), (12, 12), (13, 13)]
    captured_at = START + timedelta(hours=15)
    receipt(archive, original, now=captured_at)
    read = archive.documents.read
    corrected = False

    def change_between_blocks(name):
        """Commit a real correction after the first old immutable block has been read."""
        nonlocal corrected
        value = read(name)
        if name.startswith("quality-block-") and not corrected:
            corrected = True
            receipt(
                archive,
                [(offset, total + 100) for offset, total in original],
                now=START + timedelta(hours=16),
            )
        return value

    monkeypatch.setattr(archive.documents, "read", change_between_blocks)
    values, received_at = archive.read(
        SOURCE, START + timedelta(hours=11), START + timedelta(hours=14)
    )
    assert corrected
    assert values == {START + timedelta(hours=offset): 1 for offset in (11, 12, 13)}
    assert received_at == captured_at.isoformat()
    assert (
        archive.read(SOURCE, START + timedelta(hours=11), START + timedelta(hours=14))[0] == values
    )


def test_satellite_cache_survives_restart_and_preserves_receipts_on_failure(archive):
    """Concurrent reads share one fetch, restart reuses it, and failed refresh retains the exact earlier hours."""
    from open_energy_planner.forecast_quality.radiation import RadiationArchive
    from open_energy_planner.weather.satellite import RadiationHour

    class Source:
        """Count independent typed observations and simulate a later network outage."""

        calls = 0
        fail = False

        async def read(self, location, start, end, now):
            """Return a real zero and a missing hour without manufacturing complete coverage."""
            self.calls += 1
            if self.fail:
                raise OSError("private-provider-error")
            await asyncio.sleep(0)
            return (RadiationHour(start, 0), RadiationHour(start + timedelta(hours=2), 450))

    async def scenario():
        """Use real database writes off the event loop and fresh archive instances after restart."""
        documents = SqlDocuments(archive.documents.engine, "solar")
        service = RadiationArchive(documents)
        service.source = Source()
        now = START + timedelta(hours=4)
        end = START + timedelta(days=1)
        location = {"latitude": 52.52, "longitude": 13.41}
        results = await asyncio.gather(*(service.read(location, START, end, now) for _ in range(3)))
        assert service.source.calls == 1
        assert all(result == results[0] for result in results)
        retained, issue = results[0]
        assert issue is None
        assert retained["hours"] == [
            {"start": START.isoformat(), "ghi": 0},
            {"start": (START + timedelta(hours=2)).isoformat(), "ghi": 450},
        ]
        restarted = RadiationArchive(documents)
        restarted.source = service.source
        assert await restarted.read(location, START, end, now + timedelta(minutes=9)) == results[0]
        restarted.source.fail = True
        failed, issue = await restarted.read(location, START, end, now + timedelta(minutes=10))
        assert failed == retained
        assert "refresh failed" in issue
        assert "private-provider-error" not in issue
        assert restarted.source.calls == 2
        await restarted.read(location, START, end, now + timedelta(minutes=11))
        assert restarted.source.calls == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("other_key", ["site", "day"])
def test_satellite_failure_backoff_is_independent_for_each_site_and_day(archive, other_key):
    """Alternating unavailable keys must not repeat provider timeouts before each retry deadline."""
    from open_energy_planner.forecast_quality.radiation import RadiationArchive
    from open_energy_planner.weather.satellite import RadiationHour

    class Source:
        calls = 0
        fail = True

        async def read(self, location, start, end, now):
            self.calls += 1
            if self.fail:
                raise TimeoutError("private-provider-timeout")
            return (RadiationHour(start, 100),)

    async def scenario():
        service = RadiationArchive(SqlDocuments(archive.documents.engine, "solar"))
        service.source = Source()
        location = {"latitude": 52.52, "longitude": 13.41}
        other_location = {**location, "latitude": 53.0} if other_key == "site" else location
        other_start = START + timedelta(days=1) if other_key == "day" else START
        requests = [(location, START), (other_location, other_start)]
        now = START + timedelta(days=2)
        for instant in (now, now + timedelta(minutes=9, seconds=59)):
            for site, start in requests:
                cached, issue = await service.read(site, start, start + timedelta(days=1), instant)
                assert cached == {} and "refresh failed" in issue
                assert "private-provider-timeout" not in issue
        assert service.source.calls == 2
        service.source.fail = False
        for site, start in requests:
            receipt, issue = await service.read(
                site, start, start + timedelta(days=1), now + timedelta(minutes=10)
            )
            assert issue is None and receipt["hours"] == [{"start": start.isoformat(), "ghi": 100}]
            assert await service.read(
                site, start, start + timedelta(days=1), now + timedelta(minutes=11)
            ) == (receipt, None)
        assert service.source.calls == 4

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "timestamp",
    [
        {},
        {"received_at": None},
        {"received_at": "bad-time"},
        {"received_at": "2026-10-26T00:00:00"},
    ],
)
def test_satellite_corrupt_pointer_recovers_without_rewriting_receipts(archive, timestamp):
    """Invalid pointer timestamps permit bounded recovery and never overwrite immutable history."""
    from open_energy_planner.forecast_quality.radiation import RadiationArchive
    from open_energy_planner.solar.calculation.model import version
    from open_energy_planner.weather.satellite import RadiationHour

    class Source:
        calls = 0
        fail = False

        async def read(self, location, start, end, now):
            self.calls += 1
            if self.fail:
                raise OSError("provider unavailable")
            return (RadiationHour(start, self.calls * 100),)

    async def scenario():
        documents = SqlDocuments(archive.documents.engine, "solar")
        service = RadiationArchive(documents)
        service.source = Source()
        location = {"latitude": 52.52, "longitude": 13.41}
        end, now = START + timedelta(days=1), START + timedelta(hours=4)
        original, _issue = await service.read(location, START, end, now)
        key = (
            "quality-satellite-"
            + version(
                {
                    "location": location,
                    "start": START.isoformat(),
                    "end": end.isoformat(),
                    "dataset": "dwd_sis_europe_africa_v4",
                }
            )
            + ".json"
        )
        original_name = "quality-satellite-receipt-" + version(original) + ".json"
        damaged = {name: value for name, value in original.items() if name != "received_at"}
        documents.write(key, {**damaged, **timestamp})
        service.source.fail = True
        unavailable, issue = await service.read(location, START, end, now + timedelta(minutes=1))
        assert unavailable == {} and "refresh failed" in issue
        assert documents.read(original_name) == original
        assert service.source.calls == 2
        service.source.fail = False
        await service.read(location, START, end, now + timedelta(minutes=10))
        assert service.source.calls == 2
        recovered, issue = await service.read(location, START, end, now + timedelta(minutes=11))
        assert issue is None and recovered["hours"] == [{"start": START.isoformat(), "ghi": 300}]
        assert documents.read(key) == recovered
        assert documents.read(original_name) == original
        assert (
            documents.read("quality-satellite-receipt-" + version(recovered) + ".json") == recovered
        )
        assert service.source.calls == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("other_key", ["site", "day"])
def test_satellite_pending_refresh_does_not_block_another_cached_key(archive, other_key):
    """Hold provider I/O explicitly while another cache hit completes and same-key readers share the fetch."""
    from open_energy_planner.forecast_quality.radiation import RadiationArchive
    from open_energy_planner.weather.satellite import RadiationHour

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class Source:
            calls = 0
            hold = False

            async def read(self, location, start, end, now):
                self.calls += 1
                if self.hold:
                    entered.set()
                    await release.wait()
                return (RadiationHour(start, 0),)

        service = RadiationArchive(SqlDocuments(archive.documents.engine, "solar"))
        service.source = Source()
        location = {"latitude": 52.52, "longitude": 13.41}
        other_location = {**location, "latitude": 53.0} if other_key == "site" else location
        other_start = START + timedelta(days=1) if other_key == "day" else START
        now = START + timedelta(days=2)
        cached = await service.read(
            other_location, other_start, other_start + timedelta(days=1), now
        )
        service.source.hold = True
        pending = asyncio.create_task(service.read(location, START, START + timedelta(days=1), now))
        await asyncio.wait_for(entered.wait(), 3)
        same_key = asyncio.create_task(
            service.read(location, START, START + timedelta(days=1), now)
        )
        try:
            assert (
                await asyncio.wait_for(
                    service.read(other_location, other_start, other_start + timedelta(days=1), now),
                    1,
                )
                == cached
            )
            assert service.source.calls == 2
        finally:
            release.set()
            results = await asyncio.gather(pending, same_key)
        assert results[0] == results[1]
        assert service.source.calls == 2

    asyncio.run(scenario())


def test_satellite_empty_receipts_never_announce_recovery(archive, caplog):
    """Empty fresh, cached and stale receipts remain unavailable until a real zero observation recovers."""
    import logging

    from open_energy_planner.forecast_quality.radiation import RadiationArchive
    from open_energy_planner.solar.calculation.model import version
    from open_energy_planner.weather.satellite import RadiationHour

    async def verify_unusable_receipts(service, location, end, now):
        """Keep failed, fresh-empty, cached-empty and stale receipts unavailable."""
        _missing, issue = await service.read(location, START, end, now)
        assert issue and not service.status.has_succeeded
        service.source.mode = "empty"
        empty, issue = await service.read(location, START, end, now + timedelta(minutes=10))
        assert empty["hours"] == [] and "unavailable" in issue
        assert not service.status.has_succeeded
        assert await service.read(
            location, START, end, now + timedelta(minutes=19, seconds=59)
        ) == (empty, issue)
        assert service.source.calls == 2
        refreshed, issue = await service.read(location, START, end, now + timedelta(minutes=20))
        assert refreshed["hours"] == [] and "unavailable" in issue
        assert not service.status.has_succeeded
        service.source.mode = "failure"
        stale, issue = await service.read(location, START, end, now + timedelta(minutes=30))
        assert stale == refreshed and "refresh failed" in issue
        assert not service.status.has_succeeded
        assert not any(
            "ready." in record.message or "recovered." in record.message
            for record in caplog.records
        )
        return empty, refreshed

    async def scenario():
        class Source:
            calls = 0
            mode = "failure"

            async def read(self, location, start, end, now):
                self.calls += 1
                if self.mode == "failure":
                    raise OSError("provider unavailable")
                return (RadiationHour(start, 0),) if self.mode == "observed" else ()

        documents = SqlDocuments(archive.documents.engine, "solar")
        service = RadiationArchive(documents)
        service.source = Source()
        location = {"latitude": 52.52, "longitude": 13.41}
        end, now = START + timedelta(days=1), START + timedelta(days=2)
        empty, refreshed = await verify_unusable_receipts(service, location, end, now)
        service.source.mode = "observed"
        recovered, issue = await service.read(location, START, end, now + timedelta(minutes=40))
        assert issue is None and recovered["hours"] == [{"start": START.isoformat(), "ghi": 0}]
        assert service.status.has_succeeded
        for receipt in (empty, refreshed, recovered):
            assert (
                documents.read("quality-satellite-receipt-" + version(receipt) + ".json") == receipt
            )
        assert sum("recovered." in record.message for record in caplog.records) == 1
        service.source.mode = "empty"
        later, issue = await service.read(location, START, end, now + timedelta(minutes=50))
        assert later["hours"] == [] and "unavailable" in issue
        assert sum("recovered." in record.message for record in caplog.records) == 1

    with caplog.at_level(logging.DEBUG, logger="open_energy_planner.forecast_quality.radiation"):
        asyncio.run(scenario())


def test_original_radiation_uses_frozen_manifest_not_newer_weather(archive):
    """A changed weather block cannot replace the original values or admit evidence received after issuance."""
    from open_energy_planner.forecast_quality.radiation import original_radiation
    from open_energy_planner.storage.series import SeriesArchive

    store = SeriesArchive(SqlDocuments(archive.documents.engine, "weather"))
    rows = [
        {
            "start": (START + timedelta(hours=index)).isoformat(),
            "ghi": value,
            "received_at": (
                START - timedelta(minutes=5) if index < 2 else START + timedelta(minutes=1)
            ).isoformat(),
        }
        for index, value in enumerate((100, 130, 200))
    ]
    store.archive_series("weather", "original", rows)
    store.archive_series("weather", "new", [{**row, "ghi": 999} for row in rows])
    forecast = {"weather_version": "original", "issued_at": START.isoformat()}
    expected = {START: 100, START + timedelta(hours=1): 130}
    end = START + timedelta(hours=3)
    assert original_radiation(store.documents, forecast, START, end) == expected
    restored = SqlDocuments(archive.documents.engine, "weather")
    assert original_radiation(restored, forecast, START, end) == expected


def test_daily_candidates_keep_cutoff_configuration_and_complete_day_eligibility(archive):
    """An original 24-kWh day and 12-kWh candidate share 30 measured kWh. Later/configuration-mismatched models stay excluded."""
    from open_energy_planner.forecast_quality.evidence import alternatives

    _daily, record, now, _context = daily_fixture(archive)
    documents = archive.documents
    original = documents.read("forecast-daily-original.json")["forecast"]
    original["configuration_version"] = "daily-house"
    documents.write("forecast-daily-original.json", {"forecast": original})
    candidate = {
        **original,
        "version": "candidate",
        "model": "ridge-v2",
        "steps": [{**step, "kwh": 0.125} for step in original["steps"]],
    }
    documents.write("forecast-candidate.json", {"forecast": candidate})
    later = {**candidate, "version": "later", "issued_at": now.isoformat()}
    documents.write("forecast-later.json", {"forecast": later})
    other = {**candidate, "version": "other", "configuration_version": "different-house"}
    documents.write("forecast-other.json", {"forecast": other})
    documents.write(
        "quality-candidates-daily-original.json",
        {
            "forecasts": [
                {"version": name, "model": "ridge-v2"} for name in ("candidate", "later", "other")
            ]
        },
    )
    result = daily_evidence(
        record,
        _evidence_archives(archive),
        now,
    )
    household = result["series"][0]
    assert household["daily"]["error_kwh"] == -6
    assert len(household["alternatives"]) == 1
    retained = household["alternatives"][0]
    assert retained["daily"]["predicted_kwh"] == 12
    assert retained["daily"]["measured_kwh"] == 30
    assert retained["daily"]["error_kwh"] == -18
    assert retained["metrics"]["mae_kwh"] == 0.75
    incomplete = daily_evidence(
        record,
        _evidence_archives(archive),
        now - timedelta(hours=1),
    )
    assert incomplete["series"][0]["alternatives"][0]["daily"]["error_kwh"] is None
    assert incomplete["series"][0]["alternatives"][0]["metrics"]["mae_kwh"] is None
    assert (
        alternatives(
            documents,
            {**original, "version": "missing"},
            ForecastComparison("household", "Home", {}, (START, now), now),
        )
        == []
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        {},
        {"received_at": None},
        {"received_at": "bad-time"},
        {"received_at": "2026-10-26T00:00:00"},
    ],
)
def test_solar_day_api_combines_original_weather_and_independent_satellite_cache(
    tmp_path, timestamp
):
    """Real authenticated HTTP joins frozen GHI and typed observations without changing the energy comparison."""
    from contextlib import asynccontextmanager

    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.app import create_app
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from open_energy_planner.storage.series import SeriesArchive
    from open_energy_planner.weather.satellite import RadiationHour
    from tests.ha_contract.support.metadata import setup_metadata

    repository = SqlPlanRepository(tmp_path)
    history = HistoryArchive(SqlDocuments(repository.engine, "demand"))
    plan, solar_documents = frozen_plan(history)
    start, end = day_window("2026-10-26", "Europe/Amsterdam")
    forecast = solar_documents.read("forecast-pv-original.json")["forecast"]
    forecast.update(
        configuration_version="solar-definition",
        weather_version="frozen-weather",
        location={
            "latitude": 52.52,
            "longitude": 13.41,
            "timezone": "Europe/Amsterdam",
            "elevation": 30,
        },
        issued_at=(start - timedelta(minutes=5)).isoformat(),
    )
    solar_documents.write("forecast-pv-original.json", {"forecast": forecast})
    SeriesArchive(SqlDocuments(repository.engine, "weather")).archive_series(
        "weather",
        "frozen-weather",
        [{"start": start.isoformat(), "ghi": 100, "received_at": forecast["issued_at"]}],
    )
    context = {
        "forecast_quality_sources": plan["forecast_quality_sources"],
        "forecast_quality_names": {},
        "comparison_names": {"roof": "South roof"},
        "input_snapshot": {
            "demand_evidence": [],
            "solar_evidence": [
                {**plan["input_snapshot"]["solar_evidence"][0], "issued_at": forecast["issued_at"]}
            ],
        },
    }
    daily = DailyForecastArchive(history.documents)
    daily.observe(start - timedelta(seconds=3), "Europe/Amsterdam", context)
    daily.observe(start + timedelta(seconds=2), "Europe/Amsterdam", context)
    repository.close()

    class Source:
        """Provide independently observed hours and count actual provider calls."""

        calls = 0
        empty = False

        async def read(self, location, requested_start, requested_end, now):
            """Return a zero, a gap and a later observation on the exact requested local day."""
            self.calls += 1
            assert (requested_start, requested_end) == (start, end)
            assert location["latitude"] == 52.52
            if self.empty:
                return ()
            return (RadiationHour(start, 0), RadiationHour(start + timedelta(hours=2), 300))

    source = Source()

    @asynccontextmanager
    async def factory():
        """Inject only provider I/O while preserving real HTTP, projection and storage."""
        yield source

    async def mcp_hourly(client, token):
        """Read one selected solar source through the public MCP HTTP shape."""
        async with client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_forecast_quality",
                    "arguments": {"day": "2026-10-26", "source_id": "roof"},
                },
            },
        ) as response:
            assert response.status == 200
            result = (await response.json())["result"]["structuredContent"]
        assert len(result["sources"]) == 1
        return result["sources"][0]

    def energy_hours(rows):
        """Project the compared hour boundaries and energy independently of radiation."""
        fields = ("start", "end", "predicted_kwh", "measured_kwh")
        return [tuple(row[field] for field in fields) for row in rows]

    def assert_hourly_forecast(hourly, roof):
        """Match every production hour while preserving real zeroes and irradiance gaps."""
        assert [row["satellite_w_m2"] for row in hourly["hours"][:3]] == [0, None, 300]
        assert hourly["hours"][0]["forecast_w_m2"] == 100
        assert energy_hours(hourly["hours"]) == energy_hours(roof["rows"])
        assert hourly["irradiance"]["observed_hours"] == 2
        assert "weather_location" not in hourly

    async def verify_satellite_recovery(client, path, headers, roof, reference):
        """Keep energy evidence when the retained satellite payload corrupts or expires."""
        from open_energy_planner.solar.calculation.model import version

        documents = SqlDocuments(repository.engine, "weather")
        key = (
            "quality-satellite-"
            + version(
                {
                    "location": forecast["location"],
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "dataset": "dwd_sis_europe_africa_v4",
                }
            )
            + ".json"
        )
        saved = documents.read(key)
        documents.write(key, {**saved, "hours": [{"start": "corrupt-time", "ghi": 300}]})
        degraded_response = await client.get(path, headers=headers)
        assert degraded_response.status == 200
        degraded = (await degraded_response.json())["series"][0]
        assert "Satellite archive unavailable" in degraded["radiation"]["issue"]
        assert degraded["rows"] == roof["rows"]
        assert degraded["daily"] == roof["daily"]
        damaged = {name: value for name, value in saved.items() if name != "received_at"}
        documents.write(key, {**damaged, **timestamp})
        recovered_response = await client.get(path, headers=headers)
        assert recovered_response.status == 200
        recovered = (await recovered_response.json())["series"][0]
        assert recovered["radiation"]["issue"] is None
        assert recovered["radiation"]["rows"] == reference["rows"]
        assert recovered["rows"] == roof["rows"]
        assert recovered["daily"] == roof["daily"]
        assert source.calls == 2
        return documents, key, saved

    async def verify_optional_mcp_radiation(client, read_token, roof, storage):
        """Malformed retained JSON cannot hide accepted energy evidence or contact the provider."""
        documents, key, _saved = storage
        retained = documents.read(key)
        calls = source.calls
        expected = energy_hours(roof["rows"])
        assert any(pv is not None and actual is not None for _, _, pv, actual in expected)
        try:
            for malformed in (["damaged"], 7, None):
                documents.write(key, malformed)
                result = await mcp_hourly(client, read_token)
                assert "Satellite archive unavailable" in result["irradiance"]["issue"]
                assert all(row["satellite_w_m2"] is None for row in result["hours"])
                assert energy_hours(result["hours"]) == expected
            assert source.calls == calls
        finally:
            documents.write(key, retained)

    async def verify_empty_satellite_receipt(client, path, headers, roof, reference, storage):
        """Cache an empty receipt and restore coverage without changing forecast scores."""
        documents, key, saved = storage
        source.empty = True
        documents.write(key, {**saved, "received_at": start.isoformat()})
        unavailable_response = await client.get(path, headers=headers)
        assert unavailable_response.status == 200
        unavailable = (await unavailable_response.json())["series"][0]
        assert "unavailable" in unavailable["radiation"]["issue"]
        assert unavailable["radiation"]["observed_hours"] == 0
        assert unavailable["rows"] == roof["rows"]
        assert unavailable["daily"] == roof["daily"]
        empty_cached = (await (await client.get(path, headers=headers)).json())["series"][0]
        assert "unavailable" in empty_cached["radiation"]["issue"]
        assert empty_cached["rows"] == roof["rows"]
        assert empty_cached["daily"] == roof["daily"]
        assert source.calls == 3
        source.empty = False
        empty_receipt = documents.read(key)
        documents.write(key, {**empty_receipt, "received_at": start.isoformat()})
        restored = (await (await client.get(path, headers=headers)).json())["series"][0]
        assert restored["radiation"]["issue"] is None
        assert restored["radiation"]["rows"] == reference["rows"]
        assert restored["rows"] == roof["rows"]
        assert restored["daily"] == roof["daily"]
        assert source.calls == 4

    async def scenario():
        """Verify authentication, real archived joins, cache reuse and restart on the app-owned database."""
        token = "satellite-quality-test-0123456789"
        headers = {"Authorization": "Bearer " + token}
        for restart in range(2):
            async with TestClient(
                TestServer(
                    create_app(tmp_path, token, source="home_assistant", satellite_factory=factory)
                )
            ) as client:
                path = "/v1/forecast-quality/days/2026-10-26"
                assert (await client.get(path)).status == 401
                assert source.calls == (0 if restart == 0 else 4)
                assert (
                    await client.post("/v1/ha/catalogue", headers=headers, json=setup_metadata())
                ).status == 200
                async with client.post("/v1/mcp-access", headers=headers, json={}) as response:
                    assert response.status == 200
                    read_token = (await response.json())["token"]
                if restart == 0:
                    uncached = await mcp_hourly(client, read_token)
                    assert source.calls == 0
                    assert uncached["hours"][0]["forecast_w_m2"] == 100
                    assert uncached["hours"][0]["satellite_w_m2"] is None
                    assert "No retained satellite" in uncached["irradiance"]["issue"]
                response = await client.get(path, headers=headers)
                assert response.status == 200
                data = await response.json()
                roof = data["series"][0]
                assert roof["forecast_version"] == "pv-original"
                assert "weather_location" not in roof
                reference = roof["radiation"]
                assert reference["dataset"] == "dwd_sis_europe_africa_v4"
                assert reference["complete_until"] == (start + timedelta(hours=1)).isoformat()
                assert reference["observed_hours"] == 2
                assert reference["rows"][0]["forecast_w_m2"] == 100
                assert reference["rows"][0]["satellite_w_m2"] == 0
                assert reference["rows"][1]["satellite_w_m2"] is None
                assert reference["rows"][2]["satellite_w_m2"] == 300
                assert_hourly_forecast(await mcp_hourly(client, read_token), roof)
                assert source.calls == (1 if restart == 0 else 4)
                repeated = await (await client.get(path, headers=headers)).json()
                assert repeated["series"][0]["rows"] == roof["rows"]
                assert repeated["series"][0]["daily"] == roof["daily"]
                assert source.calls == (1 if restart == 0 else 4)
                if restart == 0:
                    storage = await verify_satellite_recovery(
                        client, path, headers, roof, reference
                    )
                    await verify_optional_mcp_radiation(client, read_token, roof, storage)
                    await verify_empty_satellite_receipt(
                        client, path, headers, roof, reference, storage
                    )

    asyncio.run(scenario())


@pytest.mark.parametrize("has_evidence", [False, True])
def test_daily_activity_requires_accepted_original_forecast_evidence(archive, has_evidence):
    """A continuously observed midnight without forecast entries cannot claim availability or recovery."""
    import asyncio
    from copy import deepcopy

    from open_energy_planner.activities.events import Events, Outcome
    from open_energy_planner.storage.adapters.activities import ActivityStore

    _daily, record, _now, context = daily_fixture(archive)
    context = deepcopy(context)
    if not has_evidence:
        context["input_snapshot"]["demand_evidence"] = []
    start = datetime.fromisoformat(record["end"])

    async def scenario():
        """Archive the next real midnight on the shared backend with event-loop-owned outcomes."""
        daily = DailyForecastArchive(archive.documents)
        events = Events(ActivityStore(archive.documents.engine), lambda: start)
        events.loop = asyncio.get_running_loop()
        daily.events = events
        try:
            identity = await events.start("forecast-quality", "quality", "Earlier daily archive")
            await events.finish(identity, Outcome.FAILED, "Earlier missing evidence.")
            cursor = events.cursor
            await asyncio.to_thread(
                daily.observe, start - timedelta(seconds=3), "Europe/Amsterdam", context
            )
            await asyncio.to_thread(
                daily.observe, start + timedelta(seconds=2), "Europe/Amsterdam", context
            )
            await events.flush()
            terminal = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity" and row["value"]["state"] != "running"
            ]
            assert len(terminal) == 1
            assert terminal[0]["state"] == ("completed" if has_evidence else "failed")
            assert terminal[0]["context"] == {
                "start": start.isoformat(),
                "end": (start + timedelta(days=1)).isoformat(),
            }
            assert terminal[0]["recovered"] is has_evidence
            assert events.health["forecast-quality"]["state"] == (
                "available" if has_evidence else "unavailable"
            )
        finally:
            await events.close()

    asyncio.run(scenario())
