"""Forecast detail expiry preserves live evidence and commits its reference graph atomically."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle import document_retention
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.retention import collect_blocks, thin
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATIONS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    PLANS,
    VALUES,
)
from tests.database.support.document_retention import (
    archived,
    finish_index,
    seed_orphan_plan_values,
)
from tests.database.support.reference_links import LINK_ROWS

NOW = datetime(2026, 5, 1, 12, tzinfo=UTC)


def finish_collection(documents, now=NOW):
    """Allow parent-first collection to revisit lexical predecessors after removing their owners."""
    for _attempt in range(8):
        maintain_documents(documents, now)


def test_rewriting_a_pointer_preserves_first_storage_age_and_replaces_its_links(settlement):
    """A mutable pointer retains its age while only its new target remains protected after restart."""
    _runtime, _store, maintenance, engine, _plans = settlement
    demand = SqlDocuments(engine, "demand")
    first, second = "a" * 64, "b" * 64
    first_name = archived(demand, "forecast", first, {"version": first})
    second_name = archived(demand, "forecast", second, {"version": second})
    demand.write("current-model.json", {"reference": first})
    with engine.connect() as connection:
        original_age = connection.scalar(
            select(DOCUMENT_METADATA.c.created_at).where(
                DOCUMENT_METADATA.c.namespace == "demand",
                DOCUMENT_METADATA.c.name == "current-model.json",
            )
        )
    demand.write("current-model.json", {"reference": second})
    with engine.connect() as connection:
        assert (
            connection.scalar(
                select(DOCUMENT_METADATA.c.created_at).where(
                    DOCUMENT_METADATA.c.namespace == "demand",
                    DOCUMENT_METADATA.c.name == "current-model.json",
                )
            )
            == original_age
        )
    finish_index(maintenance)
    reopened = SqlDocuments(engine, "savings")
    finish_collection(reopened)
    assert not demand.exists(first_name)
    assert demand.read(second_name) == {"version": second}


def test_legacy_age_starts_at_indexing_and_exactly_thirty_days_is_not_expired(settlement):
    """An old embedded model date cannot shorten the full grace period of a newly indexed archive."""
    _runtime, _store, maintenance, engine, _plans = settlement
    identity = "c" * 64
    name = f"forecast-{identity}.json"
    value = {"version": identity, "issued_at": "2001-01-01T00:00:00+00:00"}
    with engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert().values(namespace="solar", name=name, payload=json.dumps(value))
        )
    finish_index(maintenance)
    solar = SqlDocuments(engine, "solar")
    with engine.connect() as connection:
        assert (
            connection.scalar(
                select(DOCUMENT_METADATA.c.created_at).where(
                    DOCUMENT_METADATA.c.namespace == "solar", DOCUMENT_METADATA.c.name == name
                )
            )
            == "2026-05-01T12:00:00.000000+00:00"
        )
    assert maintain_documents(maintenance, NOW + timedelta(days=30)) == 0
    assert solar.read(name) == value
    assert maintain_documents(maintenance, NOW + timedelta(days=30, microseconds=1)) == 1
    assert not solar.exists(name)


def test_incomplete_index_never_expires_a_target_whose_legacy_root_is_not_indexed(
    settlement, monkeypatch
):
    """Small resumable batches cannot delete a forecast before discovering a later daily-quality root."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    identity = "d" * 64
    name = archived(solar, "forecast", identity, {"version": identity})
    with engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert(),
            [
                {"namespace": "solar", "name": f"older-root-{index}.json", "payload": "{}"}
                for index in range(8)
            ]
            + [
                {
                    "namespace": "solar",
                    "name": "quality-day-2026-04-01.json",
                    "payload": json.dumps({"solar_evidence": {"version": identity}}),
                }
            ],
        )
    monkeypatch.setattr(document_retention, "REFERENCE_BACKFILL_BATCH_ROWS", 2)
    assert maintain_documents(maintenance, NOW) == 0
    assert maintenance.read("archive-retention.json")["stage"] == "documents"
    assert solar.exists(name)
    finish_index(maintenance)
    finish_collection(maintenance)
    assert solar.read(name) == {"version": identity}


