"""Settlement failures expose bounded evidence guidance while retaining raw archives and status semantics."""

import asyncio
import logging
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.savings import api as savings_api
from open_energy_planner.savings import daily
from open_energy_planner.savings.daily import DailyCalculation
from open_energy_planner.savings.meter_timing import admit_timing
from open_energy_planner.savings.runtime import SavingsRuntime, SettlementRequest
from open_energy_planner.savings.storage.adapters.sqlalchemy import SettlementStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.savings.support.scenarios import START, bindings, contract, frame, prices

PRIVATE_EVIDENCE = (
    "postgresql://private-user:SECRET_PASSWORD@private.invalid/archive?token=SECRET_TOKEN"
)


def test_archive_maintenance_failure_does_not_report_a_financial_failure(
    tmp_path, monkeypatch, caplog
):
    """An isolated retention failure retains usable financial status and logs locations without secret exception values."""
    repository = SqlPlanRepository(tmp_path)

    def failed_retention(_documents, _now, _timezone):
        """Exercise the actual worker's unexpected maintenance-error boundary with private-value sentinels."""
        raise RuntimeError(PRIVATE_EVIDENCE)

    monkeypatch.setattr(savings_api, "thin", failed_retention)

    async def observe_worker():
        """Wait for the real maintenance attempt rather than substituting financial execution."""
        app = web.Application()
        _, _, runtime = savings_api.register(
            app,
            repository,
            SimpleNamespace(current=None),
            SimpleNamespace(current=None),
            SimpleNamespace(current=None),
            SimpleNamespace(configuration=None),
            SimpleNamespace(configuration=None),
            asyncio.Lock(),
            SimpleNamespace(value=None),
            lambda: SiteLocation(52, 6, "UTC"),
            mutation_lock=asyncio.Lock(),
        )
        async with TestServer(app):
            async with asyncio.timeout(3):
                while not any(
                    record.name == savings_api.__name__
                    and record.getMessage().startswith("Archive maintenance failed")
                    for record in caplog.records
                ):
                    await asyncio.sleep(0.01)
            assert runtime.issue is None
            assert runtime.attention is False

    try:
        with caplog.at_level(logging.INFO, logger=savings_api.__name__):
            asyncio.run(observe_worker())
        assert "failed_retention" in caplog.text
        assert "SECRET_PASSWORD" not in caplog.text
        assert "SECRET_TOKEN" not in caplog.text
    finally:
        repository.close()


def daily_savings(measured):
    """Use published prices for each test quarter and explicit market identity in the rows."""
    market = [price for interval in measured for price in prices(interval.start)]
    store = SimpleNamespace(
        published=lambda *_: market,
        context_plan=lambda *_: None,
        activations=lambda *_: (),
    )
    runtime = SimpleNamespace(
        store=store,
        documents=None,
        plans=SimpleNamespace(day_plan=lambda *_: None),
        issue=None,
        attention=False,
    )
    return daily.DailySavings(runtime)


def supply_measured_rows(monkeypatch, measured, invalid):
    """Simulate retained rows at the archive boundary, with duplicate meter bindings for invalid quarters."""
    rows = []
    for index, interval in enumerate(measured):
        selected = bindings()
        if index in invalid:
            selected["terms"].append(selected["terms"][0])
        context = {
            "bindings": selected,
            "location": None,
            "market_identity": {"currency": "EUR", "market_area": "NL"},
        }
        rows.append((interval, {"context": context}))
    monkeypatch.setattr(daily, "_measured_rows", lambda *_: iter(rows))


def test_daily_invalid_quarters_keep_coverage_visible_without_action_required(monkeypatch):
    """Recurring invalid evidence stays visible as missing coverage without a Home Assistant alert."""
    measured = [frame(start=START + timedelta(minutes=15 * index)) for index in range(3)]
    savings = daily_savings(measured)
    selected_contract = contract()
    after_midnight = START.replace(hour=0) + timedelta(days=1)
    day = START.date().isoformat()
    for attempt, invalid in enumerate(((0,), (0,), (0,), (0, 1), (), (1,))):
        supply_measured_rows(monkeypatch, measured, invalid)
        report = savings.calculate(
            DailyCalculation(
                day,
                "UTC",
                selected_contract,
                after_midnight + timedelta(seconds=30 * attempt),
                START,
            )
        )
        assert report["cash"]["coverage_seconds"] == 900 * (3 - len(invalid))
        gaps = report["scenarios"]["actual"]["missing"]
        for index in invalid:
            assert any(
                gap["start"] <= measured[index].start.isoformat() < gap["end"]
                and gap["reason"] == "Required prices or physical evidence are unavailable."
                for gap in gaps
            )
        assert savings.runtime.attention is False
        if invalid:
            assert savings.runtime.issue.startswith("Retained settlement evidence is invalid.")
        else:
            assert savings.runtime.issue is None


