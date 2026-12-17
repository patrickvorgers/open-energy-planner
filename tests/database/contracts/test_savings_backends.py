"""Settlement continuity, corrections and complete evidence on every advertised database backend."""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from open_energy_planner.savings.daily import DailyCalculation, DailySavings
from open_energy_planner.savings.runtime import SettlementRequest
from open_energy_planner.savings.storage.adapters.sqlalchemy import SettlementStore
from tests.app.savings.support.scenarios import END, START, bindings, contract, frame
from tests.database.support.history_datasets import (
    retained_evaluation,
    seed_settlement_rows,
    settlement_batches,
)
from tests.database.support.query_evidence import executed_sql, query_count


def test_reconstructed_soc_quality_survives_restart(settlement, tmp_path):
    """Estimated SoC evidence remains immutable and labelled after restart on all four backends."""

    _runtime, store, _docs, engine, _plans = settlement
    original = store.frames()
    reconstructed = replace(frame(start=END + timedelta(minutes=15)), quality="estimated_soc")
    context = {"bindings": bindings(), "seeds": [], "location": None}
    store.put_frames((reconstructed,), context)
    restarted = SettlementStore(engine)
    assert restarted.frames()[:2] == original
    assert restarted.frames()[-1]["frame"]["quality"] == "estimated_soc"


def test_ingestion_retries_do_not_duplicate_or_replace_meter_evidence(settlement):
    """Identical evidence is idempotent. Conflicting meter totals never silently rewrite evaluated history."""
    _runtime, store, _docs, _engine, _plans = settlement
    context = {"bindings": bindings(), "seeds": [], "location": None}
    store.put_frames((frame(),), context)
    assert len(store.frames()) == 2
    with pytest.raises(ValueError, match="immutable"):
        store.put_frames((replace(frame(), channels={"sensor.import": 2}),), context)
    assert store.frames()[0]["frame"]["channels"]["sensor.import"] == 1


def test_ingestion_preserves_duplicate_evidence_and_rolls_back_a_late_conflict(settlement):
    """One capture accepts identical repeats and rolls back prior batches when later evidence conflicts."""
    _runtime, store, _docs, _engine, _plans = settlement
    original = store.frames()
    context = {"bindings": bindings(), "seeds": [], "location": None}
    frames = tuple(
        frame(start=END + timedelta(minutes=15 * quarter), imported_kwh=quarter)
        for quarter in range(1, 97)
    )
    changed = replace(frames[0], channels={**frames[0].channels, "sensor.import": 100})

    with pytest.raises(ValueError, match="immutable"):
        store.put_frames(iter((*frames, changed)), context)
    assert store.frames() == original

    store.put_frames(iter((frames[0], *frames, frames[0])), context)
    assert store.frames(limit=100) == [
        *original,
        *({"frame": retained.record(), "context": context} for retained in frames),
    ]


def test_empty_scanned_batch_advances_without_inventing_measurements(settlement):
    """A whole unavailable day can be passed without zero frames or costs being fabricated."""
    runtime, store, documents, _engine, _plans = settlement
    start = END + timedelta(minutes=15)
    end = start + timedelta(days=1)
    pending = {
        "version": "empty",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bindings": bindings(),
    }
    runtime.receive(
        pending,
        {
            "request_version": "empty",
            "imports": ["sensor.import"],
            "exports": ["sensor.export"],
            "frames": [],
            "scanned_until": end.isoformat(),
        },
        end,
        None,
    )
    assert documents.read("capture.json") == {"end": end.isoformat()}
    assert len(store.frames()) == 2


