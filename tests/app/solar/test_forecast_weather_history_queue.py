"""Exercise newly complete original-weather runs after the accepted history range changes."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from aiohttp import ClientResponseError

from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.weather.provider import OpenMeteoWeatherSource, forecast_weather_query
from open_energy_planner.weather.run_cache import ForecastWeatherCache
from tests.app.solar.support import SITE
from tests.app.solar.test_forecast_weather import INITIALIZED, FrozenRunSession
from tests.database.support.archive import make_store


def requested_runs(session):
    """Read the fixed provider initialization on every actual weather request."""
    return [
        datetime.fromisoformat(options["params"]["run"]).replace(tzinfo=UTC)
        for _, options in session.calls
    ]


def test_new_original_weather_is_admitted_ahead_of_out_of_range_pending_runs(tmp_path):
    """Shortening history cannot block newly complete originals or lose recoverable earlier ones."""

    async def scenario():
        """Advance provider time and the accepted measurement boundary independently."""
        now = INITIALIZED + timedelta(hours=8)
        oldest_original = INITIALIZED - timedelta(days=3)
        first_measurement = [oldest_original]
        session = FrozenRunSession()
        source = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: first_measurement[0]
        )
        initial = await source.import_runs(SITE, now)
        assert [row.initialized_at for row in initial] == [oldest_original]

        await source.import_runs(SITE, now + timedelta(days=6))
        assert requested_runs(session) == [
            oldest_original,
            *(oldest_original + timedelta(days=offset) for offset in range(6, 2, -1)),
        ]

        newest = oldest_original + timedelta(days=7)
        newest_receipt = now + timedelta(days=7)
        first_measurement[0] = newest
        session.calls.clear()
        accepted = await source.import_runs(SITE, newest_receipt)
        assert requested_runs(session) == [newest]
        assert accepted[-1].initialized_at == newest
        assert accepted[-1].received_at == newest_receipt
        assert accepted[-1].available_at is None

        first_measurement[0] = oldest_original
        session.calls.clear()
        recovered = await source.import_runs(SITE, newest_receipt + timedelta(minutes=5))
        assert requested_runs(session) == [
            oldest_original + timedelta(days=2),
            oldest_original + timedelta(days=1),
        ]
        assert recovered[-1] == accepted[-1]
        assert len(recovered) == 8

        reopened_session = FrozenRunSession("failure")
        reopened = OpenMeteoWeatherSource(reopened_session, make_store(tmp_path, SolarStore))
        assert (
            await reopened.read_run(SITE, newest, None, newest_receipt + timedelta(hours=1))
            == accepted[-1]
        )
        assert reopened_session.calls == []

    asyncio.run(scenario())


def test_original_backfill_stops_at_the_run_boundary_and_reuses_the_saved_run(tmp_path):
    """Keep the next run queued when planning takes priority during the current import."""

    async def verify():
        now = INITIALIZED + timedelta(hours=8)
        oldest = INITIALIZED - timedelta(days=6)
        session = FrozenRunSession()
        source = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: oldest
        )
        first = await source.import_runs(SITE, now, stopping=lambda: bool(session.calls))
        assert len(first) == 1
        assert source.initial_history_progress() == (1, 4)
        result = await source.import_runs(SITE, now)
        assert len(result) == 4
        assert len(set(requested_runs(session))) == len(session.calls) == 4
        assert source.initial_history_progress() == (4, 4)

    asyncio.run(verify())


def test_restart_restores_all_matching_originals_and_requests_only_the_actual_gap(tmp_path):
    """Hydrate a complete matching cache fast, without refetching prior receipts or mistaking another site."""

    async def verify():
        """Restore eight accepted runs in one local slot, then resolve one actual missing date."""
        now = INITIALIZED + timedelta(hours=8)
        latest = INITIALIZED - timedelta(days=3)
        first = latest - timedelta(days=8)
        missing = latest - timedelta(days=3)
        store = make_store(tmp_path, SolarStore)
        seed = OpenMeteoWeatherSource(FrozenRunSession(), store)
        original = {
            day: await seed.read_run(SITE, day, None, now)
            for day in (first + timedelta(days=index) for index in range(9))
            if day != missing
        }
        await seed.read_run(replace(SITE, latitude=SITE.latitude + 1), missing, None, now)

        session = FrozenRunSession()
        restarted = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: first
        )
        later = now + timedelta(hours=1)
        assert restarted.initial_download_progress() == (0, None)
        restored = await restarted.import_runs(SITE, later)
        assert tuple(original.values()) == restored
        assert session.calls == []
        assert restarted.initial_history_progress() == (8, 9)
        assert restarted.initial_download_progress() == (0, 1)
        assert restarted.initial_retry_progress() == (0, 0)
        completed = await restarted.import_runs(SITE, later)
        assert requested_runs(session) == [missing]
        assert restarted.initial_history_progress() == (9, 9)
        assert restarted.initial_download_progress() == (0, 0)
        assert {
            run.initialized_at: run for run in completed if run.initialized_at != missing
        } == original
        assert next(run for run in completed if run.initialized_at == missing).received_at == later

        no_http = FrozenRunSession("failure")
        reopened = OpenMeteoWeatherSource(
            no_http, make_store(tmp_path, SolarStore), history_start=lambda: first
        )
        assert await reopened.import_runs(SITE, later) == completed
        assert reopened.initial_history_progress() == (9, 9)
        assert reopened.initial_download_progress() == (0, 0)
        assert reopened.initial_retry_progress() == (0, 0)
        assert await reopened.import_runs(SITE, later) == completed
        assert no_http.calls == []

    asyncio.run(verify())


@pytest.mark.parametrize("recovered_in_cache", [False, True])
def test_original_gap_retry_survives_restart_and_accepts_a_recovered_receipt(
    tmp_path, recovered_in_cache
):
    """Resume the original per-date delay, or clear it if the actual accepted receipt is now present."""

    async def verify():
        """Provide three real originals and defer the sole missing noon run."""
        now = INITIALIZED + timedelta(hours=8)
        latest = INITIALIZED - timedelta(days=3)
        first = latest - timedelta(days=3)
        missing = latest - timedelta(days=1)

        class MissingSession(FrozenRunSession):
            """Serve every historical date except one exact independently retryable run."""

            def get(self, url, **kwargs):
                """Return the provider gap while preserving every older input."""
                if kwargs["params"]["run"] == missing.strftime("%Y-%m-%dT%H:%M"):
                    self.calls.append((url, kwargs))
                    raise ClientResponseError(None, (), status=404)
                return super().get(url, **kwargs)

        store = make_store(tmp_path, SolarStore)
        source = OpenMeteoWeatherSource(MissingSession(), store, history_start=lambda: first)
        originals = await source.import_runs(SITE, now)
        assert len(originals) == 3 and source.initial_history_progress() == (3, 4)
        assert source._missing_run_retries[missing] == now + timedelta(minutes=15)
        assert source._missing_run_attempts[missing] == 1

        if recovered_in_cache:
            # Simulate another accepted receipt followed by interruption before the retry ledger cleared.
            seed = OpenMeteoWeatherSource(FrozenRunSession(), store)
            await seed.read_run(SITE, missing, None, now + timedelta(minutes=1))
        session = FrozenRunSession()
        restarted = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: first
        )
        await restarted.import_runs(SITE, now + timedelta(minutes=5))
        assert not session.calls
        assert restarted.initial_history_progress() == ((4, 4) if recovered_in_cache else (3, 4))
        assert restarted.initial_download_progress() == (0, 0)
        assert restarted.initial_retry_progress() == (0, int(not recovered_in_cache))
        if not recovered_in_cache:
            assert restarted._missing_run_retries[missing] == now + timedelta(minutes=15)
            assert restarted._missing_run_attempts[missing] == 1
            await restarted.import_runs(SITE, now + timedelta(minutes=14))
            assert not session.calls
            await restarted.import_runs(SITE, now + timedelta(minutes=15))
            assert requested_runs(session) == [missing]
        assert restarted.initial_history_progress() == (4, 4)
        assert restarted.history_issues == {}
        assert store.documents.read(restarted._retry_document(SITE)) == {}

    asyncio.run(verify())


def test_failed_retry_checkpoint_preserves_deadline_and_other_downloads(tmp_path, monkeypatch):
    """A missing run must not re-enter the regular provider queue after its retry write fails."""

    async def verify():
        """Fail the first retry checkpoint, resolve other runs, then retry only at the deadline."""
        now = INITIALIZED + timedelta(hours=8)
        latest = INITIALIZED - timedelta(days=3)
        first = latest - timedelta(days=2)

        class MissingOnce(FrozenRunSession):
            """Return one missing-run response, then recover the same initialization."""

            def get(self, url, **kwargs):
                """Count the initial failure as a real network attempt."""
                if not self.calls:
                    self.calls.append((url, kwargs))
                    raise ClientResponseError(None, (), status=404)
                return super().get(url, **kwargs)

        store = make_store(tmp_path, SolarStore)
        session = MissingOnce()
        source = OpenMeteoWeatherSource(session, store, history_start=lambda: first)
        write = store.documents.write
        fail_checkpoint = True

        def write_once(name, value):
            """Fail retry metadata independently of original-run payload writes."""
            nonlocal fail_checkpoint
            if name == source._retry_document(SITE) and fail_checkpoint:
                fail_checkpoint = False
                raise OSError("Synthetic retry checkpoint failure")
            return write(name, value)

        monkeypatch.setattr(store.documents, "write", write_once)
        with pytest.raises(OSError, match="retry checkpoint failure"):
            await source.import_runs(SITE, now)
        assert requested_runs(session) == [latest]
        assert source._missing_run_retries[latest] == now + timedelta(minutes=15)
        assert source.initial_download_progress() == (0, 2)
        assert source.initial_retry_progress() == (0, 1)
        await source.import_runs(SITE, now + timedelta(minutes=1))
        assert requested_runs(session) == [latest, latest - timedelta(days=1), first]
        assert source.initial_history_progress() == (2, 3)
        assert source.initial_download_progress() == (0, 0)
        await source.import_runs(SITE, now + timedelta(minutes=14))
        assert len(session.calls) == 3
        await source.import_runs(SITE, now + timedelta(minutes=15))
        assert requested_runs(session) == [latest, latest - timedelta(days=1), first, latest]
        assert source.initial_history_progress() == (3, 3)
        assert source.initial_retry_progress() == (0, 0)
        assert store.documents.read(source._retry_document(SITE)) == {}

    asyncio.run(verify())


@pytest.mark.parametrize("damage", ["date", "deadline", "attempts", "issue"])
def test_invalid_retry_metadata_cannot_suppress_an_actual_missing_download(tmp_path, damage):
    """Reject malformed retry evidence while preserving valid neighboring deadlines."""

    async def verify():
        """Restore a valid original and retry only the genuinely missing, unprotected date."""
        now = INITIALIZED + timedelta(hours=8)
        latest = INITIALIZED - timedelta(days=3)
        protected = latest - timedelta(days=1)
        first = latest - timedelta(days=2)
        store = make_store(tmp_path, SolarStore)
        seed = OpenMeteoWeatherSource(FrozenRunSession(), store)
        original = await seed.read_run(SITE, first, None, now)
        valid = {
            "retry_after": (now + timedelta(minutes=15)).isoformat(),
            "attempts": 1,
            "issue": "forecast_run_missing",
        }
        key, invalid = latest.isoformat(), dict(valid)
        if damage == "date":
            key = (latest + timedelta(hours=1)).isoformat()
        elif damage == "deadline":
            invalid["retry_after"] = (now + timedelta(days=2)).isoformat()
        elif damage == "attempts":
            invalid["attempts"] = 0
        else:
            invalid["issue"] = "unknown"
        store.documents.write(
            seed._retry_document(SITE), {protected.isoformat(): valid, key: invalid}
        )
        session = FrozenRunSession()
        restarted = OpenMeteoWeatherSource(session, store, history_start=lambda: first)
        assert await restarted.import_runs(SITE, now) == (original,)
        assert restarted.initial_download_progress() == (0, 1)
        assert restarted.initial_retry_progress() == (0, 1)
        accepted = await restarted.import_runs(SITE, now)
        assert len(accepted) == 2 and requested_runs(session) == [latest]
        assert restarted.initial_retry_progress() == (0, 1)
        await restarted.import_runs(SITE, now + timedelta(minutes=15))
        assert requested_runs(session) == [latest, protected]
        assert restarted.initial_retry_progress() == (0, 0)
        assert restarted.initial_history_progress() == (3, 3)

    asyncio.run(verify())


@pytest.mark.parametrize("damage", ["pointer", "missing_manifest"])
def test_restart_preserves_damaged_original_and_restores_other_dates(tmp_path, damage):
    """Leave a damaged original pending without replacement HTTP or blockage of older cached dates."""

    async def verify():
        """Damage exactly one retained identity while keeping neighboring days intact."""
        now = INITIALIZED + timedelta(hours=8)
        latest = INITIALIZED - timedelta(days=3)
        first = latest - timedelta(days=1)
        store = make_store(tmp_path, SolarStore)
        source = OpenMeteoWeatherSource(FrozenRunSession(), store)
        previous = await source.read_run(SITE, first, None, now)
        await source.read_run(SITE, latest, None, now)
        query = forecast_weather_query(SITE, latest)
        pointer = ForecastWeatherCache._index(query)
        reference = store.documents.read(pointer)
        if damage == "pointer":
            store.documents.write(pointer, "corrupt")
        else:
            receipt = store.documents.read("forecast-weather-receipt-" + reference + ".json")
            store.documents.delete("forecast-weather-data-" + receipt["data_reference"] + ".json")
        retained_pointer = store.documents.read(pointer)
        session = FrozenRunSession("failure")
        restarted = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: first
        )
        later = now + timedelta(hours=1)
        assert await restarted.import_runs(SITE, later) == (previous,)
        assert restarted.initial_history_progress() == (1, 2)
        assert restarted.history_issues == {latest: "forecast_run_unusable"}
        assert restarted.initial_download_progress() == (0, 0)
        assert restarted.initial_retry_progress() == (0, 1)
        assert session.calls == []
        await restarted.import_runs(SITE, later + timedelta(minutes=15))
        assert session.calls == []
        assert restarted.initial_history_progress() == (1, 2)
        assert store.documents.read(pointer) == retained_pointer

    asyncio.run(verify())


def test_cache_hydration_checkpoint_yields_before_another_original(tmp_path, monkeypatch):
    """A foreground planning request pauses the local validation lane without rereading accepted runs."""
    from open_energy_planner.weather import provider

    async def verify():
        """Interrupt during the first durable read, then restore in bounded groups."""
        now = INITIALIZED + timedelta(hours=8)
        latest = INITIALIZED - timedelta(days=3)
        first = latest - timedelta(days=4)
        store = make_store(tmp_path, SolarStore)
        seed = OpenMeteoWeatherSource(FrozenRunSession(), store)
        for offset in range(5):
            await seed.read_run(SITE, latest - timedelta(days=offset), None, now)
        reads = []
        entered, release = Event(), Event()
        work = BackgroundWork()
        original_read = ForecastWeatherCache.read

        def read(cache, query, origin=None):
            """Record every real complete cache read."""
            reads.append(query["initialized_at"])
            if len(reads) == 1:
                entered.set()
                assert release.wait(5), "The foreground event loop did not resume"
            return original_read(cache, query, origin)

        monkeypatch.setattr(ForecastWeatherCache, "read", read)
        monkeypatch.setattr(provider, "HISTORICAL_CACHE_BATCH_SIZE", 3)
        session = FrozenRunSession("failure")
        source = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: first
        )
        pending = asyncio.create_task(source.import_runs(SITE, now, stopping=work.planning.is_set))
        assert await asyncio.to_thread(entered.wait, 5)
        work.planning.set()
        release.set()
        await pending
        work.planning.clear()
        assert len(reads) == 1 and source.initial_history_progress() == (1, 5)
        assert source.initial_download_progress() == (0, None)
        await source.import_runs(SITE, now)
        assert len(reads) == 4 and source.initial_history_progress() == (4, 5)
        await source.import_runs(SITE, now)
        assert len(reads) == len(set(reads)) == 5
        assert source.initial_history_progress() == (5, 5)
        assert not session.calls

    asyncio.run(verify())


def test_identical_weather_cohort_skips_repeated_admission_but_configuration_and_failures_retry(
    tmp_path, monkeypatch
):
    """Reuse an admitted original cohort only for an unchanged configured recipient."""
    from types import SimpleNamespace

    from open_energy_planner import app as app_module
    from open_energy_planner.solar.runtime import SolarRuntime
    from tests.app.solar.support import plant, weather

    async def verify():
        """Invoke the real app's consumer callback with a durable original and real Solar owner."""
        now = INITIALIZED + timedelta(hours=8)
        store = make_store(tmp_path, SolarStore)
        source = OpenMeteoWeatherSource(FrozenRunSession(), store)
        original = await source.read_run(SITE, INITIALIZED, None, now)
        solar = SolarRuntime(store)
        solar.configure(plant())
        solar.set_weather(SITE, weather(now))
        original_admission = solar.training.accept_runs
        admissions, demand_runs = [], []
        fail = False

        def accept(*args, **kwargs):
            """Count actual durable admissions, retaining the original failure behavior."""
            nonlocal fail
            admissions.append(args)
            if fail:
                fail = False
                raise OSError("Synthetic original-run admission failure")
            return original_admission(*args, **kwargs)

        monkeypatch.setattr(solar.training, "accept_runs", accept)
        recipients = []

        def register(*_args):
            """Capture the normal registration's original-run recipient without provider polling."""
            recipients.append(_args[-1])

        monkeypatch.setattr(app_module, "register_live_weather", register)
        demand = SimpleNamespace(
            configuration=True,
            consumers=SimpleNamespace(selected=()),
            set_original_weather_runs=demand_runs.append,
        )
        app_module._register_weather_inputs(
            object(),
            object(),
            asyncio.Lock(),
            app_module._WeatherForecastInputs(
                factory=None,
                store=store,
                demand=demand,
                solar=solar,
                oldest_demand_history=lambda: None,
            ),
        )
        receive = recipients[0].receive_original_runs
        await receive(SITE, (original,))
        assert len(admissions) == 1
        await receive(SITE, (original,))
        assert len(admissions) == 1 and not demand_runs

        # A newly eligible demand recipient receives the same shared original cohort.
        demand.consumers.selected = ({"weather_sensitive": True},)
        await receive(SITE, (original,))
        assert demand_runs == [(original,)] and len(admissions) == 1

        # A new Solar source requires its own context even when weather data is identical.
        configured = solar.configuration
        source_binding = replace(configured.sources[0], entity_id="sensor.replaced_pv")
        solar.configure(replace(configured, sources=(source_binding, *configured.sources[1:])))
        fail = True
        with pytest.raises(OSError, match="admission failure"):
            await receive(SITE, (original,))
        await receive(SITE, (original,))
        assert len(admissions) == 3 and solar.forecast_runs == (original,)
        await receive(SITE, (original,))
        assert len(admissions) == 3

        # A failure after installing a different cohort must clear the prior acceptance.
        earlier = await source.read_run(SITE, INITIALIZED - timedelta(days=1), None, now)
        changed = (earlier, original)
        original_set = solar.set_forecast_runs
        fail_after = True

        def partial_acceptance(*args, **kwargs):
            """Simulate a callback failure after durable admission and projection."""
            nonlocal fail_after
            result = original_set(*args, **kwargs)
            if fail_after:
                fail_after = False
                raise OSError("Synthetic failure after admission")
            return result

        monkeypatch.setattr(solar, "set_forecast_runs", partial_acceptance)
        with pytest.raises(OSError, match="failure after admission"):
            await receive(SITE, changed)
        assert solar.forecast_runs == changed and len(admissions) == 4
        await receive(SITE, changed)
        assert len(admissions) == 5
        await receive(SITE, changed)
        assert len(admissions) == 5

        other_site = replace(SITE, latitude=SITE.latitude + 1)
        other = await source.read_run(other_site, INITIALIZED, None, now)
        solar.set_weather(other_site, weather(now))
        await receive(other_site, (other,))
        assert len(admissions) == 6 and solar.forecast_runs == (other,)

    asyncio.run(verify())
