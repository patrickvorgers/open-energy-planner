"""Settlement failures expose bounded evidence guidance while retaining raw archives and status semantics."""

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer

from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.savings import api as savings_api
from open_energy_planner.savings import daily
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
        _, runtime = savings_api.register(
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


def test_daily_invalid_quarters_keep_coverage_visible_without_action_required(monkeypatch):
    """Recurring invalid evidence stays visible as missing coverage without a Home Assistant alert."""
    measured = [frame(start=START + timedelta(minutes=15 * index)) for index in range(3)]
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
    savings = daily.DailySavings(runtime)
    selected_contract = contract()
    after_midnight = START.replace(hour=0) + timedelta(days=1)
    day = START.date().isoformat()
    for attempt, invalid in enumerate(((0,), (0,), (0,), (0, 1), (), (1,))):
        rows = []
        for index, interval in enumerate(measured):
            selected = bindings()
            if index in invalid:
                selected["terms"].append(selected["terms"][0])
            rows.append(
                (
                    interval,
                    {
                        "context": {
                            "bindings": selected,
                            "location": None,
                            "market_identity": {"currency": "EUR", "market_area": "NL"},
                        }
                    },
                )
            )
        monkeypatch.setattr(daily, "_measured_rows", lambda *_, rows=rows: iter(rows))
        report = savings.calculate(
            day, "UTC", selected_contract, after_midnight + timedelta(seconds=30 * attempt), START
        )
        assert report["cash"]["coverage_seconds"] == 900 * (3 - len(invalid))
        gaps = report["scenarios"]["actual"]["missing"]
        for index in invalid:
            assert any(
                gap["start"] <= measured[index].start.isoformat() < gap["end"]
                and gap["reason"] == "Required prices or physical evidence are unavailable."
                for gap in gaps
            )
        assert runtime.attention is False
        if invalid:
            assert runtime.issue.startswith("Retained settlement evidence is invalid.")
        else:
            assert runtime.issue is None


def test_daily_contract_gap_still_requests_action_after_an_unknown_evidence_failure():
    """A specific contract issue still reaches Home Assistant after a generic gap."""
    runtime = SimpleNamespace(store=None, documents=None, issue=None, attention=False)
    savings = daily.DailySavings(runtime)
    savings._problem(ValueError(PRIVATE_EVIDENCE))
    assert runtime.attention is False
    savings._problem(ValueError("Contract coverage is missing"))
    assert runtime.attention is True
    assert runtime.issue == "Contract coverage is missing"
