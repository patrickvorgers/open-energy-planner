"""Select database contracts after parametrizing against the complete backend matrix."""

import pytest

from tests.database.support.backends import BACKENDS


def pytest_addoption(parser):
    """Require one explicit contract backend when loading this plugin."""
    parser.addoption("--contract-backend", choices=tuple(dict(BACKENDS)), required=True)


def _configured_pair_backend(value, configured):
    """Recognize a fixture's exact configured backend/URL parameter."""
    if not isinstance(value, tuple) or len(value) != 2:
        return None
    name = value[0]
    if not isinstance(name, str) or name not in configured:
        return None
    return name if value == (name, configured[name]) else None


def _backend_for_case(item, configured):
    """Keep ambiguous cross-backend cases outside the individual contract shards."""
    parameters = getattr(getattr(item, "callspec", None), "params", {})
    backends = {
        backend
        for value in parameters.values()
        if (backend := _configured_pair_backend(value, configured)) is not None
    }
    named_backend = parameters.get("backend")
    if isinstance(named_backend, str) and named_backend in configured:
        backends.add(named_backend)
    if len(backends) > 1:
        raise pytest.UsageError(f"Cross-backend contract belongs in migrations: {item.nodeid}")
    return next(iter(backends), "sqlite")


def pytest_collection_modifyitems(config, items):
    """Run backend-specific cases once and assign shared contracts to SQLite."""
    selected_backend = config.getoption("--contract-backend")
    configured = dict(BACKENDS)
    selected, deselected = [], []
    for item in items:
        backend = _backend_for_case(item, configured)
        (selected if backend == selected_backend else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
