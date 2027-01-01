"""Capture recovery cannot erase a financial failure or leave an unexplained action flag."""

import asyncio
import json
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from open_energy_planner.demand.calculation.model import EnergyTerm
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.savings import api as savings_api
from open_energy_planner.savings.daily import DailySavings
from open_energy_planner.savings.runtime import SettlementRequest
from open_energy_planner.savings.storage.adapters.sqlalchemy import stamp
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATIONS
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.savings.support.scenarios import END, START, contract, frame, problem
from tests.database.support.plan_identity import plan_key


def settlement_service(repository, location):
    """Use real capture storage and daily processing with a same-day original activation."""
    document = {
        "plan_id": "same-day-original",
        "generated_at": START.isoformat(),
        "strategy": "minimize cost",
        "solution_status": "optimal",
        "steps": [],
        "input_snapshot": {
            "problem": json.loads(
                json.dumps(asdict(problem()), default=lambda value: value.isoformat())
            )
        },
    }
    repository.state["plan"] = document
    repository.save()
    with repository.engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=stamp(START),
                plan_id=plan_key(document["plan_id"]),
            )
        )
    app = web.Application()
    capture, _, runtime = savings_api.register(
        app,
        repository,
        SimpleNamespace(current=contract()),
        SimpleNamespace(current=None),
        SimpleNamespace(current=SimpleNamespace(batteries=())),
        SimpleNamespace(configuration=SimpleNamespace(sources=())),
        SimpleNamespace(
            configuration=SimpleNamespace(
                terms=(EnergyTerm("sensor.import", 1), EnergyTerm("sensor.export", -1))
            )
        ),
        asyncio.Lock(),
        SimpleNamespace(value=None),
        lambda: location[0],
        mutation_lock=asyncio.Lock(),
    )
    return app, capture, runtime


def captured_body(pending):
    """One measured quarter has no PV or battery channels in the configured capture bindings."""
    measured = replace(
        frame(), channels={"sensor.import": 1, "sensor.export": 0}, battery_start={}, battery_end={}
    )
    return {
        "request_version": pending["version"],
        "frames": [measured.record()],
        "imports": ["sensor.import"],
        "exports": ["sensor.export"],
    }


def test_startup_location_recovery_after_capture_needs_no_completed_day(tmp_path, monkeypatch):
    """Real startup, capture and same-day recovery clear both prerequisite fields without calculating a day."""

    class FixedClock(datetime):
        """Keep the worker and original activation on the same independently specified calendar day."""

        @classmethod
        def now(cls, timezone=None):
            """Leave enough completed quarters for a real bounded capture request."""
            instant = START + timedelta(hours=1)
            return instant.astimezone(timezone) if timezone else instant.replace(tzinfo=None)

    monkeypatch.setattr(savings_api, "datetime", FixedClock)
    monkeypatch.setattr(savings_api, "SAVINGS_WORKER_SECONDS", 3600)

    async def scenario(repository):
        """Observe the actual startup worker before accepting history and running its next daily step."""
        location = [None]
        app, capture, runtime = settlement_service(repository, location)
        async with TestServer(app) as server:
            async with asyncio.timeout(3):
                while not runtime.attention:
                    await asyncio.sleep(0.01)
            expected = "Installation location is required for settlement. Configure the location under Installation"
            assert runtime.issue == expected
            location[0] = SiteLocation(52, 6, "UTC")
            pending = await capture()
            async with (
                ClientSession() as client,
                client.post(
                    server.make_url("/v1/settlement"), json=captured_body(pending)
                ) as response,
            ):
                assert response.status == 200, await response.text()
            assert runtime.issue == expected
            assert runtime.attention is True
            assert (
                DailySavings(runtime).process(contract(), FixedClock.now(START.tzinfo), location[0])
                is None
            )
            assert runtime.issue is None
            assert runtime.attention is False
            assert len(runtime.store.frames()) == 1
            assert not runtime.documents.exists("daily-progress.json")

    with closing(SqlPlanRepository(tmp_path)) as repository:
        asyncio.run(scenario(repository))


