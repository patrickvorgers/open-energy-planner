"""Portable day closure preserves gaps, independent scenario coverage and immutable checkpoints."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import StatementError

from open_energy_planner.core.calendar import day_window
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.published import retain
from open_energy_planner.savings.daily import DailyCalculation, DailySavings, finalization_time
from open_energy_planner.savings.runtime import SavingsRuntime, SettlementRequest
from open_energy_planner.savings.storage.adapters.sqlalchemy import SettlementStore, stamp
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATIONS,
    PUBLISHED_PRICES,
    SAVINGS_DAYS,
    SETTLEMENT_FRAMES,
)
from tests.app.savings.support.scenarios import END, START, bindings, contract, frame
from tests.database.support.plan_identity import plan_key


def _empty_request(now):
    """Build one captured request with empty source bindings for restart selection tests."""
    return SettlementRequest(
        now,
        SimpleNamespace(batteries=[]),
        SimpleNamespace(sources=[]),
        SimpleNamespace(terms=[]),
        SiteLocation(52, 5, "UTC"),
    )


def test_daily_cash_advances_through_bounded_frame_pages(settlement, monkeypatch):
    """One retained quarter per page preserves the ordering and the matched day totals."""
    runtime, store, _documents, _engine, _plans = settlement
    original_frames = store.frames
    reads = []

    def one_frame(cursor, *, end):
        """Observe the chronological resume point through the real storage adapter."""
        reads.append(cursor)
        return original_frames(cursor, end=end, limit=1)

    monkeypatch.setattr(store, "frames", one_frame)
    result = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )

    assert reads == [START, END, END + timedelta(minutes=15)]
    assert result["cash"]["coverage_seconds"] == 1800
    assert result["cash"]["actual_cost"] == pytest.approx(0.6)
    assert result["cash"]["without_battery_cost"] == pytest.approx(0.6)


def test_recovery_skips_all_97_retained_frames_when_a_configuration_splits_a_quarter(settlement):
    """A stale full-day gap must not re-request the 97th already accepted configuration fragment."""
    runtime, store, documents, _engine, _plans = settlement
    day = (START + timedelta(days=1)).date().isoformat()
    first, end = day_window(day, "UTC")
    now = end + timedelta(hours=1)
    report = DailySavings(runtime).calculate(DailyCalculation(day, "UTC", contract(), now, START))
    report["finalized_at"] = None
    store.put_day(report, documents, end.date().isoformat())
    fragments = [
        replace(frame(start=first, imported_kwh=1 / 3), end=first + timedelta(minutes=5)),
        replace(
            frame(start=first + timedelta(minutes=5), imported_kwh=2 / 3),
            end=first + timedelta(minutes=15),
        ),
        *(frame(start=first + timedelta(minutes=15 * index)) for index in range(1, 96)),
    ]
    store.put_frames(tuple(fragments), {"bindings": bindings(), "seeds": [], "location": None})
    assert len(store.frames(first, end=end, limit=1000)) == 97
    forward = now - timedelta(minutes=15)
    documents.write("capture.json", {"end": forward.isoformat()})
    request = runtime.request(
        SettlementRequest(
            now,
            SimpleNamespace(batteries=[]),
            SimpleNamespace(sources=[]),
            SimpleNamespace(terms=[]),
            SiteLocation(52, 5, "UTC"),
        )
    )
    assert request is None
    assert documents.read("capture.json") == {"end": forward.isoformat()}
    assert not documents.exists("recovery.json")


@pytest.mark.parametrize("day_offset", [0, 20])
def test_permanent_first_gap_does_not_starve_later_recovery_after_restart(
    settlement, monkeypatch, day_offset
):
    """An empty first retry rotates to a recoverable later gap, within a day or across upgrade days."""
    runtime, store, documents, engine, plans = settlement
    later = START + timedelta(days=day_offset, minutes=30 if day_offset == 0 else 0)
    gaps = {START, later}
    context = {"bindings": bindings(), "seeds": [], "location": None}
    day_names = sorted({instant.date().isoformat() for instant in gaps})
    with engine.begin() as connection:
        connection.execute(SETTLEMENT_FRAMES.delete())
    for day in day_names:
        first, last = day_window(day, "UTC")
        first = max(first, START)
        count = int((last - first).total_seconds() / 900)
        measured = [first + timedelta(minutes=15 * index) for index in range(count)]
        store.put_frames(
            tuple(frame(start=instant) for instant in measured if instant not in gaps), context
        )
        report = DailySavings(runtime).calculate(
            DailyCalculation(day, "UTC", contract(), last, START)
        )
        report["finalized_at"] = None
        store.put_day(report, documents, (last.date()).isoformat())
    original_context = plans.get_context

    def historical_context(identity):
        """Supply the fixture's frozen source binding without modifying the archived original plan."""
        original = original_context(identity)
        return {**original, "comparison_bindings": bindings()} if original else None

    monkeypatch.setattr(plans, "get_context", historical_context)
    now = later + timedelta(days=1)
    forward = now - timedelta(minutes=15)
    documents.write("capture.json", {"end": forward.isoformat()})
    arguments = _empty_request(now)
    first_request = runtime.request(arguments)
    assert first_request["start"] == START.isoformat()
    assert first_request["end"] == END.isoformat()
    runtime.receive(
        first_request,
        {
            "request_version": first_request["version"],
            "imports": ["sensor.import"],
            "exports": ["sensor.export"],
            "frames": [],
            "scanned_until": END.isoformat(),
        },
        now,
        None,
    )
    runtime = SavingsRuntime(SettlementStore(engine), SqlDocuments(engine, "savings"), plans)
    later_request = runtime.request(arguments)
    assert later_request["start"] == later.isoformat()
    assert later_request["end"] == (later + timedelta(minutes=15)).isoformat()
    # Repeated snapshot/receipt selection must stay stable until the attempt is accepted.
    assert runtime.request(arguments) == later_request
    runtime.receive(
        later_request,
        {
            "request_version": later_request["version"],
            "imports": ["sensor.import"],
            "exports": ["sensor.export"],
            "frames": [frame(start=later).record()],
            "scanned_until": later_request["end"],
        },
        now,
        None,
    )
    assert documents.read("capture.json")["end"] == forward.isoformat()
    assert store.frames(START, end=END) == []
    assert (
        store.frames(later, end=later + timedelta(minutes=15))[0]["frame"]
        == frame(start=later).record()
    )
    assert runtime.request(arguments)["start"] == START.isoformat()