def test_daily_negative_household_keeps_grid_cost_and_explains_the_comparison_gap(monkeypatch):
    """A late battery counter can invalidate the comparison while leaving metered grid cost usable."""
    measured = frame(imported_kwh=0.36)
    measured = replace(measured, channels={**measured.channels, "sensor.charge": 0.9})
    selected = bindings()
    selected["terms"].append({"entity_id": "sensor.charge", "sign": -1})
    context = {
        "bindings": selected,
        "location": None,
        "market_identity": {"currency": "EUR", "market_area": "NL"},
    }
    savings = daily_savings([measured])
    rows = [(measured, {"context": context})]
    monkeypatch.setattr(daily, "_measured_rows", lambda *_: iter(rows))

    report = savings.calculate(
        DailyCalculation(
            START.date().isoformat(), "UTC", contract(), START + timedelta(days=1), START
        )
    )

    actual, comparison = (report["scenarios"][kind] for kind in ("actual", "without_battery"))
    assert actual["totals"]["grid_cash"] == pytest.approx(0.108)
    assert actual["coverage_seconds"] == 900
    assert comparison["coverage_seconds"] == report["cash"]["coverage_seconds"] == 0
    assert {
        "start": measured.start.isoformat(),
        "end": measured.end.isoformat(),
        "reason": (
            "The energy meters imply negative household consumption. "
            "Check that the battery, grid and solar counters cover the same interval."
        ),
    } in comparison["missing"]
    assert savings.runtime.issue == "Measured household balance is negative"
    assert savings.runtime.attention is False


def test_daily_contract_gap_still_requests_action_after_an_unknown_evidence_failure(monkeypatch):
    """An invalid first quarter and an uncovered second quarter leave only the third chargeable."""
    measured = [frame(start=START + timedelta(minutes=15 * index)) for index in range(3)]
    savings = daily_savings(measured)
    selected_contract = contract()
    tariff = replace(selected_contract.periods[0], effective_from=measured[2].start)
    selected_contract = replace(selected_contract, periods=(tariff,))
    supply_measured_rows(monkeypatch, measured, (0,))
    report = savings.calculate(
        DailyCalculation(
            START.date().isoformat(), "UTC", selected_contract, START + timedelta(days=1), START
        )
    )
    assert report["cash"]["coverage_seconds"] == 900
    assert {
        "start": measured[0].start.isoformat(),
        "end": measured[1].end.isoformat(),
        "reason": "Required prices or physical evidence are unavailable.",
    } in report["scenarios"]["actual"]["missing"]
    assert savings.runtime.attention is True
    assert savings.runtime.issue == "Contract coverage is missing"


def _late_battery_quarters():
    """Create a 1 kWh charge increment whose late attribution makes the second quarter negative."""
    boundary = START + timedelta(minutes=15)
    charge = "sensor.charge"
    before = frame(imported_kwh=1)
    after = frame(start=boundary, imported_kwh=0.44)
    before = replace(before, channels={**before.channels, charge: 0})
    after = replace(after, channels={**after.channels, charge: 1}, meter_start={charge: 99})
    selected = bindings()
    selected["terms"].append({"entity_id": charge, "sign": -1})
    selected["batteries"][0].update(charge_energy_entity=charge, power_entity="sensor.power")
    context = {
        "bindings": selected,
        "location": None,
        "market_identity": {"currency": "EUR", "market_area": "NL"},
    }
    return before, after, context


def _timing_reply(pending, boundary, case):
    """Represent Recorder's original 99 to 100 kWh step with 0.6 kWh before the boundary."""
    counter, counter_end = {"reset": (99, 2), "wrong_counter": (40, 41)}.get(case, (99, 100))
    witness = [
        "sensor.charge",
        (boundary - timedelta(minutes=6)).isoformat(),
        (boundary + timedelta(minutes=4)).isoformat(),
        counter,
        counter_end,
        0.25 if case == "power_mismatch" else 0.6,
        0.4,
    ]
    return {
        "request_version": pending["version"],
        "frames": [],
        "imports": pending["bindings"]["imports"],
        "exports": pending["bindings"]["exports"],
        "scanned_until": pending["end"],
        "battery_timing": [witness],
    }


