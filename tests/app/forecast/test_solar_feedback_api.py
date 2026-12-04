"""Preserve partial plan accuracy and separate whole-day admission through the actual authenticated API."""

import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from tests.app.forecast.support.solar_feedback import seed
from tests.ha_contract.support.metadata import setup_metadata


@pytest.mark.parametrize("retarget", ["source", "meter"])
def test_retained_plan_replays_after_actual_current_source_binding_changes(tmp_path, retarget):
    """Changing only current bindings cannot remove the frozen old plan's independently known accuracy."""
    historical_retarget_case(tmp_path, retarget, paired=17)


@pytest.mark.parametrize("failure", ["absent", "unreadable"])
def test_historical_binding_cannot_bypass_current_feedback_unavailability(
    tmp_path, monkeypatch, failure
):
    """An old binding must not read around the current sensor's known absence or restore failure."""
    from open_energy_planner.solar import runtime

    def unavailable_read(_documents, _entity, _now):
        """Keep a valid stored archive behind an independently unavailable current restore result."""
        if failure == "unreadable":
            raise OSError("Synthetic feedback storage unavailable")

    monkeypatch.setattr(runtime, "load_feedback", unavailable_read)
    historical_retarget_case(tmp_path, "source", paired=0)


def historical_retarget_case(tmp_path, retarget, *, paired):
    """Persist a changed current binding and query the unchanged historical plan and midnight capture."""
    from dataclasses import replace

    from open_energy_planner.solar.storage import SolarStore
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from tests.app.solar.support import fixture_weather

    seed(tmp_path, active=True)
    entity = "sensor.replacement_pv" if retarget == "meter" else "sensor.synthetic_pv"
    with closing(SqlPlanRepository(tmp_path)) as repository:
        original = repository.get_plan("synthetic-feedback-plan")
        solar = SolarStore(SqlDocuments(repository.engine, "solar"))
        changed = replace(
            solar.current,
            sources=(
                replace(
                    solar.current.sources[0],
                    entity_id=entity,
                    source_id="replacement_roof" if retarget == "source" else "roof",
                ),
            ),
        )
        solar.save(changed)
        assert repository.get_plan("synthetic-feedback-plan") == original

    async def scenario():
        token = "solar-historical-binding-test-0123456789"
        async with TestClient(
            TestServer(
                create_app(
                    tmp_path, token, source="home_assistant", live_weather_factory=fixture_weather
                )
            )
        ) as client:
            headers = {"Authorization": "Bearer " + token}
            metadata = setup_metadata()
            metadata["timezone"] = "UTC"
            metadata["entities"].append(
                {
                    "entity_id": entity,
                    "name": "Current PV",
                    "unit": "kWh",
                    "device_id": "synthetic-meter",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                }
            )
            metadata["suggestions"].update(
                solar=True,
                solar_sources=[entity],
                terms=[{"entity_id": "sensor.import", "sign": 1}, {"entity_id": entity, "sign": 1}],
                solar_configurations=[
                    {
                        "entity_id": entity,
                        "providers": [],
                        "issue": "solar_configuration_not_available",
                    }
                ],
            )
            submitted = await client.post("/v1/ha/catalogue", headers=headers, json=metadata)
            assert submitted.status == 200, await submitted.text()
            response = await client.get(
                "/v1/forecast-quality/synthetic-feedback-plan", headers=headers
            )
            assert response.status == 200
            source = (await response.json())["series"][0]
            assert source["coverage"]["paired_hours"] == paired
            if paired:
                assert source["metrics"]["mae_kwh"] == pytest.approx(0.07)
                assert source["alternatives"][0]["metrics"]["mae_kwh"] == pytest.approx(0.035)
            else:
                assert source["metrics"]["mae_kwh"] is None
                assert source["alternatives"][0]["metrics"]["mae_kwh"] is None
            response = await client.get("/v1/forecast-quality/days/2026-06-15", headers=headers)
            assert response.status == 200
            daily = (await response.json())["series"][0]
            assert daily["coverage"]["paired_hours"] == paired
            assert daily["daily"]["error_kwh"] is None

    asyncio.run(scenario())
    with closing(SqlPlanRepository(tmp_path)) as repository:
        assert repository.get_plan("synthetic-feedback-plan") == original