@pytest.mark.parametrize("age_days", [1, 20])
def test_sparse_capture_retains_later_costs_and_recovers_only_the_missing_quarter(
    settlement, age_days
):
    """A missing middle quarter leaves 1800 seconds and .60 actual cost, then fills without cursor rewind."""
    runtime, store, documents, engine, plans = settlement
    third = END + timedelta(minutes=15)
    scanned = third + timedelta(minutes=15)
    with engine.begin() as connection:
        connection.execute(
            SETTLEMENT_FRAMES.delete().where(SETTLEMENT_FRAMES.c.start == stamp(END))
        )
        retain(
            connection,
            (
                PriceSeries(
                    "later",
                    "NL",
                    "EUR",
                    START,
                    None,
                    None,
                    (PricePoint(third, scanned, 0.1, PriceKind.PUBLISHED, 15),),
                ),
            ),
        )
    pending = {
        "start": END.isoformat(),
        "end": scanned.isoformat(),
        "version": "sparse",
        "bindings": bindings(),
    }
    runtime.receive(
        pending,
        {
            "request_version": "sparse",
            "imports": ["sensor.import"],
            "exports": ["sensor.export"],
            "frames": [frame(start=third).record()],
            "scanned_until": scanned.isoformat(),
        },
        scanned,
        None,
    )
    daily = DailySavings(runtime)
    report = daily.calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), scanned + timedelta(days=1), START)
    )
    assert report["scenarios"]["actual"]["coverage_seconds"] == 1800
    assert report["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(0.6)
    assert {
        "start": END.isoformat(),
        "end": third.isoformat(),
        "reason": "Required measurements are missing. Missing energy is not treated as zero.",
    } in report["scenarios"]["actual"]["missing"]
    report["finalized_at"] = None
    store.put_day(report, documents, "2026-10-23")
    now = START + timedelta(days=age_days)
    forward = now - timedelta(minutes=15)
    arguments = SettlementRequest(
        now,
        SimpleNamespace(batteries=[]),
        SimpleNamespace(sources=[]),
        SimpleNamespace(terms=[]),
        SiteLocation(52, 5, "UTC"),
    )
    assert runtime.request(arguments)["start"] == scanned.isoformat()
    documents.write("capture.json", {"end": forward.isoformat()})
    runtime = SavingsRuntime(SettlementStore(engine), SqlDocuments(engine, "savings"), plans)
    request = runtime.request(arguments)
    assert request["start"] == END.isoformat()
    assert request["end"] == third.isoformat()
    # Intake is checked against the frozen original binding, independently of request selection.
    pending = {**pending, "end": third.isoformat(), "version": "repair"}
    runtime.receive(
        pending,
        {
            "request_version": "repair",
            "imports": ["sensor.import"],
            "exports": ["sensor.export"],
            "frames": [frame(start=END).record()],
            "scanned_until": third.isoformat(),
        },
        now,
        None,
    )
    assert documents.read("capture.json")["end"] == forward.isoformat()
    assert len(store.frames()) == 3
    assert runtime.request(arguments)["start"] == scanned.isoformat()
    repaired = daily.calculate(DailyCalculation("2026-10-22", "UTC", contract(), now, START))
    assert repaired["scenarios"]["actual"]["coverage_seconds"] == 2700
    assert repaired["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(0.9)
    report["finalized_at"] = now.isoformat()
    store.put_day(report, documents, "2026-10-23")
    assert runtime.request(arguments) is None


@pytest.mark.parametrize("damage", ["missing", "physics", "market"])
def test_measured_energy_survives_unavailable_plan_accounting(settlement, monkeypatch, damage):
    """Measured energy survives missing metadata. Cash requires historical identity but no usable physical problem."""
    from copy import deepcopy

    runtime, _store, _docs, _engine, plans = settlement
    original = deepcopy(plans.get_context("original-plan"))
    if damage == "missing":
        original = None
    elif damage == "physics":
        original["input_snapshot"]["problem"] = {}
    else:
        original["market_area"] = "PRIVATE-MARKET-SENTINEL"
    monkeypatch.setattr(plans, "get_context", lambda _identity: original)
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), END)
    )
    assert report["energy"] == {
        "grid_import": {"kwh": 1, "coverage_seconds": 900},
        "grid_export": {"kwh": 0, "coverage_seconds": 900},
        "household": {"kwh": 1, "coverage_seconds": 900},
        "solar_ac": {"kwh": 0, "coverage_seconds": 900},
    }
    if damage in ("market", "missing"):
        assert report["cash"]["coverage_seconds"] == 0
        assert report["cash"]["savings"] is None
    else:
        assert report["cash"]["coverage_seconds"] == 900
        assert report["cash"]["actual_cost"] == pytest.approx(0.30)
        assert report["cash"]["without_battery_cost"] == pytest.approx(0.30)
        assert report["cash"]["savings"] == 0
    assert "PRIVATE-MARKET-SENTINEL" not in str(report)
    assert "PRIVATE-MARKET-SENTINEL" not in (runtime.issue or "")


def test_invalid_energy_bindings_do_not_abort_later_measured_quarters(settlement):
    """Reject a malformed first frame atomically, then retain the next valid quarter without raw diagnostics."""
    runtime, store, _docs, engine, _plans = settlement
    malformed = bindings()
    malformed["solar"] = [{"source_id": "roof", "entity_id": "PRIVATE-BINDING-SENTINEL"}]
    with engine.begin() as connection:
        connection.execute(
            SETTLEMENT_FRAMES.delete().where(SETTLEMENT_FRAMES.c.start == stamp(START))
        )
    store.put_frames((frame(),), {"bindings": malformed, "seeds": [], "location": None})
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )
    assert report["energy"] == {
        "grid_import": {"kwh": 1, "coverage_seconds": 900},
        "grid_export": {"kwh": 0, "coverage_seconds": 900},
        "household": {"kwh": 1, "coverage_seconds": 900},
        "solar_ac": {"kwh": 0, "coverage_seconds": 900},
    }
    assert report["scenarios"]["actual"]["coverage_seconds"] == 900
    assert "PRIVATE-BINDING-SENTINEL" not in str(report)
    assert "PRIVATE-BINDING-SENTINEL" not in runtime.issue


def test_invalid_price_is_rejected_and_missing_quarter_only_invalidates_its_overlap(settlement):
    """Reject an invalid instant at the archive boundary and preserve cost in the valid quarters."""
    runtime, store, _docs, engine, _plans = settlement
    third = END + timedelta(minutes=15)
    store.put_frames((frame(start=third),), {"bindings": bindings(), "seeds": [], "location": None})
    with engine.begin() as connection:
        retain(
            connection,
            (
                PriceSeries(
                    "synthetic-third-quarter",
                    "NL",
                    "EUR",
                    START,
                    None,
                    None,
                    (
                        PricePoint(
                            third, third + timedelta(minutes=15), 0.1, PriceKind.PUBLISHED, 15
                        ),
                    ),
                ),
            ),
        )
        with pytest.raises(StatementError, match="Invalid isoformat string"):
            connection.execute(
                PUBLISHED_PRICES.update()
                .where(PUBLISHED_PRICES.c.start == stamp(END))
                .values(start="2026-10-22T10:15:PRIVATE")
            )
        deleted = connection.execute(
            PUBLISHED_PRICES.delete().where(PUBLISHED_PRICES.c.start == stamp(END))
        )
        assert deleted.rowcount == 1
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )
    actual = report["scenarios"]["actual"]
    assert actual["totals"]["purchase"] == pytest.approx(0.6)
    assert actual["coverage_seconds"] == 1800
    assert {
        "start": END.isoformat(),
        "end": third.isoformat(),
        "reason": "Published electricity prices are missing for this measurement interval.",
    } in actual["missing"]
    # The valid meter-only middle quarter advances stock. Accepted costs are .20 then .30.
    assert report["energy"]["grid_import"] == {"kwh": 3, "coverage_seconds": 2700}
    assert "PRIVATE" not in str(report) and "PRIVATE" not in (runtime.issue or "")