def test_recovery_receipt_commits_frames_and_both_cursors_atomically(settlement, monkeypatch):
    """Failure writing recovery progress rolls back new frames and the forward cursor on every backend."""
    runtime, store, documents, _engine, _plans = settlement
    start, end = END + timedelta(minutes=15), END + timedelta(minutes=30)
    documents.write("capture.json", {"end": end.isoformat()})
    pending = {
        "version": "atomic-recovery",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bindings": bindings(),
    }
    response = {
        "request_version": pending["version"],
        "imports": ["sensor.import"],
        "exports": ["sensor.export"],
        "frames": [frame(start=start).record()],
        "scanned_until": end.isoformat(),
    }
    original_write = documents.write

    def fail_recovery(name, value):
        """Fail only the final recovery-cursor write after the earlier transaction writes have executed."""
        if name == "recovery.json":
            raise OSError("Synthetic recovery storage failure")
        return original_write(name, value)

    with monkeypatch.context() as patch:
        patch.setattr(documents, "write", fail_recovery)
        with pytest.raises(OSError, match="Synthetic recovery storage failure"):
            runtime.receive(pending, response, end, None)
    assert len(store.frames()) == 2
    assert documents.read("capture.json") == {"end": end.isoformat()}
    assert not documents.exists("recovery.json")
    runtime.receive(pending, response, end, None)
    assert len(store.frames()) == 3
    assert documents.read("capture.json") == {"end": end.isoformat()}
    assert documents.read("recovery.json") == {"end": end.isoformat()}


@pytest.mark.parametrize(
    "damage,reason",
    [
        ("future", "outside requested coverage"),
        ("outside", "outside requested coverage"),
        ("naive", "outside requested coverage"),
        ("off_grid", "requested quarter boundary"),
        ("overlap", "gaps or overlaps"),
        ("before", "outside requested coverage"),
        ("after", "outside requested coverage"),
        ("unknown_channel", "channels do not match"),
        ("negative_energy", "Invalid settlement energy"),
    ],
)
def test_sparse_capture_rejects_invalid_scan_or_frame_boundaries_atomically(
    settlement, damage, reason
):
    """Sparse transport never permits future, overlapping, off-grid or out-of-request evidence."""
    runtime, store, documents, _engine, _plans = settlement
    start = END + timedelta(minutes=15)
    end = start + timedelta(hours=1)
    scanned = end
    now = end
    captured = [frame(start=start).record()]
    if damage == "future":
        now = end - timedelta(minutes=15)
    elif damage == "outside":
        scanned += timedelta(minutes=15)
    elif damage == "naive":
        scanned = scanned.replace(tzinfo=None)
    elif damage == "off_grid":
        captured = [frame(start=start + timedelta(minutes=1)).record()]
    elif damage == "overlap":
        captured *= 2
    elif damage == "before":
        captured = [frame(start=start - timedelta(minutes=15)).record()]
    elif damage == "after":
        captured = [frame(start=end).record()]
    elif damage == "unknown_channel":
        captured[0]["channels"]["sensor.unrequested"] = 0
    else:
        captured[0]["channels"]["sensor.import"] = -0.01
    pending = {
        "version": "invalid",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bindings": bindings(),
    }
    with pytest.raises(ValueError, match=reason):
        runtime.receive(
            pending,
            {
                "request_version": "invalid",
                "imports": ["sensor.import"],
                "exports": ["sensor.export"],
                "frames": captured,
                "scanned_until": scanned.isoformat(),
            },
            now,
            None,
        )
    assert len(store.frames()) == 2
    assert not documents.exists("capture.json")


@pytest.mark.parametrize("sparse", [False, True])
def test_capture_only_accepts_a_gap_when_the_scan_acknowledges_it(settlement, sparse):
    """Keep later measured frames for sparse transport and reject the same gap in legacy transport."""
    runtime, store, documents, _engine, _plans = settlement
    start = END + timedelta(minutes=15)
    later = start + timedelta(minutes=30)
    end = later + timedelta(minutes=15)
    selected = bindings()
    pending = {
        "version": "coverage-contract",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bindings": selected,
    }
    report = {
        "request_version": pending["version"],
        "frames": [frame(start=start).record(), frame(start=later).record()],
        "imports": selected["imports"],
        "exports": selected["exports"],
    }
    if not sparse:
        with pytest.raises(ValueError, match="Settlement batch has gaps or overlaps"):
            runtime.receive(pending, report, end, None)
        assert store.frames(start, end=end) == []
        assert not documents.exists("capture.json")
        return

    runtime.receive(pending, {**report, "scanned_until": end.isoformat()}, end, None)

    assert [row["frame"]["start"] for row in store.frames(start, end=end)] == [
        start.isoformat(),
        later.isoformat(),
    ]
    assert documents.read("capture.json") == {"end": end.isoformat()}


