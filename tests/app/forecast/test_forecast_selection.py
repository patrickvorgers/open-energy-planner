"""Independent shadow-plan economics, evidence limits and consistent model promotion."""

import json
import logging
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from open_energy_planner.demand.calculation.model import DemandForecast, ForecastStep
from open_energy_planner.forecast_selection.calculation.decision import learned_is_better
from open_energy_planner.forecast_selection.evaluation import ReplayEvidence, realized_inputs, score
from open_energy_planner.forecast_selection.runtime import ModelSelection
from open_energy_planner.forecast_selection.storage import SelectionStore
from open_energy_planner.forecast_selection.worker import capture_pair
from open_energy_planner.installation.commands import plan_document
from open_energy_planner.installation.model import InstalledBattery
from open_energy_planner.installation.soc_limits import SocPowerLimit
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.highs.replay import dispatch
from open_energy_planner.optimization.domain import Interval, Strategy
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.savings.model import Frame, PendingSettlement
from open_energy_planner.solar.calculation.model import DEFAULT_INVERTER_EFFICIENCY, SolarInverter
from open_energy_planner.storage.adapters.documents import SqlDocuments
from tests.app.savings.support.scenarios import START, contract, problem


def test_worker_does_not_copy_an_original_plan_after_daily_selection(monkeypatch):
    """The real shadow lifecycle has no work after a production daily preference is available."""
    import asyncio
    from copy import deepcopy
    from types import SimpleNamespace

    from aiohttp import web
    from sqlalchemy import create_engine

    from open_energy_planner.forecast_selection import api as selection_api
    from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA

    original, _capture, _terms, _markets, _bindings = shadow_fixture()
    copies = []

    def copy_plan(plan):
        """Measure copies without replacing the actual object detachment."""
        copies.append(plan["plan_id"])
        return deepcopy(plan)

    monkeypatch.setattr(selection_api, "deepcopy", copy_plan)

    async def scenario():
        engine = create_engine("sqlite://")
        try:
            SCHEMA.create_all(engine)
            app = web.Application()
            checked = asyncio.Event()

            def select_learned(selected):
                """Observe one actual poll of the daily selection guard."""
                assert not selected
                checked.set()

            demand = SimpleNamespace(daily_selection={}, select_learned=select_learned)
            plans = SimpleNamespace(engine=engine, state={"plan": original})
            runtime = ModelSelection(
                SelectionStore(SqlDocuments(engine, "planning")), plans, None, None, None
            )
            selection_api.register(
                app,
                runtime,
                selection_api.ForecastModelSources(
                    installation=None, demand=demand, solar=None, strategy=None
                ),
                asyncio.Lock(),
                enabled=True,
            )
            runner = web.AppRunner(app)
            await runner.setup()
            try:
                await asyncio.wait_for(checked.wait(), timeout=3)
            finally:
                await runner.cleanup()
        finally:
            engine.dispose()

    asyncio.run(scenario())
    assert copies == []


def _shadow_inverter_evidence(snapshot, evidence):
    """Provide live inverters and vary only the selected archived inverter field."""
    inverter = snapshot["problem"]["inverters"][0]
    if evidence in {"staged", "changed"}:
        inverter["charge_stages"] = [{"power_w": inverter["ac_limit_w"], "efficiency": 0.9}]
    if evidence == "missing-inverter":
        inverter["efficiency"] = DEFAULT_INVERTER_EFFICIENCY
    inverters = tuple(SolarInverter(**row) for row in snapshot["problem"]["inverters"])
    if evidence == "changed":
        inverter["charge_stages"][0]["efficiency"] = 0.8
    elif evidence == "legacy":
        inverter.pop("charge_stages")
        inverter.pop("discharge_stages")
    elif evidence == "missing-inverter":
        inverter.pop("efficiency")
    elif evidence == "inverter-phase":
        inverter["phase"] = "L1"
    elif evidence == "stale":
        snapshot["contract_version"] = "previous-contract"

    return inverters


def _shadow_battery_evidence(bindings, inverter_id, evidence):
    """Install matching battery records with the requested historical evidence gap."""
    if evidence not in {"legacy", "staged-battery", "missing-battery"}:
        return ()
    battery = InstalledBattery(
        "battery",
        inverter_id,
        "sensor.soc",
        "sensor.power",
        2,
        1000,
        1000,
        charge_soc_limits=(SocPowerLimit(90, 500),) if evidence == "staged-battery" else (),
    )
    stored = json.loads(json.dumps(asdict(battery)))
    if evidence == "legacy":
        stored.pop("charge_soc_limits")
        stored.pop("discharge_soc_limits")
    elif evidence == "missing-battery":
        stored.pop("recover_reserve")
    bindings["batteries"] = [stored]
    return (battery,)


@pytest.mark.parametrize(
    ("evidence", "accepted"),
    [
        ("empty", True),
        ("legacy", True),
        ("staged", True),
        ("staged-battery", True),
        ("phase-count", False),
        ("inverter-phase", False),
        ("changed", False),
        ("missing-inverter", False),
        ("missing-battery", False),
        ("stale", False),
    ],
)
def test_shadow_worker_copies_only_a_plan_with_current_evidence(monkeypatch, evidence, accepted):
    """Compare legacy and staged physical evidence before copying an original plan."""
    import asyncio
    from copy import deepcopy
    from types import SimpleNamespace

    from aiohttp import web
    from sqlalchemy import create_engine

    from open_energy_planner.forecast_selection import api as selection_api
    from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA

    original, _, terms, _, _ = shadow_fixture()
    problem = original["input_snapshot"]["problem"]
    if evidence == "phase-count":
        problem["connection_phases"] = 3
    current_inverters = _shadow_inverter_evidence(original["input_snapshot"], evidence)
    current_batteries = _shadow_battery_evidence(
        original["comparison_bindings"], current_inverters[0].inverter_id, evidence
    )

    copies, submitted = [], []

    def copy_plan(plan):
        """Trace the production snapshot detachment without stubbing its behavior."""
        copies.append(plan["plan_id"])
        return deepcopy(plan)

    async def record_submission(_process, plan, _choices, _now):
        """Make the submitted detached original observable without an additional native solve."""
        submitted.append(plan)

    monkeypatch.setattr(selection_api, "deepcopy", copy_plan)
    monkeypatch.setattr(
        selection_api, "variants", lambda *_: [{"kind": "demand", "family_id": "test"}]
    )
    monkeypatch.setattr(selection_api, "complete_write", record_submission)

    async def scenario():
        engine = create_engine("sqlite://")
        app = web.Application()
        runner = web.AppRunner(app)
        checked = asyncio.Event()
        current = SimpleNamespace(
            version="settings",
            inverters=current_inverters,
            batteries=current_batteries,
            import_limit_w=problem["grid_import_limit_w"],
            export_limit_w=problem["grid_export_limit_w"],
            effective_connection_phases=1,
        )
        store = SimpleNamespace(issue=None)
        configuration = SimpleNamespace(version="forecast", inverters=())
        demand = SimpleNamespace(
            daily_selection=None,
            consumers=SimpleNamespace(selected=False),
            configuration=configuration,
            store=store,
            select_learned=lambda _choice: checked.set(),
        )
        solar = SimpleNamespace(configuration=configuration, store=store)
        try:
            SCHEMA.create_all(engine)
            runtime = ModelSelection(
                SelectionStore(SqlDocuments(engine, "planning")),
                SimpleNamespace(engine=engine, state={"plan": original}),
                None,
                SimpleNamespace(current=terms, issue=None),
                SimpleNamespace(current=None, issue=None),
            )
            selection_api.register(
                app,
                runtime,
                selection_api.ForecastModelSources(
                    installation=SimpleNamespace(current=current, issue=None),
                    demand=demand,
                    solar=solar,
                    strategy=SimpleNamespace(current=original["strategy"], issue=None),
                ),
                asyncio.Lock(),
                enabled=True,
            )
            await runner.setup()
            await asyncio.wait_for(checked.wait(), timeout=3)
        finally:
            await runner.cleanup()
            engine.dispose()

    asyncio.run(scenario())
    if not accepted:
        assert copies == submitted == []
    else:
        assert copies == [original["plan_id"]]
        assert submitted == [original]
        assert submitted[0] is not original
        assert submitted[0]["input_snapshot"] is not original["input_snapshot"]


