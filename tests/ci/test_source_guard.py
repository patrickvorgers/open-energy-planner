"""Ownership guards can cache immutable checkout reads and still inspect live fixtures."""

import ast

from tests.ci import source_guard
from tests.ci.test_ci_ownership import lifecycle_dependencies
from tests.ci.test_import_boundaries import forbidden_integration_imports


def test_ast_ownership_inventory_reads_changed_fixtures(tmp_path, monkeypatch):
    """One cached checkout read survives repeated checks while rewritten fixtures stay live."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(source_guard, "_CHECKOUT_AREAS", (checkout,))
    original = checkout / "original.py"
    original.write_text("import allowed", encoding="utf-8")
    fixture = tmp_path / "fixture.py"
    fixture.write_text("import allowed", encoding="utf-8")

    snapshot = source_guard.read_python_source(original)
    tree = source_guard.python_tree(snapshot)
    assert source_guard.python_tree(source_guard.read_python_source(fixture)) is tree

    fixture.write_text("import open_energy_planner.lifecycle", encoding="utf-8")
    assert source_guard.read_python_source(original) is snapshot
    changed = source_guard.read_python_source(fixture)
    expected = ["open_energy_planner.lifecycle"]
    assert list(forbidden_integration_imports("fixture.py", changed)) == expected
    assert (
        lifecycle_dependencies(changed, "example.fixture", forbidden={"open_energy_planner"})
        == expected
    )
    assert ast.unparse(tree) == "import allowed"
