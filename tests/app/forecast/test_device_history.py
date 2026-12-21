"""Use only earlier training and original temperature forecasts in device replays."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from aiohttp import web

from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.demand.api import DemandApiRequest, register
from open_energy_planner.demand.build import DemandWork
from open_energy_planner.demand.calculation.forecasting import RidgeDemandModel
from open_energy_planner.demand.calculation.model import DemandConfiguration, DemandHour, EnergyTerm
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.demand.training import daily_models
from open_energy_planner.forecast_selection.device_history import (
    DeviceReplayInputs,
    replay_days,
    replay_family,
    replay_scores,
    replay_season,
    replay_weather_history_floor,
    spread_replays,
)
from open_energy_planner.weather.model import TemperatureHour, WeatherHour
from open_energy_planner.weather.run import ForecastWeatherRun
from tests.database.support.archive import make_store


def test_replay_spreads_24_days_and_replaces_missing_candidates():
    """Cover both day types and several weekdays across all meteorological seasons."""
    first = date(2026, 1, 1)
    candidates = [(first + timedelta(days=index), None, None) for index in range(365)]
    rejected = set()

    def score(candidate):
        """Skip the first candidate in each season/day-type without consulting an error score."""
        day = candidate[0]
        group = replay_season(day), day.weekday() >= 5
        if group not in rejected:
            rejected.add(group)
            return None
        return {"day": day}

    selected = spread_replays(candidates, "UTC", score)
    assert len(selected) == 24 and len(rejected) == 8
    for season in ("winter", "spring", "summer", "autumn"):
        weekdays = {row["day"].weekday() for row in selected if replay_season(row["day"]) == season}
        assert len(weekdays - {5, 6}) == 4
        assert {5, 6} <= weekdays
    rejected.clear()
    assert spread_replays(reversed(candidates), "UTC", score) == selected


def test_replay_spreads_cold_and_mild_original_forecasts():
    """Use forecast temperatures to cover both regimes for weekdays and weekends."""
    first = datetime(2026, 1, 1, tzinfo=UTC)
    candidates = []
    for index in range(365):
        start = first + timedelta(days=index)
        origin = start - timedelta(days=1)
        temperature = 2 if index // 7 % 2 == 0 else 14
        run = SimpleNamespace(
            hours=tuple(
                WeatherHour(start + timedelta(hours=hour), 0, 0, 0, temperature, 0, origin)
                for hour in range(24)
            )
        )
        candidates.append((start.date(), origin, run))

    def score(candidate):
        day, _, run = candidate
        return {"day": day, "temperature": run.hours[0].celsius}

    selected = spread_replays(candidates, "UTC", score)
    for season in ("winter", "spring", "summer", "autumn"):
        for weekend in (False, True):
            assert {
                row["temperature"]
                for row in selected
                if replay_season(row["day"]) == season and (row["day"].weekday() >= 5) == weekend
            } == {2, 14}


def replay_job(key, *, blocked_sources=None):
    """Use the production captured work shape with trailing retained-source metadata."""
    return DemandWork(
        key,
        SimpleNamespace(timezone="UTC"),
        (),
        (),
        datetime.now(UTC),
        False,
        (),
        "none",
        None,
        None,
        (),
        {},
        ("current",),
        blocked_retained_sources=blocked_sources,
    )


def test_slow_background_replay_does_not_hold_live_prediction():
    """Finish two live requests while one historical batch is blocked, then install evidence."""

    async def verify():
        """Exercise the actual app lifecycle queue and off-loop writers."""
        started = Event()
        release = Event()
        installed = asyncio.Event()

        def build(job, replay_jobs):
            """Produce immediate forecast results and hand off a historical batch."""
            replay_jobs.append("background")
            return job[0]

        def evaluate(binding, jobs, timezone, stop):
            """Hold background testing until both live results have been delivered."""
            assert jobs == ["background"] and timezone == "UTC" and not stop.is_set()
            started.set()
            assert release.wait(5)
            return binding, {"completed": True}

        def install(binding, evidence):
            """Confirm only the current result is published to the next live build."""
            assert binding == ("current",) and evidence == {"completed": True}
            installed.set()

        demand = SimpleNamespace(
            build=build,
            evaluate_replays=evaluate,
            install_replays=install,
            replay_binding=lambda: ("current",),
        )
        app = web.Application()
        build_live = register(
            DemandApiRequest(
                app,
                demand,
                live=None,
                setup_catalogue=None,
                lock=asyncio.Lock(),
                persist_then_install=None,
                snapshot=None,
            )
        )
        lifecycle = app.cleanup_ctx[-1](app)
        await anext(lifecycle)
        try:
            assert await asyncio.wait_for(build_live(replay_job(1)), 3) == 1
            assert await asyncio.to_thread(started.wait, 3)
            assert (
                await asyncio.wait_for(
                    build_live(replay_job(2, blocked_sources=frozenset({"sensor.blocked"}))), 3
                )
                == 2
            )
            assert not installed.is_set()
            release.set()
            await asyncio.wait_for(installed.wait(), 3)
        finally:
            release.set()
            await lifecycle.aclose()

    asyncio.run(verify())


def test_replay_weather_history_floor_changes_only_at_utc_midnight():
    """Keep intraday polls from resetting the scheduled weather refresh."""
    midnight = datetime(2026, 8, 24, tzinfo=UTC)
    assert replay_weather_history_floor(midnight) == replay_weather_history_floor(
        midnight + timedelta(hours=23, minutes=59)
    )
    assert replay_weather_history_floor(midnight + timedelta(days=1)) == (
        replay_weather_history_floor(midnight) + timedelta(days=1)
    )


def _weather_replay_inputs(now):
    """Provide an original cold forecast and distinct held-out observations."""
    initialized = now - timedelta(days=4)
    origin = initialized + timedelta(days=1)
    run = ForecastWeatherRun(
        initialized_at=initialized,
        received_at=now,
        location_version="a" * 64,
        hours=tuple(
            WeatherHour(initialized + timedelta(hours=index), 0, 0, 0, 6, 0, now)
            for index in range(95)
        ),
    )
    ((day, captured_origin, evidence),) = replay_days(now, "UTC", (run,))
    assert captured_origin == origin
    assert evidence.version == run.version
    target = datetime.combine(day, datetime.min.time(), UTC)
    samples, historical_weather = [], []
    for index in range(90 * 24):
        hour = now - timedelta(hours=90 * 24 - index)
        temperature = 6 + 12 * ((index // 24) % 4) / 3
        energy = 1.4 if temperature == 6 else 0.1
        if target <= hour < target + timedelta(days=1):
            # Realized weather in this synthetic test would lead to the wrong forecast.
            temperature, energy = 18, 1.4
        samples.append(DemandHour(hour, energy, energy))
        historical_weather.append(TemperatureHour(hour, temperature, now))
    configuration = DemandConfiguration("UTC", 0, (EnergyTerm("sensor.device", 1),))
    models = daily_models(
        None, configuration, samples, now, temperatures=historical_weather, weather_sensitive=True
    )
    return configuration, samples, historical_weather, (day, origin, run), models, target


def test_replay_preserves_original_weather_and_cannot_fit_held_out_energy(
    tmp_path, monkeypatch, caplog
):
    """Temperature models win independent replay. Corrected held-out energy changes scores only."""
    now = datetime(2026, 8, 24, 12, tzinfo=UTC)
    configuration, samples, historical_weather, replay, models, target = _weather_replay_inputs(now)
    day = replay[0]
    archive = make_store(tmp_path, DemandStore).documents

    def score(documents, measured, excluded_dates=()):
        """Score the same original weather and training against the supplied measurements."""
        return replay_scores(
            documents,
            DeviceReplayInputs(
                configuration,
                tuple(measured),
                historical_weather,
                (replay,),
                models,
                excluded_dates,
                now,
            ),
        )

    def temporarily_unavailable(*args, **kwargs):
        raise RuntimeError("Training engine temporarily unavailable")

    with monkeypatch.context() as transient:
        transient.setattr(RidgeDemandModel, "fit", temporarily_unavailable)
        for _ in range(2):
            assert not score(archive, samples)
    assert caplog.text.count("Device forecast history replay failed") == 1

    caplog.set_level("INFO", logger=replay_scores.__module__)
    (window,) = score(archive, samples)
    assert "Device forecast history replay recovered" in caplog.text
    assert window["source"] == "historical_replay"
    assert window["hours"] == 24
    assert set(window["mae_kwh"]) == {"baseline", "ridge", "weather"}
    assert window["mae_kwh"]["weather"] < window["mae_kwh"]["baseline"]
    corrected = tuple(
        DemandHour(sample.start, 2.8, 2.8)
        if target <= sample.start < target + timedelta(days=1)
        else sample
        for sample in samples
    )
    archive.engine.dispose()
    restarted_archive = make_store(tmp_path, DemandStore).documents
    with monkeypatch.context() as cached:
        cached.setattr(RidgeDemandModel, "fit", temporarily_unavailable)
        cached.setattr(f"{replay_scores.__module__}.mean_absolute_error", temporarily_unavailable)
        assert score(restarted_archive, samples) == (window,)
    with monkeypatch.context() as cached:
        cached.setattr(RidgeDemandModel, "fit", temporarily_unavailable)
        (updated,) = score(restarted_archive, corrected)
    assert updated["forecast_version"] == window["forecast_version"]
    assert updated["actual_version"] != window["actual_version"]
    assert not score(restarted_archive, corrected, (day.isoformat(),))


def test_replay_replaces_incomplete_measured_day_with_complete_weekend(tmp_path):
    """Use actual measured-hour admission when the newest Saturday has a gap."""
    now = datetime(2026, 8, 24, 12, tzinfo=UTC)
    complete = now.date() - timedelta(days=9)
    incomplete = complete + timedelta(days=7)
    configuration = DemandConfiguration("UTC", 0, (EnergyTerm("sensor.device", 1),))
    windows = tuple(
        (day, datetime.combine(day, datetime.min.time(), UTC) - timedelta(hours=12), None)
        for day in (complete, incomplete)
    )
    missing = datetime.combine(incomplete, datetime.min.time(), UTC) + timedelta(hours=12)
    samples = tuple(
        DemandHour(hour, 0.4, 0.4)
        for index in range(60 * 24)
        if (hour := now - timedelta(hours=60 * 24 - index)) != missing
    )
    models = daily_models(None, configuration, samples, now, weather_sensitive=False)
    archive = make_store(tmp_path, DemandStore).documents
    inputs = DeviceReplayInputs(configuration, samples, (), windows, models, (), now)
    (result,) = replay_scores(archive, inputs)
    assert result["day"] == complete.isoformat() and result["hours"] == 24


def test_replay_persists_completed_day_before_stopping_and_checks_archive_on_resume(tmp_path):
    """Keep a finished score across cancellation and reject corrupted retained predictions."""
    now = datetime(2026, 8, 24, 12, tzinfo=UTC)
    first = now.date() - timedelta(days=9)
    second = now.date() - timedelta(days=8)
    configuration = DemandConfiguration("UTC", 0, (EnergyTerm("sensor.device", 1),))
    windows = tuple(
        (day, datetime.combine(day, datetime.min.time(), UTC) - timedelta(hours=12), None)
        for day in (first, second)
    )
    samples = tuple(
        DemandHour(now - timedelta(hours=hour), 0.4, 0.4) for hour in range(60 * 24, 0, -1)
    )
    models = daily_models(None, configuration, samples, now, weather_sensitive=False)
    archive = make_store(tmp_path, DemandStore).documents
    path = f"device-replay-{replay_family(configuration, models)}.json"

    def after_first_commit():
        """Stop only after the archive stores the completed selection."""
        try:
            return len(archive.read(path)["replays"]) == 1
        except FileNotFoundError:
            return False

    inputs = DeviceReplayInputs(configuration, samples, (), windows, models, (), now)
    (completed,) = replay_scores(archive, inputs, stopping=after_first_commit)
    assert archive.read(path)["replays"][completed["day"]]["score"] == completed

    resumed = replay_scores(archive, inputs)
    assert [result["day"] for result in resumed] == [first.isoformat(), second.isoformat()]
    assert completed in resumed

    envelope = archive.read(path)
    envelope["replays"][completed["day"]]["origin"] = "changed without a new checksum"
    archive.write(path, envelope)
    with pytest.raises(ValueError, match="^Invalid archived device replay checksum or coverage$"):
        replay_scores(archive, inputs)


def test_replay_retains_unloaded_weather_days_and_admits_only_current_evidence(
    tmp_path, monkeypatch
):
    """Reopening a partial weather cohort must not discard or use unseen predictions."""
    from open_energy_planner.forecast_selection import device_history
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.series import SeriesArchive
    from open_energy_planner.weather.provider import forecast_weather_query
    from open_energy_planner.weather.run_cache import ForecastWeatherCache
    from tests.app.forecast.support.weather_learning import CONFIGURATION, START, history
    from tests.app.solar.support import SITE

    now = START + timedelta(days=90)
    samples, observations = history(90 * 24)
    models = daily_models(
        None, CONFIGURATION, samples, now, temperatures=observations, weather_sensitive=True
    )
    assert set(models) == {"baseline", "ridge", "weather"}

    def original(days_ago, *, delay=0, temperature=6):
        """Build a complete original forecast independent of held-out observations."""
        initial = now - timedelta(days=days_ago) + timedelta(hours=delay)
        return ForecastWeatherRun(
            initialized_at=initial,
            received_at=now,
            location_version=forecast_weather_query(SITE, initial)["location_version"],
            hours=tuple(
                WeatherHour(initial + timedelta(hours=hour), 0, 0, 0, temperature, 0, now)
                for hour in range(95)
            ),
        )

    older, newer = original(29), original(8)
    full = replay_days(now, CONFIGURATION.timezone, (older, newer))
    (older_day, older_origin, _), (newer_day, _, _) = full
    path = f"device-replay-{replay_family(CONFIGURATION, models)}.json"

    def score(documents, windows, captured_at=now):
        """Execute the regular historical learner against the admitted windows."""
        inputs = DeviceReplayInputs(
            CONFIGURATION, samples, observations, windows, models, (), captured_at
        )
        return replay_scores(documents, inputs)

    def frozen_cache(documents):
        """Use the same weather and demand archives on a single SQLite engine."""
        return ForecastWeatherCache(SeriesArchive(SqlDocuments(documents.engine, "weather")))

    def query(run):
        return forecast_weather_query(SITE, run.initialized_at)

    documents = make_store(tmp_path, DemandStore).documents
    cache = frozen_cache(documents)
    for run in (older, newer):
        cache.write(query(run), run)
    initial = score(documents, full)
    assert {row["day"] for row in initial} == {older_day.isoformat(), newer_day.isoformat()}
    saved = documents.read(path)
    documents.engine.dispose()

    native = device_history.daily_models
    fits = []

    def capture_fit(documents, configuration, rows, cutoff, **kwargs):
        """Count genuinely evaluated replay windows while running the same learner."""
        fits.append(cutoff)
        return native(documents, configuration, rows, cutoff, **kwargs)

    monkeypatch.setattr(device_history, "daily_models", capture_fit)

    reopened = make_store(tmp_path, DemandStore).documents
    cache = frozen_cache(reopened)
    restored_newer = cache.read(query(newer))
    assert restored_newer.version == newer.version
    partial = replay_days(now, CONFIGURATION.timezone, (restored_newer,))
    assert [row["day"] for row in score(reopened, partial)] == [newer_day.isoformat()]
    assert reopened.read(path) == saved
    restored_older = cache.read(query(older))
    assert restored_older.version == older.version
    restored_full = replay_days(now, CONFIGURATION.timezone, (restored_older, restored_newer))
    assert score(reopened, restored_full) == initial
    assert fits == []

    corrected = original(29, delay=6, temperature=9)
    updated = replay_days(now, CONFIGURATION.timezone, (older, newer, corrected))
    assert updated[0][0] == older_day and updated[0][2] is corrected
    assert score(reopened, updated) != initial
    assert fits == [older_origin + timedelta(hours=6)]
    refreshed = reopened.read(path)
    assert refreshed["replays"][older_day.isoformat()]["weather_run"] == corrected.version
    assert refreshed["replays"][newer_day.isoformat()] == saved["replays"][newer_day.isoformat()]

    last_retained = datetime.combine(older_day + timedelta(days=364), datetime.min.time(), UTC)
    assert [row["day"] for row in score(reopened, partial, last_retained)] == [
        newer_day.isoformat()
    ]
    assert reopened.read(path) == refreshed
    expired = last_retained + timedelta(days=1)
    assert [row["day"] for row in score(reopened, updated, expired)] == [newer_day.isoformat()]
    assert set(reopened.read(path)["replays"]) == {newer_day.isoformat()}
    assert fits == [older_origin + timedelta(hours=6)]


def _seed_consumer_replay_history(runtime, measured, now, consumers):
    """Populate real Recorder receipts for the household and the two selected devices."""
    from open_energy_planner.history.importer import parse_report
    from tests.app.demand.history_support import history_report, receive_source
    from tests.app.demand.test_demand import channel

    heat, calendar = consumers
    configuration = runtime.configuration
    household = channel("sensor.house", [row.residual_kwh + 0.5 for row in measured])
    receive_source(runtime, household, now)
    assert set(runtime.histories) == {"sensor.house"}
    for entity, increments in (
        (heat, [row.residual_kwh for row in measured]),
        (calendar, [0.1] * len(measured)),
    ):
        retained = channel(entity, increments)
        for _ in range(5):
            pending = runtime.consumers.request(configuration, now)
            if pending is None or pending["entity_id"] != entity:
                break
            report = parse_report(history_report(pending, retained))
            runtime.consumers.receive(pending, report, now=now)
        assert entity in runtime.consumers.histories

    assert runtime.consumers.request(configuration, now) is None


def _original_replay_weather_reader(store, now, location):
    """Prepare a reader that persists and validates each exact original weather receipt."""
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.series import SeriesArchive
    from open_energy_planner.weather.provider import forecast_weather_query
    from open_energy_planner.weather.run_cache import ForecastWeatherCache

    cache = ForecastWeatherCache(SeriesArchive(SqlDocuments(store.documents.engine, "weather")))

    def original(days_ago, *, delay=0, temperature=6):
        """Read the archived original provider receipt for this replay window."""
        initial = now - timedelta(days=days_ago) + timedelta(hours=delay)
        query = forecast_weather_query(location, initial)
        run = ForecastWeatherRun(
            initialized_at=initial,
            received_at=now,
            location_version=query["location_version"],
            hours=tuple(
                WeatherHour(initial + timedelta(hours=hour), 0, 0, 0, temperature, 0, now)
                for hour in range(95)
            ),
        )
        cache.write(query, run)
        restored = cache.read(query)
        assert restored.version == run.version
        return restored

    return original


def _restored_consumer_replay_runtime(tmp_path):
    """Restore both selected device meters and the original weather receipt provider."""
    from dataclasses import replace

    from open_energy_planner.appliances.forecasting import parse_selection
    from open_energy_planner.demand.runtime import DemandRuntime
    from open_energy_planner.installation.location import SiteLocation
    from tests.app.demand.test_demand import config
    from tests.app.forecast.support.weather_learning import START, history

    heat, calendar = "sensor.heat", "sensor.laundry"
    measured, observations = history(90 * 24)
    now = START + timedelta(days=90)
    configuration = replace(config(), timezone="UTC")
    store = make_store(tmp_path, DemandStore)
    store.save(configuration)
    runtime = DemandRuntime(store)
    catalogue = {
        "entities": [{"entity_id": entity} for entity in (heat, calendar)],
        "suggestions": {
            "consumers": [{"entity_id": entity, "upstream": None} for entity in (heat, calendar)]
        },
    }
    runtime.consumers.sync(catalogue)
    runtime.consumers.save(
        parse_selection(
            [
                {"entity_id": heat, "weather_sensitive": True},
                {"entity_id": calendar, "weather_sensitive": False},
            ]
        ),
        runtime.consumers.version,
    )
    _seed_consumer_replay_history(runtime, measured, now, (heat, calendar))

    durable_household, durable_consumers = runtime.histories, runtime.consumers.histories
    store.documents.engine.dispose()
    store = make_store(tmp_path, DemandStore)
    runtime = DemandRuntime(store)
    runtime.consumers.sync(catalogue)
    assert runtime.histories == durable_household
    assert runtime.consumers.histories == durable_consumers
    location = SiteLocation(52, 5, "UTC")
    runtime.weather(observations)
    runtime.set_weather_location((location.latitude, location.longitude))
    runtime.set_live_weather(
        tuple(TemperatureHour(now + timedelta(hours=hour), 8, now) for hour in range(73)),
        "b" * 64,
        now + timedelta(hours=2),
    )

    original = _original_replay_weather_reader(store, now, location)
    return runtime, store, configuration, now, heat, calendar, original


def test_runtime_only_admits_replays_of_current_weather_windows(tmp_path, monkeypatch):
    """Replay restored Recorder inputs and exact weather runs without accepting obsolete scores."""
    from dataclasses import replace

    from open_energy_planner.forecast_selection import device_history

    runtime, store, configuration, now, heat, calendar, original = (
        _restored_consumer_replay_runtime(tmp_path)
    )

    def build(elapsed):
        """Advance the real forecasting path and project the admitted historic versions."""
        when = now + timedelta(seconds=elapsed)
        jobs = []
        job = runtime.job(when)
        assert job is not None and runtime.install(runtime.build(job, jobs), when)
        scores = {
            device["entity_id"]: {
                window["day"]: window["forecast_version"]
                for window in device["model_selection"]["windows"]
                if window["source"] == "historical_replay"
            }
            for device in runtime.consumers.result["devices"]
        }
        return jobs, scores

    def score(jobs):
        """Run the real learner and preserve the current pending batch receipt."""
        return runtime.evaluate_replays(
            runtime.replay_binding(), jobs, configuration.timezone, Event()
        )

    first, unrelated, replacement = original(29), original(8), original(29, delay=6, temperature=11)
    first_day = replay_days(now, configuration.timezone, (first,))[0][0].isoformat()
    other_day = replay_days(now, configuration.timezone, (unrelated,))[0][0].isoformat()
    runtime.set_original_weather_runs((first,), now)
    pending, initial = build(0)
    assert initial == {heat: {}, calendar: {}}
    first_score = score(pending)

    # The pending score stayed valid when the same receipt is reloaded and a
    # separately initialized run becomes available for another comparison day.
    runtime.set_original_weather_runs((replace(first), unrelated), now)
    extra, _ = build(5)
    runtime.install_replays(*first_score)
    _, existing = build(10)
    assert set(existing[heat]) == {first_day}
    assert existing[calendar]
    both_scores = score(extra)

    runtime.set_original_weather_runs((first, unrelated, replacement), now)
    new_jobs, waiting = build(15)
    assert waiting == {heat: {}, calendar: existing[calendar]}
    runtime.install_replays(*both_scores)
    _, late = build(20)
    assert set(late[heat]) == {other_day}
    assert late[calendar] == existing[calendar]

    runtime.install_replays(*score(new_jobs))
    _, corrected = build(25)
    assert corrected[heat][first_day] != existing[heat][first_day]
    assert corrected[heat][other_day] == late[heat][other_day]

    saved = list(store.documents.iter_prefix("device-replay-"))
    runtime.set_original_weather_runs((), now)
    absent_jobs, absent = build(30)
    assert absent == {heat: {}, calendar: corrected[calendar]}
    runtime.install_replays(*score(absent_jobs))
    assert list(store.documents.iter_prefix("device-replay-")) == saved

    def redundant_fit(*args, **kwargs):
        raise AssertionError("The same durable forecast evidence must be reused")

    monkeypatch.setattr(device_history, "daily_models", redundant_fit)
    runtime.set_original_weather_runs((first, unrelated, replacement), now)
    recovered_jobs, recovering = build(35)
    assert recovering == absent
    runtime.install_replays(*score(recovered_jobs))
    _, recovered = build(40)
    assert recovered == corrected
    assert list(store.documents.iter_prefix("device-replay-")) == saved


def test_interrupted_device_replay_resumes_without_publishing_a_partial_batch():
    """A new plan interrupts historical replay at its checkpoint and a later idle slot finishes it."""

    async def verify():
        """Use the production replay lifecycle with a controlled interruption and acceptance."""
        work = BackgroundWork()
        started, release, checkpoint = Event(), Event(), Event()
        installed = asyncio.Event()
        attempts = 0

        def build(job, jobs):
            """Queue one historical device batch with an immediate live forecast."""
            jobs.append("device")
            return job[0]

        def evaluate(binding, jobs, timezone, stop):
            """Pause at the first natural boundary and return a full result when admitted again."""
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                assert release.wait(5)
                assert stop.is_set()
                checkpoint.set()
                return binding, {}
            assert not stop.is_set()
            return binding, {"device": "checked"}

        def install(binding, evidence):
            """Publish the completed comparison only; partial evidence remains in its archive."""
            assert binding == ("current",) and evidence == {"device": "checked"}
            installed.set()

        demand = SimpleNamespace(
            build=build,
            evaluate_replays=evaluate,
            install_replays=install,
            replay_binding=lambda: ("current",),
        )
        app = web.Application()
        build_live = register(
            DemandApiRequest(
                app,
                demand,
                SimpleNamespace(background_work=work),
                None,
                asyncio.Lock(),
                None,
                None,
            )
        )
        lifecycle = app.cleanup_ctx[-1](app)
        await anext(lifecycle)
        try:
            assert await build_live(replay_job(1)) == 1
            assert await asyncio.to_thread(started.wait, 3)
            work.planning.set()
            release.set()
            assert await asyncio.to_thread(checkpoint.wait, 3)
            assert not installed.is_set()
            assert work.progress_for("Device model comparisons").completed == 0
            work.planning.clear()
            await asyncio.wait_for(installed.wait(), 4)
            assert attempts == 2
            assert work.progress_for("Device model comparisons").complete
        finally:
            work.planning.clear()
            release.set()
            await lifecycle.aclose()

    asyncio.run(verify())