@pytest.mark.parametrize(
    ("final_status", "activity_state", "health_state"),
    [
        ("pending", "skipped", "unknown"),
        ("failed", "failed", "degraded"),
        ("ok", "completed", "available"),
        ("interrupted", "interrupted", "unknown"),
    ],
)
@pytest.mark.parametrize("operation", ["capture", "evaluate"])
@pytest.mark.parametrize(
    "kind, names, expected_label, expected_app_owned",
    [
        ("demand", {}, "Household consumption", True),
        ("solar", {"opaque-source": "Garden roof"}, "Garden roof", False),
        ("solar", {}, "Solar production", True),
        ("solar", {"opaque-source": "Solar production"}, "Solar production", False),
    ],
)
def test_model_comparison_activity_names_its_captured_subject(
    tmp_path,
    monkeypatch,
    operation,
    kind,
    names,
    expected_label,
    expected_app_owned,
    final_status,
    activity_state,
    health_state,
):
    """Report the final retained outcome and identify the household or roof without opaque IDs."""
    import asyncio

    from open_energy_planner.activities.events import Events
    from open_energy_planner.forecast_selection.runtime import ModelSelection
    from open_energy_planner.forecast_selection.storage import SelectionStore
    from open_energy_planner.storage.adapters.activities import ActivityStore
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    async def scenario():
        """Publish a pending real comparison activity on the event loop from its worker thread."""
        repository = SqlPlanRepository(tmp_path)
        events = Events(ActivityStore(repository.engine), lambda: START)
        cursor = events.cursor
        events.loop = asyncio.get_running_loop()
        runtime = ModelSelection(
            SelectionStore(SqlDocuments(repository.engine, "planning")),
            repository,
            None,
            None,
            None,
        )
        runtime.events = events
        monkeypatch.setattr(runtime, "_execute", lambda payload: {"status": "pending"})
        payload = {
            "operation": operation,
            "original": {"comparison_names": names},
            "variant" if operation == "capture" else "capture": {
                "kind": kind,
                "source_id": "opaque-source",
                "label": "Solar: opaque-source",
            },
        }

        def compare():
            """Settle the caller's outcome before the activity context closes."""
            with runtime._comparison(payload) as result:
                assert result == {"status": "pending"}
                if final_status == "interrupted":
                    runtime.stop.set()
                else:
                    result["status"] = final_status

        try:
            await asyncio.to_thread(compare)
            rows = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity"
            ]
            assert [row["state"] for row in rows] == ["running", activity_state]
            assert events.health["models"]["state"] == health_state
            expected = {
                "label": expected_label,
                **({"app_owned": True} if expected_app_owned else {}),
            }
            assert all(row["context"] == expected for row in rows)
        finally:
            await events.close()
            repository.engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["ev_work", "appliances"])
def test_controlled_work_cannot_create_unmatched_shadow_decision_evidence(kind):
    """A shadow evaluator lacking realized controlled-load boundaries must reject comparisons, not promote a model."""
    original = {"input_snapshot": {"problem": {kind: [{"id": "controlled"}]}}}
    with pytest.raises(ValueError, match="Controlled-load realization"):
        capture_pair(original, {}, START)


def shadow_fixture():
    """Known forecasts disagree about a 1 kWh load. Charging at 0.10 avoids later purchase at 0.50."""
    tariffs = (1, 0.1, 0.5)
    inputs = problem()
    inputs = replace(
        inputs,
        pv_sources=(),
        intervals=tuple(
            Interval(START + timedelta(minutes=15 * index), 0.25, price, 0, load)
            for index, (price, load) in enumerate(zip(tariffs, (0, 1, 0), strict=True))
        ),
        batteries=(
            replace(
                inputs.batteries[0],
                battery=replace(inputs.batteries[0].battery, initial_kwh=0, capacity_kwh=1),
            ),
        ),
        terminal_valuations=(replace(inputs.terminal_valuations[0], rate=0, usable_kwh=1),),
    )
    terms = contract(buy="market", sell="0")
    snapshot = InputSnapshot(
        "original",
        "settings",
        START,
        "measurements",
        "forecast",
        "prices",
        inputs,
        contract_version=terms.version,
    )
    solved = HighsSolver().solve(inputs)
    original = plan_document(snapshot, solved, validate(inputs, solved.plan), START)
    bindings = {"terms": [{"entity_id": "sensor.load", "sign": 1}], "solar": [], "batteries": []}
    original["comparison_bindings"] = bindings
    baseline = DemandForecast(
        "demand",
        "history",
        START,
        "baseline",
        tuple(ForecastStep(row.start, 0.25, row.load_kwh) for row in inputs.intervals),
        (),
    )
    candidate = replace(
        baseline,
        model="candidate",
        steps=tuple(
            replace(row, kwh=load) for row, load in zip(baseline.steps, (0, 0, 1), strict=True)
        ),
    )
    variant = {
        "family_id": "family",
        "kind": "demand",
        "baseline": baseline,
        "candidate": candidate,
    }
    capture = capture_pair(original, variant, START)
    markets = [
        {
            "start": row.start.isoformat(),
            "end": (row.start + timedelta(minutes=15)).isoformat(),
            "price": row.buy_price,
            "version": "published",
        }
        for row in inputs.intervals[1:]
    ]
    return original, capture, terms, markets, bindings