def test_corrupt_legacy_document_rolls_back_the_whole_backfill_batch(settlement):
    """A valid earlier row cannot leave a partial index or advanced cursor when the next JSON is corrupt."""
    _runtime, _store, maintenance, engine, _plans = settlement
    with engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert(),
            [
                {"namespace": "solar", "name": "a-legacy.json", "payload": "{}"},
                {"namespace": "solar", "name": "b-legacy.json", "payload": "broken-json"},
            ],
        )
    with pytest.raises(ValueError):
        maintain_documents(maintenance, NOW)
    with engine.connect() as connection:
        assert (
            connection.scalar(
                select(DOCUMENT_METADATA.c.name).where(
                    DOCUMENT_METADATA.c.namespace == "solar",
                    DOCUMENT_METADATA.c.name == "a-legacy.json",
                )
            )
            is None
        )
    assert not maintenance.exists("archive-retention.json")


@pytest.mark.parametrize(
    "progress",
    [
        "not-a-progress-record",
        {"stage": "unknown", "after": None},
        {"stage": "complete", "after": "bad"},
        {"stage": "documents", "after": ["solar", ""]},
        {"stage": "values", "after": "g" * 64},
        {
            "stage": "complete",
            "after": ["not-expiring", "2026-03-30T12:00:00.000000+00:00", "solar", "future.json"],
        },
        {
            "stage": "complete",
            "after": ["forecast", "2026-03-30T12:00:00+00:00", "solar", "future.json"],
        },
        {
            "stage": "complete",
            "after": ["forecast", "2026-03-30T12:00:00.000000+01:00", "solar", "future.json"],
        },
    ],
)
def test_corrupt_progress_cannot_enable_expiry(settlement, progress):
    """An invalid phase or cursor remains an explicit failure while old forecast evidence survives."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    name = archived(solar, "forecast", "e" * 64, {"kwh": 0.25})
    maintenance.write("archive-retention.json", progress)
    with pytest.raises(ValueError, match="Invalid document retention"):
        maintain_documents(maintenance, NOW)
    assert solar.read(name) == {"kwh": 0.25}
    assert maintenance.read("archive-retention.json") == progress


def test_daily_model_quality_and_original_plan_roots_protect_their_recursive_evidence(settlement):
    """Current models, frozen quality and shared original-plan leaves retain exact old dependencies."""
    _runtime, _store, maintenance, engine, plans = settlement
    solar, demand = SqlDocuments(engine, "solar"), SqlDocuments(engine, "demand")
    first, alternative, parameters, daily, plan_forecast, orphan = (
        character * 64 for character in "abcdef"
    )
    first_name = archived(solar, "forecast", first, {"version": first, "alternative": alternative})
    alternative_name = archived(solar, "forecast", alternative, {"version": alternative})
    companion = archived(solar, "quality-candidates", first, {"forecasts": [first, alternative]})
    parameter_name = archived(demand, "model-parameters", parameters, {"coefficient": 0.375})
    daily_name = archived(demand, "daily-models", daily, {"model_parameters": parameters})
    plan_name = archived(solar, "forecast", plan_forecast, {"version": plan_forecast})
    orphan_name = archived(solar, "forecast", orphan, {"version": orphan})
    solar.write("quality-day-2026-04-01.json", {"solar_evidence": {"version": first}})
    demand.write("current-model.json", {"reference": daily})
    original = plans.get_plan("original-plan")
    plan = {**deepcopy(original), "plan_id": "retention-reference-plan"}
    plan["input_snapshot"]["solar_evidence"] = {"version": plan_forecast}
    plans.state["plan"] = plan
    plans.save()
    finish_index(maintenance)
    assert maintain_documents(maintenance, NOW) == 1
    assert not solar.exists(orphan_name)
    assert plans.get_plan(plan["plan_id"]) == plan
    assert all(solar.exists(name) for name in (first_name, alternative_name, companion, plan_name))
    assert demand.read(parameter_name) == {"coefficient": 0.375}
    assert demand.read(daily_name) == {"model_parameters": parameters}
    solar.delete("quality-day-2026-04-01.json")
    demand.delete("current-model.json")
    finish_collection(maintenance)
    assert all(not solar.exists(name) for name in (first_name, alternative_name, companion))
    assert not demand.exists(parameter_name) and not demand.exists(daily_name)
    assert solar.exists(plan_name)
    plans.state["plan"] = None
    plans.save()
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.update()
            .where(ACTIVATIONS.c.plan_id == plan["plan_id"])
            .values(plan_id=None)
        )
        connection.execute(PLANS.delete().where(PLANS.c.plan_id == plan["plan_id"]))
        for _round in range(4):
            collect_blocks(connection)
    finish_collection(maintenance)
    assert not solar.exists(plan_name)


def test_a_new_companion_protects_the_whole_old_forecast_family(settlement):
    """A 31-day forecast survives until its 29-day companion has also exceeded thirty days."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    identity = "a" * 64
    forecast = archived(solar, "forecast", identity, {"version": identity})
    companion = archived(
        solar, "quality-candidates", identity, {"forecasts": [identity]}, age_days=29
    )
    finish_index(maintenance)
    assert maintain_documents(maintenance, NOW) == 0
    assert maintain_documents(maintenance, NOW + timedelta(days=1)) == 0
    assert solar.exists(forecast) and solar.exists(companion)
    assert maintain_documents(maintenance, NOW + timedelta(days=1, microseconds=1)) == 2
    assert not solar.exists(forecast) and not solar.exists(companion)