@pytest.mark.parametrize("missing", ["contract", "location"])
def test_missing_daily_prerequisite_is_visible_and_blocks_maintenance_until_recovery(
    settlement, monkeypatch, caplog, missing
):
    """The worker exposes a missing prerequisite through HTTP/attention, preserves sealed .60 costs, and resumes only after configuration returns."""
    import asyncio
    import logging
    from types import SimpleNamespace

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.savings import api as savings_api
    from open_energy_planner.savings.daily import SavingsPrerequisiteMissing

    original_process = DailySavings.process

    def prerequisite_with_private_exception_args(*arguments, **keywords):
        """Exception text is not the owned prerequisite guidance used by HTTP and diagnostics."""
        try:
            return original_process(*arguments, **keywords)
        except SavingsPrerequisiteMissing as error:
            error.args = ("PRIVATE-PREREQUISITE-SENTINEL",)
            raise

    monkeypatch.setattr(DailySavings, "process", prerequisite_with_private_exception_args)

    runtime, store, docs, _engine, plans = settlement
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=5), START)
    )
    report["finalized_at"] = (END + timedelta(days=5)).isoformat()
    store.put_day(report, docs, datetime.now(UTC).date().isoformat())
    sealed, progress = store.day(finalized=True), docs.read("daily-progress.json")
    selected = SimpleNamespace(current=None if missing == "contract" else contract())
    location = SimpleNamespace(value=None if missing == "location" else SiteLocation(52, 6, "UTC"))
    maintenance = []
    monkeypatch.setattr(savings_api, "SAVINGS_WORKER_SECONDS", 0.01)
    monkeypatch.setattr(savings_api, "thin", lambda *_arguments: maintenance.append("thin"))
    expected = (
        "Contract configuration is required for settlement"
        if missing == "contract"
        else "Installation location is required for settlement. Configure the location under Installation"
    )

    async def observe():
        """Run the actual worker and existing financial HTTP projection."""
        app = web.Application()
        _, _, worker = savings_api.register(
            app,
            plans,
            selected,
            SimpleNamespace(current=None),
            SimpleNamespace(current=None),
            SimpleNamespace(configuration=None),
            SimpleNamespace(configuration=None),
            asyncio.Lock(),
            SimpleNamespace(value=None),
            lambda: location.value,
            mutation_lock=asyncio.Lock(),
        )
        async with TestClient(TestServer(app)) as client:
            async with asyncio.timeout(5):
                while worker.issue is None and not maintenance:
                    await asyncio.sleep(0.01)
            assert worker.issue == expected
            assert worker.attention is True
            assert maintenance == []
            assert docs.read("daily-progress.json") == progress
            data = await (
                await client.get(
                    "/v1/savings",
                    params={
                        "start": "2026-10-22T00:00:00+00:00",
                        "end": "2026-10-23T00:00:00+00:00",
                    },
                )
            ).json()
            assert data["issue"] == expected
            assert data["cash"]["actual_cost"] == pytest.approx(0.6)
            assert not any(
                "processing is running" in record.getMessage() for record in caplog.records
            )
            selected.current, location.value = contract(), SiteLocation(52, 6, "UTC")
            async with asyncio.timeout(5):
                while worker.issue is not None or not maintenance:
                    await asyncio.sleep(0.01)
            assert worker.attention is False
            assert store.day(finalized=True) == sealed
            data = await (
                await client.get(
                    "/v1/savings",
                    params={
                        "start": "2026-10-22T00:00:00+00:00",
                        "end": "2026-10-23T00:00:00+00:00",
                    },
                )
            ).json()
            assert data["issue"] is None
            assert data["cash"]["actual_cost"] == pytest.approx(0.6)

    with caplog.at_level(logging.INFO, logger="open_energy_planner.savings"):
        asyncio.run(observe())
    assert not any(record.exc_info for record in caplog.records)
    assert "PRIVATE-PREREQUISITE-SENTINEL" not in caplog.text


def test_prerequisite_recovery_does_not_clear_an_unrelated_issue_before_a_day_can_run(settlement):
    """Only the worker's own prerequisite issue can be cleared by prerequisite restoration."""
    from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATION_CONTEXTS

    runtime, _store, _docs, engine, _plans = settlement
    now = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(ACTIVATION_CONTEXTS.delete())
        connection.execute(ACTIVATIONS.delete())
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=stamp(now),
                plan_id=plan_key("original-plan"),
            )
        )
    runtime.issue, runtime.attention = "An unrelated retained warning", True
    assert DailySavings(runtime).process(contract(), now, SiteLocation(52, 6, "UTC")) is None
    assert runtime.issue == "An unrelated retained warning"
    assert runtime.attention is True
    with engine.begin() as connection:
        connection.execute(ACTIVATIONS.delete())
    assert DailySavings(runtime).process(None, now, None) is None
    assert runtime.issue == "An unrelated retained warning"


def test_timezone_pause_is_owned_visible_and_recovers_without_rewriting_days(
    settlement, monkeypatch, caplog
):
    """A timezone change preserves sealed .60 costs, blocks thinning and exposes an actionable pause until UTC is restored."""
    import asyncio
    import logging
    from types import SimpleNamespace

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.savings import api as savings_api

    runtime, store, docs, _engine, plans = settlement
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=5), START)
    )
    report["finalized_at"] = (END + timedelta(days=5)).isoformat()
    store.put_day(report, docs, datetime.now(UTC).date().isoformat())
    original_progress, original_day = docs.read("daily-progress.json"), store.day(latest=True)
    maintenance = []
    monkeypatch.setattr(savings_api, "SAVINGS_WORKER_SECONDS", 0.01)
    monkeypatch.setattr(savings_api, "thin", lambda *_arguments: maintenance.append("thin"))
    site = SimpleNamespace(value=SiteLocation(52, 6, "Europe/Amsterdam"))

    async def observe():
        """Read the real worker and HTTP projection, then restore the original timezone."""
        app = web.Application()
        _, _, worker = savings_api.register(
            app,
            plans,
            SimpleNamespace(current=contract()),
            SimpleNamespace(current=None),
            SimpleNamespace(current=None),
            SimpleNamespace(configuration=None),
            SimpleNamespace(configuration=None),
            asyncio.Lock(),
            SimpleNamespace(value=None),
            lambda: site.value,
            mutation_lock=asyncio.Lock(),
        )
        async with TestClient(TestServer(app)) as client:
            async with asyncio.timeout(5):
                while worker.issue is None:
                    await asyncio.sleep(0.01)
            assert (
                worker.issue
                == "Historical savings are paused because the Home Assistant timezone changed. Restore the original Home Assistant timezone to resume. Existing daily results are retained."
            )
            assert worker.attention is True
            response = await client.get(
                "/v1/savings",
                params={"start": "2026-10-22T00:00:00+00:00", "end": "2026-10-23T00:00:00+00:00"},
            )
            assert response.status == 200
            body = await response.json()
            assert body["issue"] == worker.issue
            assert body["cash"]["actual_cost"] == pytest.approx(0.6)
            assert docs.read("daily-progress.json") == original_progress
            assert store.day(latest=True) == original_day
            assert not docs.exists("daily-upgrade.json")
            assert maintenance == []
            site.value = SiteLocation(52, 6, "UTC")
            async with asyncio.timeout(5):
                while worker.issue is not None or not maintenance:
                    await asyncio.sleep(0.01)
            assert worker.attention is False
            assert (
                store.day(before=START.replace(hour=0) + timedelta(days=1), latest=True)
                == original_day
            )
            body = await (
                await client.get(
                    "/v1/savings",
                    params={
                        "start": "2026-10-22T00:00:00+00:00",
                        "end": "2026-10-23T00:00:00+00:00",
                    },
                )
            ).json()
            assert body["issue"] is None
            assert body["cash"]["actual_cost"] == pytest.approx(0.6)

    with caplog.at_level(logging.INFO, logger="open_energy_planner.savings"):
        asyncio.run(observe())
    assert "usable again" in caplog.text
    assert not any(record.exc_info for record in caplog.records)
    assert "Settlement processing failed" not in caplog.text


