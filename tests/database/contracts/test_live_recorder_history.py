"""Exercise multi-year live Recorder history and compact source continuity."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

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
FIRST = datetime(2025, 5, 17, tzinfo=UTC)


def _history(first_total):
    """Provide accepted endpoints and two much older readings outside the learning window."""
    return CumulativeHistory(
        ENTITY,
        (
            EnergyEndpoint(datetime(2015, 1, 1, tzinfo=UTC), 1.0),
            EnergyEndpoint(datetime(2024, 3, 1, tzinfo=UTC), 30.0),
            EnergyEndpoint(FIRST, first_total),
            EnergyEndpoint(FIRST + timedelta(hours=1), 41.0),
            EnergyEndpoint(datetime(2026, 5, 1, tzinfo=UTC), 130.0),
        ),
    )


def _transfer(runtime, history, now):
    """Follow the production request/receipt path using independent Recorder evidence."""
    years = []
    for _ in range(20):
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


def test_live_history_refetches_needed_years_and_uses_corrected_recorder_values(archive):
    """A later Recorder cycle corrects an old year and restart has no permanent raw cache."""
    runtime, documents = _live_runtime(archive)
    assert _transfer(runtime, _history(40.0), NOW) == list(range(2015, 2027))
    assert runtime.histories[ENTITY].hours[2].total_kwh == 40.0
    before = runtime._recorder_model_version()
    assert _transfer(runtime, _history(40.5), NOW) == []
    following = NOW + timedelta(days=1)
    assert _transfer(runtime, _history(40.5), following) == list(range(2015, 2027))
    assert runtime.histories[ENTITY].hours[2].total_kwh == 40.5
    assert runtime._recorder_model_version() != before
    for prefix in ("history-import-", "household-history-cohort-"):
        assert not list(documents.iter_prefix(prefix))
    assert len(list(documents.iter_prefix("history-source-binding-"))) == 1

    restarted = DemandRuntime(DemandStore(documents), live_history=True)
    assert restarted.histories == {}
    assert restarted.request(following)["basis"] == "energy_history_range"
    assert _transfer(restarted, _history(40.5), following) == list(range(2015, 2027))
    assert restarted.histories[ENTITY].hours[2].total_kwh == 40.5
    assert len(list(documents.iter_prefix("history-source-binding-"))) == 1


def test_sliding_household_window_releases_obsolete_chunks_and_unselected_meters(archive):
    """Old endpoints leave the accepted source and memory once the current range has moved."""
    runtime, documents = _live_runtime(archive)
    history = _history(40.0)
    _transfer(runtime, history, NOW)
    before = runtime._recorder_model_version()
    assert [row.start.year for row in runtime.histories[ENTITY].hours] == [
        2015,
        2024,
        2025,
        2025,
        2026,
    ]
    runtime._release_fitted_history(NOW, {"household"})
    assert [row.start.year for row in runtime.histories[ENTITY].hours] == [2025, 2025, 2026]
    assert (ENTITY, 2015) not in runtime.history_import._chunks
    assert runtime.request(NOW) is None
    assert runtime._recorder_model_version() == before
    assert runtime.request(NOW + timedelta(days=1))["basis"] == "energy_history_range"

    runtime.configure(
        DemandConfiguration("Europe/Amsterdam", 4000, (EnergyTerm("sensor.replacement", 1),))
    )
    assert runtime.history_import.store.documents.values == {}
    assert len(list(documents.iter_prefix("history-source-binding-"))) == 1


def test_live_refresh_drops_obsolete_year_but_keeps_predecessor(archive):
    """The refreshed year supplies the cumulative edge without retaining the entire prior year."""
    runtime, _documents = _live_runtime(archive)
    now = datetime(2025, 1, 4, tzinfo=UTC)
    first = datetime(2025, 1, 1, tzinfo=UTC)
    predecessor = EnergyEndpoint(first - timedelta(hours=1), 50)
    current = EnergyEndpoint(first, 52)
    history = CumulativeHistory(
        ENTITY, (EnergyEndpoint(datetime(2024, 1, 1, tzinfo=UTC), 1), predecessor, current)
    )
    assert _transfer(runtime, history, now) == [2024, 2025]
    next_day = now + timedelta(days=1)
    pending = runtime.request(next_day)
    response = history_report(pending, history)
    response["available_start"] = first.isoformat()
    runtime.receive(pending["version"], parse_report(response), next_day)
    pending = runtime.request(next_day)
    assert pending["import_year"] == 2025
    response = history_report(pending, history)
    runtime.receive(pending["version"], parse_report(response), next_day)
    assert runtime.histories[ENTITY].hours == (predecessor, current)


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
    """The live Solar runtime waits for the bounded cohort and publishes without copying meter rows."""
    from open_energy_planner.solar.runtime import SolarRuntime
    from open_energy_planner.solar.storage import SolarStore
    from tests.app.solar.history_support import chunk_report, discover, finish
    from tests.app.solar.support import SITE, plant, weather

    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    store = SolarStore(documents)
    store.save(plant())
    runtime = SolarRuntime(store, live_history=True)
    now = datetime(2026, 2, 15, tzinfo=UTC)
    discover(runtime, now)
    pending = runtime.request(now)
    assert pending["import_year"] == 2025
    window_start = datetime.fromisoformat(pending["start"])
    assert timedelta(days=63) < now - window_start < timedelta(days=64)
    report = chunk_report(pending)
    runtime.receive(pending["version"], report.history, now, report=report)
    assert runtime.histories == {}
    assert [request["import_year"] for request in finish(runtime, now)] == [2026]
    assert len(runtime.histories["sensor.pv0"].hours) == 63 * 24
    runtime.set_weather(SITE, weather(now))
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert documents.exists(f"forecast-{runtime.forecast.version}.json")
    assert list(documents.iter_prefix("history-")) == list(
        documents.iter_prefix("history-source-binding-")
    )
    restarted = SolarRuntime(SolarStore(documents), live_history=True)
    assert restarted.histories == {}
    assert restarted.request(NOW)["basis"] == "solar_history_range"


def test_solar_live_releases_all_available_weather_matched_history_after_fit(archive):
    """Use all weather-matched years, then release the older hours after fitting."""
    from open_energy_planner.solar.boosting import TrainingResult, TrainingStatus, TrainingSummary
    from open_energy_planner.solar.runtime import SolarRuntime
    from open_energy_planner.solar.storage import SolarStore
    from tests.app.solar.history_support import discover, finish
    from tests.app.solar.support import plant

    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    store = SolarStore(documents)
    config = plant()
    store.save(config)
    runtime = SolarRuntime(store, live_history=True)
    discover(runtime, NOW, first="2015-01-01T00:00:00+00:00")
    finish(runtime, NOW)
    entity = config.sources[0].entity_id
    routine_hours = len(runtime.histories[entity].hours)
    assert routine_hours == 63 * 24
    assert runtime.weather_history_start() == datetime(2015, 1, 1, tzinfo=UTC)
    first_weather = datetime(2022, 1, 10, tzinfo=UTC)
    runtime.location, runtime.weather = True, (True,)
    runtime.forecast_runs = (SimpleNamespace(initialized_at=first_weather),)
    assert runtime._awaiting_fitting_history(NOW) == {entity}
    requests = finish(runtime, NOW)
    assert 4 <= len(requests) <= 5
    assert datetime.fromisoformat(requests[0]["start"]) == first_weather - timedelta(hours=1)
    assert not runtime._awaiting_fitting_history(NOW)
    assert len(runtime.histories[entity].hours) > timedelta(days=365 * 4).days * 24
    runtime.location = None

    def install(status):
        summary = TrainingSummary(status, 1, 0, 0, {}, ())
        learning = {config.sources[0].source_id: TrainingResult(None, summary)}
        return runtime.install((runtime.key(NOW), None, (), None, None, {}, {}, learning), NOW)

    for status in (TrainingStatus.FAILED, TrainingStatus.INSUFFICIENT_HISTORY):
        assert install(status)
        assert len(runtime.histories[entity].hours) > timedelta(days=365 * 4).days * 24
    assert not runtime._awaiting_fitting_history(NOW)
    assert install(TrainingStatus.BASELINE_PREFERRED)
    assert len(runtime.histories[entity].hours) == routine_hours
    assert not runtime.history_import.store.documents.values
    assert runtime.request(NOW) is None
    assert runtime._awaiting_fitting_history(NOW) == {entity}
    assert runtime.request(NOW + timedelta(days=1))["basis"] == "solar_history_range"


def test_individual_consumer_live_history_is_not_persisted(archive):
    """An individual HA consumer follows the same transient multi-year source policy."""
    from open_energy_planner.appliances.forecasting import ConsumerForecasts

    runtime, documents = _live_runtime(archive)
    selected = ({"entity_id": ENTITY, "weather_sensitive": False},)
    catalogue = {"entities": [], "suggestions": {"consumers": list(selected)}}
    consumers = runtime.consumers
    consumers.sync(catalogue)
    consumers.save(selected, consumers.version)
    for _ in range(20):
        pending = consumers.request(runtime.configuration, NOW)
        if pending is None:
            break
        consumers.receive(pending, parse_report(history_report(pending, _history(40.0))), now=NOW)
    assert consumers.histories[ENTITY].hours[2].total_kwh == 40.0
    assert consumers.recorder_version()
    assert not list(documents.iter_prefix("consumer-history-cohort-"))
    assert not list(documents.iter_prefix("history-import-"))

    restarted = ConsumerForecasts(documents, live_history=True)
    restarted.sync(catalogue)
    assert restarted.histories == {}
    assert restarted.request(runtime.configuration, NOW)["basis"] == "energy_history_range"


def test_live_release_waits_for_residual_fit_when_both_meters_are_ready(archive):
    """Keep both full meter inputs available for a same-day residual fit retry."""
    runtime, _documents = _live_runtime(archive)
    household = _history(40.0)
    _transfer(runtime, household, NOW)
    device = "sensor.pump"
    device_history = replace(_history(40.0), entity_id=device)
    selected = {"entity_id": device, "weather_sensitive": False}
    consumers = runtime.consumers
    consumers.sync({"entities": [], "suggestions": {"consumers": [selected]}})
    consumers.save((selected,), consumers.version)
    while pending := consumers.request(runtime.configuration, NOW):
        consumers.receive(pending, parse_report(history_report(pending, device_history)), now=NOW)
    accepted_household = runtime.histories[ENTITY]
    accepted_device = consumers.histories[device]

    runtime._release_fitted_history(NOW, {"household", device})
    assert runtime.released_history_day is None
    assert not consumers.released_history
    assert runtime.histories[ENTITY] == accepted_household
    assert consumers.histories[device] == accepted_device

    runtime._release_fitted_history(NOW, {"household", device, "residual"})
    assert runtime.released_history_day == NOW.date()
    assert device in consumers.released_history
    assert len(runtime.histories[ENTITY].hours) == 3
    assert len(consumers.histories[device].hours) == 3


def _hourly_history(entity, hourly_kwh):
    """Provide constant independent Recorder readings across fourteen days."""
    first = NOW - timedelta(days=14)
    return CumulativeHistory(
        entity,
        tuple(
            EnergyEndpoint(first + timedelta(hours=index), index * hourly_kwh)
            for index in range(14 * 24)
        ),
    )


def _transfer_consumer(runtime, device_history, now):
    """Import the selected device through its normal Recorder request and report."""
    while request := runtime.consumers.request(runtime.configuration, now):
        report = parse_report(history_report(request, device_history))
        runtime.consumers.receive(request, report, now=now)


def test_restart_projects_standalone_household_before_recorder_history_returns(archive):
    """Keep the measured household forecast usable without any selected appliance."""
    runtime, documents = _live_runtime(archive)
    _transfer(runtime, _hourly_history(ENTITY, 3), NOW)
    assert runtime.install(runtime.build(runtime.job(NOW)), NOW)
    following = NOW + timedelta(hours=5, minutes=15)
    restarted = DemandRuntime(DemandStore(documents), live_history=True)
    assert not restarted.histories and restarted.request(following)
    assert restarted.install(restarted.build(restarted.job(following)), following)
    assert restarted.forecast.issued_at == following
    assert restarted.forecast.model == "weekday-hour-v2"
    assert restarted.forecast.steps[0].kwh == pytest.approx(0.75)


def _startup_ev_service(engine, runtime):
    """Build the normal planning owners for a persistent EV installation."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.appliances.ev.service import EVService

    consumers = runtime.consumers
    appliances = ApplianceService(SqlDocuments(engine, "planning"), consumers)
    return EVService(SqlDocuments(engine, "planning"), consumers, appliances)


