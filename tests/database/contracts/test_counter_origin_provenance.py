"""Optional opening evidence is independent of an accepted retained export counter."""

from datetime import timedelta

from open_energy_planner.contracts.bonus_history import BonusHistory
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.counters import CounterStore
from tests.app.history.support.bonus import NOW, history, inputs


def test_invalid_hourly_origin_never_changes_the_accepted_opening(settlement):
    """Malformed optional receipts cannot alter the eight-kWh opening or its immutable version."""
    _runtime, _settlement, _maintenance, engine, _plans = settlement
    documents = SqlDocuments(engine, "bonus-counters")
    store = CounterStore(documents)
    contract, configuration = inputs()
    service = BonusHistory()
    request = service.request(contract, configuration, None, NOW)
    statistics = history()
    book = service.derive(request, statistics, None, NOW)
    [seed] = book.seeds
    store.save_history(book, request=request, history=statistics)
    accepted = documents.read(f"{book.version}.json")
    origin = store.provenance(seed)
    assert origin["source"] == "home_assistant_history"
    assert origin["start_sum_kwh"] == 100
    assert origin["end_sum_kwh"] == 108
    assert origin["hourly_rows"] == 5
    assert seed.used_kwh == 8
    name, _identity = store._origin_identity(seed)

    for field, invalid in (
        ("recorded_at", (seed.observed_at - timedelta(seconds=1)).isoformat()),
        ("history_start", (seed.period_start + timedelta(hours=1)).isoformat()),
        ("hourly_rows", True),
        ("hourly_rows", 4),
        ("end_sum_kwh", 109),
        ("history_digest", "A" * 64),
        ("request_version", "not-a-hash"),
    ):
        damaged = {**origin, field: invalid}
        documents.write(name, damaged)
        restored = CounterStore(SqlDocuments(engine, "bonus-counters"))
        assert restored.provenance(seed) is None, field
        assert restored.current == book
        assert restored.current.version == book.version
        assert restored.current.seeds[0].used_kwh == 8
        assert restored.documents.read(name) == damaged
        assert restored.documents.read(f"{book.version}.json") == accepted

    documents.write(name, origin)
    restored = CounterStore(SqlDocuments(engine, "bonus-counters"))
    assert restored.provenance(seed) == origin
    assert restored.load(book.version) == book