def test_background_plan_repricing_publishes_only_successful_versions(settlement):
    """Corrected .40 costs are separate. A later uncovered contract leaves that successful valuation and original plan intact."""
    from open_energy_planner.savings.repricing import PlanValuations
    from tests.app.savings.test_plan_repricing import original_plan

    _runtime, _store, docs, _engine, plans = settlement
    original = original_plan()
    plans.state["plan"] = original
    plans.save()
    values = PlanValuations(docs, plans)
    values.process(contract(buy="0.4"), None, END)
    first = values.latest(original["plan_id"])
    assert first["valuation"]["ems_costs"]["purchase"] == pytest.approx(0.4)
    broken = replace(contract(), periods=(replace(contract().periods[0], effective_from=END),))
    values.process(broken, None, END + timedelta(hours=1))
    after = values.latest(original["plan_id"])
    assert after["valuation"] == first["valuation"]
    assert after["valuation_status"]["issue"]
    assert plans.get_plan(original["plan_id"]) == original


def test_background_repricing_skips_current_contract_without_loading_plans(settlement, monkeypatch):
    """A current-contract queue entry advances without reconstructing its original plan."""
    from open_energy_planner.savings.repricing import PlanValuations
    from tests.app.savings.test_plan_repricing import original_plan

    _runtime, _store, docs, _engine, plans = settlement
    original = original_plan()
    original["input_snapshot"]["contract_version"] = contract().version
    plans.state["plan"] = original
    plans.save()

    read_original = plans.get_plan

    def forbidden_read(identity):
        """Fail if a queue skip reconstructs the entire immutable plan."""
        assert identity != original["plan_id"], "Current-contract plan must not be reconstructed"
        return read_original(identity)

    monkeypatch.setattr(plans, "get_plan", forbidden_read)
    PlanValuations(docs, plans).process(contract(), None, END)
    assert docs.read("repricing.json")["complete"] is True


def test_corrupt_contract_leaf_does_not_block_other_plan_values(settlement):
    """A corrupt newest plan keeps its prior value while the healthy plan receives the new rate."""
    from copy import deepcopy

    from open_energy_planner.savings.repricing import PlanValuations
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import VALUES, digest
    from tests.app.savings.test_plan_repricing import original_plan

    _runtime, _store, docs, engine, plans = settlement
    healthy = original_plan()
    healthy["plan_id"] = "healthy-plan"
    healthy["input_snapshot"]["contract_version"] = "healthy-original-contract"
    plans.state["plan"] = healthy
    plans.save()
    broken = deepcopy(healthy)
    broken["plan_id"] = "broken-plan"
    broken["generated_at"] = (START + timedelta(minutes=1)).isoformat()
    broken["input_snapshot"]["contract_version"] = "broken-original-contract"
    plans.state["plan"] = broken
    plans.save()
    values = PlanValuations(docs, plans)
    values.process(contract(buy="0.4"), None, END)
    accepted = values.latest("broken-plan")["valuation"]
    with engine.begin() as connection:
        connection.execute(
            VALUES.update()
            .where(VALUES.c.digest == digest("broken-original-contract"))
            .values(payload=b'"corrupt"', encoding=0)
        )
    values.process(contract(buy="0.5"), None, END + timedelta(hours=1))
    assert values.latest("broken-plan")["valuation"] == accepted
    assert values.latest("broken-plan")["valuation_status"]["issue"]
    assert values.latest("healthy-plan")["valuation"]["ems_costs"]["purchase"] == pytest.approx(0.5)
    assert docs.read("repricing.json")["complete"] is True


def test_sparse_multi_year_query_preserves_year_bounds_and_bounded_details(settlement):
    """Ninety-seven quarters inside 2023 exclude both neighbors and retain the detail and calendar limits."""
    from datetime import UTC, datetime

    runtime, _store, docs, engine, _plans = settlement
    head, sample = retained_evaluation(docs)
    windows = [
        (datetime(2022, 12, 31, 23, 45, tzinfo=UTC), 1),
        (datetime(2023, 1, 1, tzinfo=UTC), 97),
        (datetime(2024, 1, 1, tzinfo=UTC), 1),
    ]
    frames, evaluations = [], []
    for first, quarters in windows:
        for frame_rows, evaluation_rows in settlement_batches(
            sample, head["revision"], first, first + timedelta(minutes=15 * quarters)
        ):
            frames.extend(frame_rows)
            evaluations.extend(evaluation_rows)
    with engine.begin() as connection:
        seed_settlement_rows(connection, frames, evaluations)

    with executed_sql(engine) as annual_sql:
        result = runtime.overview(
            datetime(2023, 1, 1, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC)
        )
    assert result["coverage"]["evaluated"] == 97
    assert result["savings"] == pytest.approx(-9.7)
    assert len(result["intervals"]) == 96
    assert result["details_truncated"]
    assert [row["start"] for row in result["chart"]] == ["2023-01-01", "2023-01-02"]
    with executed_sql(engine) as full_sql:
        full = runtime.overview(datetime(2022, 1, 1, tzinfo=UTC), datetime(2025, 1, 1, tzinfo=UTC))
    assert full["coverage"]["evaluated"] == 99
    assert [row["start"] for row in full["chart"]] == ["2022-12-01", "2023-01-01", "2024-01-01"]
    assert query_count(annual_sql) == query_count(full_sql) == 4


