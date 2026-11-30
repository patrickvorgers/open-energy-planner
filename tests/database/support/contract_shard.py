"""Select database contracts after parametrizing against the complete backend matrix."""

import pytest

from tests.database.support.backends import BACKENDS


def pytest_addoption(parser):
    """Require one explicit contract backend when loading this plugin."""
    parser.addoption("--contract-backend", choices=tuple(dict(BACKENDS)), required=True)


def pytest_collection_modifyitems(config, items):
    """Run backend-specific cases once and assign shared contracts to SQLite."""
    selected_backend = config.getoption("--contract-backend")
    configured = dict(BACKENDS)
    selected = []
    deselected = []
    for item in items:
        parameters = getattr(getattr(item, "callspec", None), "params", {})
        backends = {
            value[0]
            for value in parameters.values()
            if isinstance(value, tuple)
            and len(value) == 2
            and isinstance(value[0], str)
            and value[0] in configured
            and value == (value[0], configured[value[0]])
        }
        named_backend = parameters.get("backend")
        if isinstance(named_backend, str) and named_backend in configured:
            backends.add(named_backend)
        if len(backends) > 1:
            raise pytest.UsageError(f"Cross-backend contract belongs in migrations: {item.nodeid}")
        backend = next(iter(backends), "sqlite")
        (selected if backend == selected_backend else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