@pytest.mark.parametrize(
    "condition,paired,archive_reads",
    [
        ("valid", 17, 0),
        ("none", 0, 0),
        ("wrong_sensor", 0, 0),
        ("future", 0, 0),
        ("retarget_meter", 17, 1),
        ("retarget_source", 17, 1),
        ("retarget_feedback", 17, 1),
        ("historical", 17, 1),
        ("historical_unavailable", 0, 0),
        ("historical_wrong_sensor", 0, 0),
        ("historical_future", 0, 0),
    ],
)
def test_quality_feedback_snapshot_binding_and_fail_closed_admission(
    tmp_path, monkeypatch, condition, paired, archive_reads
):
    """Active unavailable or mismatched evidence never bypasses its guard through an archive fallback."""
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from open_energy_planner.forecast_quality.evidence import ForecastEvidenceArchives, evidence
    from open_energy_planner.forecast_quality.history import HistoryArchive
    from open_energy_planner.solar.curtailment import load_feedback
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    seed(tmp_path)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        demand = SqlDocuments(repository.engine, "demand")
        solar = SqlDocuments(repository.engine, "solar")
        now = datetime(2026, 6, 17, tzinfo=UTC)
        sensor = "binary_sensor.synthetic_curtailment"
        history = load_feedback(solar, sensor, now)
        key = ("roof", "sensor.synthetic_pv", sensor)
        if condition == "none":
            history = None
        elif condition == "wrong_sensor":
            history = replace(history, entity_id="binary_sensor.foreign")
        elif condition == "future":
            history = replace(history, checked_until=now + timedelta(hours=1))
        elif condition == "retarget_meter":
            key = ("roof", "sensor.changed", sensor)
        elif condition == "retarget_source":
            key = ("changed", "sensor.synthetic_pv", sensor)
        elif condition == "retarget_feedback":
            key = ("roof", "sensor.synthetic_pv", "binary_sensor.changed")
        elif condition.startswith("historical_"):
            key = ("replacement", "sensor.changed", sensor)
            if condition == "historical_unavailable":
                history = None
            elif condition == "historical_wrong_sensor":
                history = replace(history, entity_id="binary_sensor.foreign")
            elif condition == "historical_future":
                history = replace(history, checked_until=now + timedelta(hours=1))
        snapshots = {} if condition == "historical" else {key: history}
        reads = []
        original = solar.read_many

        def counted_segments(names):
            names = tuple(names)
            reads.extend(name for name in names if name.startswith("curtailment-segment-"))
            return original(names)

        monkeypatch.setattr(solar, "read_many", counted_segments)
        result = evidence(
            repository.get_plan("synthetic-feedback-plan"),
            ForecastEvidenceArchives(HistoryArchive(demand), demand, solar),
            now,
            solar_feedback=snapshots,
        )
        source = result["series"][0]
        assert source["coverage"]["paired_hours"] == paired
        assert len(reads) == archive_reads
        if paired:
            assert source["metrics"]["mae_kwh"] == pytest.approx(0.07)
            assert source["alternatives"][0]["metrics"]["mae_kwh"] == pytest.approx(0.035)
        else:
            assert source["metrics"]["mae_kwh"] is None
            assert source["alternatives"][0]["coverage"]["paired_hours"] == 0