@pytest.mark.parametrize("role, entities", [("imports", ["sensor.pv"]), ("exports", [])])
def test_capture_cannot_reclassify_or_omit_grid_meters(settlement, role, entities):
    """A positive PV term is not a grid import meter, and configured export channels cannot disappear from billing."""
    runtime, _store, docs, _engine, _plans = settlement
    selected = bindings()
    pending = {
        "version": "grid-role-request",
        "start": START.isoformat(),
        "end": END.isoformat(),
        "bindings": selected,
    }
    report = {
        "request_version": pending["version"],
        "frames": [frame().record()],
        "imports": selected["imports"],
        "exports": selected["exports"],
    }
    report[role] = entities
    with pytest.raises(ValueError, match="Grid settlement meters"):
        runtime.receive(pending, report, END, None)
    assert not docs.exists("capture.json")


def test_pending_capture_reuses_only_one_archived_binding_projection(settlement, monkeypatch):
    """Repeated polls reuse the immutable plan binding projection, not the full reconstructed 48-hour plan."""
    from types import SimpleNamespace

    runtime, _store, _docs, _engine, plans = settlement
    original = plans.get_context
    read_ids = []

    def counted(plan_id):
        """Count compact context reads while keeping real stored projection semantics."""
        read_ids.append(plan_id)
        return original(plan_id)

    monkeypatch.setattr(plans, "get_context", counted)
    for _ in range(2):
        assert runtime.request(
            SettlementRequest(
                END + timedelta(hours=1),
                SimpleNamespace(batteries=()),
                SimpleNamespace(sources=()),
                SimpleNamespace(terms=()),
                None,
            )
        )
    assert read_ids == ["original-plan"]


@pytest.mark.parametrize(
    "cuts",
    [
        (timedelta(minutes=5), timedelta(minutes=10), timedelta(minutes=15)),
        (timedelta(minutes=5),),
        (timedelta(minutes=15) - timedelta(microseconds=1), timedelta(minutes=15)),
    ],
    ids=["subquarters", "unfinished-prefix", "fractional-second"],
)
def test_capture_rejects_nonquarter_interior_without_poisoning_archive(settlement, cuts):
    """Off-grid interior or incomplete final frames must leave evidence/pointer unchanged. A correct retry succeeds."""
    from itertools import pairwise

    runtime, store, docs, _engine, _plans = settlement
    start = END + timedelta(minutes=15)
    end = start + timedelta(minutes=15)
    pending = {
        "version": "quarter-grid",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bindings": bindings(),
    }
    moments = (start, *(start + offset for offset in cuts))
    report = {
        "request_version": pending["version"],
        "imports": bindings()["imports"],
        "exports": bindings()["exports"],
        "frames": [
            replace(frame(start=left), end=right).record() for left, right in pairwise(moments)
        ],
    }
    with pytest.raises(ValueError, match="quarter boundary"):
        runtime.receive(pending, report, end, None)
    assert store.frames(after=start) == []
    assert not docs.exists("capture.json")
    report["frames"] = [frame(start=start).record()]
    runtime.receive(pending, report, end, None)
    assert len(store.frames(after=start)) == 1
    assert docs.read("capture.json")["end"] == end.isoformat()