def _assert_connected_ev_plan(runtime, ev, now):
    """Solve and validate a connected EV request using the newly issued forecast."""
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.installation.validation import validate
    from open_energy_planner.optimization.adapters.highs import HighsSolver
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot
    from tests.app.ev.support.devices import CAR, POINT, SESSION, observations

    ev.receive(observations(ev, now, soc=78), now, "Europe/Amsterdam")
    ev.assign(POINT, CAR, SESSION, now)
    ev.save_request(
        {
            "request_id": "00000000-0000-4000-8000-000000000006",
            "vehicle_id": CAR,
            "target_soc": 80,
            "departure": (now + timedelta(hours=2)).isoformat(),
        },
        now,
        "Europe/Amsterdam",
    )
    intervals = tuple(
        Interval(step.start, step.duration_h, 0.2, 0, step.kwh)
        for step in runtime.forecast.steps[:8]
    )
    original = InstallationProblem(intervals, (), (), (), 11000, 11000)
    snapshot = InputSnapshot(
        "boundary", "installation", now, "measurements", "demand", "prices", original
    )
    prepared = ev.prepare(snapshot, runtime, now, "Europe/Amsterdam")
    assert ev.issue is None
    assert prepared.ev_connections == ({"point_id": POINT, "vehicle_id": CAR, "soc": 78},)
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(4)
    solved = HighsSolver().solve(prepared.problem)
    validate(prepared.problem, solved.plan)
    assert sum(flow.ev[0].stored_kwh for flow in solved.plan.flows) == pytest.approx(1.2)


