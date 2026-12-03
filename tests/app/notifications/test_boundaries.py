"""Keep the generic notification owner independent from product domains and persistent stores."""

import ast
import sys
from importlib.util import resolve_name
from pathlib import Path


def _import_names(statement, package):
    """Expose the absolute target of each supported Python import form."""
    if isinstance(statement, ast.Import):
        return (alias.name for alias in statement.names)
    if isinstance(statement, ast.ImportFrom):
        if statement.level:
            relative = "." * statement.level + (statement.module or "")
            return (resolve_name(relative, package),)
        return (statement.module,)
    return ()


def _imported_modules(path, package):
    """Read each source module once and include imports at every AST depth."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return (module for statement in ast.walk(tree) for module in _import_names(statement, package))


def _allowed_import(module, namespace, path):
    """Admit only notification modules, standard library and the designated HTTP adapter."""
    return (
        module == namespace
        or module.startswith(namespace + ".")
        or module.split(".")[0] in sys.stdlib_module_names
        or (module == "aiohttp" and path.name == "api.py")
    )


def test_notification_core_imports_only_its_contract_standard_library_and_http_adapter():
    """Directory ownership cannot conceal domain, solver, HA or database dependencies."""
    root = Path(__file__).resolve().parents[3] / "src/open_energy_planner/notifications"
    namespace = "open_energy_planner.notifications"
    for path in root.rglob("*.py"):
        package = ".".join((namespace, *path.relative_to(root).parent.parts))
        for module in _imported_modules(path, package):
            assert _allowed_import(module, namespace, path), (path, module)
