"""Prove demand model admission uses original matching local days, not retrospective predictions."""

from datetime import date, timedelta

import pytest
from sqlalchemy import event

from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.forecast_selection.accuracy import DailyComparison, choose_daily
from open_energy_planner.forecast_selection.calculation.accuracy import comparison_hours
from tests.app.forecast.support.daily_accuracy import START, forecasts, measurements
from tests.database.support.archive import make_store


@pytest.mark.parametrize(
    "day,hours", [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25), (date(2026, 10, 26), 24)]
)
def test_local_daily_hours_respect_dst(day, hours):
    """A calendar day contains 23, 25 or 24 comparable hourly measurements in Amsterdam."""
    starts, end = comparison_hours(day, "Europe/Amsterdam")
    assert len(starts) == hours
    assert starts[-1] + timedelta(hours=1) == end


def test_three_original_days_select_candidate_and_keep_frozen_predictions(tmp_path):
    """A .2-kWh forecast beats .5 by .3 on three complete days, including the 25-hour day."""
    store = make_store(tmp_path, DemandStore)
    result = None
    for offset in range(6):
        now = START + timedelta(days=offset)
        result = choose_daily(
            store.documents,
            DailyComparison("washer", "Europe/Amsterdam", forecasts(now), measurements(now), now),
        )
        if offset < 4:
            assert result["selected"] == "baseline"
    assert result["selected"] == "candidate"
    assert result["completed_windows"] == 3
    assert all(window["mae_kwh"]["candidate"] == 0 for window in result["windows"])
    assert all(window["mae_kwh"]["baseline"] == pytest.approx(0.3) for window in result["windows"])
    versions = [window["forecast_version"] for window in result["windows"]]
    changed = choose_daily(
        store.documents,
        DailyComparison(
            "washer",
            "Europe/Amsterdam",
            forecasts(now, candidate=100),
            measurements(now),
            now,
        ),
    )
    assert [window["forecast_version"] for window in changed["windows"]] == versions


def test_missing_measurements_and_controlled_days_cannot_promote_a_model(tmp_path):
    """Missing hours and planner intervention days never count as successful behavior comparisons."""
    store = make_store(tmp_path, DemandStore)
    for offset in range(6):
        now = START + timedelta(days=offset)
        result = choose_daily(
            store.documents,
            DailyComparison(
                "charger",
                "Europe/Amsterdam",
                forecasts(now),
                measurements(now),
                now,
                excluded_dates=[
                    (START + timedelta(days=index)).date().isoformat() for index in range(6)
                ],
            ),
        )
    assert result["selected"] == "baseline"
    assert result["completed_windows"] == 0
    assert result["excluded_reason"] == "controlled_use"
    unknown = choose_daily(
        store.documents,
        DailyComparison(
            "charger",
            "Europe/Amsterdam",
            forecasts(now),
            measurements(now),
            now,
            excluded_dates=("*",),
        ),
    )
    assert unknown["excluded_reason"] == "control_history_unavailable"
    assert unknown["windows"] == []
    missing = choose_daily(
        store.documents, DailyComparison("charger", "Europe/Amsterdam", forecasts(now), {}, now)
    )
    assert missing["selected"] == "baseline"
    assert missing["completed_windows"] == 0


def test_restart_does_not_reconstruct_a_missing_day(tmp_path):
    """History without pre-midnight predictions cannot provide selection evidence after startup."""
    store = make_store(tmp_path, DemandStore)
    now = START + timedelta(days=10)
    result = choose_daily(
        store.documents,
        DailyComparison("household", "Europe/Amsterdam", forecasts(now), measurements(now), now),
    )
    assert result["selected"] == "baseline"
    assert result["completed_windows"] == 0


def test_device_chooses_from_history_and_rechecks_after_one_live_day(tmp_path):
    """A completed live day replaces its replay and can change the best device model."""
    documents = make_store(tmp_path, DemandStore).documents
    replay_day = (START - timedelta(days=1)).date()
    hours, _ = comparison_hours(replay_day, "UTC")
    replay = {
        "day": replay_day.isoformat(),
        "source": "historical_replay",
        "hours": 24,
        "actual_version": digest([0.2] * 24),
        "mae_kwh": {"baseline": 0.3, "candidate": 0.0},
        "daily_energy_error_kwh": {"baseline": 7.2, "candidate": 0.0},
    }
    initial = choose_daily(
        documents,
        DailyComparison(
            "washer",
            "UTC",
            forecasts(START),
            dict.fromkeys(hours, 0.2),
            START,
            replays=(replay,),
        ),
    )
    assert initial["selected"] == "candidate"
    assert initial["completed_windows"] == 1
    assert "required_windows" not in initial
    later = START + timedelta(days=2)
    measured = {hour: 0.5 for hour in measurements(later)}
    reevaluated = choose_daily(
        documents,
        DailyComparison(
            "washer",
            "UTC",
            forecasts(later),
            measured,
            later,
            replays=(
                {
                    **replay,
                    "day": (START + timedelta(days=1)).date().isoformat(),
                    "actual_version": digest([0.5] * 24),
                },
            ),
        ),
    )
    assert reevaluated["selected"] == "baseline"
    assert [window["source"] for window in reevaluated["windows"]] == ["live"]