@pytest.mark.parametrize(
    "start_minutes,end_minutes,cuts",
    [
        (0, 45, (15, 30, 45)),
        (5, 30, (15, 30)),
        (0, 20, (15, 20)),
        (5, 20, (15, 20)),
        (0, 45, (15, 30)),
    ],
    ids=["quarters", "partial-start", "partial-end", "both-edges", "whole-quarter-prefix"],
)
def test_capture_preserves_requested_configuration_edges(
    settlement, start_minutes, end_minutes, cuts
):
    """Only requested first/last boundaries may split quarters. Complete quarter prefixes may advance safely."""
    from itertools import pairwise

    runtime, store, docs, _engine, _plans = settlement
    origin = END + timedelta(minutes=15)
    start, end = origin + timedelta(minutes=start_minutes), origin + timedelta(minutes=end_minutes)
    moments = (start, *(origin + timedelta(minutes=offset) for offset in cuts))
    pending = {
        "version": "boundary-grid",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bindings": bindings(),
    }
    rows = [
        replace(
            frame(start=left),
            end=right,
            quality="estimated_boundary" if right - left < timedelta(minutes=15) else "recorded",
        ).record()
        for left, right in pairwise(moments)
    ]
    report = {
        "request_version": pending["version"],
        "imports": bindings()["imports"],
        "exports": bindings()["exports"],
        "frames": rows,
    }
    runtime.receive(pending, report, end, None)
    assert len(store.frames(after=start)) == len(rows)
    assert docs.read("capture.json")["end"] == moments[-1].isoformat()


def test_retained_export_seed_does_not_limit_current_estimates(settlement, monkeypatch):
    """A retained opening volume above the cap cannot suppress the independently priced export bonus."""
    from open_energy_planner.contracts.bonus import CounterSeed

    runtime, store, _docs, _engine, _plans = settlement
    selected = contract(bonus=True)
    original = store.frames
    seed = CounterSeed(
        "bonus", selected.bonuses[0].period_start(START), 99, 10, "sensor.export", START
    )
    record = json.loads(json.dumps(asdict(seed), default=lambda value: value.isoformat()))

    def historical_context(*args, **kwargs):
        """Supply the archived old confirmation without changing any stored measurement row."""
        rows = original(*args, **kwargs)
        for row in rows:
            row["context"]["seeds"] = [record]
            row["frame"]["channels"]["sensor.export"] = 0.5
        return rows

    monkeypatch.setattr(store, "frames", historical_context)
    result = DailySavings(runtime).calculate(
        DailyCalculation("2026-10-22", "UTC", selected, END + timedelta(days=1), START)
    )
    assert runtime.issue is None
    assert result["cash"]["coverage_seconds"] == 1800
    assert result["scenarios"]["actual"]["totals"]["bonus"] == pytest.approx(0.1)


