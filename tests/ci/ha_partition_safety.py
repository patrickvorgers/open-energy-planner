"""Read native HA test sources once and identify operations with shared state."""

import ast


def source_functions(root):
    """Read the same top-level scenario snapshot for both HA isolation checks."""
    sources = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        module = ast.parse(path.read_text(encoding="utf-8"), filename=relative.as_posix())
        functions = tuple(
            statement
            for statement in module.body
            if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef)
        )
        sources.append((relative, functions))
    return sources


def _calls(function):
    """Collect calls in a top-level scenario, including its local async functions."""
    return (node for node in ast.walk(function) if isinstance(node, ast.Call))


def _uses_shared_app(call):
    """Recognize the remote helpers and explicit remote URL arguments used by HA scenarios."""
    if isinstance(call.func, ast.Name) and call.func.id in {"remote_reset", "remote_replan"}:
        return True
    return any(keyword.arg == "remote_url" for keyword in call.keywords)


def uses_shared_app(function):
    """Identify scenarios that must stay with every other remote mutator."""
    return any(_uses_shared_app(call) for call in _calls(function))


def _starts_energy(call):
    """Recognize the direct native Energy setup with its literal domain argument."""
    if not isinstance(call.func, ast.Name) or call.func.id != "async_setup_component":
        return False
    if len(call.args) < 2:
        return False
    component = call.args[1]
    return isinstance(component, ast.Constant) and component.value == "energy"


def energy_startup_calls(function):
    """Retain every direct Energy setup, including duplicates within a function."""
    return (call for call in _calls(function) if _starts_energy(call))
