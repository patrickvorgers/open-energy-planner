"""Keep ordinary domain/provisioning code outside direct Supervisor lifecycle control."""

import ast
import importlib.util
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest

from script.ci.ci_scope import (
    CALCULATION_DIRECTORIES,
    DOMAIN_DIRECTORIES,
    NATIVE_SOLVER_DIRECTORIES,
    PROOF_CI_FILES,
    path_profile,
    selected_suites,
)
from tests.ci.source_guard import python_sources, python_tree

ROOT = Path(__file__).resolve().parents[2]
READ_ONLY_FORBIDDEN_ATTRIBUTES = frozenset(
    {
        "insert",
        "update",
        "delete",
        "create",
        "drop",
        "create_all",
        "drop_all",
        "exec_driver_sql",
        "executemany",
        "executescript",
        "cursor",
        "raw_connection",
        "get_raw_connection",
        "driver_connection",
        "connection",
        "commit",
        "rollback",
        "begin",
        "begin_nested",
        "begin_twophase",
        "into",
        "write",
    }
)
LIFECYCLE_MODULES = {
    "open_energy_planner.app",
    "open_energy_planner.live_inputs",
    "homeassistant",
    "custom_components",
    "open_energy_planner.supervisor",
    "open_energy_planner.discovery",
    "open_energy_planner.ingress",
    "open_energy_planner.pairing",
    "open_energy_planner.runtime",
    "script.runtime",
    "script.supervisor",
    "script.supervisor.provision_supervisor",
    "script.supervisor.supervisor_smoke",
    "script.supervisor.check_supervisor",
    "script.supervisor.dev",
}


CALCULATION_FORBIDDEN_MODULES = LIFECYCLE_MODULES | {
    "aiohttp",
    "homeassistant",
    "sqlalchemy",
    "sqlite3",
    "psycopg",
    "psycopg2",
    "pymysql",
    "mysql.connector",
    "script",
    "requests",
    "httpx",
    "importlib",
    "__import__",
    "eval",
    "exec",
    "open",
    "builtins",
    "os",
    "io",
    "pathlib",
    "socket",
    "subprocess",
}


NATIVE_SOLVER_FORBIDDEN_MODULES = (CALCULATION_FORBIDDEN_MODULES - {"highspy"}) | {
    "open_energy_planner.storage",
    "open_energy_planner.home_assistant",
    "open_energy_planner.frontend",
}


# Only reviewed exports may cross into owners with conservative CI coverage.
PROOF_CAPABILITIES = {
    "hashlib": {"sha256"},
    "script.ci.proof_git": {
        "VerificationError",
        "sha",
        "fetch_pr_history",
        "introduced_commits",
        "base_test_only_profile",
        "checkout_tree",
        "merged_tree",
        "immutable_test_sources",
        "immutable_blob",
        "raw_changes",
    },
    "script.ci.ci_scope": {"matrix_profile", "select_profile", "selected_suites"},
    "subprocess": {"CalledProcessError", "SubprocessError"},
    "pytest": {"hookimpl"},
    "pathlib": {"Path", "PurePosixPath"},
    "os": {"environ"},
    "sys": {"exit", "path", "stderr", "stdout"},
}
PROOF_STDLIB = {
    "argparse",
    "ast",
    "dataclasses",
    "datetime",
    "http",
    "json",
    "pathlib",
    "re",
    "sys",
    "urllib",
    "xml",
}
PROOF_DYNAMIC_NAMES = {
    "__import__",
    "eval",
    "exec",
    "compile",
    "getattr",
    "setattr",
    "globals",
    "locals",
    "vars",
    "modules",
    "load_module",
    "exec_module",
    "os",
    "_os",
    "_sys",
    "subprocess",
    "importlib",
}
PROOF_EXECUTION_ATTRIBUTES = PROOF_DYNAMIC_NAMES | {
    "system",
    "popen",
    "spawn",
    "fork",
    "execv",
    "execve",
    "execl",
    "execlp",
    "execvp",
    "posix_spawn",
    "startfile",
    "run",
    "Popen",
    "check_call",
    "check_output",
    "connect",
    "cursor",
    "execute",
}


def _execute_statement(node, tree):
    """Return the first argument of the direct call owning this execution access."""
    for candidate in ast.walk(tree):
        if isinstance(candidate, ast.Call) and candidate.func is node:
            return candidate.args[0] if candidate.args else None
    return None


def _reviewed_select_names(tree):
    """Collect exactly the local bindings of SQLAlchemy's reviewed read constructor."""
    return {
        alias.asname or alias.name
        for imported in ast.walk(tree)
        if isinstance(imported, ast.ImportFrom) and imported.module == "sqlalchemy"
        for alias in imported.names
        if alias.name == "select"
    }


