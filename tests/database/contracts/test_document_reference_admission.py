"""Archive family classification and conservative links share the document write."""

from sqlalchemy import event, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.document_references import (
    VALUE_REFERENCE_BATCH_ROWS,
)
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_METADATA,
    DOCUMENTS,
)
from open_energy_planner.storage.document_reference import DocumentReference, versioned_document
from tests.database.support.document_retention import NOW, archived
from tests.database.support.document_retention import metadata_key as document_metadata_key
from tests.database.support.reference_links import LINK_ROWS, OWNERS, TARGETS


def test_reference_index_admits_only_exact_families_without_losing_evidence_links(settlement):
    """Store similar names and keep links even when their owners are exempt from automatic expiry."""
    _runtime, _store, _maintenance, engine, _plans = settlement
    identity = "a" * 64
    target = "e" * 64
    cases = [
        ("solar", f"historical-assessment-{identity}.json", "historical-assessment", {}),
        (
            "solar",
            f"historical-assessment-current-{identity}.json",
            "historical-assessment-current",
            {},
        ),
        ("demand", f"daily-models-{identity}.json", "daily-models", {}),
        ("demand", f"daily-models-{'b' * 64}.json", None, {"native": {"model_json": "{}"}}),
        ("solar", f"forecast-{identity.upper()}.json", None, {}),
        ("solar", f"forecast-{identity}0.json", None, {}),
        ("solar", f"forecast-{identity}.JSON", None, {}),
        ("solar", f"unknown-forecast-{identity}.json", None, {}),
        ("bonus-counters", f"forecast-{identity}.json", None, {}),
    ]
    expected = {
        (namespace, name): (family, identity if family else None)
        for namespace, name, family, _extra in cases
    }

    def case_values(namespace):
        """Build the stored values for one namespace without per-document archive calls."""
        return {
            name: {**extra, "evidence": {target: True}}
            for case_namespace, name, _family, extra in cases
            if case_namespace == namespace
        }

    SqlDocuments(engine, "solar").ensure_unchanged(case_values("solar"))
    SqlDocuments(engine, "demand").ensure_unchanged(case_values("demand"))
    SqlDocuments(engine, "bonus-counters").ensure_unchanged(case_values("bonus-counters"))

    with engine.connect() as connection:
        metadata = {
            (row.namespace, row.name): (row.kind, row.identity)
            for row in connection.execute(
                select(DOCUMENT_METADATA, DOCUMENTS.c.namespace, DOCUMENTS.c.name).select_from(
                    DOCUMENT_METADATA.join(DOCUMENTS)
                )
            )
            if (row.namespace, row.name) in expected
        }
        links = {
            (row.owner_namespace, row.owner_name, row.target_hash)
            for row in connection.execute(
                select(LINK_ROWS).where(LINK_ROWS.c.owner_kind == "document")
            )
            if (row.owner_namespace, row.owner_name) in expected
        }
    assert metadata == expected
    assert links == set()