@pytest.mark.parametrize("active", [True, False])
def test_repeated_quality_views_reuse_active_feedback_but_replay_historical_links(
    tmp_path, monkeypatch, active
):
    """Real plan and day reads reuse healthy runtime snapshots and retain historical archive fallback."""
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from tests.app.solar.support import fixture_weather

    seed(tmp_path, active=active)
    reads = []
    original = SqlDocuments.read_many

    def counted_segments(documents, names):
        """Observe actual feedback segment queries while leaving every archive result unchanged."""
        names = tuple(names)
        reads.extend(name for name in names if name.startswith("curtailment-segment-"))
        return original(documents, names)

    monkeypatch.setattr(SqlDocuments, "read_many", counted_segments)

    async def scenario():
        """Read both authenticated real endpoints repeatedly after startup restoration completes."""
        token = "solar-feedback-view-test-0123456789"
        async with TestClient(
            TestServer(
                create_app(
                    tmp_path, token, source="home_assistant", live_weather_factory=fixture_weather
                )
            )
        ) as client:
            headers = {"Authorization": "Bearer " + token}
            metadata = setup_metadata()
            metadata["timezone"] = "UTC"
            if active:
                metadata["entities"].append(
                    {
                        "entity_id": "sensor.synthetic_pv",
                        "name": "Synthetic PV",
                        "unit": "kWh",
                        "device_id": "synthetic-meter",
                        "device_class": "energy",
                        "state_class": "total_increasing",
                    }
                )
                metadata["suggestions"].update(
                    solar=True,
                    solar_sources=["sensor.synthetic_pv"],
                    terms=[
                        {"entity_id": "sensor.import", "sign": 1},
                        {"entity_id": "sensor.synthetic_pv", "sign": 1},
                    ],
                    solar_configurations=[
                        {
                            "entity_id": "sensor.synthetic_pv",
                            "providers": [],
                            "issue": "solar_configuration_not_available",
                        }
                    ],
                )
            submitted = await client.post("/v1/ha/catalogue", headers=headers, json=metadata)
            assert submitted.status == 200, await submitted.text()
            reads.clear()
            for _ in range(3):
                response = await client.get(
                    "/v1/forecast-quality/synthetic-feedback-plan", headers=headers
                )
                assert response.status == 200
                source = (await response.json())["series"][0]
                assert source["coverage"]["paired_hours"] == 17
                assert source["metrics"]["mae_kwh"] == pytest.approx(0.07)
                assert source["alternatives"][0]["metrics"]["mae_kwh"] == pytest.approx(0.035)
                response = await client.get("/v1/forecast-quality/days/2026-06-15", headers=headers)
                assert response.status == 200
                daily = (await response.json())["series"][0]
                assert daily["daily"]["error_kwh"] is None
                assert all(value is None for value in daily["metrics"].values())
            assert len(reads) == (0 if active else 6)

    asyncio.run(scenario())


def test_plan_feedback_partial_hours_and_complete_day_rule_over_http(tmp_path):
    """The real API keeps 17 paired plan hours and .07/.035 MAE while the same incomplete comparable day remains unscored."""
    seed(tmp_path)

    async def scenario():
        """Read actual retained forecasts and measurements without patching comparison calculations."""
        token = "solar-feedback-api-test-0123456789"
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            path = "/v1/forecast-quality/synthetic-feedback-plan"
            assert (await client.get(path)).status == 401
            headers = {"Authorization": "Bearer " + token}
            metadata = setup_metadata()
            metadata["timezone"] = "UTC"
            assert (
                await client.post("/v1/ha/catalogue", headers=headers, json=metadata)
            ).status == 200
            response = await client.get(path, headers=headers)
            assert response.status == 200
            source = (await response.json())["series"][0]
            for row, expected in [(source, 0.07), (source["alternatives"][0], 0.035)]:
                assert row["coverage"] == {"hours": 24, "measured_hours": 24, "paired_hours": 17}
                assert row["metrics"]["mae_kwh"] == pytest.approx(expected)
                assert [
                    index for index, hour in enumerate(row["rows"]) if hour["error_kwh"] is None
                ] == [8, 9, 10, 15, 16, 22, 23]
                assert row["rows"][8]["evaluation_issue"] == (
                    "Curtailment feedback does not establish unrestricted production for this hour"
                )
            response = await client.get("/v1/forecast-quality/days/2026-06-15", headers=headers)
            assert response.status == 200
            daily = (await response.json())["series"][0]
            retained_fields = ("start", "end", "predicted_kwh", "measured_kwh")
            for candidate, plan_candidate in zip(
                (daily, *daily["alternatives"]), (source, *source["alternatives"]), strict=True
            ):
                assert candidate["forecast_version"] == plan_candidate["forecast_version"]
                assert [
                    tuple(row[field] for field in retained_fields) for row in candidate["rows"]
                ] == [
                    tuple(row[field] for field in retained_fields) for row in plan_candidate["rows"]
                ]
                assert candidate["daily"]["measured_kwh"] == pytest.approx(9.65)
                assert candidate["daily"]["error_kwh"] is None
                assert all(value is None for value in candidate["metrics"].values())
                assert candidate["daily"]["evaluation_issue"] == (
                    "Curtailment feedback does not establish unrestricted production for this hour"
                )

    asyncio.run(scenario())