def realized(bindings, loads):
    """Record independently specified quarter loads after the frozen decision boundary."""
    return [
        {
            "frame": Frame(
                START + timedelta(minutes=15 * (index + 1)),
                START + timedelta(minutes=15 * (index + 2)),
                {"sensor.load": load},
                {"battery": 0},
                {"battery": 0},
                {},
                "recorded",
            ).record(),
            "context": {"bindings": bindings},
        }
        for index, load in enumerate(loads)
    ]


def test_shadow_plan_financial_outcome_is_independent_of_forecast_cost():
    """Correct timing costs 0.10 instead of 0.50. The literal realized saving is 0.40."""
    original, capture, terms, markets, bindings = shadow_fixture()
    result = score(
        capture, original, ReplayEvidence(realized(bindings, (0, 1)), markets, terms), dispatch
    )
    assert result["baseline"]["economic_cost"] == pytest.approx(0.5)
    assert result["candidate"]["economic_cost"] == pytest.approx(0.1)
    assert capture["start_stored"] == {"battery": 0}


def test_wrong_timing_is_not_rescued_by_hindsight_dispatch():
    """Wrong charging adds 0.10 and exports at zero. Recourse cannot revise the frozen decision."""
    original, capture, terms, markets, bindings = shadow_fixture()
    result = score(
        capture, original, ReplayEvidence(realized(bindings, (1, 0)), markets, terms), dispatch
    )
    assert result["baseline"]["economic_cost"] == pytest.approx(0.1)
    assert result["candidate"]["economic_cost"] == pytest.approx(0.2)


def test_each_frozen_scenario_uses_the_same_terminal_inventory_valuation():
    """The candidate buys energy for 0.60 and retains 1 kWh worth 0.30 under the common valuation."""
    original, capture, terms, markets, bindings = shadow_fixture()
    original["input_snapshot"]["problem"]["terminal_valuations"][0]["rate"] = 0.3
    capture["candidate"]["steps"][-1]["devices"]["battery"]["power_w"] = 0

    result = score(
        capture, original, ReplayEvidence(realized(bindings, (0, 1)), markets, terms), dispatch
    )

    baseline, candidate = result["baseline"], result["candidate"]
    assert baseline["end_stored"] == {"battery": 0}
    assert baseline["inventory_change"] == 0
    assert baseline["economic_cost"] == pytest.approx(0.5)
    assert candidate["end_stored"] == {"battery": 1}
    assert candidate["purchase"] == pytest.approx(0.6)
    assert candidate["inventory_change"] == pytest.approx(0.3)
    assert candidate["economic_cost"] == pytest.approx(0.3)


def test_estimated_or_missing_measurements_cannot_promote_a_model():
    """Hourly interpolation or one absent quarter does not establish realized decision superiority."""
    original, capture, terms, markets, bindings = shadow_fixture()
    records = realized(bindings, (0, 1))
    with pytest.raises(PendingSettlement):
        score(capture, original, ReplayEvidence(records[:1], markets, terms), dispatch)
    records[0]["frame"]["quality"] = "estimated_hourly"
    with pytest.raises(PendingSettlement):
        score(capture, original, ReplayEvidence(records, markets, terms), dispatch)


def test_consistent_meaningful_financial_advantage_is_required():
    """Three 0.40 gains pass. A loss, fewer windows or a sub-cent margin cannot trigger promotion."""
    baseline = {"economic_cost": 0.5, "corrected_import_kwh": 1}
    candidate = {"economic_cost": 0.1, "corrected_import_kwh": 1}
    windows = [
        {
            "start": (START + timedelta(days=2 * index)).isoformat(),
            "end": (START + timedelta(days=2 * index + 2)).isoformat(),
            "baseline": baseline,
            "candidate": candidate,
        }
        for index in range(3)
    ]
    assert learned_is_better(windows, Strategy.COST)
    assert not learned_is_better(windows[:2], Strategy.COST)
    assert not learned_is_better(
        windows[:2] + [{**windows[2], "baseline": candidate, "candidate": baseline}], Strategy.COST
    )
    assert not learned_is_better(
        [{**row, "candidate": {**candidate, "economic_cost": 0.499}} for row in windows],
        Strategy.COST,
    )
    more_import = [
        {**row, "candidate": {**candidate, "corrected_import_kwh": 1.1}} for row in windows
    ]
    assert learned_is_better(more_import, Strategy.COST)
    assert not learned_is_better(more_import, Strategy.CONSUMPTION)
    with pytest.raises(ValueError, match="nonoverlapping"):
        learned_is_better([windows[0]] * 3, Strategy.COST)


def test_durable_preferences_restore_but_never_cross_configuration_families(tmp_path, caplog):
    """Three retained profitable windows restore preference. A changed family starts at baseline without altering plans."""
    from open_energy_planner.forecast_selection.runtime import ModelSelection
    from open_energy_planner.forecast_selection.storage import SelectionStore
    from open_energy_planner.solar.calculation.model import version
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    repository = SqlPlanRepository(tmp_path)
    try:
        documents = SqlDocuments(repository.engine, "planning")
        store = SelectionStore(documents)
        family = {"windows": [], "pending": None}
        for index in range(3):
            evaluation = {
                "start": (START + timedelta(days=index * 2)).isoformat(),
                "end": (START + timedelta(days=index * 2 + 2)).isoformat(),
                "evaluated_at": (START + timedelta(days=index * 2 + 3)).isoformat(),
                "baseline": {"economic_cost": 0.5, "corrected_import_kwh": 1},
                "candidate": {"economic_cost": 0.1, "corrected_import_kwh": 1},
            }
            family["windows"].append(version(evaluation))
            store.commit("known", family, evaluation=evaluation)
        runtime = ModelSelection(SelectionStore(documents), repository, None, None, None)
        choice = {
            "family_id": "known",
            "scope": "demand",
            "kind": "demand",
            "label": "Household consumption",
            "candidate": None,
            "baseline": None,
            "eligibility_issue": None,
        }
        original = {"strategy": "minimize cost", "currency": "EUR"}
        caplog.set_level(logging.INFO, logger="open_energy_planner.forecast_selection.runtime")
        malformed = {**choice, "family_id": "malformed"}
        del malformed["scope"]
        with pytest.raises(KeyError):
            runtime.process(original, [choice, malformed], START + timedelta(days=8))
        assert not runtime.preferences
        assert not any("Forecast model selection" in message for message in caplog.messages)
        runtime.process(original, [choice], START + timedelta(days=8))
        assert runtime.preferences == {"known": True}
        assert runtime.rows[0]["completed_windows"] == 3
        runtime.process(original, [choice], START + timedelta(days=8))
        assert sum("Forecast model selection" in message for message in caplog.messages) == 1
        runtime.process(original, [{**choice, "family_id": "changed"}], START + timedelta(days=8))
        assert runtime.preferences == {"changed": False}
        assert sum("Forecast model selection" in message for message in caplog.messages) == 2
        assert repository.state["plan"] is None
        assert len(SelectionStore(documents).state["families"]["known"]["windows"]) == 3
    finally:
        repository.close()