def test_daily_partial_results_keep_measured_totals_without_extrapolating(settlement):
    """Two measured import-only quarters cost .60 on both sides and compare exactly 1800 seconds."""
    runtime, _store, _docs, _engine, _plans = settlement
    daily = DailySavings(runtime)
    report = daily.calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )
    assert report["expected_seconds"] == 86400
    assert report["scenarios"]["actual"]["coverage_seconds"] == 1800
    assert report["scenarios"]["actual"]["status"] == "partial"
    assert report["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(0.6)
    assert report["scenarios"]["without_battery"]["totals"]["grid_cash"] == pytest.approx(0.6)
    assert report["cash"]["savings"] == 0
    assert report["cash"]["coverage_seconds"] == 1800
    assert report["scenarios"]["actual"]["missing"][-1]["end"] == "2026-10-23T00:00:00+00:00"


def test_later_cash_intervals_do_not_require_continuous_battery_history(settlement):
    """A missing opening quarter does not block two later valid cash intervals costing .60 on both sides."""
    runtime, _store, _docs, _engine, _plans = settlement
    report = DailySavings(runtime).calculate(
        DailyCalculation(
            "2026-10-22",
            "UTC",
            contract(),
            END + timedelta(days=1),
            START - timedelta(minutes=15),
        )
    )
    assert report["cash"]["savings"] == 0
    assert report["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(0.6)
    assert report["scenarios"]["without_battery"]["totals"]["purchase"] == pytest.approx(0.6)


def test_final_day_survives_restart_and_rejects_corrections(settlement):
    """A sealed partial day retains its quality and exact financial evidence after a restart."""
    runtime, store, docs, engine, _plans = settlement
    daily = DailySavings(runtime)
    now = datetime(2026, 10, 26, tzinfo=UTC)
    docs.write("daily-upgrade.json", {"day": "2026-10-22", "timezone": "UTC"})
    report = daily.process(contract(), now, SiteLocation(52, 6, "UTC"))
    assert report["finalized_at"] == now.isoformat()
    assert store.day(finalized=True) == report
    assert report["scenarios"]["actual"]["status"] == "partial"
    with engine.connect() as connection:
        assert datetime.fromisoformat(connection.scalar(select(SAVINGS_DAYS.c.finalized_at))) == now
    changed = {**report, "savings": 123}
    with pytest.raises(ValueError, match="Final daily savings are immutable"):
        store.put_day(changed, docs, "2026-10-23")
    assert store.day(finalized=True) == report
    assert docs.read("daily-progress.json")["next"] == "2026-10-23"


def test_script_contract_preserves_provisional_market_cash(settlement):
    """A switch to effective tariffs cannot erase an already priced unsealed day."""
    runtime, store, docs, _engine, _plans = settlement
    daily = DailySavings(runtime)
    site = SiteLocation(52, 6, "UTC")
    market = contract()
    switched = replace(market, tariff_script="script.example")
    now = datetime(2026, 10, 23, tzinfo=UTC)
    docs.write("daily-upgrade.json", {"day": "2026-10-22", "timezone": "UTC"})
    first = daily.process(market, now, site)
    assert first["cash"]["coverage_seconds"] > 0
    assert first["finalized_at"] is None

    assert daily.process(switched, now + timedelta(hours=1), site) == first
    store.put_frames(
        (frame(start=END + timedelta(minutes=15)),),
        {"bindings": bindings(), "seeds": [], "location": None},
    )
    recovered = daily.process(switched, now + timedelta(hours=2), site)
    assert recovered["cash"] == first["cash"]
    assert recovered["scenarios"] == first["scenarios"]
    assert recovered["energy"]["grid_import"]["coverage_seconds"] == (
        first["energy"]["grid_import"]["coverage_seconds"] + 900
    )
    assert recovered["evidence_version"] != first["evidence_version"]
    finalized_at = datetime(2026, 10, 26, tzinfo=UTC)
    docs.write("daily-progress.json", {"next": "2026-10-26", "timezone": "UTC"})
    expected = {**recovered, "finalized_at": finalized_at.isoformat()}
    assert daily.process(switched, finalized_at, site) == expected
    assert store.day(finalized=True) == expected


def test_provisional_day_accepts_late_evidence_before_calendar_deadline(settlement):
    """Provisional reports remain replaceable until three complete recovery days have elapsed."""
    runtime, store, docs, _engine, _plans = settlement
    daily = DailySavings(runtime)
    first = daily.process(
        contract(), datetime(2026, 10, 23, tzinfo=UTC), SiteLocation(52, 6, "UTC")
    )
    assert first["finalized_at"] is None
    second = {**first, "evaluated_at": "2026-10-24T00:00:00+00:00"}
    store.put_day(second, docs, "2026-10-23")
    assert store.day(finalized=False) == second


@pytest.mark.parametrize(
    "day, expected",
    [
        ("2026-03-27", "2026-03-30T22:00:00+00:00"),
        ("2026-10-23", "2026-10-26T23:00:00+00:00"),
    ],
)
def test_finalization_respects_three_complete_local_days_across_dst(day, expected):
    """The local midnight deadline follows three recovery dates, rather than adding 72 absolute hours."""
    assert finalization_time(day, "Europe/Amsterdam").isoformat() == expected


@pytest.mark.parametrize(
    "day, timezone, quarters",
    [
        ("2026-10-22", "UTC", 96),
        ("2026-10-25", "Europe/Amsterdam", 100),
    ],
)
def test_complete_days_use_every_quarter_and_independent_cost_oracles(
    settlement, day, timezone, quarters
):
    """Each quarter imports 1 kWh and costs .30 on both sides. Both 96- and 100-quarter days save zero."""
    runtime, store, _docs, engine, _plans = settlement
    start, end = day_window(day, timezone)
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=stamp(start),
                plan_id=plan_key("original-plan"),
            )
        )
        retain(
            connection,
            (
                PriceSeries(
                    "day-published",
                    "NL",
                    "EUR",
                    start - timedelta(hours=1),
                    None,
                    None,
                    tuple(
                        PricePoint(
                            start + timedelta(minutes=index * 15),
                            start + timedelta(minutes=(index + 1) * 15),
                            0.1,
                            PriceKind.PUBLISHED,
                            15,
                        )
                        for index in range(quarters)
                    ),
                ),
            ),
        )
    context = {"bindings": bindings(), "seeds": [], "location": None}
    store.put_frames(
        tuple(frame(start=start + timedelta(minutes=index * 15)) for index in range(quarters)),
        context,
    )
    daily = DailySavings(runtime)
    report = daily.calculate(
        DailyCalculation(day, timezone, contract(), end + timedelta(hours=1), start)
    )
    assert report["expected_seconds"] == quarters * 900
    assert report["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(quarters * 0.3)
    assert report["scenarios"]["without_battery"]["totals"]["purchase"] == pytest.approx(
        quarters * 0.3
    )
    assert report["cash"]["savings"] == 0
    assert all(scenario["status"] == "complete" for scenario in report["scenarios"].values())


def test_upgrade_does_not_immediately_seal_old_missing_data(settlement):
    """Old partial history gets a recovery window after upgrade rather than losing its first pending HA response."""
    runtime, store, _docs, _engine, _plans = settlement
    report = DailySavings(runtime).process(
        contract(), datetime(2026, 11, 1, 12, tzinfo=UTC), SiteLocation(52, 6, "UTC")
    )
    assert report["finalized_at"] is None
    assert report["finalizes_after"] == "2026-11-05T00:00:00+00:00"
    assert store.day(finalized=True) is None


def test_missing_price_does_not_block_a_later_cash_interval(settlement):
    """An unpriced first quarter leaves a gap while the later import-only quarter compares at zero saving."""
    runtime, _store, _docs, engine, _plans = settlement
    with engine.begin() as connection:
        connection.execute(
            PUBLISHED_PRICES.delete().where(PUBLISHED_PRICES.c.start == stamp(START))
        )
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )
    assert report["cash"]["savings"] == 0
    assert report["cash"]["coverage_seconds"] == 900
    assert report["cash"]["actual_cost"] == pytest.approx(0.30)
    assert report["cash"]["without_battery_cost"] == pytest.approx(0.30)
    assert report["energy"]["grid_import"] == {"kwh": 2, "coverage_seconds": 1800}