def test_midnight_forecast_and_alternative_score_the_same_frozen_day(tmp_path):
    """Reload the frozen receipt and compare both original candidates after Recorder coverage."""
    from open_energy_planner.forecast_quality.daily import DailyForecastArchive, daily_evidence
    from open_energy_planner.forecast_quality.evidence import ForecastEvidenceArchives
    from open_energy_planner.forecast_quality.history import HistoryArchive
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    seed(tmp_path, feedback=False)
    day = "2026-06-15"
    with closing(SqlPlanRepository(tmp_path)) as repository:
        demand = SqlDocuments(repository.engine, "demand")
        solar = SqlDocuments(repository.engine, "solar")
        archives = ForecastEvidenceArchives(HistoryArchive(demand), demand, solar)
        daily = DailyForecastArchive(demand)
        record = daily.read(day, "UTC")
        start, end = (datetime.fromisoformat(record[field]) for field in ("start", "end"))
        assert record["observed_at"] == (start - timedelta(seconds=3)).isoformat()
        assert record["captured_at"] == (start + timedelta(seconds=2)).isoformat()

        intraday = deepcopy(record["context"])
        intraday["input_snapshot"]["solar_evidence"][0]["forecast_version"] = "intraday"
        daily.observe(start + timedelta(hours=12), "UTC", intraday)
        assert daily.read(day, "UTC") == record

        waiting = daily_evidence(record, archives, end + timedelta(minutes=9))
        (original,) = waiting["series"]
        for candidate in (original, *original["alternatives"]):
            assert candidate["daily"]["error_kwh"] is None
            assert "Recorder delay" in candidate["daily"]["evaluation_issue"]
            assert all(value is None for value in candidate["metrics"].values())

        settled = daily_evidence(record, archives, end + timedelta(minutes=16))
        (original,) = settled["series"]
        (alternative,) = original["alternatives"]
        for candidate, version, error in (
            (original, "synthetic-solar-original", 1.93),
            (alternative, "synthetic-solar-alternative", 0.965),
        ):
            assert candidate["forecast_version"] == version
            assert candidate["daily"]["measured_kwh"] == pytest.approx(9.65)
            assert candidate["daily"]["error_kwh"] == pytest.approx(error)
            assert candidate["daily"]["evaluation_issue"] is None
            assert candidate["coverage"]["paired_hours"] == 24
        assert daily.read(day, "UTC") == record


def _meter_catalogue():
    """Expose the current registered meter with the original retained fixture identity."""
    metadata = setup_metadata()
    metadata["timezone"] = "UTC"
    entity = "sensor.synthetic_pv"
    metadata["entities"].append(
        {
            "entity_id": entity,
            "name": "Synthetic roof",
            "unit": "kWh",
            "device_id": "synthetic-meter",
            "device_class": "energy",
            "state_class": "total_increasing",
        }
    )
    metadata["suggestions"].update(
        solar=True,
        solar_sources=[entity],
        terms=[{"entity_id": "sensor.import", "sign": 1}, {"entity_id": entity, "sign": 1}],
        solar_configurations=[
            {"entity_id": entity, "providers": [], "issue": "solar_configuration_not_available"}
        ],
    )
    return metadata


