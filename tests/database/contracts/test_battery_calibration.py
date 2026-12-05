"""Durable measured calibration across every supported active database backend."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from open_energy_planner.installation.calibration_ledger import restore_ledger
from open_energy_planner.installation.model import Installation, InstalledBattery
from open_energy_planner.installation.storage import InstallationStore
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA
from tests.database.support.backends import BACKENDS


@pytest.fixture(params=BACKENDS, ids=[name for name, _ in BACKENDS])
def documents(request):
    """Use an isolated real schema for restart, rollback and bounded-ledger checks."""
    backend, url = request.param
    engine = create_engine("sqlite://" if backend == "sqlite" else url)
    SCHEMA.drop_all(engine)
    SCHEMA.create_all(engine)
    yield SqlDocuments(engine, "installation")
    SCHEMA.drop_all(engine)
    engine.dispose()


@pytest.mark.parametrize("foreign_pointer", [{}, "0" * 64, None])
def test_installation_restore_rejects_bad_pointer_or_changed_receipt(documents, foreign_pointer):
    """Keep invalid durable configuration evidence visible and preserve it on restart."""
    store = InstallationStore(documents)
    assert store.current is None and store.issue is None
    settings = Installation("sensor.grid", 4000, 4000)
    store.save(settings)
    name = f"{settings.version}.json"
    stored = documents.read(name)
    if foreign_pointer is None:
        stored["import_limit_w"] = 3000
        documents.write(name, stored)
    else:
        documents.write("current.json", foreign_pointer)

    restored = InstallationStore(documents)

    assert restored.current is None
    assert restored.issue == "installation_configuration_unreadable"
    pointer = settings.version if foreign_pointer is None else foreign_pointer
    assert documents.read("current.json") == pointer
    assert documents.read(name) == stored


def test_rolling_calibration_preserves_legacy_recovery_across_restart_until_measured_completion(
    documents, monkeypatch
):
    """Retry a rolling calibration without letting an old recovery anchor change the target."""
    battery = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        calibration_enabled=True,
        calibration_hold_hours=0.25,
    )
    settings = Installation("sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (battery,))
    store = InstallationStore(documents)
    store.save(settings)
    nominal = store.calibration.due_at(battery)
    start = nominal + timedelta(days=2)
    previous = start - timedelta(minutes=5)
    rows = {identity: dict(row) for identity, row in store.calibration.state.items()}
    rows["battery"]["recovery_window_started_at"] = previous.isoformat()
    rows["battery"]["observed_at"] = previous.isoformat()
    store.calibration.write(rows)
    store.calibration.install(rows)
    missed = SimpleNamespace(captured_at=start, readings=())
    write_document = documents.write

    def refuse_recovery(name, body):
        """Fail the secondary write after progress was written inside the transaction."""
        if name == "battery-calibration-recovery.json":
            raise OSError("Synthetic recovery write failure")
        write_document(name, body)

    with monkeypatch.context() as failures:
        failures.setattr(documents, "write", refuse_recovery)
        with pytest.raises(OSError, match="Synthetic recovery write failure"):
            store.observe(missed)

    assert (
        documents.read("battery-calibration.json")["batteries"]["battery"]["observed_at"]
        == previous.isoformat()
    )
    assert store.calibration.command_revision[0][-1] == previous.isoformat()
    store.observe(missed)
    legacy_rows = restore_ledger(documents.read("battery-calibration.json"))
    assert legacy_rows["battery"]["observed_at"] == start.isoformat()
    assert "recovery_window_started_at" not in legacy_rows["battery"]

    restored = InstallationStore(documents)
    later = start + timedelta(hours=5)
    restored.observe(SimpleNamespace(captured_at=later, readings=()))
    assert restored.calibration.due_at(battery) == nominal
    assert restored.calibration.directive(battery, later) == (True, None)
    assert restored.calibration.command_revision[0][-1] == previous.isoformat()

    for minute in (0, 5, 10, 15):
        captured_at = later + timedelta(minutes=minute + 1)
        readings = tuple(
            SimpleNamespace(
                key=f"battery.battery.{suffix}",
                entity_id=entity,
                value=value,
                unit=unit,
                timestamp_kind="ha_state",
                observed_at=captured_at,
            )
            for suffix, entity, value, unit in (
                ("soc", "sensor.soc", 100, "%"),
                ("power", "sensor.power", 0, "W"),
            )
        )
        restored.observe(SimpleNamespace(captured_at=captured_at, readings=readings))

    reopened = InstallationStore(documents)
    assert (
        reopened.calibration.document(battery, captured_at)["completed_at"]
        == captured_at.isoformat()
    )
    assert reopened.calibration.command_revision[0][-1] is None
    assert reopened.calibration.due_at(battery) == captured_at + timedelta(days=14)


def test_configure_restart_and_failed_write_preserve_calibration(documents, monkeypatch):
    """An enabled policy survives reopen. A failed replacement must preserve its prior settings and progress."""
    battery = InstalledBattery(
        "battery", "inv", "sensor.soc", "sensor.power", 2, 4000, 4000, calibration_enabled=True
    )
    settings = Installation("sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (battery,))
    store = InstallationStore(documents)
    store.save(settings)
    original = store.calibration.state.copy()
    restored = InstallationStore(documents)
    assert restored.current == settings
    assert restored.calibration.state == original
    saved = documents.write

    def refuse_ledger(name, value):
        """Fail after immutable settings are written but before the transaction can commit."""
        if name == "battery-calibration.json":
            raise OSError("Synthetic storage failure")
        return saved(name, value)

    monkeypatch.setattr(documents, "write", refuse_ledger)
    with pytest.raises(OSError):
        store.save(replace(settings, batteries=(replace(battery, calibration_hold_hours=4),)))
    assert store.current == settings
    assert store.calibration.state == original
    reopened = InstallationStore(documents)
    assert reopened.current == settings
    assert reopened.calibration.state == original


def _calibration_report(captured_at, *, soc=100, power=0):
    """Provide one normalized SoC and terminal power capture."""
    readings = tuple(
        SimpleNamespace(
            key=f"battery.battery.{key}",
            entity_id=entity,
            value=value,
            unit=unit,
            timestamp_kind="ha_state",
            observed_at=captured_at,
        )
        for key, entity, value, unit in (
            ("soc", "sensor.soc", soc, "%"),
            ("power", "sensor.power", power, "W"),
        )
    )
    return SimpleNamespace(captured_at=captured_at, readings=readings)


@pytest.mark.parametrize("restart_during_hold", [False, True])
def test_completed_hold_survives_restart_and_unrelated_edit(documents, restart_during_hold):
    """Real observations count once, remain independent of an immutable configuration hash and survive a grid edit."""
    battery = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        calibration_enabled=True,
        calibration_hold_hours=0.25,
    )
    settings = Installation("sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (battery,))
    store = InstallationStore(documents)
    store.save(settings)
    start = datetime.now(UTC)
    for minute in (0, 5, 10, 15):
        at = start + timedelta(minutes=minute)
        store.observe(_calibration_report(at, soc=100 if minute == 0 else 98))
        if restart_during_hold and minute == 5:
            store = InstallationStore(documents)
            progress = store.calibration.document(battery, start + timedelta(minutes=5))
            assert progress["status"] == "holding"
            assert progress["hold_until"] == (start + timedelta(minutes=15)).isoformat()
            assert progress["completed_at"] is None
    assert store.current.version == settings.version
    completed = (start + timedelta(minutes=15)).isoformat()
    assert store.calibration.state["battery"]["completed_at"] == completed
    store.save(replace(settings, import_limit_w=3000))
    restored = InstallationStore(documents)
    assert restored.calibration.state["battery"]["completed_at"] == completed
    assert restored.calibration.due_at(battery) == start + timedelta(minutes=15, days=14)


def test_natural_hold_completion_commits_both_ledgers_or_neither(documents, monkeypatch):
    """Preserve both records after a failed passive write and retry the measured end."""
    battery = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        calibration_enabled=True,
        calibration_hold_hours=0.25,
    )
    settings = Installation("sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (battery,))
    store = InstallationStore(documents)
    store.save(settings)
    started = datetime.now(UTC)
    for minute in (0, 5, 10, 15):
        store.observe(_calibration_report(started + timedelta(minutes=minute)))
    natural_start = started + timedelta(days=1)
    store.observe(_calibration_report(natural_start - timedelta(minutes=5), power=300))
    for minute in range(0, 35, 5):
        store.observe(_calibration_report(natural_start + timedelta(minutes=minute)))

    end = natural_start + timedelta(minutes=33)
    names = ("battery-calibration.json", "battery-calibration-natural.json")
    before = documents.read_many(names)
    write = documents.write

    def refuse_passive_write(name, value):
        """Fail after staging the legacy write but before the transaction can commit."""
        if name == "battery-calibration-natural.json":
            raise OSError("Synthetic passive storage failure")
        write(name, value)

    monkeypatch.setattr(documents, "write", refuse_passive_write)
    with pytest.raises(OSError, match="Synthetic passive storage failure"):
        store.observe(_calibration_report(end, power=300))

    assert documents.read_many(names) == before
    restarted = InstallationStore(documents)
    assert restarted.calibration.due_at(battery) == started + timedelta(minutes=15, days=14)

    monkeypatch.setattr(documents, "write", write)
    restarted.observe(_calibration_report(end, power=300))

    assert InstallationStore(documents).calibration.due_at(battery) == end + timedelta(days=14)


def test_missing_progress_requires_explicit_disable_before_reset(documents):
    """A missing enabled-battery row is a visible fault. Saving unrelated settings must not silently invent a fresh deadline."""
    battery = InstalledBattery(
        "battery", "inv", "sensor.soc", "sensor.power", 2, 4000, 4000, calibration_enabled=True
    )
    settings = Installation("sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (battery,))
    store = InstallationStore(documents)
    store.save(settings)
    documents.write("battery-calibration.json", {"schema": 1, "batteries": {}})
    restored = InstallationStore(documents)
    assert restored.current == settings
    assert restored.calibration.issue == "battery_calibration_unreadable"
    with pytest.raises(OSError):
        restored.save(replace(settings, import_limit_w=3000))
    restored.save(replace(settings, batteries=(replace(battery, calibration_enabled=False),)))
    assert restored.calibration.issue is None
    restored.save(settings)
    assert restored.calibration.state["battery"]["completed_at"] is None