def test_revised_replay_policy_preserves_separate_upgrade_and_rollback_evidence(tmp_path):
    """Start the revised policy with fresh evidence and preserve the original index for rollback."""
    from open_energy_planner.solar.calculation.model import version
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    repository = SqlPlanRepository(tmp_path)
    try:
        documents = SqlDocuments(repository.engine, "planning")
        old_capture = {"policy": "financial-shadow-v1", "original_plan_id": "original"}
        old_evaluation = {"capture": version(old_capture), "evaluated_at": START.isoformat()}
        old_family = {"windows": [version(old_evaluation)], "pending": version(old_capture)}
        old_index = {"policy": "financial-shadow-v1", "families": {"household": old_family}}
        documents.write(f"model-capture-{version(old_capture)}.json", old_capture)
        documents.write(f"model-evaluation-{version(old_evaluation)}.json", old_evaluation)
        documents.write("model-selection.json", old_index)

        store = SelectionStore(documents)
        assert store.issue is None
        assert store.state["families"] == {}
        new_capture = {
            "policy": "financial-shadow-v2",
            "original_plan_id": "next",
            "kind": "demand",
            "baseline": {"forecast_version": "a" * 64},
            "candidate": {"forecast_version": "b" * 64},
        }
        new_family = {"windows": [], "pending": version(new_capture)}
        store.commit("household", new_family, capture=new_capture)

        assert SelectionStore(documents).state["families"] == {"household": new_family}
        assert documents.read("model-selection.json") == old_index
        assert store.read("capture", version(old_capture)) == old_capture
        assert store.read("evaluation", version(old_evaluation)) == old_evaluation
    finally:
        repository.close()


def test_corrupt_model_evidence_cannot_restore_a_learned_preference(tmp_path):
    """A content-hash mismatch is an explicit archive fault. Its evidence is preserved and preference stays baseline."""
    from open_energy_planner.forecast_selection.storage import SelectionStore
    from open_energy_planner.solar.calculation.model import version
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    repository = SqlPlanRepository(tmp_path)
    try:
        documents = SqlDocuments(repository.engine, "planning")
        store = SelectionStore(documents)
        capture = {
            "original_plan_id": "retained",
            "kind": "solar",
            "baseline": {"forecast_version": "a" * 64},
            "candidate": {"forecast_version": "b" * 64},
        }
        reference = version(capture)
        store.commit("family", {"windows": [], "pending": reference}, capture=capture)
        documents.write(f"model-capture-{reference}.json", {"original_plan_id": "corrupt"})
        restored = SelectionStore(documents)
        assert restored.issue == "model_selection_archive_unreadable"
        assert documents.read(f"model-capture-{reference}.json") == {"original_plan_id": "corrupt"}
        with pytest.raises(ValueError, match="unreadable"):
            restored.commit("family", {"windows": [], "pending": None})
    finally:
        repository.close()


def test_realized_replay_runs_in_the_bounded_native_child():
    """The real process boundary preserves the independently known 0.50/0.10 replay outcomes."""
    from open_energy_planner.forecast_selection.worker import calculate_in_child
    from open_energy_planner.optimization.adapters.process.worker import run_child

    original, capture, terms, markets, bindings = shadow_fixture()
    payload = {
        "operation": "evaluate",
        "original": original,
        "capture": capture,
        "records": realized(bindings, (0, 1)),
        "market_rows": markets,
        "contract": terms,
        "seeds": (),
    }
    result = run_child(calculate_in_child, payload, 30)
    assert result["status"] == "ok"
    assert result["value"]["baseline"]["economic_cost"] == pytest.approx(0.5)
    assert result["value"]["candidate"]["economic_cost"] == pytest.approx(0.1)
    with pytest.raises(TimeoutError):
        run_child(calculate_in_child, payload, 0.001)
    assert run_child(calculate_in_child, payload, 30)["status"] == "ok"


def test_shared_inverter_clipping_cannot_be_missed_per_source():
    """Two 0.5 kWh AC sources saturate a shared 4 kW converter for a quarter, despite neither doing so alone."""
    from open_energy_planner.installation.model import PVUnit

    inputs = problem()
    inputs = replace(
        inputs,
        batteries=(),
        terminal_valuations=(),
        inverters=(replace(inputs.inverters[0], hybrid=False),),
        pv_sources=(PVUnit("first", "inv", False), PVUnit("second", "inv", False)),
        intervals=(
            replace(inputs.intervals[0], pv_kwh=1, pv_sources=(("first", 0.5), ("second", 0.5))),
        ),
    )
    bindings = {
        "terms": [{"entity_id": "sensor.load", "sign": 1}],
        "solar": [
            {"source_id": "first", "entity_id": "sensor.first"},
            {"source_id": "second", "entity_id": "sensor.second"},
        ],
    }
    frame = Frame(
        START,
        START + timedelta(minutes=15),
        {"sensor.load": 0.1, "sensor.first": 0.5, "sensor.second": 0.5},
        {},
        {},
        {},
        "recorded",
    )
    with pytest.raises(ValueError, match="Clipped PV"):
        realized_inputs(
            inputs,
            bindings,
            [{"frame": frame.record(), "context": {"bindings": bindings}}],
            (frame.start, frame.end),
        )


def test_realized_replay_converts_mixed_pv_sensor_boundaries_to_dc():
    """Measured 0.4 kWh AC and 0.5 kWh DC both represent 0.5 kWh DC at 80% efficiency."""
    from open_energy_planner.installation.model import PVUnit

    template = problem()
    inputs = replace(
        template,
        batteries=(),
        terminal_valuations=(),
        inverters=(replace(template.inverters[0], hybrid=False, efficiency=0.8),),
        pv_sources=(PVUnit("first", "inv", False), PVUnit("second", "inv", False)),
        intervals=(
            replace(template.intervals[0], pv_kwh=1, pv_sources=(("first", 0.5), ("second", 0.5))),
        ),
    )
    bindings = {
        "terms": [{"entity_id": "sensor.load", "sign": 1}],
        "solar": [
            {"source_id": "first", "entity_id": "sensor.first", "measurement_boundary": "ac"},
            {"source_id": "second", "entity_id": "sensor.second", "measurement_boundary": "dc"},
        ],
    }
    frame = Frame(
        START,
        START + timedelta(minutes=15),
        {"sensor.load": 0.15, "sensor.first": 0.4, "sensor.second": 0.5},
        {},
        {},
        {},
        "recorded",
    )
    ((actual, interval),) = realized_inputs(
        inputs,
        bindings,
        [{"frame": frame.record(), "context": {"bindings": bindings}}],
        (frame.start, frame.end),
    )
    assert actual == frame
    assert interval.load_kwh == pytest.approx(0.15)
    assert interval.duration_h == 0.25
    assert interval.pv_kwh == pytest.approx(1)
    assert dict(interval.pv_sources) == pytest.approx({"first": 0.5, "second": 0.5})