def _corrected_recorder_hours(start, pending, *, decrease=False):
    """Supply a complete day of 0.5 kWh/h except one optionally falling cumulative reading."""
    hours = []
    for index in range(25):
        total = 100 + index * 0.5
        if decrease and index == 8:
            total = 102
        hours.append([(start + timedelta(hours=index - 1)).timestamp(), total, total])
    return {
        "request_version": pending["version"],
        "entity_id": pending["entity_id"],
        "unit": "kWh",
        "hours": hours,
    }


def _quality_storage(tmp_path):
    """Read physical immutable blocks, receipts and the currently accepted daily pointers."""
    from sqlalchemy import select

    from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine

    engine = archive_engine(tmp_path)
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                select(DOCUMENTS.c.name, DOCUMENTS.c.payload).where(
                    DOCUMENTS.c.namespace == "demand",
                    DOCUMENTS.c.name.like("quality-%"),
                )
            ).all()
        return dict(rows)
    finally:
        engine.dispose()


async def _quality_source_views(client, headers):
    """Read the actual original-plan and midnight Forecast Quality endpoints in that order."""
    views = []
    for suffix in ("synthetic-feedback-plan", "days/2026-06-15"):
        async with client.get("/v1/forecast-quality/" + suffix, headers=headers) as response:
            assert response.status == 200, await response.text()
            (source,) = (await response.json())["series"]
            views.append(source)
    return tuple(views)


def _assert_shared_measurement_views(views, hours):
    """Both read sides use the same frozen candidate and accepted per-hour measurements."""
    plan, daily = views
    assert plan["forecast_version"] == daily["forecast_version"] == "synthetic-solar-original"
    for source in views:
        assert source["coverage"]["measured_hours"] == hours
    fields = ("start", "end", "predicted_kwh", "measured_kwh")
    assert [tuple(row[key] for key in fields) for row in plan["rows"]] == [
        tuple(row[key] for key in fields) for row in daily["rows"]
    ]


def _seed_unusable_optional_satellite(tmp_path, start):
    """Give this synthetic original a location and separately store an unusable satellite pointer."""
    from open_energy_planner.forecast_quality.radiation import _cache_key
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    location = {"latitude": 52.0, "longitude": 5.0, "timezone": "UTC", "elevation": 0}
    key = _cache_key(location, start, start + timedelta(days=1))
    with closing(SqlPlanRepository(tmp_path)) as repository:
        solar = SqlDocuments(repository.engine, "solar")
        weather = SqlDocuments(repository.engine, "weather")
        name = "forecast-synthetic-solar-original.json"
        original = solar.read(name)
        original["forecast"]["location"] = location
        solar.write(name, original)
        weather.write(key, ["synthetic unusable satellite pointer"])
    return key


async def _assert_mcp_receipt(client, read_token, daily):
    """Compare the actual MCP read-only projection with its authenticated daily HTTP counterpart."""
    async with client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {read_token}"},
        json={
            "jsonrpc": "2.0",
            "method": "tools/call",
            "id": 1,
            "params": {
                "name": "get_forecast_quality",
                "arguments": {"day": "2026-06-15", "source_id": "roof"},
            },
        },
    ) as response:
        assert response.status == 200
        (source,) = (await response.json())["result"]["structuredContent"]["sources"]
    assert source["coverage"] == daily["coverage"]
    assert source["daily"] == daily["daily"]
    assert source["model"] == daily["model"]
    fields = ("start", "end", "predicted_kwh", "measured_kwh")
    assert [tuple(row[key] for key in fields) for row in source["hours"]] == [
        tuple(row[key] for key in fields) for row in daily["rows"]
    ]
    assert "Satellite archive unavailable" in source["irradiance"]["issue"]
    assert all(row["satellite_w_m2"] is None for row in source["hours"])


def _write_failure_after_two_quality_pointers(monkeypatch):
    """Fail after two pointer flushes inside the same receipt transaction."""
    from open_energy_planner.storage.adapters.documents import SqlDocuments

    writes = []
    write = SqlDocuments.write

    def fail(documents, name, value):
        """Simulate a storage failure without suppressing the actual preceding pointer writes."""
        write(documents, name, value)
        if name.startswith("quality-history-"):
            writes.append(name)
            if len(writes) == 2:
                raise OSError("synthetic quality receipt outage")

    monkeypatch.setattr(SqlDocuments, "write", fail)
    return writes