def unreviewed_query_execution(node, tree):
    """Permit execute access only as a direct call with a reviewed inline Select expression."""
    if not isinstance(node, ast.Attribute) or node.attr != "execute":
        return False
    statement = _execute_statement(node, tree)
    while isinstance(statement, ast.Call) and isinstance(statement.func, ast.Attribute):
        statement = statement.func.value
    if not isinstance(statement, ast.Call) or not isinstance(statement.func, ast.Name):
        return True
    return statement.func.id not in _reviewed_select_names(tree)


@dataclass(frozen=True)
class _OwnershipPolicy:
    """Keep the same capabilities and forbidden owners across one dependency traversal."""

    forbidden: set[str] | frozenset[str]
    ingress_reader: bool
    diagnostics_reader: bool
    environment_reader: bool
    query_reader: bool
    proof_reader: bool

    def reviewed_import(self, base):
        """Return the sole reviewed import for an enabled reader capability."""
        if base == "open_energy_planner.ingress" and self.ingress_reader:
            return "prefix"
        if base == "os" and self.environment_reader:
            return "environ"
        if base == "sqlalchemy" and self.query_reader:
            return "select"
        return None

    def rejects_owner(self, name):
        """Apply the exact module and descended-owner restriction."""
        return any(name == owner or name.startswith(owner + ".") for owner in self.forbidden)

    def rejects_access(self, name):
        """Distinguish permitted diagnostics reads from platform startup dependencies."""
        diagnostics = "open_energy_planner.runtime.diagnostics"
        if self.diagnostics_reader and (name == diagnostics or name.startswith(diagnostics + ".")):
            return False
        return self.rejects_owner(name)


def _import_base(node, module):
    """Resolve relative imported names without importing Python modules."""
    base = node.module or ""
    if node.level:
        return importlib.util.resolve_name("." * node.level + base, module.rpartition(".")[0])
    return base


def _raw_sql_call(node, policy):
    """Recognize explicitly blocked SQL text and direct literal execution."""
    if not isinstance(node.func, ast.Attribute):
        return False
    if "sqlalchemy" not in policy.forbidden and "sqlalchemy.text" not in policy.forbidden:
        return False
    if node.func.attr == "text":
        return True
    if node.func.attr != "execute" or not node.args:
        return False
    statement = node.args[0]
    return isinstance(statement, ast.Constant) and isinstance(statement.value, str)


def _from_import_access(node, module, policy):
    """Expand imports unless every requested binding is the reviewed reader."""
    base = _import_base(node, module)
    reviewed = policy.reviewed_import(base)
    if reviewed is not None and all(alias.name == reviewed for alias in node.names):
        return base, []
    return base, [base, *(base + "." + alias.name for alias in node.names)]


def _direct_call_access(node, policy):
    """Recognize forbidden direct call names and literal SQL access."""
    if isinstance(node.func, ast.Name) and node.func.id in policy.forbidden:
        return [node.func.id]
    return ["sqlalchemy.text"] if _raw_sql_call(node, policy) else []