@pytest.mark.parametrize(
    ("fault", "issue"),
    [
        ("future_issue", "Future forecast"),
        ("missing_tail", "installation_forecast_coverage_missing"),
    ],
)
def test_invalid_challenger_is_rejected_before_either_shadow_solve(monkeypatch, fault, issue):
    """One unusable challenger cannot spend solver time or create partial decision evidence."""
    original, _capture, _terms, _markets, _bindings = shadow_fixture()
    baseline = DemandForecast(
        "demand",
        "history",
        START,
        "baseline",
        tuple(ForecastStep(START + timedelta(minutes=15 * index), 0.25, 0) for index in range(3)),
        (),
    )
    candidate = (
        replace(baseline, issued_at=START + timedelta(hours=1))
        if fault == "future_issue"
        else replace(baseline, steps=baseline.steps[:-1])
    )
    solves = []
    solve = HighsSolver.solve

    def count_solve(solver, problem, options):
        """Count actual post-fixture HiGHS calls while still exercising the old path."""
        solves.append(problem)
        return solve(solver, problem, options)

    monkeypatch.setattr(HighsSolver, "solve", count_solve)
    with pytest.raises(ValueError, match=issue):
        capture_pair(
            original,
            {
                "family_id": "invalid",
                "kind": "demand",
                "baseline": baseline,
                "candidate": candidate,
            },
            START,
        )
    assert len(solves) == 0


def test_valid_solar_pair_only_replaces_the_selected_source_before_both_solves(monkeypatch):
    """A valid PV comparison keeps identical original load and unrelated PV source in both solves."""
    from open_energy_planner.installation.location import SiteLocation
    from open_energy_planner.installation.model import PVUnit
    from open_energy_planner.solar.calculation.model import SolarEnergy, SolarForecast

    original_problem = problem(pv_kwh=0.6)
    intervals = tuple(
        replace(
            original_problem.intervals[0],
            start=START + timedelta(minutes=15 * index),
            pv_sources=(("roof", 0.4), ("shed", 0.2)),
        )
        for index in range(3)
    )
    original_problem = replace(
        original_problem,
        intervals=intervals,
        pv_sources=(*original_problem.pv_sources, PVUnit("shed", "inv", False)),
    )
    snapshot = InputSnapshot(
        "solar", "settings", START, "measurements", "forecast", "prices", original_problem
    )
    original_solve = HighsSolver().solve(original_problem)
    original = plan_document(
        snapshot, original_solve, validate(original_problem, original_solve.plan), START
    )

    def solar_forecast(model, roof):
        """Offer changed roof output and unrelated rows that the projection must ignore."""
        return SolarForecast(
            "settings",
            SiteLocation(52, 5, "Europe/Amsterdam"),
            START,
            "weather",
            tuple(
                energy
                for step in intervals
                for energy in (
                    SolarEnergy("roof", step.start, 0.25, roof, roof),
                    SolarEnergy("shed", step.start, 0.25, 0.9, 0.9),
                )
            ),
            model=model,
        )

    baseline, candidate = solar_forecast("baseline", 0.4), solar_forecast("candidate", 0.7)
    solve = HighsSolver.solve
    seen = []

    def observe(solver, inputs, options):
        """Run the native solve and retain the exact physical inputs for both scenarios."""
        seen.append(inputs)
        return solve(solver, inputs, options)

    monkeypatch.setattr(HighsSolver, "solve", observe)
    captured = capture_pair(
        original,
        {
            "family_id": "solar",
            "kind": "solar",
            "source_id": "roof",
            "baseline": baseline,
            "candidate": candidate,
        },
        START,
    )
    assert [captured[scenario]["forecast_version"] for scenario in ("baseline", "candidate")] == [
        baseline.version,
        candidate.version,
    ]
    assert len(seen) == 2
    for solved, roof in zip(seen, (0.4, 0.7), strict=True):
        for projected, retained in zip(solved.intervals, intervals[1:], strict=True):
            assert projected.load_kwh == retained.load_kwh
            assert dict(projected.pv_sources) == {"roof": roof, "shed": 0.2}
            assert projected.pv_kwh == pytest.approx(roof + 0.2)


def test_three_real_shadow_windows_promote_and_a_later_loss_restores_baseline(
    tmp_path, monkeypatch
):
    """Three independently replayed 0.40 gains promote. Reversed actual timing then loses 0.10 and restores baseline."""
    from open_energy_planner.contracts.storage import ContractStore
    from open_energy_planner.forecast_selection.runtime import ModelSelection
    from open_energy_planner.forecast_selection.storage import SelectionStore
    from open_energy_planner.savings.context import physical_context
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from open_energy_planner.storage.counters import CounterStore

    original, _capture, terms, _markets, bindings = shadow_fixture()
    template = physical_context(original)
    repository = SqlPlanRepository(tmp_path)
    contracts = ContractStore(SqlDocuments(repository.engine, "contracts"))
    contracts.save(terms)
    counters = CounterStore(SqlDocuments(repository.engine, "bonus-counters"))

    class RecordedEvidence:
        """Provide only the current test window's explicitly specified actuals and published prices."""

        def frames(self, _start, *, end, limit):
            """Return completed fine records. The runtime must not request them during capture."""
            assert end == self.end and limit >= 191
            return self.records

        def published(self, _start, end, _area, _currency):
            """Return literal published prices rather than forecasts or optimized costs."""
            assert end == self.end
            return self.markets

    evidence = RecordedEvidence()
    runtime = ModelSelection(
        SelectionStore(SqlDocuments(repository.engine, "planning")),
        repository,
        evidence,
        contracts,
        counters,
    )

    def calculate(payload):
        """Run the real planning/replay implementations inline. A separate test proves spawned transport and timeout."""
        if payload["operation"] == "capture":
            value = capture_pair(payload["original"], payload["variant"], payload["now"])
        else:
            value = score(
                payload["capture"],
                payload["original"],
                ReplayEvidence(
                    payload["records"],
                    payload["market_rows"],
                    payload["contract"],
                    payload["seeds"],
                ),
                dispatch,
            )
        return {"status": "ok", "value": value}

    monkeypatch.setattr(runtime, "_execute", calculate)
    try:
        for window_index in range(4):
            issued = START + timedelta(days=window_index * 2)
            original, intervals, end = _shadow_original(template, terms, bindings, issued)
            repository.state["plan"] = original
            repository.save()
            choice = _shadow_choice(issued, intervals)
            runtime.process(original, [choice], issued)
            assert runtime.store.state["families"]["family"]["pending"] is not None
            assert runtime.rows[0]["pending_until"] == end.isoformat()
            # Only after the pair is retained do its actual load and price evidence become available.
            evidence.end = end
            actual_quarter = 2 if window_index < 3 else 1
            evidence.records = _shadow_recorded_quarters(issued, actual_quarter, bindings)
            evidence.markets = _shadow_published_prices(intervals)
            runtime.process(original, [choice], end)
            assert runtime.preferences["family"] is (window_index == 2)
            assert runtime.rows[0]["pending_until"] is None
            assert (
                runtime.rows[0]["status"]
                == (
                    "collecting_decision_evidence",
                    "collecting_decision_evidence",
                    "learned_preferred",
                    "no_consistent_decision_benefit",
                )[window_index]
            )
            assert runtime.rows[0]["windows"][-1]["baseline"]["economic_cost"] == pytest.approx(
                0.5 if window_index < 3 else 0.1
            )
            assert runtime.rows[0]["windows"][-1]["candidate"]["economic_cost"] == pytest.approx(
                0.1 if window_index < 3 else 0.2
            )
            assert repository.get_plan(original["plan_id"])["steps"] == original["steps"]
        assert len(runtime.store.state["families"]["family"]["windows"]) == 3
    finally:
        repository.close()