def test_unpriced_export_cannot_reduce_the_next_quarters_bonus(settlement):
    """Unpriced export leaves a gap. The following quarter gets the independently computed bonus."""
    import json
    from dataclasses import asdict, replace

    from open_energy_planner.contracts.bonus import CounterSeed
    from open_energy_planner.storage.adapters.lifecycle.schema import SETTLEMENT_FRAMES
    from tests.app.savings.support.scenarios import problem

    runtime, store, _docs, engine, plans = settlement
    original = plans.get_plan("original-plan")
    solar_problem = problem(pv_kwh=1, load_kwh=0)
    solar_problem = replace(
        solar_problem, intervals=(replace(solar_problem.intervals[0], duration_h=0.5),)
    )
    plans.state["plan"] = {
        **original,
        "plan_id": "bonus-solar-context",
        "input_snapshot": {
            "problem": json.loads(
                json.dumps(asdict(solar_problem), default=lambda value: value.isoformat())
            )
        },
    }
    plans.save()
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.update()
            .where(ACTIVATIONS.c.activated_at == stamp(START))
            .values(plan_id=plan_key("bonus-solar-context"))
        )
        connection.execute(
            PUBLISHED_PRICES.delete().where(PUBLISHED_PRICES.c.start == stamp(START))
        )
        connection.execute(SETTLEMENT_FRAMES.delete())
    seed = CounterSeed("bonus", START - timedelta(days=1), 1.5, 10, "sensor.export", START)
    seed_wire = json.loads(json.dumps(asdict(seed), default=lambda value: value.isoformat()))
    measured = frame(imported_kwh=0, exported_kwh=0.5, pv_kwh=0.5)
    later = replace(
        frame(start=END, imported_kwh=0, exported_kwh=0.5, pv_kwh=0.5),
        meter_start={"sensor.export": 10.5},
    )
    store.put_frames(
        (measured, later), {"bindings": bindings(), "seeds": [seed_wire], "location": None}
    )
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(bonus=True), END + timedelta(days=1), START)
    )
    assert report["scenarios"]["actual"]["totals"]["grid_cash"] == 0
    assert report["scenarios"]["actual"]["totals"]["bonus"] == pytest.approx(0.05)
    assert report["scenarios"]["without_battery"]["totals"]["bonus"] == pytest.approx(0.05)
    assert report["scenarios"]["without_battery"]["coverage_seconds"] == 900
    assert report["cash"]["savings"] == 0


def test_partial_price_day_continues_after_sealing_and_expiring_raw_quarters(settlement):
    """After one unpriced quarter, 95 import-only quarters cost 28.50 on both cash sides. Next day both cost .30."""
    import json
    from dataclasses import asdict

    from open_energy_planner.contracts.bonus import CounterSeed
    from open_energy_planner.storage.adapters.lifecycle.retention import thin

    runtime, store, docs, engine, _plans = settlement
    start, end = day_window("2026-10-22", "UTC")
    seed = CounterSeed("bonus", START - timedelta(days=1), 1.5, 10, "sensor.export", start)
    context = {
        "bindings": bindings(),
        "seeds": [json.loads(json.dumps(asdict(seed), default=lambda value: value.isoformat()))],
        "location": None,
    }
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=stamp(start),
                plan_id=plan_key("original-plan"),
            )
        )
        retain(
            connection,
            (
                PriceSeries(
                    "complete-day",
                    "NL",
                    "EUR",
                    start - timedelta(hours=1),
                    None,
                    None,
                    tuple(
                        PricePoint(
                            start + timedelta(minutes=index * 15),
                            start + timedelta(minutes=(index + 1) * 15),
                            0.1,
                            PriceKind.PUBLISHED,
                            15,
                        )
                        for index in range(97)
                    ),
                ),
            ),
        )
        connection.execute(
            PUBLISHED_PRICES.delete().where(PUBLISHED_PRICES.c.start == stamp(start))
        )
        # Replace the fixture's two context-free frames before adding the complete seeded day.
        from open_energy_planner.storage.adapters.lifecycle.schema import SETTLEMENT_FRAMES

        connection.execute(SETTLEMENT_FRAMES.delete())
    store.put_frames(
        tuple(frame(start=start + timedelta(minutes=index * 15)) for index in range(96)), context
    )
    daily = DailySavings(runtime)
    report = daily.calculate(
        DailyCalculation("2026-10-22", "UTC", contract(bonus=True), end + timedelta(days=4), start)
    )
    assert report["scenarios"]["actual"]["totals"]["grid_cash"] == pytest.approx(28.5)
    report["finalized_at"] = (end + timedelta(days=4)).isoformat()
    store.put_day(report, docs, "2026-10-23")
    thin(docs, end + timedelta(days=4), "UTC")
    assert store.frames() == []
    store.put_frames((frame(start=end),), context)
    following = daily.calculate(
        DailyCalculation(
            "2026-10-23",
            "UTC",
            contract(bonus=True),
            end + timedelta(days=4),
            start,
        )
    )
    assert following["scenarios"]["actual"]["totals"]["grid_cash"] == pytest.approx(0.3)
    assert following["cash"]["savings"] == pytest.approx(0)