@pytest.mark.parametrize("bad_meter", [None, "sensor.unrequested", "sensor.charge"])
def test_timing_receipt_rejects_malformed_unrequested_and_duplicate_meters(bad_meter):
    """Only a single well-formed witness for each requested battery may enter the archive."""
    _, after, context = _late_battery_quarters()
    pending = {
        "version": "synthetic",
        "bindings": context["bindings"],
        "end": after.end.isoformat(),
        "battery_timing": {
            "sensor.charge": ["sensor.power", False],
            "sensor.second_charge": ["sensor.second_power", False],
        },
    }
    rows = _timing_reply(pending, after.start, "valid")["battery_timing"]
    rows.append([bad_meter, *rows[0][1:]])
    with pytest.raises(ValueError, match="Invalid battery timing"):
        admit_timing(pending, rows, START, after.end)


def _assert_timing_cash(report, original, case):
    """Check independent quarter rates and insist on the original matched result when repair fails."""
    cash = report["cash"]
    if case == "valid":
        assert report["scenarios"]["actual"] == original["scenarios"]["actual"]
        assert cash["actual_cost"] == pytest.approx(0.376)
        assert cash["without_battery_cost"] == pytest.approx(0.096)
        assert cash["estimated_seconds"] == cash["coverage_seconds"] == 1800
    else:
        assert cash["without_battery_cost"] == pytest.approx(0.20)
        assert cash["estimated_seconds"] == 0
        assert cash["coverage_seconds"] == 900


@pytest.mark.parametrize("day_age", [1, 10])
def test_partial_timing_receipt_retries_the_remaining_battery_after_restart(
    tmp_path, monkeypatch, day_age
):
    """The first 0.6 kWh move is insufficient. A later 0.5 kWh witness repairs both quarters."""
    before, after, context = _late_battery_quarters()
    boundary = after.start
    now = START + timedelta(days=day_age)
    charge = "sensor.second_charge"
    before = replace(before, channels={**before.channels, "sensor.import": 1.2, charge: 0})
    after = replace(
        after,
        channels={**after.channels, charge: 0.5},
        meter_start={**after.meter_start, charge: 20},
    )
    selected = context["bindings"]
    selected["terms"].append({"entity_id": charge, "sign": -1})
    selected["batteries"].append(
        {
            "device_id": "second",
            "energy_entity": "sensor.second_discharge",
            "charge_energy_entity": charge,
            "power_entity": "sensor.second_power",
        }
    )
    tariffs = [{**prices(START)[0], "price": 0.20}, {**prices(boundary)[0], "price": 0.40}]
    site = SiteLocation(52, 5, "UTC")
    selected_contract = contract(buy="market", sell="market")
    settings = SettlementRequest(
        now,
        SimpleNamespace(batteries=()),
        SimpleNamespace(sources=()),
        SimpleNamespace(terms=()),
        site,
    )

    with closing(SqlPlanRepository(tmp_path)) as repository:
        store = SettlementStore(repository.engine)
        monkeypatch.setattr(store, "first_activation", lambda: START.isoformat())
        monkeypatch.setattr(store, "published", lambda *_: tariffs)
        documents = SqlDocuments(repository.engine, "savings")
        plans = SimpleNamespace(day_plan=lambda *_: None)
        runtime = SavingsRuntime(store, documents, plans)
        # A retained tail lets the recovery cursor wrap without competing measurement gaps.
        quarter = timedelta(minutes=15)
        day_end = START.replace(hour=0) + timedelta(days=1)
        tail_count = (day_end - after.end) // quarter
        tail = [
            replace(
                before, start=after.end + index * quarter, end=after.end + (index + 1) * quarter
            )
            for index in range(tail_count)
        ]
        store.put_frames((before, after, *tail), context)
        original = store.frames()
        documents.write("capture.json", {"end": now.isoformat()})
        first_report = daily.DailySavings(runtime).process(selected_contract, now, site)
        assert first_report["finalized_at"] is None
        # Revisit the old provisional day once the worker has caught up to today.
        caught_up = {"timezone": site.timezone, "next": now.date().isoformat()}
        documents.write("daily-progress.json", caught_up)
        first = runtime.request(settings)
        assert set(first["battery_timing"]) == {"sensor.charge", charge}
        runtime.receive(first, _timing_reply(first, boundary, "valid"), now, site)

        restarted = SavingsRuntime(store, SqlDocuments(repository.engine, "savings"), plans)
        savings = daily.DailySavings(restarted)
        partial = savings.process(selected_contract, now, site)
        assert partial["cash"]["coverage_seconds"] == 900
        second = restarted.request(settings)
        assert second["battery_timing"] == {charge: ["sensor.second_power", False]}
        assert second["version"] != first["version"]
        reply = _timing_reply(second, boundary, "valid")
        reply["battery_timing"][0][0] = charge
        reply["battery_timing"][0][3:] = [20, 20.5, 0.5, 0]
        restarted.receive(second, reply, now, site)
        documents.write("daily-progress.json", caught_up)
        repaired = savings.process(selected_contract, now, site)
        assert repaired["day"] == first_report["day"]
        assert repaired["cash"]["actual_cost"] == pytest.approx(0.416)
        assert repaired["cash"]["without_battery_cost"] == pytest.approx(0.036)
        assert repaired["cash"]["coverage_seconds"] == repaired["cash"]["estimated_seconds"] == 1800
        assert store.frames() == original