def test_written_family_tags_drive_expiry_without_deleting_outgoing_roots(settlement):
    """Expire the admitted orphan and retain an ambiguous name protecting another old family."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    orphan_identity, protected_identity = "a" * 64, "b" * 64
    orphan = archived(solar, "historical-assessment-current", orphan_identity, {"input": "c" * 64})
    protected_value = {"assessment": "retained"}
    protected = archived(solar, "historical-assessment", protected_identity, protected_value)
    root_value = {"evidence": {protected_identity: True}}
    target = DocumentReference("solar", protected)
    root = archived(
        solar,
        "historical-assessment-current-extra",
        "d" * 64,
        root_value,
        references=(target, target),
    )

    with engine.connect() as connection:
        before = {
            row.name: (row.kind, row.identity)
            for row in connection.execute(
                select(DOCUMENT_METADATA, DOCUMENTS.c.namespace, DOCUMENTS.c.name)
                .select_from(DOCUMENT_METADATA.join(DOCUMENTS))
                .where(document_metadata_key(namespace="solar"))
            )
        }
    assert before == {
        orphan: ("historical-assessment-current", orphan_identity),
        protected: ("historical-assessment", protected_identity),
        root: (None, None),
    }

    assert maintain_documents(maintenance, NOW) == 1
    assert not solar.exists(orphan)
    assert solar.read(protected) == protected_value
    assert solar.read(root) == root_value
    with engine.connect() as connection:
        assert set(
            connection.scalars(
                select(DOCUMENTS.c.name)
                .select_from(DOCUMENT_METADATA.join(DOCUMENTS))
                .where(document_metadata_key(namespace="solar"))
            )
        ) == {protected, root}
        assert connection.execute(
            select(LINK_ROWS.c.owner_name, LINK_ROWS.c.target_hash).where(
                LINK_ROWS.c.owner_namespace == "solar"
            )
        ).all() == [(root, target.index_key())]
        assert set(connection.scalars(select(DOCUMENT_LINK_TARGETS.c.target_hash))) == {
            target.index_key()
        }


def test_reference_dictionaries_reuse_and_release_signed_64_bit_ids(settlement):
    """Continue above 32-bit IDs and remove a shared target only after its last owner."""
    _runtime, _store, _maintenance, engine, _plans = settlement
    documents = SqlDocuments(engine, "solar")
    first_id = 2**31
    shared = versioned_document("solar", "forecast", "e" * 64)
    second = versioned_document("solar", "forecast", "f" * 64)
    shared_hash = shared.index_key()
    documents.write("first", {})
    with engine.begin() as connection:
        first_document = connection.scalar(
            select(DOCUMENTS.c.id).where(DOCUMENTS.c.name == "first")
        )
        connection.execute(OWNERS.insert().values(id=first_id, document_id=first_document))
        connection.execute(TARGETS.insert().values(id=first_id, target_hash=shared_hash))

    documents.write("first", {"hash": shared_hash}, references=(shared,))
    documents.write(
        "second", {"references": [shared.name, second.name]}, references=(shared, second)
    )
    with engine.connect() as connection:
        assert set(connection.execute(select(LINK_ROWS.c.owner_id, LINK_ROWS.c.target_id))) == {
            (first_id, first_id),
            (first_id + 1, first_id),
            (first_id + 1, first_id + 1),
        }

    documents.delete("first")
    with engine.connect() as connection:
        assert set(connection.scalars(select(TARGETS.c.id))) == {first_id, first_id + 1}

    documents.delete("second")
    with engine.connect() as connection:
        assert connection.execute(select(OWNERS)).all() == []
        assert connection.execute(select(TARGETS)).all() == []


def test_new_references_allocate_once_across_bounded_insert_batches(settlement):
    """Reuse an existing target and reserve new IDs above the live range with one MAX lookup."""
    _runtime, _store, _maintenance, engine, _plans = settlement
    documents = SqlDocuments(engine, "solar")
    shared = versioned_document("solar", "forecast", "a" * 64)
    references = [
        versioned_document("solar", "forecast", f"{index:064x}")
        for index in range(2 * VALUE_REFERENCE_BATCH_ROWS + 1)
    ]
    documents.write("other-owner", {}, references=(shared,))
    allocations, insert_sizes = [], []

    def count_target_writes(statement, parameters, executemany, **_unused):
        """Observe actual target lookups and insert packet sizes at the DBAPI boundary."""
        normalized = " ".join(statement.upper().split())
        if normalized.startswith("SELECT MAX(OEP_DOCUMENT_LINK_TARGETS.ID)"):
            allocations.append(normalized)
        if normalized.startswith("INSERT INTO OEP_DOCUMENT_LINK_TARGETS"):
            insert_sizes.append(len(parameters) if executemany else 1)

    event.listen(engine, "before_cursor_execute", count_target_writes, named=True)
    try:
        documents.write("multi-page-owner", {}, references=(*references, shared))
    finally:
        event.remove(engine, "before_cursor_execute", count_target_writes)

    assert len(allocations) == 1
    assert insert_sizes == [VALUE_REFERENCE_BATCH_ROWS, VALUE_REFERENCE_BATCH_ROWS, 1]
    with engine.connect() as connection:
        edges = connection.execute(
            select(LINK_ROWS.c.target_hash).where(LINK_ROWS.c.owner_name == "multi-page-owner")
        )
        assert set(edges.scalars()) == {
            reference.index_key() for reference in (*references, shared)
        }