def test_a_batch_never_deletes_more_than_128_documents_across_companion_families(settlement):
    """A 260-document archive expires through several resumable batches without splitting companions."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    names = []
    for index in range(130):
        identity = f"{index:064x}"
        names.append(archived(solar, "forecast", identity, {"version": identity}))
        names.append(archived(solar, "quality-candidates", identity, {"forecasts": [identity]}))
    finish_index(maintenance)
    removed = []
    for _round in range(8):
        deleted = maintain_documents(maintenance, NOW)
        assert 0 <= deleted <= 128
        removed.append(deleted)
        with engine.connect() as connection:
            remaining = set(
                connection.scalars(select(DOCUMENTS.c.name).where(DOCUMENTS.c.namespace == "solar"))
            )
        assert all(
            (forecast in remaining) == (companion in remaining)
            for forecast, companion in zip(names[::2], names[1::2], strict=True)
        )
    assert removed[0] > 0 and sum(removed) == 260
    assert not remaining


def test_cross_family_cycles_are_retained_and_old_assessment_chains_can_be_collected(settlement):
    """Conservative cyclic ownership never loses data while obsolete pointer-to-assessment chains expire."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    first, second, pointer, assessment, fit = (character * 64 for character in "abcde")
    first_name = archived(solar, "forecast", first, {"other": second})
    second_name = archived(solar, "forecast", second, {"other": first})
    obsolete = [
        archived(solar, "historical-assessment-current", pointer, assessment),
        archived(solar, "historical-assessment", assessment, {"training_reference": fit}),
        archived(solar, "historical-fit", fit, {"mae_kwh": 0.125}),
    ]
    finish_index(maintenance)
    finish_collection(maintenance)
    assert solar.read(first_name) == {"other": second}
    assert solar.read(second_name) == {"other": first}
    assert all(not solar.exists(name) for name in obsolete)


def test_removed_family_releases_the_next_family_in_the_same_batch(settlement):
    """Later expiry checks ignore links from an owner whose body was removed in this pass."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    first_identity, second_identity = "a" * 64, "b" * 64
    first = archived(solar, "forecast", first_identity, {"input": second_identity})
    second = archived(solar, "forecast", second_identity, {"estimate": 0.5})
    finish_index(maintenance)

    assert maintain_documents(maintenance, NOW) == 2
    assert not solar.exists(first)
    assert not solar.exists(second)


def test_same_hash_in_other_namespace_remains_an_external_owner_until_removed(settlement):
    """The solar document protects demand despite sharing its hash; the next page can remove demand."""
    _runtime, _store, maintenance, engine, _plans = settlement
    demand, solar = SqlDocuments(engine, "demand"), SqlDocuments(engine, "solar")
    identity = "f" * 64
    demand_name = archived(demand, "forecast", identity, {"kwh": 0.125})
    solar_name = archived(solar, "forecast", identity, {"version": identity})
    finish_index(maintenance)

    assert maintain_documents(maintenance, NOW) == 1
    assert demand.read(demand_name) == {"kwh": 0.125}
    assert not solar.exists(solar_name)
    assert maintain_documents(maintenance, NOW) == 1
    assert not demand.exists(demand_name)


def test_interrupted_family_deletion_rolls_back_documents_links_metadata_and_cursor(settlement):
    """A failure after deleting the body cannot publish a missing forecast or a partially removed index."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    identity = "f" * 64
    name = archived(solar, "forecast", identity, {"version": identity, "kwh": 0.375})
    finish_index(maintenance)
    before = maintenance.read("archive-retention.json")

    def interrupt_metadata_delete(_connection, _cursor, statement, _parameters, _context, _many):
        """Interrupt the actual family transaction after body/link deletion but before metadata commits."""
        if statement.lstrip().upper().startswith("DELETE") and "oep_document_metadata" in statement:
            raise RuntimeError("Synthetic interrupted family deletion")

    event.listen(engine, "before_cursor_execute", interrupt_metadata_delete)
    try:
        with pytest.raises(RuntimeError, match="Synthetic interrupted family deletion"):
            maintain_documents(maintenance, NOW)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt_metadata_delete)
    assert solar.read(name) == {"version": identity, "kwh": 0.375}
    assert maintenance.read("archive-retention.json") == before
    with engine.connect() as connection:
        assert (
            connection.scalar(
                select(DOCUMENT_METADATA.c.name).where(
                    DOCUMENT_METADATA.c.namespace == "solar", DOCUMENT_METADATA.c.name == name
                )
            )
            == name
        )
        assert (
            connection.scalar(
                select(LINK_ROWS.c.target_hash).where(
                    LINK_ROWS.c.owner_kind == "document",
                    LINK_ROWS.c.owner_namespace == "solar",
                    LINK_ROWS.c.owner_name == name,
                )
            )
            == identity
        )
    assert maintain_documents(maintenance, NOW) == 1