@pytest.mark.parametrize(
    "case", ["valid", "no_price", "reset", "wrong_counter", "power_mismatch", "changed_binding"]
)
def test_provisional_day_recovers_late_battery_meter_after_restart(tmp_path, monkeypatch, case):
    """Shift 0.6 kWh to the first quarter for comparison, pricing it at 0.20 instead of 0.40."""
    before, after, context = _late_battery_quarters()
    boundary, end = after.start, after.end
    now = START + timedelta(days=1)
    selected = context["bindings"]
    tariffs = [{**prices(START)[0], "price": 0.20}, {**prices(boundary)[0], "price": 0.40}]
    site = SiteLocation(52, 5, "UTC")
    selected_contract = contract(buy="market", sell="market")

    with closing(SqlPlanRepository(tmp_path)) as repository:
        store = SettlementStore(repository.engine)
        monkeypatch.setattr(store, "first_activation", lambda: START.isoformat())
        monkeypatch.setattr(store, "published", lambda *_: tariffs)
        documents = SqlDocuments(repository.engine, "savings")
        runtime = SavingsRuntime(store, documents, SimpleNamespace(day_plan=lambda *_: None))
        store.put_frames((before,), context)
        if case == "changed_binding":
            battery = {**selected["batteries"][0], "power_entity": "sensor.new_power"}
            context = {**context, "bindings": {**selected, "batteries": [battery]}}
        store.put_frames((after,), context)
        retained = store.frames()
        documents.write("capture.json", {"end": now.isoformat()})
        first = daily.DailySavings(runtime).process(selected_contract, now, site)
        assert first["cash"]["coverage_seconds"] == 900
        assert first["finalized_at"] is None
        arguments = SettlementRequest(
            now,
            SimpleNamespace(batteries=()),
            SimpleNamespace(sources=()),
            SimpleNamespace(terms=()),
            site,
        )
        pending = runtime.request(arguments)
        if case == "changed_binding":
            assert "battery_timing" not in pending
            assert first["cash"]["estimated_seconds"] == 0
            return
        assert pending["battery_timing"] and pending["bindings"] == selected
        assert (pending["start"], pending["end"]) == (START.isoformat(), end.isoformat())
        runtime.receive(pending, _timing_reply(pending, boundary, case), now, site)
        restarted = daily.DailySavings(
            SavingsRuntime(store, SqlDocuments(repository.engine, "savings"), runtime.plans)
        )
        if case == "no_price":
            tariffs.pop()
        report = restarted.process(selected_contract, now, site)
        assert report["energy"] == first["energy"]
        assert store.frames() == retained
        _assert_timing_cash(report, first, case)

        late = now + timedelta(days=5)
        documents.write(
            "daily-progress.json", {"timezone": site.timezone, "next": late.date().isoformat()}
        )
        finalized = restarted.process(selected_contract, late, site)
        assert finalized["finalized_at"] is not None
        assert restarted.runtime._next_recovery_day(START, now, site.timezone) is None