def test_repricing_reuses_effective_inputs_and_summarizes_successes(settlement, monkeypatch):
    """Repeated books only update eligible plans when their used seed balances change."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from open_energy_planner.savings import repricing
    from tests.app.savings.test_plan_repricing import original_plan

    _runtime, _store, docs, _engine, plans = settlement
    original = original_plan()
    for plan_id in ("first", "second"):
        plans.state["plan"] = {**original, "plan_id": plan_id}
        plans.save()
    source_rows = plans.list_plans()
    monkeypatch.setattr(
        plans,
        "list_plans",
        lambda **_: [r for r in source_rows if r["plan_id"] in {"first", "second"}],
    )
    monkeypatch.setattr(
        repricing,
        "initial_counters",
        lambda plan, _contract, book, _reference: (
            {"applicable": book.used if plan["plan_id"] == "first" else 0},
            {},
        ),
    )
    calculations = []
    summaries = []
    calculate = repricing.reprice

    def track(plan, *args, **kwargs):
        calculations.append(plan["plan_id"])
        return calculate(plan, *args, **kwargs)

    @contextmanager
    def thread_attempt(_owner, _kind, title, **_):
        yield title

    def finish_thread(title, outcome, detail, **_):
        summaries.append((title, outcome.value, detail))

    monkeypatch.setattr(repricing, "reprice", track)
    values = repricing.PlanValuations(docs, plans)
    values.events = SimpleNamespace(thread_attempt=thread_attempt, finish_thread=finish_thread)
    selected = contract(buy="0.4")

    values.process(selected, SimpleNamespace(version="first", used=0), END)
    original_value = values.latest("first")
    original_name = docs.read("planvalue-" + repricing.key("first") + ".json")
    assert set(calculations) == {"first", "second"}
    assert summaries == [
        ("Recalculate plan values", "completed", "Updated 2 plan valuations. Reused 0. Failed 0.")
    ]

    values.process(selected, SimpleNamespace(version="irrelevant", used=0), END)
    assert len(calculations) == 2 and len(summaries) == 1
    assert values.latest("first") == original_value

    values.process(selected, SimpleNamespace(version="changed", used=1), END)
    assert calculations[2:] == ["first"]
    assert values.latest("first")["valuation"]["initial_counters"]["ems"] == {"applicable": 1}
    assert summaries[-1][2] == "Updated 1 plan valuations. Reused 1. Failed 0."

    values.process(selected, SimpleNamespace(version="reverted", used=0), END)
    assert len(calculations) == 3 and len(summaries) == 2
    assert values.latest("first") == original_value

    # A bad cached result must leave the readable current result published.
    values.process(selected, SimpleNamespace(version="changed-again", used=1), END)
    latest = values.latest("first")["valuation"]
    read = docs.read

    def read_with_damage(name):
        if name == original_name:
            raise ValueError("Invalid cached valuation")
        return read(name)

    monkeypatch.setattr(docs, "read", read_with_damage)
    values.process(selected, SimpleNamespace(version="damaged", used=0), END)
    status = values.latest("first")
    assert status["valuation"] == latest
    assert status["valuation_status"]["issue"] == repricing.REPRICING_FAILURE_MESSAGE
    assert summaries[-1][1] == "failed"
    assert len(calculations) == 3

    values.process(selected, SimpleNamespace(version="later", used=2), END)
    assert calculations[3:] == ["first"]
    assert values.latest("first")["valuation_status"]["issue"] is None


def test_repricing_summarizes_committed_work_when_the_batch_is_interrupted(settlement, monkeypatch):
    """Keep the success evidence and retry the unfinished batch after a transient archive error."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from open_energy_planner.savings import repricing
    from tests.app.savings.test_plan_repricing import original_plan

    _runtime, _store, docs, _engine, plans = settlement
    for plan_id in ("first", "second"):
        plans.state["plan"] = {**original_plan(), "plan_id": plan_id}
        plans.save()
    rows = {row["plan_id"]: row for row in plans.list_plans()}
    monkeypatch.setattr(plans, "list_plans", lambda **_: [rows["first"], rows["second"]])
    load_plan = plans.get_plan

    def interrupt(plan_id):
        if plan_id == "second":
            raise OSError("Transient database read failure")
        return load_plan(plan_id)

    monkeypatch.setattr(plans, "get_plan", interrupt)
    summaries = []
    events = SimpleNamespace(
        thread_attempt=lambda *_args, **_kwargs: nullcontext(),
        finish_thread=lambda _, outcome, detail, **_kwargs: summaries.append(
            (outcome.value, detail)
        ),
    )
    values = repricing.PlanValuations(docs, plans)
    values.events = events
    selected = contract(buy="0.4")
    with pytest.raises(OSError, match="Transient database read failure"):
        values.process(selected, None, END)
    assert values.latest("first")["valuation"] is not None
    assert values.latest("second")["valuation"] is None
    assert not docs.exists("repricing.json")
    assert summaries == [("completed", "Updated 1 plan valuations. Reused 0. Failed 0.")]

    monkeypatch.setattr(plans, "get_plan", load_plan)
    values = repricing.PlanValuations(docs, plans)
    values.events = events
    values.process(selected, None, END)
    assert values.latest("second")["valuation"] is not None
    assert docs.read("repricing.json")["complete"]
    assert summaries[-1] == ("completed", "Updated 1 plan valuations. Reused 1. Failed 0.")
    assert len(summaries) == 2