def test_expiry_cursor_resumes_across_kinds_ages_and_namespaces(settlement):
    """Every backend seeks past a protected full page and reaches older rows in another namespace and kind."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar, demand = SqlDocuments(engine, "solar"), SqlDocuments(engine, "demand")
    protected = []
    for index in range(128):
        identity = f"{index:064x}"
        protected.append(identity)
        archived(demand, "forecast", identity, {"version": identity}, age_days=33)
    root = "quality-day-frozen.json"
    demand.write(root, {"references": protected})
    next_name = archived(demand, "forecast", "a" * 64, {"kwh": 0.125}, age_days=33)
    next_namespace = archived(solar, "forecast", "b" * 64, {"kwh": 0.125}, age_days=33)
    solar_name = archived(solar, "forecast", "c" * 64, {"kwh": 0.25}, age_days=32)
    other_kind = archived(demand, "model-parameters", "d" * 64, {"coefficient": 0.375})
    young = archived(demand, "forecast", "e" * 64, {"kwh": 0.5}, age_days=29)
    finish_index(maintenance)
    assert maintain_documents(maintenance, NOW) == 0
    cursor = maintenance.read("archive-retention.json")["after"]
    assert cursor[0] == "forecast" and len(cursor) == 4
    reopened = SqlDocuments(engine, "savings")
    assert maintain_documents(reopened, NOW) == 4
    assert not demand.exists(next_name) and not solar.exists(next_namespace)
    assert not solar.exists(solar_name) and not demand.exists(other_kind)
    assert demand.exists(young)
    assert all(demand.exists(f"forecast-{identity}.json") for identity in protected)
    demand.delete(root)
    assert maintain_documents(reopened, NOW) == 128


@pytest.mark.parametrize("local_now", ["2026-04-15T12:00:00", "2026-11-15T12:00:00"])
def test_exact_thirty_elapsed_days_survives_both_dst_transitions(settlement, local_now):
    """Thirty elapsed UTC days retain the boundary through spring and autumn clock changes."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    now = datetime.fromisoformat(local_now).replace(tzinfo=ZoneInfo("Europe/Amsterdam"))
    cutoff = now.astimezone(UTC) - timedelta(days=30)
    boundary = archived(solar, "forecast", "a" * 64, {"kwh": 0.25})
    older = archived(solar, "forecast", "b" * 64, {"kwh": 0.5})
    with engine.begin() as connection:
        for name, age in ((boundary, cutoff), (older, cutoff - timedelta(microseconds=1))):
            connection.execute(
                DOCUMENT_METADATA.update()
                .where(DOCUMENT_METADATA.c.namespace == "solar", DOCUMENT_METADATA.c.name == name)
                .values(created_at=age.isoformat(timespec="microseconds"))
            )
    finish_index(maintenance, now)
    assert maintain_documents(maintenance, now) == 1
    assert solar.exists(boundary) and not solar.exists(older)
    assert maintain_documents(maintenance, now + timedelta(microseconds=1)) == 1
    assert not solar.exists(boundary)


