"""Archive family classification and conservative links share the document write."""

from sqlalchemy import select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENT_LINKS, DOCUMENT_METADATA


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
    expected = {}
    for namespace, name, family, extra in cases:
        SqlDocuments(engine, namespace).write(name, {**extra, "evidence": {target: True}})
        expected[namespace, name] = (family, identity if family else None)

    with engine.connect() as connection:
        metadata = {
            (row.namespace, row.name): (row.kind, row.identity)
            for row in connection.execute(select(DOCUMENT_METADATA))
            if (row.namespace, row.name) in expected
        }
        links = {
            (row.owner_namespace, row.owner_name, row.target_hash)
            for row in connection.execute(
                select(DOCUMENT_LINKS).where(DOCUMENT_LINKS.c.owner_kind == "document")
            )
            if (row.owner_namespace, row.owner_name) in expected
        }
    assert metadata == expected
    assert links == {(namespace, name, target) for namespace, name in expected}