def test_repricing_failure_hides_private_exception_values(settlement, monkeypatch, caplog):
    """Private pricing evidence cannot enter returned status, logs or overwrite the successful valuation."""
    from open_energy_planner.savings import repricing
    from tests.app.savings.test_plan_repricing import original_plan

    _runtime, _store, docs, _engine, plans = settlement
    original = original_plan()
    plans.state["plan"] = original
    plans.save()
    values = repricing.PlanValuations(docs, plans)
    values.process(contract(buy="0.4"), None, END)
    accepted = values.latest(original["plan_id"])["valuation"]

    def reject(*args, **kwargs):
        """Simulate an untrusted retained value without changing the monetary oracle."""
        raise ValueError("PRIVATE_REPRICING_TOKEN_AND_ARCHIVE_VALUE")

    monkeypatch.setattr(repricing, "reprice", reject)
    values.process(contract(buy="0.5"), None, END + timedelta(hours=1))
    result = values.latest(original["plan_id"])
    assert result["valuation"] == accepted
    assert "PRIVATE_REPRICING_TOKEN_AND_ARCHIVE_VALUE" not in json.dumps(result)
    assert "PRIVATE_REPRICING_TOKEN_AND_ARCHIVE_VALUE" not in caplog.text
    diagnostics = [row for row in caplog.records if row.name.endswith("savings.repricing")]
    assert diagnostics and all(row.exc_info is None for row in diagnostics)
    assert any("ValueError" in record.getMessage() for record in diagnostics)


def test_repricing_activity_identifies_plan_period_and_preserves_safe_failure(
    settlement, monkeypatch
):
    """Real stored activities identify the original horizon and explain financial failure without changing advice."""

    from open_energy_planner.activities.events import Events
    from open_energy_planner.savings import repricing
    from open_energy_planner.storage.adapters.activities import ActivityStore
    from tests.app.savings.support.scenarios import START
    from tests.app.savings.test_plan_repricing import original_plan

    async def scenario():
        """Keep both real attempts and the prior successful estimate when the next generation fails."""
        _runtime, _store, docs, engine, plans = settlement
        original = original_plan()
        plans.state["plan"] = original
        plans.save()
        list_plans = plans.list_plans

        def selected_plans(**options):
            """Isolate the fully valued archive while preserving real repository reads and writes."""
            return [row for row in list_plans(**options) if row["plan_id"] == original["plan_id"]]

        monkeypatch.setattr(plans, "list_plans", selected_plans)
        events = Events(ActivityStore(engine), lambda: END)
        events.loop = asyncio.get_running_loop()
        values = repricing.PlanValuations(docs, plans)
        values.events = events
        try:
            await asyncio.to_thread(values.process, contract(buy="0.4"), None, END)
            accepted = values.latest(original["plan_id"])["valuation"]

            def reject(*args, **kwargs):
                """Private archived evidence is never suitable activity guidance."""
                raise ValueError("PRIVATE_ACTIVITY_REPRICING_EVIDENCE")

            monkeypatch.setattr(repricing, "reprice", reject)
            changed = contract(buy="0.5")
            await asyncio.to_thread(values.process, changed, None, END)
            await asyncio.to_thread(values.process, changed, None, END)
            await events.flush()
            rows = events.store.read(END - timedelta(days=1), END + timedelta(days=1))
            assert len(rows) == 2
            failed = next(row for row in rows if row["state"] == "failed")
            assert failed["context"] == {
                "label": "Archived plan",
                "plan_id": "repricing-source",
                "plan_generated_at": START.isoformat(),
                "plan_strategy": "minimize cost",
                "start": START.isoformat(),
                "end": END.isoformat(),
            }
            assert (
                "does not change the active energy plan or its device commands" in failed["detail"]
            )
            assert "under Planning" in failed["detail"] and "Contract settings" in failed["detail"]
            assert "PRIVATE_ACTIVITY_REPRICING_EVIDENCE" not in json.dumps(rows)
            assert values.latest(original["plan_id"])["valuation"] == accepted
            assert plans.get_plan(original["plan_id"]) == original
        finally:
            await events.close()

    asyncio.run(scenario())


def test_old_repricing_failure_status_is_sanitized_without_rewriting_evidence(settlement):
    """Previously retained private failure values stay out of current projections without changing archives."""
    from open_energy_planner.savings.repricing import PlanValuations, key

    _runtime, _store, docs, _engine, plans = settlement
    name = "valueissue-" + key("synthetic-plan") + ".json"
    retained = {"issue": "PRIVATE_RETAINED_FAILURE", "contract_version": "retained-version"}
    docs.write(name, retained)
    result = PlanValuations(docs, plans).latest("synthetic-plan")
    assert "PRIVATE_RETAINED_FAILURE" not in json.dumps(result)
    assert result["valuation_status"]["contract_version"] == "retained-version"
    assert docs.read(name) == retained
