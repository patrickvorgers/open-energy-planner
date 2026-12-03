"""Prove the database partition hook preserves selection and reporting order."""

from types import SimpleNamespace

import pytest

from tests.database.support import contract_shard
from tests.database.support.backends import BACKENDS


def _case(nodeid, **parameters):
    """Provide one pytest-like item with the specified collection parameters."""
    return SimpleNamespace(nodeid=nodeid, callspec=SimpleNamespace(params=parameters))


@pytest.mark.parametrize("backend", BACKENDS, ids=[name for name, _ in BACKENDS])
def test_database_contract_hook_reports_removed_cases_in_collection_order(backend, monkeypatch):
    """Preserve retained order and report every removed case within its database owner."""
    selected_name = backend[0]
    other = ("postgresql", "synthetic-other-url") if selected_name == "sqlite" else ("sqlite", None)
    monkeypatch.setattr(contract_shard, "BACKENDS", (backend, other))
    removed = []
    config = SimpleNamespace(
        getoption=lambda _option: selected_name,
        hook=SimpleNamespace(pytest_deselected=lambda items: removed.extend(items)),
    )
    foreign_fixture = _case("foreign-fixture", store=other)
    selected_fixture = _case("selected-fixture", store=backend)
    shared = _case("shared")
    foreign_named = _case("foreign-named", backend=other[0])
    selected_named = _case("selected-named", backend=selected_name)
    items = [foreign_fixture, selected_fixture, shared, foreign_named, selected_named]
    contract_shard.pytest_collection_modifyitems(config, items)
    if selected_name == "sqlite":
        assert items == [selected_fixture, shared, selected_named]
        assert removed == [foreign_fixture, foreign_named]
    else:
        assert items == [selected_fixture, selected_named]
        assert removed == [foreign_fixture, shared, foreign_named]