def test_daily_read_cannot_mix_concurrently_corrected_details_and_totals(settlement, monkeypatch):
    """A .60 cash snapshot stays consistent while another connection publishes a .80 cash correction."""
    runtime, store, docs, _engine, _plans = settlement
    daily = DailySavings(runtime)
    old = daily.calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=1), START)
    )
    corrected = daily.calculate(
        DailyCalculation("2026-10-22", "UTC", contract(buy=".4"), END + timedelta(days=2), START)
    )
    store.put_day(old, docs, "2026-10-23")
    from sqlalchemy import event

    published = False

    def publish_after_totals(_connection, _cursor, statement, _parameters, _context, _many):
        """Publish between the actual aggregate query and the following chart query."""
        nonlocal published
        if (
            not published
            and "sum(oep_savings_uncapped_days" in statement
            and "GROUP BY" not in statement
        ):
            published = True
            store.put_day(corrected, docs, "2026-10-23")

    event.listen(_engine, "after_cursor_execute", publish_after_totals)
    try:
        result = daily.overview(START.replace(hour=0), START.replace(hour=0) + timedelta(days=1))
    finally:
        event.remove(_engine, "after_cursor_execute", publish_after_totals)
    assert published
    assert result["cash"]["actual_cost"] == pytest.approx(0.6)
    assert result["days"][0]["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(0.6)
    assert result["cash"]["chart"][0]["actual_cost"] == pytest.approx(0.6)
    assert daily.overview(START.replace(hour=0), START.replace(hour=0) + timedelta(days=1))["cash"][
        "actual_cost"
    ] == pytest.approx(0.8)


@pytest.mark.parametrize("completed", [False, True])
def test_daily_http_projection_returns_matching_cash_without_internal_checkpoint(
    settlement, monkeypatch, completed
):
    """The real route serves sealed daily costs and coverage instead of replaying or exposing internal continuation."""
    import asyncio
    from types import SimpleNamespace

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.savings import api as savings_api
    from open_energy_planner.savings.api import register

    class CalendarNow(datetime):
        """Keep the HTTP calendar at the first activation day or the following day."""

        @classmethod
        def now(cls, timezone=None):
            return (START + timedelta(days=int(completed))).astimezone(timezone)

    monkeypatch.setattr(savings_api, "datetime", CalendarNow)
    runtime, store, docs, _engine, plans = settlement
    report = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", contract(), END + timedelta(days=4), START)
    )
    report["finalized_at"] = (END + timedelta(days=4)).isoformat()
    report["device_names"] = {"battery": "Archived battery"}
    report["display_sources"] = {"battery": "sensor.discharge"}
    store.put_day(report, docs, "2026-10-23")
    docs.write(
        "battery-inventory-2026-10.json",
        {
            "2026-10-22": {
                "start": report["start"],
                "end": report["end"],
                "missing": {"sensor.synthetic_soc": ["end"]},
            },
        },
    )

    async def request_report():
        """Keep the actual financial worker and HTTP response projection on the same isolated database."""
        app = web.Application()
        catalogue = SimpleNamespace(
            value={
                "entities": [
                    {"entity_id": "sensor.discharge", "energy_name": "Current battery"},
                    {"entity_id": "sensor.synthetic_soc", "device_name": "Storage cabinet"},
                ],
                "suggestions": {"batteries": [{"energy_entity": "sensor.discharge"}]},
            }
        )
        register(
            app,
            plans,
            SimpleNamespace(current=contract()),
            SimpleNamespace(current=None),
            SimpleNamespace(current=None),
            SimpleNamespace(configuration=None),
            SimpleNamespace(configuration=None),
            asyncio.Lock(),
            catalogue,
            lambda: SiteLocation(52, 6, "UTC"),
            mutation_lock=asyncio.Lock(),
        )
        async with TestClient(TestServer(app)) as client:
            params = {"start": report["start"], "end": report["end"]}
            response = await client.get("/v1/savings", params=params)
            assert response.status == 200
            data = await response.json()
            assert data["daily"] is True
            assert data["calendar"] == {
                "has_completed_days": completed,
                "min_day": "2026-10-22" if completed else None,
                "max_day": "2026-10-22" if completed else None,
            }
            assert data["cash"]["without_battery_cost"] == pytest.approx(0.6)
            assert data["cash"]["actual_cost"] == pytest.approx(0.6)
            assert data["cash"]["savings"] == 0
            assert data["days"][0]["finalized_at"] is not None
            assert "checkpoint" not in data["days"][0]
            assert response.headers["Cache-Control"] == "no-store"
            assert data["days"][0]["device_names"]["battery"] == "Current battery"
            assert data["cash"]["chart"][0]["battery_inventory"]["missing"] == [
                {"sensor": "sensor.synthetic_soc", "name": "Storage cabinet", "edges": ["end"]},
            ]
            catalogue.value["entities"][0]["energy_name"] = "Renamed battery"
            renamed = await client.get("/v1/savings", params=params)
            renamed_data = await renamed.json()
            assert renamed_data["days"][0]["device_names"]["battery"] == "Renamed battery"
            assert renamed_data["cash"] == data["cash"]
            catalogue.value["suggestions"]["batteries"] = []
            removed = await client.get("/v1/savings", params=params)
            assert (await removed.json())["days"][0]["device_names"][
                "battery"
            ] == "Archived battery"
            assert store.day(finalized=True)["device_names"] == {"battery": "Archived battery"}
            await _assert_malformed_inventory_leaves_cash(client, docs, report)

    asyncio.run(request_report())


async def _assert_malformed_inventory_leaves_cash(client, docs, report):
    """The authenticated projection treats malformed stock evidence as an explanatory gap."""
    docs.write(
        "battery-inventory-2026-10.json",
        {
            "2026-10-22": {
                "start": report["start"],
                "end": report["end"],
                "missing": ["sensor.synthetic_soc"],
            },
        },
    )
    malformed = await client.get(
        "/v1/savings",
        params={
            "start": report["start"],
            "end": report["end"],
        },
    )
    assert malformed.status == 200
    cash = (await malformed.json())["cash"]
    assert cash["actual_cost"] == pytest.approx(0.6)
    assert cash["chart"][0]["battery_inventory"] == {
        "issue": "Battery inventory history is unavailable for this period.",
    }


def test_daily_inventory_receipt_archives_all_batteries_without_revising_cash(settlement):
    """Two home batteries contribute their signed kWh and a database reopen retains only the total."""
    runtime, store, documents, engine, plans = settlement
    start, end = day_window(START.date().isoformat(), "UTC")
    report = DailySavings(runtime).calculate(
        DailyCalculation(START.date().isoformat(), "UTC", contract(), end, START)
    )
    store.put_day(report, documents, end.date().isoformat())
    before = DailySavings(runtime).overview(start, end)["cash"]["savings"]
    request = {
        "version": "inventory-request",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "battery_inventory": {
            "day": start.date().isoformat(),
            "timezone": "UTC",
            "forward": True,
            "batteries": {
                "battery_first": ["sensor.first_soc", 20],
                "battery_second": ["sensor.second_soc", 10],
            },
        },
    }
    observations = {
        "sensor.first_soc": [[start.isoformat(), 15], [end.isoformat(), 55]],
        "sensor.second_soc": [[start.isoformat(), 65], [end.isoformat(), 35]],
    }
    body = {"request_version": "inventory-request", "battery_inventory": observations}
    runtime.receive(request, body, end, None)
    reopened = SavingsRuntime(SettlementStore(engine), SqlDocuments(engine, "savings"), plans)
    overview = DailySavings(reopened).overview(start, end)
    assert overview["cash"]["savings"] == before
    assert overview["cash"]["chart"][0]["battery_inventory"] == {"kwh": 5}

    observations["sensor.second_soc"][1] = None
    runtime.receive(request, body, end, None)
    assert DailySavings(reopened).overview(start, end)["cash"]["chart"][0]["battery_inventory"] == {
        "missing": {"sensor.second_soc": ["end"]},
    }

    observations["sensor.second_soc"][1] = [(end + timedelta(seconds=1)).isoformat(), 35]
    with pytest.raises(ValueError, match="Invalid battery inventory response"):
        runtime.receive(request, body, end, None)
    assert DailySavings(reopened).overview(start, end)["cash"]["chart"][0]["battery_inventory"] == {
        "missing": {"sensor.second_soc": ["end"]},
    }