def _node_access(node, tree, module, policy):
    """Return the import base and the names reached by one syntax-tree node."""
    if isinstance(node, ast.Import):
        return None, [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        return _from_import_access(node, module, policy)
    if isinstance(node, ast.Call):
        return None, _direct_call_access(node, policy)
    if policy.query_reader and unreviewed_query_execution(node, tree):
        return None, ["sqlalchemy.text"]
    if isinstance(node, ast.Attribute) and node.attr in policy.forbidden:
        return None, [node.attr]
    return None, []


def _reviewed_metadata_import(base, name, sources):
    """Recognize standard-library and reachable local imports for a proof owner."""
    if name.split(".")[0] in PROOF_STDLIB:
        return True
    return (name if base is None else base) in sources


def _execution_attribute(name):
    """Reject capable attributes even when they are accessed through an alias."""
    if name in PROOF_EXECUTION_ATTRIBUTES or name.startswith(("exec", "spawn", "popen", "fork")):
        return True
    return name.startswith("__") and name != "__init__"


def _platform_endpoint(node):
    """Identify a literal platform socket or credential boundary in parsed source."""
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return None
    if node.value in {"SUPERVISOR_TOKEN", "SUPERVISOR_SOCKET", "supervisor/api"}:
        return node.value
    return node.value if node.value.startswith("http://supervisor") else None


def _access_name(value):
    """Treat aliases of SQLAlchemy text as the same blocked raw SQL capability."""
    if value.startswith("sqlalchemy.") and value.endswith(".text"):
        return "sqlalchemy.text"
    return value


class _OwnershipScan:
    """Follow source imports and their implicit packages exactly once per policy."""

    def __init__(self, sources, visited, policy):
        """Retain the source inventory and caller's visit state for this walk."""
        self.sources = sources
        self.visited = visited
        self.policy = policy

    def _follow(self, names, *, include_leaf):
        """Inspect the named packages in prefix order, including their initializers."""
        for name in names:
            parts = name.split(".")
            limit = len(parts) + int(include_leaf)
            for depth in range(1, limit):
                imported = ".".join(parts[:depth])
                if imported in self.sources:
                    yield from self.dependencies(*self.sources[imported])

    def _proof_capability(self, node, base, names, violations):
        """Review the exact named metadata exports and retain any ancestor package checks."""
        if not all(alias.name in PROOF_CAPABILITIES[base] for alias in node.names):
            violations.append(base + ": unreviewed capability")
        if self.policy.rejects_owner(base):
            return names
        return [base.rpartition(".")[0]] if base.startswith("script.") else []

    def _proof_imports(self, node, base, names, violations):
        """Keep reviewed metadata exports separate from ordinary import traversal."""
        if isinstance(node, ast.ImportFrom):
            if any(alias.name in PROOF_DYNAMIC_NAMES for alias in node.names):
                violations.append(base + ": execution module export")
            if base in PROOF_CAPABILITIES:
                return self._proof_capability(node, base, names, violations)
        for name in names:
            if not _reviewed_metadata_import(base, name, self.sources):
                violations.append(name + ": unreviewed import")
        return names

    def _proof_access(self, node, base, names, violations):
        """Check metadata imports and forbidden dynamic execution before dependency traversal."""
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return self._proof_imports(node, base, names, violations)
        if isinstance(node, ast.Name) and node.id in PROOF_DYNAMIC_NAMES:
            violations.append(node.id + ": dynamic execution")
        if isinstance(node, ast.Attribute) and _execution_attribute(node.attr):
            violations.append(node.attr + ": execution access")
        return names

    def dependencies(self, source, module):
        """Report direct and transitive violations in the existing syntax traversal order."""
        if module in self.visited:
            return []
        self.visited.add(module)
        violations = list(self._follow([module.removesuffix(".__init__")], include_leaf=False))
        tree = python_tree(source)
        for node in ast.walk(tree):
            base, names = _node_access(node, tree, module, self.policy)
            if self.policy.proof_reader:
                names = self._proof_access(node, base, names, violations)
            names = [_access_name(name) for name in names]
            violations.extend(name for name in names if self.policy.rejects_access(name))
            violations.extend(self._follow(names, include_leaf=True))
            endpoint = _platform_endpoint(node)
            if endpoint is not None:
                violations.append(endpoint)
        return violations


def lifecycle_dependencies(
    source,
    module,
    sources=None,
    visited=None,
    *,
    ingress_reader=False,
    diagnostics_reader=False,
    environment_reader=False,
    query_reader=False,
    proof_reader=False,
    forbidden=None,
):
    """Statically follow imports, implicit ancestor packages and forbidden dependency access.

    Args:
        source: Python source to parse without importing production modules.
        module: Qualified name used to resolve relative imports.
        sources: Available internal module sources and their qualified names.
        visited: Modules already traversed to avoid cycles.
        ingress_reader: Permit only the prefix read from the ingress module.
        diagnostics_reader: Permit the reviewed process diagnostics area, never platform startup.
        environment_reader: Permit importing only os.environ for native worker settings.
        query_reader: Permit only the reviewed SQLAlchemy select import for read-only projections.
        proof_reader: Restrict metadata owners to reviewed imports and fixed process adapters.
        forbidden: Module, builtin or attribute names to reject. Defaults to platform lifecycle owners.

    Dynamic imports beyond the checked forbidden builtins are not proven absent.
    """
    policy = _OwnershipPolicy(
        forbidden=LIFECYCLE_MODULES if forbidden is None else forbidden,
        ingress_reader=ingress_reader,
        diagnostics_reader=diagnostics_reader,
        environment_reader=environment_reader,
        query_reader=query_reader,
        proof_reader=proof_reader,
    )
    scan = _OwnershipScan(
        {} if sources is None else sources,
        set() if visited is None else visited,
        policy,
    )
    return scan.dependencies(source, module)


def _index_source_packages(*packages):
    """Read each source once for a check and keep its path and module identities."""
    by_path = {}
    for parent, package in packages:
        for path, source in python_sources(package):
            module = path.relative_to(parent).with_suffix("").as_posix().replace("/", ".")
            by_path[path] = (source, module)
    by_module = {
        module.removesuffix(".__init__"): (text, module) for text, module in by_path.values()
    }
    return by_path, by_module


def test_domains_and_example_provisioning_do_not_own_platform_control():
    """New files in an established area cannot silently introduce direct Supervisor dependencies."""
    directories = [ROOT / "src/open_energy_planner" / name for name in DOMAIN_DIRECTORIES]
    directories.append(ROOT / "script/provisioning")
    directories.append(ROOT / "src/open_energy_planner/home_assistant")
    directories.append(ROOT / "src/open_energy_planner/frontend")
    directories.append(ROOT / "src/open_energy_planner/runtime/diagnostics")
    production = ROOT / "src"
    by_path, sources = _index_source_packages(
        (production, production / "open_energy_planner"), (ROOT, ROOT / "script")
    )
    failures = []
    for directory in directories:
        for path, (text, module) in by_path.items():
            if not path.is_relative_to(directory):
                continue
            relative = path.relative_to(ROOT).as_posix().removeprefix("src/")
            dependencies = lifecycle_dependencies(
                text,
                module,
                sources,
                ingress_reader=relative.startswith("open_energy_planner/frontend/"),
                diagnostics_reader=True,
            )
            if dependencies:
                failures.append((relative, dependencies))
    assert not failures, failures


def test_ownership_guard_recognizes_relative_and_parent_imports():
    """Both relative platform imports and imports from the package root must trigger review."""
    assert lifecycle_dependencies("from .. import supervisor", "open_energy_planner.appliances.new")
    assert lifecycle_dependencies(
        "from script.supervisor import provision_supervisor", "script.provisioning.new"
    )
    assert lifecycle_dependencies(
        "from ..supervisor import connect", "open_energy_planner.appliances.new"
    )
    assert not lifecycle_dependencies(
        "from .model import Profile", "open_energy_planner.appliances.new"
    )


def test_indirect_platform_import_cannot_hide_behind_an_ordinary_helper():
    """A new domain file importing an apparently ordinary helper still exposes its Supervisor dependency."""
    sources = {
        "open_energy_planner.shared_helper": (
            "from .runtime.entrypoint import main",
            "open_energy_planner.shared_helper",
        ),
    }
    assert lifecycle_dependencies(
        "from ..shared_helper import prepare", "open_energy_planner.appliances.new", sources
    )
    assert lifecycle_dependencies('command = {"type": "supervisor/api"}', "script.provisioning.new")


def test_frontend_can_read_ingress_prefix_but_cannot_own_platform_control():
    """New renderers can read the trusted prefix without importing trust setters or Supervisor helpers."""
    assert not lifecycle_dependencies(
        "from ..ingress import prefix", "open_energy_planner.frontend.new", ingress_reader=True
    )
    for source in (
        "from ..ingress import INGRESS_PEER",
        "import open_energy_planner.ingress",
        "from ..supervisor import connect",
    ):
        assert lifecycle_dependencies(
            source, "open_energy_planner.frontend.new", ingress_reader=True
        )


def test_native_calculation_and_solver_areas_keep_independent_boundaries():
    """New native files keep focused coverage only while transitive dependencies remain outside storage and HA transports."""
    production = ROOT / "src"
    by_path, sources = _index_source_packages((production, production))
    storage_modules = {module for module in sources if "storage" in module.split(".")}
    failures = []
    for directory in (*CALCULATION_DIRECTORIES, *NATIVE_SOLVER_DIRECTORIES):
        forbidden = (
            NATIVE_SOLVER_FORBIDDEN_MODULES
            if directory in NATIVE_SOLVER_DIRECTORIES
            else CALCULATION_FORBIDDEN_MODULES
        ) | storage_modules
        root = production / "open_energy_planner" / directory
        for path, (text, module) in by_path.items():
            if not path.is_relative_to(root):
                continue
            dependencies = lifecycle_dependencies(
                text,
                module,
                sources,
                environment_reader=directory in NATIVE_SOLVER_DIRECTORIES,
                forbidden=forbidden,
            )
            if dependencies:
                failures.append((path.relative_to(production).as_posix(), dependencies))
    assert not failures, failures


def test_calculation_guard_detects_hidden_storage_through_a_new_helper():
    """A new helper cannot introduce an indirect database dependency under the cheap calculation rule."""
    sources = {
        "open_energy_planner.shared": (
            "from .storage.adapters.documents import SqlDocuments",
            "open_energy_planner.shared",
        ),
    }
    assert lifecycle_dependencies(
        "from ...shared import prepare",
        "open_energy_planner.solar.calculation.future",
        sources,
        forbidden={"open_energy_planner.storage"},
    )


def test_calculation_guard_includes_implicit_package_initialization():
    """Root, calculation ancestors and transitively imported packages cannot hide platform dependencies."""
    for ancestor in (
        "open_energy_planner",
        "open_energy_planner.contracts",
        "open_energy_planner.helpers",
    ):
        sources = {
            ancestor: ("import sqlalchemy", ancestor + ".__init__"),
            "open_energy_planner.helpers.value": ("value = 1", "open_energy_planner.helpers.value"),
        }
        assert lifecycle_dependencies(
            "from ...helpers.value import value",
            "open_energy_planner.contracts.calculation.formula",
            sources,
            forbidden={"sqlalchemy"},
        ), ancestor


def test_calculation_guard_rejects_direct_database_drivers():
    """Calculation files cannot bypass storage ownership by importing a database driver directly."""
    for module in ("sqlite3", "psycopg", "psycopg2", "pymysql", "mysql.connector"):
        assert lifecycle_dependencies(
            "import " + module,
            "open_energy_planner.contracts.calculation.future",
            forbidden=CALCULATION_FORBIDDEN_MODULES,
        ), module


def test_calculation_owners_share_their_selection_and_dependency_guard():
    """Every reviewed domain calculation area inherits cheap tests and the same import prohibition."""
    for directory in CALCULATION_DIRECTORIES:
        path = PurePosixPath("src/open_energy_planner") / directory / "future.py"
        assert selected_suites(path_profile(path)) == {"ci", "unit-app"}


def test_calculation_guard_rejects_private_file_writes():
    """A new math helper cannot hide bootstrap-file replacement or network/process IO behind cheap ownership."""
    for source in (
        'open("archive-backend.json", "w")',
        'import builtins; builtins.open("archive-backend.json", "w")',
        "import os; os.replace(source, target)",
        "from pathlib import Path; Path(target).write_text(value)",
        "from subprocess import run; run(command)",
    ):
        assert lifecycle_dependencies(
            source,
            "open_energy_planner.installation.calculation.future",
            forbidden=CALCULATION_FORBIDDEN_MODULES,
        )


def _os_attribute_name(node):
    """Recognize an attribute directly owned by the explicit os reference."""
    if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
        return None
    return node.attr if node.value.id == "os" else None


def writes_private_file(source):
    """Recognize direct OS writes and explicit writable open flags used by private bootstrap owners."""
    write_flags = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"}
    for node in ast.walk(python_tree(source)):
        if not isinstance(node, ast.Call):
            continue
        name = _os_attribute_name(node.func)
        if name in {"replace", "fsync", "write"}:
            return True
        if name == "open" and any(
            _os_attribute_name(flag) in write_flags for flag in ast.walk(node)
        ):
            return True
    return False


def test_private_bootstrap_writers_keep_real_lifecycle_acceptance():
    """Atomic bootstrap writes remain under an installation owner, including future helpers."""
    writers = []
    for path, source in python_sources(ROOT / "src/open_energy_planner"):
        if writes_private_file(source):
            writers.append(path)
            suites = selected_suites(path_profile(PurePosixPath(path.relative_to(ROOT).as_posix())))
            assert "supervisor" in suites, path
    assert writers


def test_diagnostics_permission_cannot_hide_platform_startup():
    """Domain logging may read diagnostics, but diagnostics importing startup still require lifecycle ownership."""
    module = "open_energy_planner.runtime.diagnostics.logging"
    source = "from open_energy_planner.runtime.diagnostics.logging import register_lifecycle"
    assert not lifecycle_dependencies(
        source, "open_energy_planner.demand.future", diagnostics_reader=True
    )
    assert lifecycle_dependencies(
        source,
        "open_energy_planner.demand.future",
        {module: ("from open_energy_planner.runtime.entrypoint import main", module)},
        diagnostics_reader=True,
    )
    assert lifecycle_dependencies(
        source,
        "open_energy_planner.demand.calculation.future",
        forbidden=CALCULATION_FORBIDDEN_MODULES,
    )


def test_native_solver_guard_rejects_indirect_storage_and_ha_transports():
    """A future solver helper cannot hide database or transport coupling behind an apparently ordinary import."""
    for target in (
        "open_energy_planner.storage.adapters.documents",
        "open_energy_planner.forecast_quality.storage",
        "open_energy_planner.home_assistant.catalogue",
        "open_energy_planner.frontend.assets",
        "sqlalchemy",
        "sqlite3",
        "aiohttp",
        "homeassistant",
    ):
        helper = "open_energy_planner.optimization.future_helper"
        sources = {helper: ("import " + target, helper), target: ("", target)}
        forbidden = NATIVE_SOLVER_FORBIDDEN_MODULES | {
            module for module in sources if "storage" in module.split(".")
        }
        assert lifecycle_dependencies(
            "from open_energy_planner.optimization.future_helper import result",
            "open_energy_planner.optimization.adapters.highs.future",
            sources,
            forbidden=forbidden,
        ), target


def test_native_solver_environment_access_cannot_grant_file_writes():
    """The worker can configure its child environment without acquiring descriptor or file-write capabilities."""
    module = "open_energy_planner.optimization.adapters.process.future"
    assert not lifecycle_dependencies(
        'from os import environ as process_environment; process_environment["OMP_NUM_THREADS"] = "1"',
        module,
        environment_reader=True,
        forbidden=NATIVE_SOLVER_FORBIDDEN_MODULES,
    )
    for source in (
        "import os; os.open(path, os.O_WRONLY | os.O_CREAT)",
        "import os as system; system.write(descriptor, data)",
        "from os import open as create_file",
        "from os import write",
        "from os import environ, open",
    ):
        assert lifecycle_dependencies(
            source,
            module,
            environment_reader=True,
            forbidden=NATIVE_SOLVER_FORBIDDEN_MODULES,
        ), source


def test_private_writer_detection_keeps_descriptor_writes_under_lifecycle_coverage():
    """Writable descriptors, replacement and flushes require lifecycle ownership. A known read-only descriptor does not."""
    for source in (
        "os.open(path, os.O_WRONLY | os.O_CREAT)",
        "os.open(path, flags=os.O_RDWR)",
        "os.write(descriptor, data)",
        "os.fsync(descriptor)",
        "os.replace(pending, target)",
    ):
        assert writes_private_file(source), source
    assert not writes_private_file("os.open(path, os.O_RDONLY)")


def test_forecast_admission_policy_has_no_runtime_or_transport_dependencies():
    """The cheap shared freshness policy cannot acquire storage, HA or process behavior."""
    path = ROOT / "src/open_energy_planner/installation/forecast_policy.py"
    production = ROOT / "src"
    by_path, sources = _index_source_packages((production, production))
    text, module = by_path[path]
    assert not lifecycle_dependencies(
        text,
        module,
        sources=sources,
        forbidden=CALCULATION_FORBIDDEN_MODULES,
    )


def test_domains_cannot_reach_back_into_app_composition():
    """A direct or transitive app import cannot silently broaden a domain's responsibility."""
    assert lifecycle_dependencies(
        "from ..app import create_app", "open_energy_planner.solar.future"
    )
    assert lifecycle_dependencies(
        "from ..helper import live",
        "open_energy_planner.solar.future",
        {
            "open_energy_planner.helper": (
                "from .live_inputs import LiveInputs",
                "open_energy_planner.helper",
            )
        },
    )


def query_writes(source):
    """Recognize SQL, schema and raw-connection mutation entry points in read-only query owners."""
    forbidden = READ_ONLY_FORBIDDEN_ATTRIBUTES | {"text"}
    violations = []
    tree = python_tree(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden:
            violations.append(node.attr)
        elif unreviewed_query_execution(node, tree):
            violations.append("execute")
    return violations


def test_read_only_query_owners_cannot_acquire_writes_or_runtime_adapters():
    """Skipping transfers requires read-only SQL and no transitive storage writer or framework dependency."""
    forbidden = (
        CALCULATION_FORBIDDEN_MODULES
        | {"open_energy_planner.storage.adapters"}
        | READ_ONLY_FORBIDDEN_ATTRIBUTES
    )
    production = ROOT / "src"
    by_path, sources = _index_source_packages((production, production))
    app_sources = production / "open_energy_planner"
    owners = []
    for path, (source, module) in by_path.items():
        if not path.is_relative_to(app_sources) or not {"storage", "queries"} <= set(path.parts):
            continue
        owners.append(path)
        assert not query_writes(source), path
        assert not lifecycle_dependencies(
            source, module, sources, forbidden=forbidden, query_reader=True
        ), path
    assert owners


def test_read_only_query_guard_rejects_mutation_and_hidden_sql_builders():
    """A write call or aliased SQL update cannot silently inherit the query-only selection."""
    assert set(query_writes("connection.execute(table.update().values(price=1))")) == {
        "execute",
        "update",
    }
    assert query_writes("schema.drop_all(engine)") == ["drop_all"]
    assert lifecycle_dependencies(
        "from sqlalchemy import update as change_rows",
        "open_energy_planner.prices.storage.queries.future",
        forbidden={"sqlalchemy.update"},
    )


def test_forecast_policy_guard_rejects_a_hidden_storage_helper(tmp_path, monkeypatch):
    """A pure-looking internal import cannot hide database work behind the forecast policy route."""
    import pytest

    package = tmp_path / "src/open_energy_planner/installation"
    package.mkdir(parents=True)
    (package / "forecast_policy.py").write_text("from .helper import prepare\n", encoding="utf-8")
    (package / "helper.py").write_text("import sqlalchemy\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError):
        test_forecast_admission_policy_has_no_runtime_or_transport_dependencies()


def test_read_only_query_guard_follows_mutation_calls_in_internal_helpers():
    """A helper without ORM imports must not hide a write through the borrowed connection."""
    assert lifecycle_dependencies(
        "from .helper import read",
        "open_energy_planner.prices.storage.adapters.queries.future",
        {
            "open_energy_planner.prices.storage.adapters.queries.helper": (
                "def read(connection, table):\n    connection.execute(table.update())\n",
                "open_energy_planner.prices.storage.adapters.queries.helper",
            )
        },
        forbidden={"update"},
    ) == ["update"]


@pytest.mark.parametrize(
    "source,query_writes_detects",
    [
        pytest.param(
            'import sqlalchemy as sa\nconnection.execute(sa.text("DELETE FROM retained"))',
            True,
            id="module-alias",
        ),
        pytest.param(
            'from sqlalchemy import text as statement\nconnection.execute(statement("DELETE FROM retained"))',
            True,
            id="constructor-alias",
        ),
        pytest.param(
            'from sqlalchemy.sql.expression import text as statement\nconnection.execute(statement("DELETE FROM retained"))',
            True,
            id="expression-alias",
        ),
        pytest.param('connection.execute("DELETE FROM retained")', True, id="literal"),
    ],
)
def test_read_only_guard_rejects_aliased_or_literal_raw_sql(source, query_writes_detects):
    """Raw SQL cannot bypass write detection through a SQLAlchemy alias or a literal execute call."""
    assert lifecycle_dependencies(
        source,
        "open_energy_planner.prices.storage.adapters.queries.future",
        forbidden={"sqlalchemy.text"},
    )
    assert bool(query_writes(source)) is query_writes_detects


@pytest.mark.parametrize("transaction_method", ["begin_nested", "begin_twophase"])
def test_read_only_guard_rejects_transaction_entry_points(
    transaction_method, tmp_path, monkeypatch
):
    """Nested and distributed transaction ownership cannot inherit the read-only query route."""
    source = f"connection.{transaction_method}()"
    assert query_writes(source) == [transaction_method]
    assert lifecycle_dependencies(
        source,
        "open_energy_planner.prices.storage.adapters.queries.future",
        forbidden={transaction_method},
    ) == [transaction_method]

    package = tmp_path / "src/open_energy_planner/prices"
    query = package / "storage/adapters/queries/future.py"
    query.parent.mkdir(parents=True)
    query.write_text(
        "from open_energy_planner.prices.query_helper import start\n", encoding="utf-8"
    )
    (package / "query_helper.py").write_text(
        f"def start(connection):\n    connection.{transaction_method}()\n", encoding="utf-8"
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError, match=re.escape(str(query))):
        test_read_only_query_owners_cannot_acquire_writes_or_runtime_adapters()


@pytest.mark.parametrize(
    "source",
    [
        "from sqlalchemy.dialects.sqlite import insert as sqlite_upsert\nconnection.execute(sqlite_upsert(table).values(value=1))",
        "from sqlalchemy.dialects.postgresql import insert as postgres_upsert\nconnection.execute(postgres_upsert(table).values(value=1))",
        "from sqlalchemy.sql.dml import Insert as statement\nconnection.execute(statement(table).values(value=1))",
        "import sqlalchemy as database\nconnection.execute(database.Insert(table).values(value=1))",
        "mutator = table.insert\nconnection.execute(mutator().values(value=1))",
        'connection.connection.cursor().execute("DELETE FROM retained")',
        "cursor = connection.connection.cursor()\ncursor.execute(statement_text)",
        "def read(driver, statement_text):\n    driver.execute(statement_text)",
        "def read(driver, statement_text):\n    execute = driver.execute\n    execute(statement_text)",
        "from sqlalchemy import select\nconnection.execute(select(table).into('snapshot'))",
    ],
)
def test_read_only_query_guard_rejects_hidden_write_constructors(tmp_path, monkeypatch, source):
    """A dialect alias, DML class or saved table method cannot enter through an internal helper."""
    package = tmp_path / "src/open_energy_planner/prices"
    query = package / "storage/adapters/queries/future.py"
    query.parent.mkdir(parents=True)
    query.write_text("from open_energy_planner.prices.query_helper import read\n", encoding="utf-8")
    (package / "query_helper.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError, match=re.escape(str(query))):
        test_read_only_query_owners_cannot_acquire_writes_or_runtime_adapters()


def test_read_only_query_guard_accepts_only_the_reviewed_select_import():
    """The supported read constructor may be aliased without exposing SQLAlchemy write APIs."""
    assert not lifecycle_dependencies(
        "from sqlalchemy import select as read\nconnection.execute(read(table))",
        "open_energy_planner.prices.storage.adapters.queries.future",
        forbidden={"sqlalchemy"},
        query_reader=True,
    )
    assert not query_writes(
        "from sqlalchemy import select as read\nconnection.execute(read(table))"
    )


def test_proof_owners_only_consume_reviewed_metadata_capabilities():
    """Cheap proof modules and transitive helpers cannot acquire workload execution dependencies."""
    production = ROOT / "src"
    _, sources = _index_source_packages(
        (ROOT, ROOT / "script"), (production, production / "open_energy_planner")
    )
    failures = {}
    for name in PROOF_CI_FILES:
        module = name.removesuffix(".py").replace("/", ".")
        if module not in sources:
            continue
        violations = lifecycle_dependencies(
            sources[module][0], module, sources, proof_reader=True, forbidden=set()
        )
        if violations:
            failures[name] = violations
    assert not failures, failures


@pytest.mark.parametrize(
    "source",
    [
        "import sqlalchemy",
        "import sqlite3",
        "import docker",
        "import subprocess",
        "from subprocess import run",
        "from os import system",
        "import os; os.system(command)",
        "import os as platform; platform.system(command)",
        "import importlib; importlib.import_module(name)",
        "__import__(name)",
        "eval(source)",
        "exec(source)",
        "getattr(value, name)(command)",
        "import runpy",
        "import hashlib",
        "from hashlib import file_digest",
        "from script.ci.proof_git import subprocess",
        "import script.ci.proof_git",
        "from script.ci.ci_scope import subprocess",
        "from script.ci.proof_git import *",
        "import sys; sys.modules[name]",
        "from script.missing import read",
        "from pathlib import os as platform; platform.system(command)",
        "from pathlib import os as platform; platform.execvpe(command, args, env)",
        "import pathlib as paths; paths.os.execvpe(command, args, env)",
        "from urllib.request import os as platform; platform.startfile(command)",
        "def launch(platform):\n    platform.execvpe(command, args, env)",
        "def use(database):\n    database.execute(statement)",
    ],
)
def test_proof_guard_rejects_execution_escape(source):
    """Direct workload imports, process launch and dynamic import escapes fail the cheap boundary."""
    assert lifecycle_dependencies(source, "script.ci.future", proof_reader=True, forbidden=set())


def test_proof_guard_accepts_only_the_reviewed_sha256_export():
    """The metadata owner may hash publication evidence without gaining broad hashing or file helpers."""
    assert not lifecycle_dependencies(
        "from hashlib import sha256\ndigest = sha256(b'provider metadata').hexdigest()",
        "script.ci.future",
        proof_reader=True,
        forbidden=set(),
    )


@pytest.mark.parametrize("helper", ["script", "script.ci", "script.ci.helper"])
def test_proof_guard_follows_helpers_and_ancestor_initializers(helper):
    """An innocent import cannot hide database access in its helper or implicit package initializer."""
    sources = {
        "script.ci.helper": ("", "script.ci.helper"),
        helper: ("import sqlite3", helper),
    }
    violations = lifecycle_dependencies(
        "from .helper import read",
        "script.ci.future",
        sources,
        proof_reader=True,
        forbidden=set(),
    )
    assert "sqlite3: unreviewed import" in violations


def test_proof_guard_accepts_pure_helper_cycles_and_fixed_git_capabilities():
    """Pure transitive helpers may cycle and consume reviewed metadata operations without workloads."""
    sources = {
        "script": ("", "script.__init__"),
        "script.ci": ("", "script.ci.__init__"),
        "script.ci.helper": (
            "from .peer import value\nfrom .proof_git import sha\ndef read(value):\n    return sha(value)\n",
            "script.ci.helper",
        ),
        "script.ci.peer": ("from .helper import read\nvalue = 1", "script.ci.peer"),
    }
    assert not lifecycle_dependencies(
        "from .helper import read",
        "script.ci.future",
        sources,
        proof_reader=True,
        forbidden=set(),
    )


@pytest.mark.parametrize(
    "source",
    [
        'from pathlib import Path as FilePath; name = FilePath("metadata.json").name',
        'import pathlib as paths; name = paths.Path("metadata.json").name',
    ],
)
def test_proof_guard_preserves_nonprocess_path_operations(source):
    """Ordinary path exports and module aliases remain available without leaking process modules."""
    assert not lifecycle_dependencies(
        source, "script.ci.future", proof_reader=True, forbidden=set()
    )


def pure_ci_dependencies(source, module, sources=None):
    """Pure suite data and HA collection plugins cannot acquire metadata process capabilities."""
    return lifecycle_dependencies(
        source,
        module,
        sources,
        proof_reader=True,
        forbidden={"script.ci.proof_git", "script.ci.ci_scope", "os", "sys", "http", "urllib"},
    )


def test_pure_ci_group_and_ha_owners_have_no_process_or_workload_dependencies():
    """Group definitions and HA partition/argument rules remain pure through every local helper."""
    _, sources = _index_source_packages((ROOT, ROOT / "script"))
    for module in (
        "script.ci.ci_groups",
        "script.ci.ha_suites",
        "script.ci.ha_shard",
        "script.ci.browser_suites",
        "script.ci.browser_shard",
    ):
        assert not pure_ci_dependencies(sources[module][0], module, sources), module


@pytest.mark.parametrize(
    "source",
    [
        "from script.ci.proof_git import raw_changes",
        "from script.ci.ci_scope import select_profile",
        "from os import environ",
        "import subprocess",
        "import docker",
        "import sqlalchemy",
        "from pytest import main",
        "import pytest as tests; tests.main(arguments)",
        "from pathlib import os as platform; platform.execvpe(command, args, env)",
    ],
)
def test_pure_ci_owner_rejects_execution_including_reviewed_metadata_capabilities(source):
    """A capability allowed for metadata verification is still forbidden in pure suite/HA configuration."""
    assert pure_ci_dependencies(source, "script.ci.future")


def test_pure_ci_guard_follows_process_capabilities_through_helpers_and_packages():
    """Neither an innocuous helper nor package initialization can import the protected Git process owner."""
    for owner in ("script", "script.ci", "script.ci.helper"):
        sources = {
            "script.ci.helper": ("", "script.ci.helper"),
            owner: ("from script.ci.proof_git import raw_changes", owner),
        }
        violations = pure_ci_dependencies("from .helper import read", "script.ci.future", sources)
        assert "script.ci.proof_git" in violations, owner