def _shadow_original(template, terms, bindings, issued):
    """Solve one original retained window with the independent scenario tariffs and inventory curve."""
    from open_energy_planner.planning_policy import planning_grid

    intervals = tuple(
        Interval(
            start,
            duration,
            (1, 0.1, 0.5)[index] if index < 3 else 0.1,
            0,
            1 if index == 1 else 0,
        )
        for index, (start, duration) in enumerate(planning_grid(issued))
    )
    end = intervals[-1].start + timedelta(hours=intervals[-1].duration_h)
    inputs = replace(
        template,
        intervals=intervals,
        terminal_valuations=(
            replace(
                template.terminal_valuations[0],
                window_start=end,
                window_end=end + timedelta(hours=24),
            ),
        ),
    )
    solved = HighsSolver().solve(inputs)
    snapshot = InputSnapshot(
        "original",
        "settings",
        issued,
        "measurements",
        "forecast",
        "prices",
        inputs,
        contract_version=terms.version,
    )
    original = plan_document(snapshot, solved, validate(inputs, solved.plan), issued)
    original.update(comparison_bindings=bindings, market_area="NL", currency="EUR")
    return original, intervals, end


def _shadow_choice(issued, intervals):
    """Move the candidate demand spike one quarter after the baseline's forecast spike."""
    baseline = DemandForecast(
        "demand",
        "history",
        issued,
        "baseline",
        tuple(ForecastStep(row.start, row.duration_h, row.load_kwh) for row in intervals),
        (),
    )
    candidate = replace(
        baseline,
        model="candidate",
        steps=tuple(
            replace(row, kwh=1 if index == 2 else 0) for index, row in enumerate(baseline.steps)
        ),
    )
    return {
        "family_id": "family",
        "scope": "demand",
        "kind": "demand",
        "label": "Consumption",
        "eligibility_issue": None,
        "baseline": baseline,
        "candidate": candidate,
    }


def _shadow_recorded_quarters(issued, actual_quarter, bindings):
    """Expose a literal measured load spike only after the comparison pair has been captured."""
    records = []
    for quarter_index in range(1, 192):
        start = issued + timedelta(minutes=15 * quarter_index)
        actual_load = 1 if quarter_index == actual_quarter else 0
        frame = Frame(
            start,
            start + timedelta(minutes=15),
            {"sensor.load": actual_load},
            {"battery": 0},
            {"battery": 0},
            {},
            "recorded",
        )
        records.append({"frame": frame.record(), "context": {"bindings": bindings}})
    return records


def _shadow_published_prices(intervals):
    """Project the fixture's published prices independently of either shadow forecast."""
    return [
        {
            "start": row.start.isoformat(),
            "end": (row.start + timedelta(hours=row.duration_h)).isoformat(),
            "price": row.buy_price,
            "version": "published",
        }
        for row in intervals
    ]


def test_frozen_choices_use_independent_measured_bonus_budgets():
    """Only 0.2 kWh remains at 0.10/kWh: export earns 0.02 while the idle choice consumes no budget."""
    from open_energy_planner.contracts.bonus import CounterSeed

    original, capture, _terms, markets, bindings = shadow_fixture()
    terms = contract(bonus=True, buy="market", sell="0")
    records = realized(bindings, (1, 0))
    for record in records:
        record["frame"]["meter_start"] = {"sensor.export": 100}
    seed = CounterSeed(
        "bonus", terms.bonuses[0].period_start(START), 1.8, 100, "sensor.export", START
    )
    result = score(capture, original, ReplayEvidence(records, markets, terms, (seed,)), dispatch)
    assert result["baseline"]["bonus"] == 0
    assert result["candidate"]["bonus"] == pytest.approx(0.02)
    assert result["candidate"]["economic_cost"] == pytest.approx(0.18)
    assert list(result["baseline"]["counters"].values()) == pytest.approx([1.8])
    assert list(result["candidate"]["counters"].values()) == pytest.approx([2.8])


def test_billing_edges_keep_identical_frozen_commands_replayable():
    """A daylight/rate edge inside a quarter cannot hide complete metering when the physical command stays equal."""
    from copy import deepcopy

    from open_energy_planner.forecast_selection.evaluation import frozen_commands

    original, capture, terms, markets, bindings = shadow_fixture()
    modified = deepcopy(capture)
    for scenario in ("baseline", "candidate"):
        first = modified[scenario]["steps"][0]
        edge = (START + timedelta(minutes=22)).isoformat()
        modified[scenario]["steps"] = [
            {**first, "end": edge},
            {**first, "start": edge},
            *modified[scenario]["steps"][1:],
        ]
    result = score(
        modified, original, ReplayEvidence(realized(bindings, (0, 1)), markets, terms), dispatch
    )
    assert result["baseline"]["economic_cost"] == pytest.approx(0.5)
    assert result["candidate"]["economic_cost"] == pytest.approx(0.1)
    changed = deepcopy(modified["candidate"]["steps"])
    changed[1]["devices"] = deepcopy(changed[1]["devices"])
    changed[1]["devices"]["battery"]["power_w"] = 0
    with pytest.raises(ValueError, match="finer evidence"):
        frozen_commands(changed, START + timedelta(minutes=15), START + timedelta(minutes=30))