def _reject_recorder_source(runtime, history, now, reason):
    """Deliver explicit negative Recorder evidence through the import owner."""
    request = runtime.consumers.request(runtime.configuration, now)
    if reason == "unsupported":
        runtime.consumers.receive(request, error="unsupported_statistics", now=now)
        return
    body = history_report(request, history)
    if reason == "empty":
        runtime.consumers.receive(request, parse_report({**body, "available_start": None}), now=now)
        assert runtime.consumers.request(runtime.configuration, now) is None
        return
    body["statistics_identity"]["metadata_id"] += 1
    with pytest.raises(HistoryContinuityError, match="identity changed"):
        runtime.consumers.receive(request, parse_report(body), now=now)


@pytest.mark.parametrize("rejection", ["empty", "replaced", "unsupported"])
def test_restart_projects_measured_components_before_recorder_history_returns(archive, rejection):
    """Project new inputs, solve an EV request, then admit the completed Recorder refresh."""
    from tests.app.ev.support.devices import catalogue, settings

    runtime, documents = _live_runtime(archive)
    engine, _ = archive
    charger = "sensor.charger_energy"
    runtime.consumers.sync(catalogue())
    _startup_ev_service(engine, runtime).configure(settings(), catalogue(), NOW)
    _transfer(runtime, _hourly_history(ENTITY, 3), NOW)
    device_history = _hourly_history(charger, 1)
    _transfer_consumer(runtime, device_history, NOW)
    assert runtime.install(runtime.build(runtime.job(NOW)), NOW)
    assert runtime.forecast.model == "consumer-composite-v1"
    assert not list(documents.iter_prefix("history-import-"))
    assert not list(documents.iter_prefix("consumer-history-cohort-"))

    following = NOW + timedelta(hours=5, minutes=15)
    restarted = DemandRuntime(DemandStore(documents), live_history=True)
    restarted.consumers.sync(catalogue())
    assert restarted.histories == restarted.consumers.histories == {}
    assert restarted.request(following)["basis"] == "energy_history_range"
    training = tuple(documents.iter_prefix("active-training-"))
    assert len(training) == 3

    assert restarted.install(restarted.build(restarted.job(following)), following)
    assert restarted.forecast.model == "consumer-composite-v1"
    assert restarted.forecast.issued_at == following
    result = restarted.consumers.result
    assert result["separated_entities"] == [charger]
    assert result["devices"][0]["forecast"]["issued_at"] == following.isoformat()
    assert result["devices"][0]["forecast"]["steps"][0]["kwh"] == pytest.approx(0.25)
    assert result["residual"]["steps"][0]["kwh"] == pytest.approx(0.50)
    assert restarted.forecast.steps[0].kwh == pytest.approx(0.75)
    assert restarted.request(following)["basis"] == "energy_history_range"
    assert tuple(documents.iter_prefix("active-training-")) == training
    _assert_connected_ev_plan(restarted, _startup_ev_service(engine, restarted), following)

    following += timedelta(minutes=5)
    _transfer(restarted, _hourly_history(ENTITY, 3.5), following)
    _transfer_consumer(restarted, _hourly_history(charger, 1.5), following)
    assert restarted.install(restarted.build(restarted.job(following)), following)
    assert restarted.forecast.steps[0].kwh == pytest.approx(0.875)

    missing = DemandRuntime(DemandStore(documents), live_history=True)
    missing.consumers.sync(catalogue())
    _reject_recorder_source(missing, device_history, following, rejection)
    following += timedelta(days=1, minutes=5)
    assert missing.consumers.request(missing.configuration, following)
    assert missing.install(missing.build(missing.job(following)), following)
    assert missing.forecast.model != "consumer-composite-v1"
    assert missing.consumers.result["devices"] == []

    restarted_again = DemandRuntime(DemandStore(documents), live_history=True)
    restarted_again.consumers.sync(catalogue())
    following += timedelta(minutes=5)
    assert restarted_again.install(restarted_again.build(restarted_again.job(following)), following)
    assert restarted_again.consumers.result["devices"] == []

    _transfer_consumer(restarted_again, device_history, following)
    following += timedelta(minutes=5)
    assert restarted_again.install(restarted_again.build(restarted_again.job(following)), following)
    assert restarted_again.forecast.model == "consumer-composite-v1"