def test_new_recorder_receipt_is_shared_by_the_original_plan_and_day_routes(tmp_path, monkeypatch):
    """A failed correction preserves both views. A cumulative decrease and subsequent recovery reach both views."""
    from datetime import UTC

    from open_energy_planner import app as app_module
    from open_energy_planner.forecast_quality import api
    from tests.database.support.archive import read_document

    start = datetime(2026, 6, 15, tzinfo=UTC)
    current = start + timedelta(days=1, hours=1, minutes=15)
    seed(tmp_path, active=True, feedback=False)
    satellite_key = _seed_unusable_optional_satellite(tmp_path, start)
    satellite_payload = read_document(tmp_path, "weather", satellite_key)

    class FixtureClock(datetime):
        """Keep the original day inside the normal completed-hour admission window."""

        @classmethod
        def now(cls, tz=None):
            """Read the current synthetic receive time without altering any evidence timestamp."""
            return current.astimezone(tz)

    monkeypatch.setattr(api, "datetime", FixtureClock)
    monkeypatch.setattr(app_module, "datetime", FixtureClock)

    async def scenario():
        """Submit and read the actual HTTP contracts for the same registered source."""
        nonlocal current
        token = "forecast-quality-receipt-test-0123456789"
        headers = {"Authorization": "Bearer " + token}
        async with TestClient(
            TestServer(create_app(tmp_path, token, source="home_assistant"))
        ) as client:
            response = await client.post(
                "/v1/ha/catalogue", headers=headers, json=_meter_catalogue()
            )
            assert response.status == 200, await response.text()
            async with client.post("/v1/mcp-access", headers=headers, json={}) as response:
                assert response.status == 200
                read_token = (await response.json())["token"]
            original = await _quality_source_views(client, headers)
            _assert_shared_measurement_views(original, 24)
            first_payloads = _quality_storage(tmp_path)
            response = await client.get("/v1/ha/requests", headers=headers)
            pending = (await response.json())["forecast_quality_request"]
            assert pending["entity_id"] == "sensor.synthetic_pv"
            body = _corrected_recorder_hours(start, pending, decrease=True)

            async def submit(receipt):
                """Use the authenticated HTTP path for every attempt."""
                return await client.post(
                    "/v1/forecast-quality/history", headers=headers, json=receipt
                )

            with monkeypatch.context() as patch:
                failed = _write_failure_after_two_quality_pointers(patch)
                response = await submit(body)
                assert response.status == 500, await response.text()
            assert len(failed) == 2
            assert _quality_storage(tmp_path) == first_payloads
            assert await _quality_source_views(client, headers) == original

            assert (await submit(body)).status == 200
            corrected = await _quality_source_views(client, headers)
            _assert_shared_measurement_views(corrected, 23)
            assert all(source["rows"][7]["measured_kwh"] is None for source in corrected)
            assert corrected[1]["daily"]["error_kwh"] is None
            await _assert_mcp_receipt(client, read_token, corrected[1])
            after_decrease = _quality_storage(tmp_path)
            current += timedelta(hours=1)
            response = await client.get("/v1/ha/requests", headers=headers)
            pending = (await response.json())["forecast_quality_request"]
            assert (await submit(_corrected_recorder_hours(start, pending))).status == 200
            restored = await _quality_source_views(client, headers)
            _assert_shared_measurement_views(restored, 24)
            assert all(row["measured_kwh"] == 0.5 for row in restored[1]["rows"])
            assert restored[1]["daily"]["measured_kwh"] == 12
            await _assert_mcp_receipt(client, read_token, restored[1])
            assert read_document(tmp_path, "weather", satellite_key) == satellite_payload
            payloads = _quality_storage(tmp_path)
            assert all(
                payloads[name] == value
                for name, value in (first_payloads | after_decrease).items()
                if not name.startswith("quality-history-")
            )

    asyncio.run(scenario())