def test_model_family_identity_tracks_location_contract_strategy_and_feature_mode(tmp_path):
    """Changed physical/financial/site definitions cannot reuse old preferences. Ridge feature modes are isolated."""
    from open_energy_planner.demand.runtime import DemandRuntime
    from open_energy_planner.demand.storage import DemandStore
    from open_energy_planner.forecast_selection.runtime import FamilyRevisions, variants
    from open_energy_planner.installation.model import Installation
    from open_energy_planner.solar.calculation.model import SolarForecast
    from open_energy_planner.solar.learning import Calibration
    from open_energy_planner.solar.runtime import SolarRuntime
    from open_energy_planner.solar.storage import SolarStore
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from tests.app.demand.test_demand import config
    from tests.app.solar.support import SITE, plant

    repository = SqlPlanRepository(tmp_path)
    try:
        demand = DemandRuntime(DemandStore(SqlDocuments(repository.engine, "demand")))
        demand.configure(config())
        demand.baseline = DemandForecast(
            demand.configuration.version, "history", START, "weekday-hour-v2", (), ()
        )
        demand.candidate = replace(demand.baseline, model="ridge-v2")
        solar = SolarRuntime(SolarStore(SqlDocuments(repository.engine, "solar")))
        solar.configure(plant(count=2))
        solar.location = SITE
        solar.baseline = SolarForecast(solar.configuration.version, SITE, START, "weather", ())
        solar.candidate = replace(solar.baseline, model="pvwatts-calibrated-v2")
        solar.calibrations = tuple(
            Calibration(source.source_id, 1.1, 100, "training", START)
            for source in solar.configuration.sources
        )
        installation = Installation("sensor.grid", 10000, 10000)
        terms = contract()
        revisions = FamilyRevisions(installation.version, terms.version, Strategy.COST, "counter-a")
        first = variants(demand, solar, revisions)
        assert len({row["family_id"] for row in first}) == 3
        first_ids = {row["family_id"] for row in first}
        assert first_ids.isdisjoint(
            row["family_id"]
            for row in variants(demand, solar, replace(revisions, strategy=Strategy.CONSUMPTION))
        )
        assert first_ids.isdisjoint(
            row["family_id"]
            for row in variants(demand, solar, replace(revisions, counters="counter-b"))
        )
        solar.location = replace(SITE, latitude=53)
        assert first_ids.isdisjoint(row["family_id"] for row in variants(demand, solar, revisions))
        solar.location = SITE
        demand.candidate_features = "temperature"
        temperature = variants(demand, solar, revisions)
        assert first[0]["family_id"] != temperature[0]["family_id"]
        assert [row["family_id"] for row in first[1:]] == [
            row["family_id"] for row in temperature[1:]
        ]
        assert all(row["eligibility_issue"] is None for row in first)

        solar.configuration = replace(
            solar.configuration,
            inverters=tuple(
                replace(inverter, hybrid=True) for inverter in solar.configuration.inverters
            ),
        )
        pv_blocked = variants(demand, solar, revisions)
        assert {row["eligibility_issue"] for row in pv_blocked} == {
            "Available PV needs uncurtailed, independent production evidence"
        }
        demand.candidate = replace(demand.candidate, excluded_devices=("controlled-load",))
        load_blocked = variants(demand, solar, revisions)
        assert {row["eligibility_issue"] for row in load_blocked} == {
            "Controlled-load realization is required for model comparison"
        }
    finally:
        repository.close()


def unresponsive_selection_child(payload, sender):
    """Deliberately withhold a result while the parent proves it can stop a running native child."""
    import time

    assert payload == "wait"
    time.sleep(60)
    sender.close()


def test_selection_child_can_be_stopped_without_waiting_for_workload_budget():
    """App shutdown reaps a running child through its stop event instead of waiting for a long evaluation deadline."""
    import multiprocessing
    from threading import Event, Timer

    from open_energy_planner.optimization.adapters.process.worker import run_child

    children = {child.pid for child in multiprocessing.active_children()}
    stop = Event()
    timer = Timer(0.05, stop.set)
    timer.start()
    try:
        with pytest.raises(RuntimeError, match="worker_cancelled"):
            run_child(unresponsive_selection_child, "wait", 2, cancel=stop)
    finally:
        timer.cancel()
        timer.join()
    assert {child.pid for child in multiprocessing.active_children()} == children


def test_actual_capture_window_minimum_is_checked_before_launch(tmp_path, monkeypatch):
    """A plan ending 47.5 hours from now leaves only 47.25 hours after the next quarter, so no capture is launched."""
    from open_energy_planner.forecast_selection.runtime import ModelSelection
    from open_energy_planner.forecast_selection.storage import SelectionStore
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    repository = SqlPlanRepository(tmp_path)
    try:
        runtime = ModelSelection(
            SelectionStore(SqlDocuments(repository.engine, "planning")),
            repository,
            None,
            None,
            None,
        )

        def forbidden(_payload):
            """An undersized window must be rejected before any numerical worker or evidence collection."""
            raise AssertionError("Short comparison reached the worker")

        monkeypatch.setattr(runtime, "_execute", forbidden)
        original = {
            "valid_until": (START + timedelta(minutes=15)).isoformat(),
            "input_snapshot": {
                "problem": {
                    "intervals": [
                        {
                            "start": (START + timedelta(hours=47, minutes=15)).isoformat(),
                            "duration_h": 0.25,
                        }
                    ]
                }
            },
        }
        family = {"windows": [], "pending": None}
        assert runtime._advance(original, {"family_id": "short"}, family, START)
        assert runtime.store.state["families"]["short"]["pending"] is None
        assert "full-horizon" in runtime.store.state["families"]["short"]["issue"]
    finally:
        repository.close()


def test_model_evaluation_timeout_preserves_the_pending_capture(tmp_path, monkeypatch):
    """A timed-out evaluation keeps its immutable pair and retries. It never becomes a zero score or a discarded window."""
    from open_energy_planner.contracts.storage import ContractStore
    from open_energy_planner.forecast_selection import runtime as selection_runtime
    from open_energy_planner.forecast_selection.runtime import ModelSelection
    from open_energy_planner.forecast_selection.storage import SelectionStore
    from open_energy_planner.solar.calculation.model import version
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
    from open_energy_planner.storage.counters import CounterStore

    original, capture, terms, markets, bindings = shadow_fixture()
    original.update(market_area="NL", currency="EUR")
    repository = SqlPlanRepository(tmp_path)
    try:
        repository.state["plan"] = original
        repository.save()
        contracts = ContractStore(SqlDocuments(repository.engine, "contracts"))
        contracts.save(terms)
        counters = CounterStore(SqlDocuments(repository.engine, "bonus-counters"))
        store = SelectionStore(SqlDocuments(repository.engine, "planning"))
        reference = version(capture)
        family = {"windows": [], "pending": reference}
        store.commit("family", family, capture=capture)

        class Evidence:
            """Offer complete literal actuals. Only the numerical operation is made to time out."""

            def frames(self, _start, *, end, limit):
                """Return genuine fine evidence without altering the retained command pair."""
                return realized(bindings, (0, 1))

            def published(self, _start, _end, _area, _currency):
                """Return known complete prices, isolating timeout from absent market data."""
                return markets

        runtime = ModelSelection(store, repository, Evidence(), contracts, counters)

        def timeout(*_args, **_kwargs):
            """Simulate the parent numerical deadline, not a missing-price or storage error."""
            raise TimeoutError("fixture deadline")

        monkeypatch.setattr(selection_runtime, "run_child", timeout)
        end = START + timedelta(minutes=45)
        runtime._advance(original, {"family_id": "family"}, family, end)
        restored = SelectionStore(SqlDocuments(repository.engine, "planning"))
        assert restored.state["families"]["family"]["pending"] == reference
        assert restored.state["families"]["family"]["windows"] == []
        assert "timed out" in restored.state["families"]["family"]["issue"]
        assert restored.read("capture", reference) == capture
    finally:
        repository.close()