def test_released_consumer_survives_selection_save(archive):
    """Keep retained raw tails and their fit generation when another device is selected."""
    runtime, _documents = _live_runtime(archive)
    selected = {"entity_id": ENTITY, "weather_sensitive": False}
    other = {"entity_id": "sensor.pump", "weather_sensitive": True}
    consumers = runtime.consumers
    consumers.sync({"entities": [], "suggestions": {"consumers": [selected, other]}})
    consumers.save((selected,), consumers.version)
    while pending := consumers.request(runtime.configuration, NOW):
        consumers.receive(pending, parse_report(history_report(pending, _history(40.0))), now=NOW)
    runtime.released_history_day = NOW.date()
    runtime._release_fitted_history(NOW, {ENTITY})
    assert ENTITY in consumers.released_history
    assert len(consumers.histories[ENTITY].hours) == 3
    consumers.save((selected, other), consumers.version)
    assert len(consumers.histories[ENTITY].hours) == 3
    assert consumers.request(runtime.configuration, NOW)["entity_id"] == other["entity_id"]
    consumers.save(({**selected, "weather_sensitive": True}, other), consumers.version)
    assert len(consumers.histories[ENTITY].hours) == 3
    assert consumers.request(runtime.configuration, NOW)["entity_id"] == ENTITY