def test_new_original_plan_after_finished_backfill_immediately_protects_forecast(settlement):
    """The ordinary plan save hook publishes new reference links after one-time backfill is complete."""
    _runtime, _store, maintenance, engine, plans = settlement
    solar = SqlDocuments(engine, "solar")
    protected, orphan = "c" * 64, "d" * 64
    protected_name = archived(solar, "forecast", protected, {"version": protected})
    orphan_name = archived(solar, "forecast", orphan, {"version": orphan})
    finish_index(maintenance)
    original = plans.get_plan("original-plan")
    plan = {**deepcopy(original), "plan_id": "saved-after-reference-backfill"}
    plan["input_snapshot"]["solar_evidence"] = {"version": protected}
    plans.state["plan"] = plan
    plans.save()
    assert maintain_documents(maintenance, NOW) == 1
    assert plans.get_plan(plan["plan_id"]) == plan
    assert solar.exists(protected_name) and not solar.exists(orphan_name)


def test_plan_thinning_releases_only_superseded_forecast_roots(settlement):
    """An hourly anchor retains its forecast after thinning releases the superseded plan's root."""
    _runtime, _store, maintenance, engine, plans = settlement
    solar = SqlDocuments(engine, "solar")
    anchor_ref, replaced_ref = "8" * 64, "9" * 64
    anchor_forecast = archived(solar, "forecast", anchor_ref, {"version": anchor_ref, "kwh": 1})
    replaced_forecast = archived(
        solar, "forecast", replaced_ref, {"version": replaced_ref, "kwh": 2}
    )
    original = plans.get_plan("original-plan")
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    anchor_start = now - timedelta(days=7)
    for identity, generated_at, reference in (
        ("hourly-anchor", anchor_start, anchor_ref),
        ("hourly-replaced", anchor_start + timedelta(minutes=10), replaced_ref),
        ("recent-active", now, None),
    ):
        plan = {
            **deepcopy(original),
            "plan_id": identity,
            "generated_at": generated_at.isoformat(),
        }
        if reference is not None:
            plan["input_snapshot"]["solar_evidence"] = {"version": reference}
        plans.state["plan"] = plan
        plans.save()
    before = {
        identity: plans.get_plan(identity) for identity in ("hourly-anchor", "hourly-replaced")
    }
    finish_index(maintenance)
    assert maintain_documents(maintenance, now) == 0

    assert thin(plans, maintenance, now, "UTC") == 1
    finish_collection(SqlDocuments(engine, "savings"), now)

    assert plans.get_plan("hourly-anchor") == before["hourly-anchor"]
    assert plans.get_plan("hourly-replaced") is None
    for identity, plan in before.items():
        expected = {
            key: value for key, value in plan["input_snapshot"].items() if key != "solar_evidence"
        }
        assert plans.get_context(identity)["input_snapshot"] == expected
    assert solar.read(anchor_forecast) == {"version": anchor_ref, "kwh": 1}
    assert not solar.exists(replaced_forecast)


def test_leaf_collection_rolls_back_links_and_keeps_shared_targets(settlement):
    """Collect at most one leaf page, preserving incoming references and rolling back as a unit."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    shared, orphan = "a" * 64, "b" * 64
    solar.write("current-model.json", {"reference": shared})
    identities = seed_orphan_plan_values(engine, 129, [shared, orphan])

    def fail_link_removal(_connection, _cursor, statement, _parameters, _context, _many):
        """Interrupt collection after the selected value rows and their owner edges were removed."""
        if " ".join(statement.upper().split()).startswith("DELETE FROM OEP_DOCUMENT_LINK_TARGETS"):
            raise RuntimeError("interrupted reference collection")

    event.listen(engine, "before_cursor_execute", fail_link_removal)
    try:
        with (
            pytest.raises(RuntimeError, match="interrupted reference collection"),
            maintenance.transaction(),
        ):
            collect_blocks(maintenance.pending.connection)
    finally:
        event.remove(engine, "before_cursor_execute", fail_link_removal)

    links = select(LINK_ROWS.c.owner_name, LINK_ROWS.c.target_hash).where(
        LINK_ROWS.c.owner_kind == "value"
    )
    with engine.connect() as connection:
        assert set(
            connection.scalars(select(VALUES.c.digest).where(VALUES.c.digest.in_(identities)))
        ) == set(identities)
        assert set(connection.execute(links)) == {
            (identity, reference) for identity in identities for reference in (shared, orphan)
        }

    with maintenance.transaction():
        assert collect_blocks(maintenance.pending.connection) == 128
    with engine.connect() as connection:
        assert set(connection.execute(links)) == {
            (identities[-1], shared),
            (identities[-1], orphan),
        }

    with maintenance.transaction():
        assert collect_blocks(maintenance.pending.connection) == 1
    with engine.connect() as connection:
        assert connection.execute(links).all() == []
        assert set(connection.scalars(select(LINK_ROWS.c.target_hash))) == {shared}