def test_short_retained_windows_have_a_distinct_duration_error():
    """Three disjoint one-day records are not near-horizon evidence, even when their literal financial gains are positive."""
    windows = [
        {
            "start": (START + timedelta(days=2 * index)).isoformat(),
            "end": (START + timedelta(days=2 * index + 1)).isoformat(),
            "baseline": {"economic_cost": 0.5, "corrected_import_kwh": 1},
            "candidate": {"economic_cost": 0.1, "corrected_import_kwh": 1},
        }
        for index in range(3)
    ]
    with pytest.raises(ValueError, match="shorter than the near-horizon minimum"):
        learned_is_better(windows, Strategy.COST)


def test_child_replay_timeout_is_pending_evidence(monkeypatch):
    """A per-frame native timeout crosses the worker boundary as pending, never invalid evidence."""
    from open_energy_planner.forecast_selection import worker
    from open_energy_planner.optimization.adapters.highs import replay

    original, capture, terms, markets, bindings = shadow_fixture()

    def timeout(*_args):
        """Represent an exhausted native frame with otherwise complete recorded evidence."""
        raise TimeoutError("Replay native time limit")

    class Sender:
        """Record the exact child-process transport result without starting another process."""

        def send(self, result):
            """Retain the worker's result for the assertion."""
            self.result = result

        def close(self):
            """Mirror the pipe close contract without external resources."""

    sender = Sender()
    monkeypatch.setattr(replay, "dispatch", timeout)
    worker.calculate_in_child(
        {
            "operation": "evaluate",
            "original": original,
            "capture": capture,
            "records": realized(bindings, (0, 1)),
            "market_rows": markets,
            "contract": terms,
            "seeds": (),
        },
        sender,
    )
    assert sender.result == {"status": "pending", "issue": "Replay native time limit"}


def _protected_export_original():
    """Solve an original with prior solar export and an active protection mask."""
    from open_energy_planner.optimization.export_bonus import ExportBonus

    template = problem()
    battery = template.batteries[0]
    pv_inverter = replace(template.inverters[0], hybrid=False)
    battery_inverter = replace(pv_inverter, inverter_id="battery-inv")
    inputs = replace(
        template,
        intervals=tuple(
            Interval(
                START + timedelta(minutes=15 * index),
                0.25,
                0.3,
                0.3,
                0,
                pv,
                pv_sources=(("roof", pv),),
            )
            for index, pv in enumerate((0.25, 0.25, 0))
        ),
        inverters=(pv_inverter, battery_inverter),
        batteries=(
            replace(
                battery,
                inverter_id=battery_inverter.inverter_id,
                battery=replace(battery.battery, initial_kwh=4),
            ),
        ),
        terminal_valuations=(replace(template.terminal_valuations[0], rate=0),),
        export_bonuses=(
            ExportBonus("bonus", (0.1,) * 3, (2,) * 3, ("year",) * 3, 0, (True, True, False)),
        ),
    )
    terms = contract(bonus=True, buy="market", sell="market")
    snapshot = InputSnapshot(
        "original",
        "settings",
        START,
        "measurements",
        "forecast",
        "prices",
        inputs,
        contract_version=terms.version,
    )
    solved = HighsSolver().solve(inputs)
    original = plan_document(snapshot, solved, validate(inputs, solved.plan), START)
    original["comparison_bindings"] = {
        "terms": [{"entity_id": "sensor.load", "sign": 1}],
        "solar": [{"source_id": "roof", "entity_id": "sensor.pv"}],
        "batteries": [],
    }
    return original, terms, inputs.intervals


def test_shadow_capture_decodes_and_slices_original_export_protection():
    """Preserve prior solar export, protected battery commands, and both replayed bonus totals."""
    from open_energy_planner.contracts.bonus import CounterSeed

    original, terms, intervals = _protected_export_original()
    baseline = DemandForecast(
        "demand",
        "history",
        START,
        "baseline",
        tuple(ForecastStep(row.start, 0.25, 0) for row in intervals),
        (),
    )
    candidate = replace(
        baseline,
        model="candidate",
        steps=(baseline.steps[0], replace(baseline.steps[1], kwh=0.125), baseline.steps[2]),
    )
    capture = capture_pair(
        original,
        {"family_id": "family", "kind": "demand", "baseline": baseline, "candidate": candidate},
        START,
    )
    assert original["expected_flows"][0]["grid_export"] == pytest.approx(0.25)
    assert capture["opening_counters"] == {"bonus|year": pytest.approx(0.25)}
    assert capture["start_stored"] == {"battery": 4}
    assert capture["baseline"]["steps"][0]["start"] == (START + timedelta(minutes=15)).isoformat()

    records = realized(original["comparison_bindings"], (0.125, 0))
    for record, solar in zip(records, (0.25, 0), strict=True):
        record["frame"]["channels"]["sensor.pv"] = solar
        record["frame"]["battery_start"]["battery"] = 4
        record["frame"]["meter_start"] = {"sensor.export": 100}
    markets = [
        {
            "start": row["frame"]["start"],
            "end": row["frame"]["end"],
            "price": 0.3,
            "version": "published",
        }
        for row in records
    ]
    seed = CounterSeed(
        "bonus", terms.bonuses[0].period_start(START), 0.25, 100, "sensor.export", START
    )
    result = score(capture, original, ReplayEvidence(records, markets, terms, (seed,)), dispatch)
    for scenario in ("baseline", "candidate"):
        first, second = capture[scenario]["steps"]
        assert first["devices"]["battery"]["power_w"] == 0
        assert second["devices"]["battery"]["power_w"] == 4000
        assert result[scenario]["end_stored"] == {"battery": 3}
        assert result[scenario]["bonus"] == pytest.approx(0.1125)
        assert result[scenario]["sale"] == pytest.approx(0.3375)
        assert list(result[scenario]["counters"].values()) == pytest.approx([1.375])