def test_consumer_key_changes_when_identical_readings_are_readmitted(archive):
    """An older worker cannot install against a different checkpoint with identical rows."""
    runtime, _documents = _live_runtime(archive)
    selected = {"entity_id": ENTITY, "weather_sensitive": False}
    consumers = runtime.consumers
    consumers.sync({"entities": [], "suggestions": {"consumers": [selected]}})
    consumers.save((selected,), consumers.version)
    keys = []
    histories = []
    for now in (NOW, NOW + timedelta(days=1)):
        while pending := consumers.request(runtime.configuration, now):
            response = history_report(pending, _history(40.0))
            consumers.receive(pending, parse_report(response), now=now)
        keys.append(consumers.key())
        histories.append(consumers.histories[ENTITY])
    assert histories[0] == histories[1]
    assert keys[0] != keys[1]


def test_solar_signature_includes_only_contiguous_midnight_predecessor(archive):
    """A first-hour production correction is detected even if only its predecessor changes."""
    from open_energy_planner.solar.storage.history import (
        HourSignatureCapture,
        remember_hour_signatures,
    )

    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    first = datetime(2023, 5, 6, tzinfo=UTC)
    predecessor = first - timedelta(hours=1)
    day_before = first - timedelta(hours=2)
    end = first + timedelta(days=1)

    def store_signature(previous_kwh, earlier_kwh):
        history = CumulativeHistory(
            ENTITY,
            (
                EnergyEndpoint(day_before, earlier_kwh),
                EnergyEndpoint(predecessor, previous_kwh),
                EnergyEndpoint(first, 9.0),
                EnergyEndpoint(first + timedelta(hours=1), 12.0),
            ),
        )
        return remember_hour_signatures(
            HourSignatureCapture(documents, ENTITY, first.isoformat(), history, predecessor, end)
        )

    assert not store_signature(6.0, 3.0)
    assert not store_signature(6.0, 4.0)
    assert store_signature(7.0, 4.0)


