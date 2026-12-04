"""Typed appliance removal and component-forecast membership commit or roll back together."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select

from open_energy_planner.appliances.ev.service import EVService
from open_energy_planner.appliances.forecasting import (
    ConsumerForecasts,
    ForecastIssue,
    build_components,
    parse_selection,
)
from open_energy_planner.appliances.thermal.service import ThermalService
from open_energy_planner.demand.calculation.model import DemandConfiguration, EnergyTerm
from open_energy_planner.history.importer import CumulativeHistory, EnergyEndpoint, parse_report
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, SCHEMA
from tests.app.demand.history_support import history_report
from tests.app.ev.support.devices import CAR, NOW, planned_requests
from tests.app.ev.support.devices import catalogue as ev_catalogue
from tests.app.ev.support.devices import settings as ev_settings
from tests.database.support.backends import BACKENDS
from tests.database.support.thermal import catalogue as thermal_catalogue
from tests.database.support.thermal import settings as thermal_settings


@pytest.fixture(params=BACKENDS, ids=[name for name, _url in BACKENDS])
def source_settings(request):
    """Use three independently assigned sources and both typed stores on the real four-backend matrix."""
    backend, url = request.param
    engine = create_engine("sqlite://" if backend == "sqlite" else url)
    SCHEMA.drop_all(engine)
    SCHEMA.create_all(engine)
    catalogue = ev_catalogue()
    thermal_metadata = thermal_catalogue()
    catalogue["entities"].extend(thermal_metadata["entities"])
    catalogue["suggestions"]["consumers"].extend(thermal_metadata["suggestions"]["consumers"])
    catalogue["entities"].append(
        {"entity_id": "sensor.ordinary", "unit": "kWh", "device_class": "energy"}
    )
    catalogue["suggestions"]["consumers"].append({"entity_id": "sensor.ordinary", "upstream": None})
    consumers = ConsumerForecasts(SqlDocuments(engine, "demand"))
    consumers.sync(catalogue)
    consumers.save(
        parse_selection([{"entity_id": "sensor.ordinary", "weather_sensitive": True}]),
        consumers.version,
    )
    appliances = SimpleNamespace(state={"devices": {}})
    ev = EVService(SqlDocuments(engine, "planning"), consumers, appliances)
    ev.configure(ev_settings(), catalogue)
    thermal = ThermalService(SqlDocuments(engine, "planning"), consumers, appliances, ev)
    thermal.configure(thermal_settings(), catalogue)
    try:
        yield engine, catalogue, consumers, ev, thermal
    finally:
        SCHEMA.drop_all(engine)
        engine.dispose()


def document_rows(engine):
    """Compare every immutable document and active pointer, rather than just public summaries."""
    with engine.connect() as connection:
        return connection.execute(
            select(DOCUMENTS).order_by(DOCUMENTS.c.namespace, DOCUMENTS.c.name)
        ).all()


def _appliance_settings(category, ev, thermal):
    """Match the typed service, writable settings and admitted source list."""
    if category == "ev":
        return ev, ev_settings(), "points"
    return thermal, thermal_settings(), "stores"


def _restored_service(category, source_settings):
    """Restore both shared consumer ownership and the requested typed configuration."""
    _engine, catalogue, consumers, ev, thermal = source_settings
    restored_consumers = ConsumerForecasts(consumers.documents)
    restored_consumers.sync(catalogue)
    restored_ev = EVService(ev.documents, restored_consumers, ev.appliances)
    if category == "ev":
        return restored_consumers, restored_ev
    return restored_consumers, ThermalService(
        thermal.documents, restored_consumers, thermal.appliances, restored_ev
    )


def _assert_original_forecasts_preserved(engine, before, category):
    """Compare every retained document after releasing an actively configured source."""
    after = {(row.namespace, row.name): row.payload for row in document_rows(engine)}
    for row in before:
        if row.name not in {
            "consumer-settings.json",
            "ev-state.json" if category == "ev" else "thermal-state.json",
        }:
            assert after[(row.namespace, row.name)] == row.payload


@pytest.mark.parametrize("category", ["ev", "thermal"])
def test_removal_persists_release_and_readdition_without_deleting_history(
    source_settings, category
):
    """A successful removal releases only its own source across reconstruction and preserves both original archives."""
    engine, catalogue, consumers, ev, thermal = source_settings
    service, settings, field = _appliance_settings(category, ev, thermal)
    source = settings[field][0]["energy_entity"]
    before = document_rows(engine)
    selected = consumers.selected
    settings[field] = []
    service.configure(settings, catalogue)
    assert service.state[field] == []
    assert consumers.selected == tuple(row for row in selected if row["entity_id"] != source)
    restored_consumers, restored = _restored_service(category, source_settings)
    assert restored_consumers.selected == consumers.selected
    assert restored.state[field] == []
    _assert_original_forecasts_preserved(engine, before, category)
    service.configure(ev_settings() if category == "ev" else thermal_settings(), catalogue)
    assert len(service.state[field]) == 1
    assert sum(row["entity_id"] == source for row in consumers.selected) == 1
    assert (
        next(row for row in consumers.selected if row["entity_id"] == "sensor.ordinary")[
            "weather_sensitive"
        ]
        is True
    )


def _assert_failed_source_removal(source_settings, settings, category, failure_at):
    """Reject the selected write or commit after the transaction acquires its participants."""
    engine, catalogue, consumers, ev, thermal = source_settings
    service = ev if category == "ev" else thermal
    target = consumers.documents if failure_at == "consumer-pointer" else service.documents
    pointer = (
        "consumer-settings.json"
        if failure_at == "consumer-pointer"
        else "ev-state.json"
        if category == "ev"
        else "thermal-state.json"
    )
    original_write = target.write

    def interrupted_write(name, value):
        """Fail only after the real pointer write so rollback must cover both already-written records."""
        original_write(name, value)
        if name == pointer:
            raise OSError("Synthetic appliance archive write failure")

    def interrupted_commit(_connection):
        """Reject the real shared database commit before it can become durable."""
        raise OSError("Synthetic appliance commit failure")

    with pytest.MonkeyPatch.context() as during_write:
        if failure_at == "commit":
            event.listen(engine, "commit", interrupted_commit)
        else:
            during_write.setattr(target, "write", interrupted_write)
        try:
            with pytest.raises(OSError):
                service.configure(settings, catalogue)
        finally:
            if failure_at == "commit":
                event.remove(engine, "commit", interrupted_commit)


@pytest.mark.parametrize("category", ["ev", "thermal"])
@pytest.mark.parametrize("failure_at", ["consumer-pointer", "typed-pointer", "commit"])
def test_failed_removal_rolls_back_both_configuration_namespaces(
    source_settings, category, failure_at
):
    """Faults after either archive write or at commit leave all pointers, archives and live settings exactly unchanged."""
    engine, catalogue, consumers, ev, thermal = source_settings
    service, settings, field = _appliance_settings(category, ev, thermal)
    settings[field] = []
    before_rows = document_rows(engine)
    before_state = deepcopy(service.state)
    before_selection = consumers.selected
    before_version = consumers.version
    before_typed_version = service.configuration_version
    _assert_failed_source_removal(source_settings, settings, category, failure_at)
    assert document_rows(engine) == before_rows
    assert service.state == before_state
    assert service.configuration_version == before_typed_version
    assert consumers.selected == before_selection
    assert consumers.version == before_version
    restored_consumers, restored = _restored_service(category, source_settings)
    assert restored_consumers.selected == before_selection
    assert restored.state == before_state
    service.configure(settings, catalogue)
    assert service.state[field] == []
    removed_source = before_state[field][0]["energy_entity"]
    assert removed_source not in {row["entity_id"] for row in consumers.selected}


def test_related_document_transactions_reject_late_join_and_foreign_engines(source_settings):
    """Enrollment cannot borrow an unrelated transaction or silently span independent databases."""
    engine, _catalogue, consumers, ev, _thermal = source_settings
    before = document_rows(engine)
    with (
        ev.documents.transaction(),
        pytest.raises(ValueError, match="outer transaction boundary"),
        ev.documents.transaction(consumers.documents),
    ):
        pytest.fail("Late enrollment must not execute")
    other_engine = create_engine("sqlite://")
    try:
        with (
            pytest.raises(ValueError, match="share one database engine"),
            ev.documents.transaction(SqlDocuments(other_engine, "demand")),
        ):
            pytest.fail("Foreign-engine enrollment must not execute")
    finally:
        other_engine.dispose()
    assert document_rows(engine) == before


@pytest.mark.parametrize("category", ["ev", "thermal"])
@pytest.mark.parametrize("remove", [False, True], ids=["unchanged-selection", "removed-selection"])
def test_related_settings_cannot_install_memory_before_an_external_commit(
    source_settings, category, remove
):
    """Typed settings reject an already-enrolled caller transaction before writing or installing either configuration."""
    engine, catalogue, consumers, ev, thermal = source_settings
    service = ev if category == "ev" else thermal
    settings = ev_settings() if category == "ev" else thermal_settings()
    if remove:
        settings["points" if category == "ev" else "stores"] = []
    else:
        settings["points" if category == "ev" else "stores"][0][
            "maximum_w" if category == "ev" else "heater_w"
        ] = 21000 if category == "ev" else 2200
    before_rows = document_rows(engine)
    before_state = deepcopy(service.state)
    before_selection = consumers.selected
    with (
        consumers.documents.transaction(service.documents),
        pytest.raises(ValueError, match="must own their commit boundary"),
    ):
        service.configure(settings, catalogue)
    assert document_rows(engine) == before_rows
    assert service.state == before_state
    assert consumers.selected == before_selection


def cache_consumer_history(consumers):
    """Import actual archived chunks and produce a real composition result before observing cache reuse."""
    anchor = (NOW - timedelta(days=1)).replace(hour=18)
    for selected in consumers.selected:
        history = CumulativeHistory(
            selected["entity_id"],
            tuple(
                EnergyEndpoint(anchor + timedelta(hours=index), 100 + index * 0.2)
                for index in range(5)
            ),
        )
        pending = consumers.history_import.request(history.entity_id, consumers.version, NOW)
        while pending is not None:
            consumers.receive(pending, parse_report(history_report(pending, history)), now=NOW)
            pending = consumers.history_import.request(history.entity_id, consumers.version, NOW)
    assert len(consumers.histories) == 3 and consumers.history_import._chunks
    household = CumulativeHistory(
        "sensor.house",
        tuple(
            EnergyEndpoint(anchor + timedelta(hours=index), 200 + index * 1.1) for index in range(5)
        ),
    )
    configuration = DemandConfiguration("Europe/Amsterdam", 3650, (EnergyTerm("sensor.house", 1),))
    _, consumers.result = build_components(
        configuration, (household,), ForecastIssue((), NOW), consumers.inputs()
    )
    assert consumers.result is not None
    return consumers.histories, consumers.history_import._chunks, consumers.result


def _write_with_existing_meter(source_settings, category, operation):
    """Exercise one typed write and verify its requested field without changing consumer ownership."""
    _engine, catalogue, _consumers, ev, thermal = source_settings
    if category == "ev" and operation == "intent":
        ev.intent(CAR, "target_soc", 81, NOW, "Europe/Amsterdam")
        assert ev.state["requests"][ev.state["active_requests"][CAR]]["target_soc"] == 81
        return

    service, settings, field = _appliance_settings(category, ev, thermal)
    if operation == "changed-settings":
        setting, value = ("maximum_w", 21000) if category == "ev" else ("heater_w", 2200)
        settings[field][0][setting] = value
        service.configure(settings, catalogue)
        assert service.state[field][0][setting] == value
    elif operation == "intent":
        settings["stores"][0]["enabled"] = False
        service.configure(settings, catalogue)
        assert service.state["stores"][0]["enabled"] is False
    else:
        service.configure(settings, catalogue)


@pytest.mark.parametrize("category", ["ev", "thermal"])
@pytest.mark.parametrize("operation", ["same-settings", "changed-settings", "intent"])
def test_unchanged_membership_keeps_real_history_and_forecast_caches(
    source_settings, monkeypatch, category, operation
):
    """Saving settings or intent with the same source choices performs no history reads and retains real cached evidence."""
    _engine, _catalogue, consumers, ev, _thermal = source_settings
    if category == "ev" and operation == "intent":
        planned_requests(ev, NOW)
    histories, chunks, result = cache_consumer_history(consumers)
    consumers.failures = {"sensor.ordinary": "temporary_history_error"}
    consumers.retry_after = {"sensor.ordinary": NOW + timedelta(minutes=5)}
    failures, retry_after = consumers.failures, consumers.retry_after
    reads = []
    original_read = consumers.documents.read

    def observe_read(name):
        """Count real demand-document reads without replacing their returned evidence."""
        reads.append(name)
        return original_read(name)

    monkeypatch.setattr(consumers.documents, "read", observe_read)
    selected = consumers.selected
    version = consumers.version
    _write_with_existing_meter(source_settings, category, operation)
    assert reads == []
    assert consumers.selected == selected and consumers.version == version
    assert consumers.histories is histories
    assert consumers.history_import._chunks is chunks
    assert consumers.result is result
    assert consumers.failures is failures and consumers.retry_after is retry_after


def test_equivalent_selection_order_keeps_history_caches(source_settings):
    """A different sequence of the same canonical source choices does not reimport history or invalidate the result."""
    _engine, _catalogue, consumers, _ev, _thermal = source_settings
    histories, chunks, result = cache_consumer_history(consumers)
    selected = consumers.selected
    consumers.save(tuple(reversed(selected)), consumers.version)
    assert consumers.selected == selected
    assert consumers.histories is histories
    assert consumers.history_import._chunks is chunks
    assert consumers.result is result


def test_changed_weather_choice_reloads_history_and_invalidates_result(source_settings):
    """Changing a weather flag is a genuine configuration change even when all meter identities are retained."""
    _engine, _catalogue, consumers, _ev, _thermal = source_settings
    histories, chunks, _result = cache_consumer_history(consumers)
    selected = [dict(row) for row in consumers.selected]
    next(row for row in selected if row["entity_id"] == "sensor.ordinary")["weather_sensitive"] = (
        False
    )
    consumers.save(parse_selection(selected), consumers.version)
    assert consumers.histories is not histories
    assert consumers.history_import._chunks is not chunks
    assert consumers.result is None
    assert set(consumers.histories) == {row["entity_id"] for row in selected}


def _write_vehicle_settings(engine, ev, requested, catalogue, fail_commit):
    """Execute the same vehicle transaction with an optional real commit failure."""
    if not fail_commit:
        ev.configure(requested, catalogue)
        return

    def interrupted_commit(_connection):
        """Reject the independent EV commit before it can become durable."""
        raise OSError("Synthetic vehicle-only commit failure")

    event.listen(engine, "commit", interrupted_commit)
    try:
        with pytest.raises(OSError, match="vehicle-only"):
            ev.configure(requested, catalogue)
    finally:
        event.remove(engine, "commit", interrupted_commit)


def _vehicle_only_request(operation):
    """Change vehicles independently of the already empty typed source membership."""
    requested = ev_settings()
    requested["points"] = []
    if operation == "edit":
        requested["vehicles"][0]["capacity_kwh"] = 61
    elif operation == "remove":
        requested["vehicles"] = []

    return requested


def _assert_persisted_vehicle_update(state, before_state, requested, operation):
    """Check changed vehicle evidence independently of the unchanged source ownership."""
    assert state != before_state
    assert not state["points"]
    assert [row["id"] for row in state["vehicles"]] == [row["id"] for row in requested["vehicles"]]
    if operation == "edit":
        assert state["vehicles"][0]["capacity_kwh"] == 61


@pytest.mark.parametrize("operation", ["add", "edit", "remove"])
@pytest.mark.parametrize("fail_commit", [False, True], ids=["persist", "rollback"])
def test_vehicle_only_changes_preserve_unreadable_consumer_ownership(
    source_settings, operation, fail_commit
):
    """Independent vehicle settings persist or roll back without touching corrupt source ownership."""
    engine, catalogue, consumers, ev, _thermal = source_settings
    previous = ev_settings()
    previous["points"] = []
    if operation == "add":
        previous["vehicles"] = []
    ev.configure(previous, catalogue)
    consumers.documents.write("consumer-settings.json", ["invalid"])
    consumers = ConsumerForecasts(consumers.documents)
    consumers.sync(catalogue)
    ev = EVService(ev.documents, consumers, ev.appliances)
    before_rows = document_rows(engine)
    before_state = deepcopy(ev.state)
    before_consumer = consumers.document()
    before_version = consumers.version
    requested = _vehicle_only_request(operation)
    _write_vehicle_settings(engine, ev, requested, catalogue, fail_commit)
    assert consumers.document() == before_consumer
    assert consumers.version == before_version
    assert consumers.issue == "consumer_configuration_unreadable"
    assert consumers.documents.read("consumer-settings.json") == ["invalid"]
    after_rows = document_rows(engine)
    assert [row for row in after_rows if row.namespace == "demand"] == [
        row for row in before_rows if row.namespace == "demand"
    ]
    restored = EVService(ev.documents, consumers, ev.appliances)
    assert restored.state == ev.state
    if fail_commit:
        assert after_rows == before_rows and ev.state == before_state
    else:
        _assert_persisted_vehicle_update(ev.state, before_state, requested, operation)


@pytest.mark.parametrize("category", ["ev", "thermal"])
@pytest.mark.parametrize("operation", ["edit", "replace", "remove"])
def test_unreadable_ownership_still_blocks_involved_typed_sources(
    source_settings, category, operation
):
    """Unknown source ownership cannot be bypassed by keeping, replacing or removing a typed source."""
    engine, catalogue, consumers, ev, thermal = source_settings
    consumers.documents.write("consumer-settings.json", ["invalid"])
    consumers = ConsumerForecasts(consumers.documents)
    consumers.sync(catalogue)
    service = ev if category == "ev" else thermal
    service.consumers = consumers
    requested = ev_settings() if category == "ev" else thermal_settings()
    field = "points" if category == "ev" else "stores"
    if operation == "remove":
        requested[field] = []
    elif operation == "replace":
        requested[field][0]["id"] = "00000000-0000-4000-8000-000000000099"
    else:
        requested[field][0]["maximum_w" if category == "ev" else "heater_w"] = (
            21000 if category == "ev" else 2200
        )
    before_rows = document_rows(engine)
    before_state = deepcopy(service.state)
    before_consumer = consumers.document()
    with pytest.raises(ValueError, match="Restore the saved database"):
        service.configure(requested, catalogue)
    assert document_rows(engine) == before_rows
    assert service.state == before_state
    assert consumers.document() == before_consumer
    with pytest.raises(ValueError, match="Restore the saved database"):
        consumers.save(consumers.selected, consumers.version)
    assert document_rows(engine) == before_rows