def test_unreadable_inventory_keeps_daily_cash_visible(settlement):
    """An invalid inventory archive is an explanatory gap and does not change monetary results."""
    runtime, store, documents, _engine, _plans = settlement
    start, end = day_window(START.date().isoformat(), "UTC")
    report = DailySavings(runtime).calculate(
        DailyCalculation(START.date().isoformat(), "UTC", contract(), end, START)
    )
    store.put_day(report, documents, end.date().isoformat())
    documents.write("battery-inventory-2026-10.json", {START.date().isoformat(): None})
    overview = DailySavings(runtime).overview(start, end)
    assert overview["cash"]["actual_cost"] == pytest.approx(0.6)
    assert overview["cash"]["chart"][0]["battery_inventory"] == {
        "issue": "Battery inventory history is unavailable for this period.",
    }


def test_inventory_offer_keeps_dst_bounds_and_uses_archived_batteries(settlement, monkeypatch):
    """The latest local day can offer its archived sensors while the cash window still has work."""
    runtime, store, documents, _engine, plans = settlement
    start, end = day_window("2026-10-25", "Europe/Amsterdam")
    first = start - timedelta(days=2)
    now = end + timedelta(hours=1)
    monkeypatch.setattr(store, "first_activation", lambda: first.isoformat())
    first_binding = {
        "activated_at": first.isoformat(),
        "plan_id": "archived",
        "context_hash": "archived-binding",
    }
    monkeypatch.setattr(store, "activations", lambda *_window, **_options: [first_binding])
    monkeypatch.setattr(
        plans,
        "get_context",
        lambda _plan_id: {
            "comparison_bindings": {
                "batteries": [
                    {
                        "device_id": "home_a",
                        "soc_entity": "sensor.home_a",
                        "capacity_kwh": 12,
                        "charge_energy_entity": "sensor.a_in",
                        "energy_entity": "sensor.a_out",
                    },
                    {
                        "device_id": "home_b",
                        "soc_entity": "sensor.home_b",
                        "capacity_kwh": 20,
                        "charge_energy_entity": "sensor.b_in",
                        "energy_entity": "sensor.b_out",
                    },
                ],
            }
        },
    )
    documents.write(
        "daily-progress.json", {"next": end.date().isoformat(), "timezone": "Europe/Amsterdam"}
    )
    arguments = replace(_empty_request(now), location=SiteLocation(52, 5, "Europe/Amsterdam"))
    assert runtime.request(arguments)["start"] != start.isoformat()
    inventory = runtime.battery_inventory_request(arguments)
    assert inventory["start"] == "2026-10-24T22:00:00+00:00"
    assert inventory["end"] == "2026-10-25T23:00:00+00:00"
    assert inventory["battery_inventory"]["batteries"] == {
        "home_a": ["sensor.home_a", 12],
        "home_b": ["sensor.home_b", 20],
    }
    assert inventory["battery_inventory"]["energy_meters"] == {
        "home_a": ["sensor.a_in", "sensor.a_out"],
        "home_b": ["sensor.b_in", "sensor.b_out"],
    }
    # Keep a measured stock result from the previous archive, even after raw history expires.
    documents.write(
        "battery-inventory-progress.json",
        {"timezone": "Europe/Amsterdam", "forward": end.date().isoformat(), "older": "2026-10-23"},
    )
    documents.write(
        "battery-inventory-2026-10.json",
        {
            "2026-10-25": {"start": start.isoformat(), "end": end.isoformat(), "kwh": 3},
        },
    )
    readings = {"sensor.a_in": 20, "sensor.a_out": 12, "sensor.b_in": 10, "sensor.b_out": 14}
    runtime.receive(
        inventory,
        {
            "request_version": inventory["version"],
            "battery_inventory": {"sensor.home_a": [None, None], "sensor.home_b": [None, None]},
            "battery_energy": readings,
        },
        now,
        arguments.location,
    )
    assert not documents.exists("capture.json")
    assert runtime.battery_inventory_request(arguments)["battery_inventory"]["day"] == "2026-10-24"
    preserved = documents.read("battery-inventory-2026-10.json")
    recorded = preserved["2026-10-25"]
    assert recorded["kwh"] == 3
    assert recorded["energy"] == {"in_kwh": 30, "out_kwh": 26, "estimated": False}
    switched = replace(arguments, location=SiteLocation(52, 5, "UTC"))
    assert runtime.battery_inventory_request(switched) is None
    mismatched = {
        **inventory,
        "battery_inventory": {**inventory["battery_inventory"], "timezone": "UTC"},
    }
    with pytest.raises(ValueError, match="Invalid battery inventory response"):
        runtime.receive(
            mismatched,
            {
                "request_version": inventory["version"],
                "battery_inventory": {"sensor.home_a": [None, None], "sensor.home_b": [None, None]},
                "battery_energy": readings,
            },
            now,
            switched.location,
        )
    assert documents.read("battery-inventory-2026-10.json") == preserved
    original_context = plans.get_context
    monkeypatch.setattr(
        store,
        "activations",
        lambda window_start, _window_end, **_options: [
            first_binding,
            {
                "activated_at": (window_start + timedelta(hours=2)).isoformat(),
                "plan_id": "changed",
                "context_hash": "different-batteries",
            },
        ],
    )
    monkeypatch.setattr(
        plans,
        "get_context",
        lambda plan_id: (
            {"comparison_bindings": {"batteries": []}}
            if plan_id == "changed"
            else original_context(plan_id)
        ),
    )
    changed = runtime.battery_inventory_request(arguments)
    assert changed["battery_inventory"]["batteries"] is None
    runtime.receive(
        changed,
        {"request_version": changed["version"], "battery_inventory": {}, "battery_energy": {}},
        now,
        arguments.location,
    )
    archived = documents.read("battery-inventory-2026-10.json")
    assert archived["2026-10-24"]["issue"] == (
        "Historical battery configuration is unavailable or changed in this period."
    )


def test_monthly_inventory_requires_all_selected_days(settlement):
    """A missing middle date leaves a monthly gap instead of displaying a partial signed total."""
    from open_energy_planner.savings.inventory import chart_inventory

    _runtime, _store, documents, _engine, _plans = settlement
    start, end = day_window("2026-10-25", "Europe/Amsterdam")
    following = end + timedelta(days=1)
    final = following + timedelta(days=1)
    first = {"start": start.isoformat(), "end": end.isoformat(), "kwh": 6}
    middle = {"start": end.isoformat(), "end": following.isoformat(), "kwh": -4}
    last = {"start": following.isoformat(), "end": final.isoformat(), "kwh": -3}
    month = {"2026-10-25": first, "2026-10-27": last}
    bin_row = {"period": "2026-10", "start": start.isoformat(), "end": final.isoformat()}
    documents.write("battery-inventory-2026-10.json", month)
    missing = chart_inventory(bin_row, documents.read("battery-inventory-2026-10.json"))
    assert missing == {
        "issue": "Battery inventory history is unavailable for this period.",
    }
    documents.write("battery-inventory-2026-10.json", {**month, "2026-10-26": middle})
    complete = chart_inventory(bin_row, documents.read("battery-inventory-2026-10.json"))
    assert complete == {"kwh": -1}