@pytest.mark.parametrize("correction", [None, 0.5])
def test_device_reuses_only_replays_matching_current_measured_hours(tmp_path, correction):
    """An omitted or corrected hour excludes only its day until that day is rescored."""
    documents = make_store(tmp_path, DemandStore).documents
    days = (date(2026, 10, 20), date(2026, 10, 21))
    measured = {}
    replays = []
    for day in days:
        hours, _ = comparison_hours(day, "UTC")
        measured.update(dict.fromkeys(hours, 0.2))
        replays.append(
            {
                "day": day.isoformat(),
                "source": "historical_replay",
                "hours": 24,
                "actual_version": digest([0.2] * 24),
                "mae_kwh": {"baseline": 0.3, "candidate": 0.0},
                "daily_energy_error_kwh": {"baseline": 7.2, "candidate": 0.0},
            }
        )
    if correction is None:
        measured.pop(hours[0])
    else:
        measured[hours[0]] = correction
    selected = choose_daily(
        documents,
        DailyComparison("dryer", "UTC", forecasts(START), measured, START, replays=replays),
    )
    assert selected["selected"] == "candidate"
    assert selected["historical_seasons"] == {"winter": 0, "spring": 0, "summer": 0, "autumn": 1}
    assert [window["day"] for window in selected["windows"]] == ["2026-10-20"]


def test_device_selects_from_a_single_complete_original_day_without_replay(tmp_path):
    """A device does not wait for three new days when its first usable evidence is live."""
    documents = make_store(tmp_path, DemandStore).documents
    choose_daily(documents, DailyComparison("oven", "UTC", forecasts(START), {}, START, replays=()))
    later = START + timedelta(days=2)
    result = choose_daily(
        documents,
        DailyComparison("oven", "UTC", forecasts(later), measurements(later), later, replays=()),
    )
    assert result["selected"] == "candidate"
    assert result["completed_windows"] == 1


def test_latest_pre_midnight_forecast_is_used(tmp_path):
    """An improved evening forecast replaces the morning pending capture, never a frozen day."""
    store = make_store(tmp_path, DemandStore)
    now = START
    choose_daily(
        store.documents, DailyComparison("washer", "UTC", forecasts(now, candidate=2), {}, now)
    )
    evening = now.replace(hour=23, minute=45)
    choose_daily(store.documents, DailyComparison("washer", "UTC", forecasts(evening), {}, evening))
    for offset in (1, 2):
        later = evening + timedelta(days=offset)
        result = choose_daily(
            store.documents,
            DailyComparison("washer", "UTC", forecasts(later), measurements(later), later),
        )
    assert result["completed_windows"] == 1
    assert result["windows"][0]["mae_kwh"]["candidate"] == 0


def test_a_later_bad_day_revokes_selection_without_rewriting_forecasts(tmp_path):
    """An admitted .2-kWh model loses to the .5-kWh baseline after actual use changes to .5."""
    documents = make_store(tmp_path, DemandStore).documents
    for offset in range(6):
        now = START + timedelta(days=offset)
        result = choose_daily(
            documents, DailyComparison("washer", "UTC", forecasts(now), measurements(now), now)
        )
    assert result["selected"] == "candidate"
    original = list(documents.iter_prefix("accuracy-day-"))
    later = now + timedelta(days=2)
    changed = {
        instant: (0.5 if instant >= now else amount)
        for instant, amount in measurements(later).items()
    }
    result = choose_daily(
        documents, DailyComparison("washer", "UTC", forecasts(later), changed, later)
    )
    assert result["selected"] == "baseline"
    assert result["status"] == "no_consistent_accuracy_benefit"
    assert all(record in list(documents.iter_prefix("accuracy-day-")) for record in original)