@pytest.mark.parametrize("attention", [False, True])
def test_capture_preserves_an_unresolved_financial_status(tmp_path, attention):
    """Accepted raw measurements cannot claim recovery of a separate financial failure or pending result."""

    async def scenario(repository):
        """Use the real request and atomic receive without starting an unrelated financial worker."""
        location = [SiteLocation(52, 6, "UTC")]
        _app, _capture, runtime = settlement_service(repository, location)
        pending = runtime.request(
            SettlementRequest(
                START + timedelta(hours=1),
                SimpleNamespace(batteries=()),
                SimpleNamespace(sources=()),
                SimpleNamespace(
                    terms=(EnergyTerm("sensor.import", 1), EnergyTerm("sensor.export", -1))
                ),
                location[0],
            )
        )
        runtime.issue, runtime.attention = (
            "Existing financial evidence needs investigation",
            attention,
        )
        runtime.receive(pending, captured_body(pending), END + timedelta(minutes=1), location[0])
        assert runtime.issue == "Existing financial evidence needs investigation"
        assert runtime.attention is attention
        assert len(runtime.store.frames()) == 1

    with closing(SqlPlanRepository(tmp_path)) as repository:
        asyncio.run(scenario(repository))


def test_capture_request_recovery_clears_only_its_own_failure(tmp_path, monkeypatch):
    """A recovered archive request clears its warning even when no full day or new capture is due."""

    async def scenario(repository):
        """Fail and recover the actual asynchronous capture-request boundary."""
        _app, capture, runtime = settlement_service(repository, [SiteLocation(52, 6, "UTC")])

        def unavailable_request(*_arguments):
            """Model an unexpected metadata-read failure without exposing a private driver message."""
            raise OSError("Synthetic archive unavailable")

        monkeypatch.setattr(runtime, "request", unavailable_request)
        assert await capture() is None
        assert runtime.issue == "Settlement capture unavailable. Inspect application logs"
        assert runtime.attention is True
        monkeypatch.setattr(runtime, "request", lambda *_arguments: None)
        assert await capture() is None
        assert runtime.issue is None
        assert runtime.attention is False
        runtime.issue, runtime.attention = "An unresolved financial failure", True
        assert await capture() is None
        assert runtime.issue == "An unresolved financial failure"
        assert runtime.attention is True

    with closing(SqlPlanRepository(tmp_path)) as repository:
        asyncio.run(scenario(repository))


@pytest.mark.parametrize("repricing_fails", [False, True])
def test_settlement_balance_recovery_requires_the_same_interval(
    tmp_path, monkeypatch, caplog, repricing_fails
):
    """The worker should only report recovery for a previously blocked interval that is covered."""
    start = START.isoformat()
    end = END.isoformat()
    day = START.date().isoformat()
    other_day = (START + timedelta(days=1)).date().isoformat()
    negative = "Measured household balance is negative"
    gap = {
        "start": start,
        "end": end,
        "reason": (
            "The energy meters imply negative household consumption. "
            "Check that the battery, grid and solar counters cover the same interval."
        ),
    }

    def report(report_day, missing):
        """Build the settlement report shape emitted by the daily worker."""
        return {
            "day": report_day,
            "finalized_at": None,
            "scenarios": {"without_battery": {"missing": missing}},
        }

    rounds = enumerate(
        [
            (report(day, [gap]), negative),
            (report(other_day, []), None),
            (report(day, [gap]), negative),
            (report(day, [{**gap, "reason": "Measured energy is missing."}]), None),
            ({**report(day, []), "finalized_at": end}, None),
            (report(other_day, []), None),
        ]
    )
    finished = False
    recovered_early = None
    finalized = False

    def process(daily, *args):
        """Feed successive persisted day results through the normal background worker."""
        nonlocal finished, recovered_early, finalized
        outcome = next(rounds, None)
        if outcome is None:
            finished = True
            return None
        index, (result, daily.runtime.issue) = outcome
        finalized = bool(result["finalized_at"])
        if index == 4:
            recovered_early = any("usable again" in record.message for record in caplog.records)
        return result

    def reprice(*_arguments):
        """Fail independently after the daily writer has returned a finalized report."""
        if finalized and repricing_fails:
            raise OSError("Synthetic repricing failure")

    monkeypatch.setattr(DailySavings, "process", process)
    monkeypatch.setattr(savings_api.PlanValuations, "process", reprice)
    monkeypatch.setattr(savings_api, "SAVINGS_WORKER_SECONDS", 0.01)

    async def scenario(repository):
        """Observe the application's emitted settlement messages."""
        app, _, _ = settlement_service(repository, [SiteLocation(52, 6, "UTC")])
        with caplog.at_level("INFO", logger=savings_api.__name__):
            async with TestServer(app), asyncio.timeout(5):
                while not finished:
                    await asyncio.sleep(0.01)
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == savings_api.__name__
            and (
                "Measured household balance" in record.message
                or "usable again for" in record.message
            )
        ]
        assert messages == [
            f"Settlement waiting: {negative} for {start} to {end}. Planning continues independently.",
            f"Settlement evidence is usable again for {start} to {end}.",
        ]
        assert recovered_early is False

    with closing(SqlPlanRepository(tmp_path)) as repository:
        asyncio.run(scenario(repository))