def test_energy_history_gap_preserves_measured_inventory(settlement):
    """Missing or malformed meter data leaves a gap independently of real stock evidence."""
    from open_energy_planner.savings.inventory import chart_battery_activity

    _runtime, _store, documents, _engine, _plans = settlement
    start, end = day_window("2026-10-25", "Europe/Amsterdam")
    report = {"period": "2026-10-25", "start": start.isoformat(), "end": end.isoformat()}
    for energy, expected in (
        ({"missing": ["sensor.fixture_charge"]}, {"missing": ["sensor.fixture_charge"]}),
        (
            {"in_kwh": "invalid", "out_kwh": 2},
            {"issue": "Battery energy history is unavailable for this period."},
        ),
    ):
        month = {"2026-10-25": {**report, "kwh": 3, "energy": energy}}
        del month["2026-10-25"]["period"]
        documents.write("battery-inventory-2026-10.json", month)
        stock, flow = chart_battery_activity(
            report, documents.read("battery-inventory-2026-10.json")
        )
        assert stock == {"kwh": 3}
        assert flow == expected


def _seed_historical_battery_plan(plans, engine, start):
    """Provide one original battery configuration throughout an archived calendar day."""
    original_id = "fixture-expired-battery-plan"
    original = {
        **plans.get_plan("original-plan"),
        "plan_id": original_id,
        "comparison_bindings": {
            "batteries": [
                {
                    "device_id": "home",
                    "soc_entity": "sensor.fixture_soc",
                    "capacity_kwh": 20,
                    "energy_entity": "sensor.fixture_out",
                    "charge_energy_entity": "sensor.fixture_in",
                }
            ],
        },
    }
    plans.state["plan"] = original
    plans.save()
    with engine.begin() as connection:
        historical_key = connection.scalar(select(plan_key(original_id)))
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=stamp(start),
                plan_id=historical_key,
            )
        )
        connection.execute(
            ACTIVATIONS.update()
            .where(ACTIVATIONS.c.activated_at == stamp(START))
            .values(plan_id=historical_key)
        )
    return original_id


def _expire_battery_calculation_context(engine, original_id):
    """Reproduce compact archive retention while leaving the original leaf available."""
    from open_energy_planner.storage.adapters.lifecycle.schema import PLAN_CONTEXTS

    with engine.begin() as connection:
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id == plan_key(original_id))
            .values(payload=None)
        )


def test_finalized_battery_bindings_survive_expired_calculation_context(settlement, monkeypatch):
    """Recover a finalized day's original meter leaf after calculation context expiry."""
    runtime, store, documents, engine, plans = settlement
    start, end = day_window(START.date().isoformat(), "UTC")
    original_id = _seed_historical_battery_plan(plans, engine, start)
    _expire_battery_calculation_context(engine, original_id)
    assert plans.get_context(original_id) is None
    report = DailySavings(runtime).calculate(
        DailyCalculation(START.date().isoformat(), "UTC", contract(), end, START)
    )
    report["day_plan_id"] = original_id
    report["finalized_at"] = end.isoformat()
    store.put_day(report, documents, end.date().isoformat())
    arguments = _empty_request(end + timedelta(hours=1))
    request = runtime.battery_inventory_request(arguments)
    assert request["battery_inventory"]["energy_meters"] == {
        "home": ["sensor.fixture_in", "sensor.fixture_out"],
    }
    documents.write(
        "battery-inventory-2026-10.json",
        {
            "2026-10-22": {"start": start.isoformat(), "end": end.isoformat(), "kwh": 2},
        },
    )
    monkeypatch.setattr(plans, "get_plan", lambda *_args, **_kwargs: None)
    unavailable = runtime.battery_inventory_request(arguments)
    assert unavailable["battery_inventory"]["energy_meters"] is None
    assert unavailable["battery_inventory"]["meters_changed"] is False
    runtime.receive(
        unavailable,
        {"request_version": unavailable["version"], "battery_inventory": {}, "battery_energy": {}},
        end + timedelta(hours=1),
        None,
    )
    archived = documents.read("battery-inventory-2026-10.json")["2026-10-22"]
    assert archived["kwh"] == 2
    assert archived["energy"] == {"issue": "Battery energy history is unavailable for this period."}


def test_new_savings_day_seals_meter_bindings_before_context_expiry(settlement, monkeypatch):
    """A newly sealed day supplies the exact old meter bindings after both plan sources expire."""
    runtime, store, documents, engine, plans = settlement
    day = START.date().isoformat()
    start, end = day_window(day, "UTC")
    original_id = _seed_historical_battery_plan(plans, engine, start)
    documents.write("daily-upgrade.json", {"day": day, "timezone": "UTC"})
    documents.write("daily-progress.json", {"next": day, "timezone": "UTC"})
    report = DailySavings(runtime).process(
        contract(), end + timedelta(days=4), SiteLocation(52, 5, "UTC")
    )
    assert report["finalized_at"]
    assert store.day(after=start, before=end, finalized=True)["battery_sources"][
        "energy_meters"
    ] == {
        "home": ["sensor.fixture_in", "sensor.fixture_out"],
    }
    assert "battery_sources" not in DailySavings(runtime).overview(start, end)["days"][0]
    _expire_battery_calculation_context(engine, original_id)
    monkeypatch.setattr(plans, "get_plan", lambda *_args, **_kwargs: None)
    offer = runtime.battery_inventory_request(_empty_request(end + timedelta(hours=1)))
    assert offer["battery_inventory"]["energy_meters"] == {
        "home": ["sensor.fixture_in", "sensor.fixture_out"],
    }


@pytest.mark.parametrize("eventually_available", [True, False])
def test_late_battery_statistics_retry_without_stopping_backfill(settlement, eventually_available):
    """Retry a missing meter twice while older days continue to be recorded."""
    from open_energy_planner.savings.inventory import inventory_request

    runtime, _store, documents, _engine, _plans = settlement
    first = datetime(2026, 10, 20, tzinfo=UTC)
    now = datetime(2026, 10, 26, 12, tzinfo=UTC)
    documents.write("daily-progress.json", {"next": "2026-10-26", "timezone": "UTC"})

    def receive(moment, day, attempt, charge):
        """Pass the selected completed day through the regular report intake."""
        request = inventory_request(documents, (first, moment), "UTC")
        details = request["battery_inventory"]
        assert details["day"] == day
        assert details["attempt"] == attempt
        request["version"] = "fixture"
        details.update(
            batteries={},
            energy_meters={"home": ["sensor.fixture_in", "sensor.fixture_out"]},
        )
        runtime.receive(
            request,
            {
                "request_version": "fixture",
                "battery_inventory": {},
                "battery_energy": {"sensor.fixture_in": charge, "sensor.fixture_out": 4},
            },
            moment,
            None,
        )

    receive(now, "2026-10-25", 0, None)
    receive(now + timedelta(minutes=5), "2026-10-24", 0, 7)
    receive(now + timedelta(minutes=31), "2026-10-25", 1, None)
    receive(now + timedelta(hours=7), "2026-10-23", 0, 7)
    receive(now + timedelta(hours=7), "2026-10-25", 2, 8 if eventually_available else None)
    progress = documents.read("battery-energy-progress.json")
    assert progress["older"] == "2026-10-22"
    assert progress["retries"] == {}
    result = documents.read("battery-inventory-2026-10.json")["2026-10-25"]["energy"]
    assert result == (
        {"in_kwh": 8, "out_kwh": 4, "estimated": False}
        if eventually_available
        else {"missing": ["sensor.fixture_in"]}
    )
