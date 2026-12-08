"""Exercise multi-year live Recorder history and compact source continuity."""

from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.demand.calculation.model import DemandConfiguration, EnergyTerm
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.history.importer import (
    CumulativeHistory,
    EnergyEndpoint,
    HistoryContinuityError,
    parse_report,
)
from open_energy_planner.storage.adapters.documents import SqlDocuments
from tests.app.demand.history_support import history_report
from tests.database.contracts.test_document_backends import archive

__all__ = ["archive"]

ENTITY = "sensor.house"
NOW = datetime(2026, 6, 5, tzinfo=UTC)
FIRST = datetime(2023, 5, 1, tzinfo=UTC)


def _history(first_total):
    """Provide sparse but valid endpoints spanning three closed calendar years."""
    return CumulativeHistory(
        ENTITY,
        (
            EnergyEndpoint(FIRST, first_total),
            EnergyEndpoint(FIRST + timedelta(hours=1), 41.0),
            EnergyEndpoint(datetime(2024, 3, 1, tzinfo=UTC), 80.0),
            EnergyEndpoint(datetime(2026, 5, 1, tzinfo=UTC), 130.0),
        ),
    )


def _transfer(runtime, history, now):
    """Follow the production request/receipt path using independent Recorder evidence."""
    years = []
    for _ in range(7):
        pending = runtime.request(now)
        if not pending:
            return years
        if "import_year" in pending:
            years.append(pending["import_year"])
        body = history_report(pending, history)
        runtime.receive(pending["version"], parse_report(body), now)
    raise AssertionError("Recorder history request never completed")


def _live_runtime(archive):
    """Build the same live demand runtime used by the Home Assistant app."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    store = DemandStore(documents)
    store.save(DemandConfiguration("Europe/Amsterdam", 4000, (EnergyTerm(ENTITY, 1),)))
    return DemandRuntime(store, live_history=True), documents


def test_live_history_refetches_old_years_and_uses_corrected_recorder_values(archive):
    """A later Recorder cycle corrects an old year and restart has no permanent raw cache."""
    runtime, documents = _live_runtime(archive)
    assert _transfer(runtime, _history(40.0), NOW) == [2023, 2024, 2025, 2026]
    assert runtime.histories[ENTITY].hours[0].total_kwh == 40.0
    before = runtime._recorder_model_version()
    assert _transfer(runtime, _history(40.5), NOW) == []
    following = NOW + timedelta(days=1)
    assert _transfer(runtime, _history(40.5), following) == [2023, 2024, 2025, 2026]
    assert runtime.histories[ENTITY].hours[0].total_kwh == 40.5
    assert runtime._recorder_model_version() != before
    for prefix in ("history-import-", "household-history-cohort-"):
        assert not list(documents.iter_prefix(prefix))
    assert len(list(documents.iter_prefix("history-source-binding-"))) == 1

    restarted = DemandRuntime(DemandStore(documents), live_history=True)
    assert restarted.histories == {}
    assert restarted.request(following)["basis"] == "energy_history_range"
    assert _transfer(restarted, _history(40.5), following) == [2023, 2024, 2025, 2026]
    assert restarted.histories[ENTITY].hours[0].total_kwh == 40.5
    assert len(list(documents.iter_prefix("history-source-binding-"))) == 1


def test_live_history_rejects_replaced_meter_after_restart(archive):
    """Persist only meter identity and reject a different one after memory has been cleared."""
    runtime, documents = _live_runtime(archive)
    _transfer(runtime, _history(40.0), NOW)
    restarted = DemandRuntime(DemandStore(documents), live_history=True)
    pending = restarted.request(NOW)
    report = history_report(pending, _history(40.0))
    report["statistics_identity"]["metadata_id"] = 18
    with pytest.raises(HistoryContinuityError):
        restarted.receive(pending["version"], parse_report(report), NOW)
    assert restarted.histories == {}
    assert not list(documents.iter_prefix("history-import-"))


def test_solar_live_history_publishes_only_complete_source_refresh(archive):
    """The live solar runtime accepts all years before using corrections and leaves no raw archive."""
    from open_energy_planner.solar.runtime import SolarRuntime
    from open_energy_planner.solar.storage import SolarStore
    from tests.app.solar.history_support import chunk_report, discover, finish
    from tests.app.solar.support import plant

    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    store = SolarStore(documents)
    store.save(plant())
    runtime = SolarRuntime(store, live_history=True)
    discover(runtime, NOW)
    pending = runtime.request(NOW)
    report = chunk_report(pending)
    runtime.receive(pending["version"], report.history, NOW, report=report)
    assert runtime.histories == {}
    assert [request["import_year"] for request in finish(runtime, NOW)] == [2024, 2025, 2026]
    assert len(runtime.histories["sensor.pv0"].hours) > 25_000
    assert not list(documents.iter_prefix("history-import-"))
    restarted = SolarRuntime(SolarStore(documents), live_history=True)
    assert restarted.histories == {}
    assert restarted.request(NOW)["basis"] == "solar_history_range"


def test_individual_consumer_live_history_is_not_persisted(archive):
    """An individual HA consumer follows the same transient multi-year source policy."""
    from open_energy_planner.appliances.forecasting import ConsumerForecasts

    runtime, documents = _live_runtime(archive)
    selected = ({"entity_id": ENTITY, "weather_sensitive": False},)
    catalogue = {"entities": [], "suggestions": {"consumers": list(selected)}}
    consumers = runtime.consumers
    consumers.sync(catalogue)
    consumers.save(selected, consumers.version)
    for _ in range(6):
        pending = consumers.request(runtime.configuration, NOW)
        if pending is None:
            break
        consumers.receive(pending, parse_report(history_report(pending, _history(40.0))), now=NOW)
    assert consumers.histories[ENTITY].hours[0].total_kwh == 40.0
    assert consumers.recorder_version()
    assert not list(documents.iter_prefix("consumer-history-cohort-"))
    assert not list(documents.iter_prefix("history-import-"))

    restarted = ConsumerForecasts(documents, live_history=True)
    restarted.sync(catalogue)
    assert restarted.histories == {}
    assert restarted.request(runtime.configuration, NOW)["basis"] == "energy_history_range"


def test_complete_empty_recorder_refresh_withdraws_previous_history(archive):
    """Removing the source values in HA withdraws an earlier complete snapshot."""
    runtime, documents = _live_runtime(archive)
    history = _history(40.0)
    _transfer(runtime, history, NOW)
    following = NOW + timedelta(days=1)
    for _ in range(6):
        pending = runtime.request(following)
        if pending is None:
            break
        body = history_report(pending, history)
        if pending["basis"] == "energy_history_range":
            body["available_start"] = None
        else:
            body["hours"] = []
        runtime.receive(pending["version"], parse_report(body), following)
    assert runtime.request(following) is None
    assert runtime.histories == {}
    assert runtime.forecast is None
    assert len(list(documents.iter_prefix("history-source-binding-"))) == 1