def test_solar_signatures_detect_old_corrections_without_raw_archive(archive):
    """A later process verifies older measured days while ignoring appended recent days."""
    from open_energy_planner.solar.storage.history import (
        HourSignatureCapture,
        remember_hour_signatures,
    )

    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    first = datetime(2023, 5, 6, tzinfo=UTC)
    rows = (EnergyEndpoint(first, 9.0), EnergyEndpoint(first + timedelta(hours=1), 12.0))
    history = CumulativeHistory(ENTITY, rows)
    end = first + timedelta(days=2)
    assert not remember_hour_signatures(
        HourSignatureCapture(documents, ENTITY, None, history, first, end)
    )
    extended = CumulativeHistory(ENTITY, (*rows, EnergyEndpoint(end, 30.0)))
    reopened = SqlDocuments(engine, "solar")
    assert not remember_hour_signatures(
        HourSignatureCapture(reopened, ENTITY, None, extended, first, end + timedelta(days=1))
    )
    corrected = CumulativeHistory(
        ENTITY, (rows[0], EnergyEndpoint(rows[1].start, 11.0), extended.hours[-1])
    )
    assert remember_hour_signatures(
        HourSignatureCapture(reopened, ENTITY, None, corrected, first, end + timedelta(days=1))
    )
    assert not list(reopened.iter_prefix("history-"))


def test_complete_empty_recorder_refresh_withdraws_previous_history(archive):
    """Removing the source values in HA withdraws an earlier complete snapshot."""
    runtime, documents = _live_runtime(archive)
    history = _history(40.0)
    _transfer(runtime, history, NOW)
    following = NOW + timedelta(days=1)
    for _ in range(20):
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
