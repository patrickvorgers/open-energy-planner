"""Check published controls used to admit chronological demand-model evidence."""

from datetime import datetime, timedelta

from sqlalchemy import event

from open_energy_planner.core.calendar import day_window
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.forecast_selection.calculation.accuracy import MAX_ACCURACY_LOOKBACK_DAYS
from open_energy_planner.storage.adapters.lifecycle import sqlalchemy as repository_module
from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATIONS
from tests.app.demand.test_demand import config
from tests.database.support.archive import make_store


def test_control_days_bulk_read_preserves_publication_boundaries(tmp_path, monkeypatch):
    """Use exact local-day bounds, including the 25-hour day and disabled midnight change."""
    configuration = config()
    start, end = day_window("2026-10-25", configuration.timezone)
    assert end - start == timedelta(hours=25)
    now = end + timedelta(days=2)
    store = make_store(tmp_path, DemandStore)
    store.save(configuration)
    engine = store.documents.engine

    class PublicationClock(datetime):
        """Give the real archive independently controlled publication instants."""

        instant = start - timedelta(days=100)

        @classmethod
        def now(cls, tz=None):
            """Keep repository publication clocks independent of the plan generation clock."""
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(repository_module, "datetime", PublicationClock)
    repository = repository_module.SqlPlanRepository(tmp_path, engine=engine)

    def publish(at, sensor, *, enabled=True):
        """Publish or disable a real stored plan, preserving its immutable control leaf."""
        PublicationClock.instant = at
        document = {
            "plan_id": "controlled-" + sensor,
            "generated_at": (start - timedelta(days=101)).isoformat(),
            "forecast_quality_controlled": [sensor],
        }
        repository.state.update(plan=document, enabled=enabled)
        repository.save()

    publish(start - timedelta(days=100), "sensor.old")
    publish(start, "sensor.midnight")
    publish(end, "sensor.midnight", enabled=False)
    publish(end + timedelta(minutes=5), "sensor.new")
    runtime = DemandRuntime(store, plans=repository)

    reads = []

    def observe(_connection, _cursor, statement, _parameters, _context, _many):
        """Measure actual SQL issued against the authoritative publication history."""
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        selected = runtime.control_days(now)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert selected["sensor.midnight"] == ["2026-10-25"]
    assert selected["sensor.new"] == ["2026-10-26", "2026-10-27"]
    assert selected["sensor.old"][-1] == "2026-10-24"
    assert len(selected["sensor.old"]) == MAX_ACCURACY_LOOKBACK_DAYS - 3
    assert sum(ACTIVATIONS.name in statement for statement in reads) == 2
    assert len(reads) == 5

    sparse = runtime.control_days(now, historical_days=[start.date() - timedelta(days=52)])
    assert sparse["sensor.old"] == ["2026-09-02", *selected["sensor.old"]]
    assert sparse["sensor.midnight"] == selected["sensor.midnight"]
    assert sparse["sensor.new"] == selected["sensor.new"]


def test_control_days_withholds_accuracy_when_control_projection_fails(tmp_path, monkeypatch):
    """Keep the wildcard exclusion when the archive cannot prove consumer controls."""
    store = make_store(tmp_path, DemandStore)
    store.save(config())
    repository = repository_module.SqlPlanRepository(tmp_path, engine=store.documents.engine)

    def corrupt(*args):
        raise ValueError("Control leaf checksum does not match")

    monkeypatch.setattr(repository, "controlled_entities", corrupt)
    runtime = DemandRuntime(store, plans=repository)
    assert runtime.control_days(datetime.fromisoformat("2026-10-27T12:00:00+00:00")) == {
        "household": ["*"],
    }