def test_corrupted_pending_forecast_is_preserved_and_cannot_promote(tmp_path):
    """Changing a retained prediction without its digest disables comparison without silent replacement."""
    documents = make_store(tmp_path, DemandStore).documents
    choose_daily(documents, DailyComparison("washer", "UTC", forecasts(START), {}, START))
    record = next(documents.iter_prefix("accuracy-pending-"))
    record["capture"]["predictions"]["candidate"][0] = 999
    from open_energy_planner.demand.calculation.model import digest

    family = record["capture"]["family"]
    path = "accuracy-pending-" + family + ".json"
    documents.write(path, record)
    result = choose_daily(
        documents,
        DailyComparison(
            "washer",
            "UTC",
            forecasts(START + timedelta(days=1)),
            {},
            START + timedelta(days=1),
        ),
    )
    assert result["selected"] == "baseline"
    assert result["status"] == "comparison_evidence_unreadable"
    assert documents.read(path) == record
    assert record["version"] != digest(record["capture"])


@pytest.mark.parametrize("device_selection", [False, True])
def test_digest_valid_forecast_from_another_family_is_never_frozen(tmp_path, device_selection):
    """A valid archive digest cannot authorize evidence for another meter."""
    documents = make_store(tmp_path, DemandStore).documents
    options = {"replays": ()} if device_selection else {}
    choose_daily(
        documents, DailyComparison("washer", "UTC", forecasts(START), {}, START, **options)
    )
    pending = next(documents.iter_prefix("accuracy-pending-"))
    path = "accuracy-pending-" + pending["capture"]["family"] + ".json"
    pending["capture"]["family"] = "unrelated-meter"
    pending["version"] = digest(pending["capture"])
    documents.write(path, pending)

    now = START + timedelta(days=2)
    result = choose_daily(
        documents,
        DailyComparison("washer", "UTC", forecasts(now), measurements(now), now, **options),
    )

    assert result["selected"] == "baseline"
    assert result["status"] == "comparison_evidence_unreadable"
    assert result["windows"] == []
    assert list(documents.iter_prefix("accuracy-day-")) == []
    assert documents.read(path) == pending


def test_device_live_capture_reads_use_one_bounded_archive_query(tmp_path):
    """Read available, missing and controlled dates together without changing the original scores."""
    documents = make_store(tmp_path, DemandStore).documents
    excluded = ("2026-10-26",)
    for offset in range(8):
        if offset == 4:
            continue
        now = START + timedelta(days=offset)
        expected = choose_daily(
            documents,
            DailyComparison(
                "washer",
                "Europe/Amsterdam",
                forecasts(now),
                measurements(now),
                now,
                replays=(),
                excluded_dates=excluded,
            ),
        )
    assert expected["selected"] == "candidate"
    assert expected["excluded_reason"] == "controlled_use"
    assert any(row["day"] == "2026-10-25" and row["hours"] == 25 for row in expected["windows"])

    reads = []

    def observe(_connection, _cursor, statement, parameters, _context, _many):
        """Count archive SELECTs for stored forward-day identities."""
        if statement.lstrip().upper().startswith("SELECT"):
            keys = [
                value
                for value in parameters
                if isinstance(value, str) and value.startswith("accuracy-day-")
            ]
            if keys:
                reads.append(keys)

    event.listen(documents.engine, "before_cursor_execute", observe)
    try:
        actual = choose_daily(
            documents,
            DailyComparison(
                "washer",
                "Europe/Amsterdam",
                forecasts(now),
                measurements(now),
                now,
                replays=(),
                excluded_dates=excluded,
            ),
        )
    finally:
        event.remove(documents.engine, "before_cursor_execute", observe)

    assert actual == expected
    assert len(reads) == 1
    assert len(reads[0]) == 29


def test_bulk_device_capture_rejects_corruption_beyond_the_household_cohort(tmp_path):
    """An older unreadable day still invalidates device comparisons while a checked household can stop."""
    documents = make_store(tmp_path, DemandStore).documents
    for offset in range(7):
        now = START + timedelta(days=offset)
        choose_daily(
            documents,
            DailyComparison("washer", "Europe/Amsterdam", forecasts(now), measurements(now), now),
        )
    originals = sorted(
        documents.iter_prefix("accuracy-day-"), key=lambda row: row["capture"]["day"]
    )
    old = originals[0]["capture"]
    path = f"accuracy-day-{old['family']}-{old['day']}.json"
    documents.write(path, None)
    for replays, expected_status in (
        (None, "accuracy_validated"),
        ((), "comparison_evidence_unreadable"),
    ):
        result = choose_daily(
            documents,
            DailyComparison(
                "washer",
                "Europe/Amsterdam",
                forecasts(now),
                measurements(now),
                now,
                replays=replays,
            ),
        )
        assert result["status"] == expected_status
    assert documents.read(path) is None
