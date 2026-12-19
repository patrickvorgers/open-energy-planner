"""Select conservative test routes from complete immutable base and intended merge trees."""

import ast
import json
import re
import sys
from os import environ
from pathlib import Path, PurePosixPath
from subprocess import SubprocessError

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from script.ci.ci_groups import (
    APP_TEST_AREAS,
    APP_UNIT_SUITES,
    ATOMIC_SUITES,
    CONTAINED_SUITES,
    FUNCTIONAL_DATABASE_SUITES,
    HA_TEST_DIRECTORIES,
    PROFILES,
    PYTEST_AREAS,
    add_performance_queries,
    focused_profile,
    matrix_profile,
    minimal_suites,
    selected_suites,
)
from script.ci.proof_git import immutable_blob, immutable_test_sources, raw_changes

__all__ = [
    "APP_TEST_AREAS",
    "APP_UNIT_SUITES",
    "ATOMIC_SUITES",
    "CONTAINED_SUITES",
    "FUNCTIONAL_DATABASE_SUITES",
    "HA_TEST_DIRECTORIES",
    "PROFILES",
    "PYTEST_AREAS",
    "add_performance_queries",
    "focused_profile",
    "immutable_test_sources",
    "matrix_profile",
    "minimal_suites",
    "selected_suites",
]

DOCUMENTATION_FILES = frozenset({"README.md", "CONTRIBUTING.md", "AGENTS.md"})
DOCUMENTATION_DIRECTORIES = frozenset({"docs", "design"})
DOMAIN_DIRECTORIES = frozenset(
    {
        "appliances",
        "contracts",
        "demand",
        "ev",
        "forecast_quality",
        "forecast_selection",
        "optimization",
        "prices",
        "savings",
        "solar",
        "thermal",
        "installation",
        "history",
    }
)
# Calculation ownership and its import guard share the same reviewed domain set.
CALCULATION_DIRECTORIES = (
    "core",
    *(domain + "/calculation" for domain in sorted(DOMAIN_DIRECTORIES)),
)

NATIVE_SOLVER_DIRECTORIES = (
    "optimization/adapters/highs",
    "optimization/adapters/process",
)

# Flat composition modules keep their actual contracts without adding every HA feature.
APP_ROOT_PROFILES = {
    "app.py": focused_profile(
        "unit-app",
        "unit-ha-contract",
        "unit-supervisor",
        "browser",
        "databases",
        "ha-contracts",
        "ha-connection",
        "provisioning",
        "supervisor",
    ),
    "live_inputs.py": focused_profile(
        "unit-app", "unit-ha-contract", "ha-contracts", "ha-controls"
    ),
    "planning.py": focused_profile(
        "unit-app",
        "unit-ha-contract",
        "browser",
        "databases",
        "ha-contracts",
        "ha-controls",
        "ha-history",
        "ha-thermal",
    ),
    "discovery.py": focused_profile(
        "unit-app-thermal", "unit-ha-contract", "unit-component", "ha-connection", "supervisor"
    ),
}

# Native app domains use the separately owned peer contracts. Execution owners retain real controls.
DOMAIN_HA_SUITES = {
    "appliances": ("ha-controls", "ha-thermal", "ha-history"),
    "ev": ("ha-controls",),
    "thermal": ("ha-thermal",),
    "installation": ("ha-contracts", "ha-controls", "ha-thermal", "ha-history"),
    "optimization": ("ha-controls",),
    "forecast_quality": ("ha-contracts", "ha-history"),
}


PROOF_CI_FILES = frozenset(
    "script/ci/" + name + ".py"
    for name in (
        "label_ci_scope",
        "check_ci_candidate",
        "check_commit_signatures",
        "check_main_ci_reuse",
        "check_suite_completion",
        "review_preflight",
        "review_orchestration",
        "scope_report",
        "ci_scope",
        "ci_groups",
    )
)


HA_CI_FILES = frozenset({"script/ci/ha_suites.py", "script/ci/ha_shard.py"})
ADMISSION_WORKFLOW = ".github/workflows/ci-admission.yaml"
REVIEW_METADATA_FILES = frozenset(
    {
        ".coderabbit.yaml",
        ".github/workflows/review-preflight.yaml",
        ".github/workflows/review-orchestration.yaml",
    }
)
FOCUSED_CI_FILES = PROOF_CI_FILES | REVIEW_METADATA_FILES | {ADMISSION_WORKFLOW}
CHECKS_WORKFLOW = ".github/workflows/checks.yaml"
SETUP_PYTHON_REFERENCE = (
    r"(?m)^([ \t]*uses: actions/setup-python@)[0-9a-f]{40}(?:[ \t]+#[^\r\n]*)?[ \t]*$"
)


# Most-specific directories win. New files inherit their area's reviewed contract.
DIRECTORY_PROFILES = {
    "script/ci/": "full",
    "script/ha_container/": focused_profile("container"),
    "script/supervisor/": focused_profile("unit-supervisor", "supervisor"),
    "script/release/": "full",
    "script/runtime/": focused_profile("unit-supervisor", "supervisor", "provisioning"),
    "script/home_assistant/bootstrap/": focused_profile(
        "unit-provisioning", "unit-supervisor", "provisioning", "supervisor", "ha-connection"
    ),
    "script/home_assistant/": focused_profile("unit-provisioning", "provisioning"),
    "script/app/": focused_profile("unit-app"),
    "script/provisioning/": focused_profile("unit-provisioning", "unit-supervisor", "provisioning"),
    "tests/ci/": "ci",
    "tests/documentation/": "documentation",
    "tests/frontend/browser/": focused_profile("browser"),
    "tests/supervisor/support/": focused_profile("unit-supervisor"),
    "custom_components/open_energy_planner/supervisor/": focused_profile(
        "unit-component", "unit-supervisor", "ha-connection", "supervisor"
    ),
    "tests/custom_component/support/": focused_profile(
        "ha-contracts",
        "ha-connection",
        "ha-controls",
        "ha-history",
        "ha-thermal",
        "ha-test-environment",
    ),
    "tests/test_environment/support/": focused_profile("unit-test-environment"),
    "tests/ha_contract/support/": focused_profile("unit-ha-contract"),
    "tests/provisioning/support/": focused_profile("unit-provisioning"),
    "tests/database/": focused_profile("databases"),
    "tests/database/contracts/": focused_profile("database-contracts"),
    "tests/database/migrations/": focused_profile("database-migrations"),
    "tests/database/performance/": "ci",
    "tests/support/": "full",
    "test_environment/oep_test_fixture/calculation/recorder/": focused_profile(
        "unit-test-environment", "ha-test-environment", "provisioning"
    ),
    "test_environment/oep_test_fixture/calculation/": focused_profile("unit-test-environment"),
    "test_environment/oep_test_fixture/": focused_profile(
        "unit-test-environment", "ha-test-environment", "provisioning"
    ),
    **{
        "src/open_energy_planner/" + directory + "/": focused_profile("unit-app", "ha-solver")
        for directory in NATIVE_SOLVER_DIRECTORIES
    },
    "src/open_energy_planner/supervisor/": focused_profile("unit-supervisor", "supervisor"),
    "src/open_energy_planner/frontend/": focused_profile("unit-frontend", "browser"),
    "src/open_energy_planner/notifications/": focused_profile(
        "unit-app", "unit-frontend", "browser"
    ),
    "src/open_energy_planner/activities/": focused_profile(
        "unit-app", "unit-frontend", "browser", "database-contracts"
    ),
    "src/open_energy_planner/web/": focused_profile("unit-frontend", "browser"),
    "src/open_energy_planner/home_assistant/": focused_profile(
        "unit-ha-contract", "ha-contracts", "ha-history", "ha-controls"
    ),
    "src/open_energy_planner/runtime/diagnostics/": focused_profile(
        "unit-app", "unit-supervisor", "browser"
    ),
    "src/open_energy_planner/runtime/": focused_profile(
        "unit-app", "unit-supervisor", "ha-connection", "provisioning", "supervisor"
    ),
    "src/open_energy_planner/storage/adapters/lifecycle/": focused_profile(
        "unit-app",
        "databases",
        "ha-contracts",
        "ha-connection",
        "provisioning",
        "supervisor",
        "unit-supervisor",
    ),
}
for directory in CALCULATION_DIRECTORIES:
    DIRECTORY_PROFILES["src/open_energy_planner/" + directory + "/"] = focused_profile("unit-app")
for suite, directories in PYTEST_AREAS.items():
    for directory in directories:
        DIRECTORY_PROFILES[directory + "/"] = focused_profile(suite)
REGULAR_FILE_MODES = frozenset({b"000000", b"100644"})
PYTEST_MODULE_PATTERNS = ("test_*.py", "*_test.py")


def is_pytest_module(path):
    """Match pytest's default module patterns independently of the containing suite directory."""
    return any(PurePosixPath(path).match(pattern) for pattern in PYTEST_MODULE_PATTERNS)


def _import_dependencies(node, package, path, dynamic_loaders):
    """Return static import names, or None if an import cannot be resolved statically."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            parts = package.split(".")
            if node.level > len(parts):
                raise ValueError(f"Invalid relative test import in {path}")
            base = ".".join(parts[: len(parts) - node.level + 1] + ([base] if base else []))
        return [base, *(base + "." + alias.name for alias in node.names)]
    if isinstance(node, ast.Call):
        return _dynamic_dependency(node, dynamic_loaders)
    return ()


def _dynamic_loader_kind(function, dynamic_loaders):
    """Distinguish builtin and importlib loaders from unrelated callables."""
    if isinstance(function, ast.Name):
        return dynamic_loaders.get(function.id)
    if isinstance(function, ast.Attribute):
        return {"import_module": "importlib", "__import__": "builtin"}.get(function.attr)
    return None


def _literal_module_argument(call):
    """Return one absolute literal module name, or preserve uncertainty."""
    argument = next(iter(call.args), None)
    if not isinstance(argument, ast.Constant):
        return None
    module = argument.value
    return [module] if isinstance(module, str) and not module.startswith(".") else None


def _dynamic_dependency(call, dynamic_loaders):
    """Resolve a recognized dynamic import, preserving uncertainty for nonliteral calls."""
    kind = _dynamic_loader_kind(call.func, dynamic_loaders)
    if kind is None:
        return ()
    if kind == "builtin" and (len(call.args) > 1 or call.keywords):
        return None
    return _literal_module_argument(call)


def _dynamic_import_names(nodes):
    """Recognize aliased loaders, counting ambiguous named bindings as builtins."""
    aliases = {
        (alias.asname or alias.name, alias.name)
        for node in nodes
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if (node.module, alias.name) in {("importlib", "import_module"), ("builtins", "__import__")}
    }
    names = dict.fromkeys({"import_module"} | {name for name, _ in aliases}, "importlib")
    names.update(
        dict.fromkeys(
            {"__import__"} | {name for name, origin in aliases if origin == "__import__"}, "builtin"
        )
    )
    return names


def _indirect_loader(node, dynamic_loaders, direct_calls):
    """A reference outside a direct call can load a helper through another name."""
    if id(node) in direct_calls:
        return False
    if isinstance(node, ast.Name):
        return isinstance(node.ctx, ast.Load) and node.id in dynamic_loaders
    if isinstance(node, ast.Attribute):
        return isinstance(node.ctx, ast.Load) and node.attr in {"import_module", "__import__"}
    return False


def _unclassified_test_declaration(node):
    """Unresolved plugin and wildcard declarations may affect any test suite."""
    if isinstance(node, ast.Name):
        return node.id == "pytest_plugins" and isinstance(node.ctx, ast.Store)
    if isinstance(node, ast.alias):
        return node.name == "*" or (node.asname or node.name.split(".")[0]) == "pytest_plugins"
    return False


def _matching_test_modules(names, test_modules):
    """Include known ancestor packages as well as an exact imported test module."""
    for name in names:
        parts = name.split(".")
        for index in range(1, len(parts) + 1):
            prefix = ".".join(parts[:index])
            if prefix in test_modules:
                yield test_modules[prefix]


def _source_test_dependencies(path, source, test_modules):
    """Resolve one parsed source and detect conservative coverage requirements."""
    module = path.removesuffix(".py").replace("/", ".")
    package = (
        module.removesuffix(".__init__")
        if path.endswith("/__init__.py")
        else module.rpartition(".")[0]
    )
    dependencies = set()
    has_dynamic_imports = False
    nodes = tuple(ast.walk(ast.parse(source, filename=path)))
    dynamic_loaders = _dynamic_import_names(nodes)
    direct_calls = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
    for node in nodes:
        if _indirect_loader(node, dynamic_loaders, direct_calls):
            has_dynamic_imports = True
        if _unclassified_test_declaration(node):
            raise ValueError("Unclassified pytest plugin or wildcard declarations require full CI")
        names = _import_dependencies(node, package, path, dynamic_loaders)
        if names is None:
            has_dynamic_imports = True
            continue
        dependencies.update(_matching_test_modules(names, test_modules))
    return dependencies, has_dynamic_imports


def test_consumer_graph(sources):
    """Parse each source once and return per-helper reachability without candidate execution.

    Package initialization and ancestor conftest files are implicit dependencies.
    Dynamic import users are conservatively potential consumers of every helper.
    Runtime payloads and external commands still require explicit area contracts.
    """
    test_modules = {
        path.removesuffix(".py").replace("/", ".").removesuffix(".__init__"): path
        for path in sources
    }
    dependents = {}
    fixture_consumers = {}
    dynamic_importers = set()
    for path, source in sources.items():
        dependencies, has_dynamic_imports = _source_test_dependencies(path, source, test_modules)
        if has_dynamic_imports:
            dynamic_importers.add(path)
        for parent in PurePosixPath(path).parents:
            initializer = str(parent / "__init__.py")
            if initializer in sources:
                dependencies.add(initializer)
            fixture = str(parent / "conftest.py")
            if fixture in sources and is_pytest_module(path):
                fixture_consumers.setdefault(fixture, set()).add(path)
        for dependency in dependencies:
            dependents.setdefault(dependency, set()).add(path)

    def scenarios_for(helper, *, include_dynamic=True):
        """Keep static ownership proof separate from conservative dynamic suite coverage."""
        reached = {helper}
        if include_dynamic:
            reached.update(dynamic_importers)
        pending = list(reached)
        while pending:
            for consumer in dependents.get(pending.pop(), ()):
                if consumer not in reached:
                    reached.add(consumer)
                    pending.append(consumer)
        scenarios = {path for path in reached if is_pytest_module(path)}
        for path in reached:
            scenarios.update(fixture_consumers.get(path, ()))
        return scenarios

    return scenarios_for


def test_helper_consumers(sources, changed):
    """Return the union for existing callers while sharing one parsed dependency graph."""
    scenarios_for = test_consumer_graph(sources)
    return set().union(*(scenarios_for(helper) for helper in changed))


def _app_storage_profile(module_directories, domain, ha_suites):
    """Select the existing shared storage and query adapter contracts."""
    if {"storage", "adapters", "queries"} <= module_directories:
        return focused_profile(
            "unit-app",
            "browser",
            "database-contracts",
            *(("unit-ha-contract",) if domain != "storage" else ()),
            *ha_suites,
        )
    if domain == "storage":
        return focused_profile("unit-app", "browser", "databases")
    return None


def _is_app_wire_contract(path):
    """Recognize shared app data contracts by their documented filenames."""
    return path.stem in {"wire", "model"} or path.stem.endswith("_wire")


def _app_source_profile(path, module):
    """Apply first-party app ownership after shared and explicit path overrides."""
    domain, separator, _ = module.partition("/")
    if not separator or domain not in DOMAIN_DIRECTORIES | {"storage"}:
        return "full"
    ha_suites = DOMAIN_HA_SUITES.get(domain, ())
    if _is_app_wire_contract(path):
        return focused_profile(
            "unit-app",
            "unit-ha-contract",
            "browser",
            "databases",
            *ha_suites,
        )
    module_directories = set(module.split("/")[:-1])
    storage_profile = _app_storage_profile(module_directories, domain, ha_suites)
    if storage_profile is not None:
        return storage_profile
    if path.suffix != ".py":
        return "full"
    domain_storage = "storage" in module_directories or path.stem == "storage"
    return focused_profile(
        "unit-app",
        "unit-ha-contract",
        "browser",
        *ha_suites,
        *(("databases",) if domain_storage else ()),
    )


def _integration_profile(path, name):
    """Select supported integration tests and leave other HA integrations on full CI."""
    if name == "custom_components/open_energy_planner/config_flow.py":
        return focused_profile(
            "unit-component",
            "unit-supervisor",
            "ha-contracts",
            "ha-connection",
            "provisioning",
            "supervisor",
        )
    if name.startswith("custom_components/"):
        if not name.startswith("custom_components/open_energy_planner/"):
            return "full"
        return (
            "full"
            if path.name
            in {
                "__init__.py",
                "manifest.json",
                "build-info.json",
                "config_flow.py",
                "supervisor.py",
            }
            else focused_profile(
                "unit-component",
                "unit-ha-contract",
                "ha-contracts",
                "ha-connection",
                "ha-controls",
                "ha-history",
                "ha-thermal",
            )
        )
    return "full"


def _is_documentation_path(path, name):
    """Recognize the complete documentation tree and maintained Markdown sources."""
    if name.startswith("docs/"):
        return True
    if path.suffix != ".md":
        return False
    if len(path.parts) > 1:
        return path.parts[0] in DOCUMENTATION_DIRECTORIES
    return name in DOCUMENTATION_FILES


def _early_path_profile(path, name):
    """Recognize documentation and explicit boundaries that always require full CI."""
    if _is_documentation_path(path, name):
        return "documentation"
    if (
        name.startswith("tests/app/")
        and len(path.parts) > 3
        and path.parts[2] not in APP_TEST_AREAS
    ):
        return "full"
    # HA owns this fixed installation contract, including test integrations.
    if path.name == "manifest.json" and name.startswith(
        ("custom_components/", "test_environment/")
    ):
        return "full"
    return None


def _remaining_path_profile(path, name):
    """Apply image, app and integration ownership after directory overrides."""
    if name in {
        ".github/workflows/developer-page.yaml",
        ".github/workflows/pages.yaml",
        "Dockerfile.ui-test",
    }:
        return focused_profile("unit-frontend", "browser")
    if name == "Dockerfile.native-test":
        return focused_profile(
            *(suite for suite in PYTEST_AREAS if suite.startswith("unit-")),
            "databases",
            "provisioning",
        )
    # The HA framework image also pins the Core version used for provisioning.
    if name == "Dockerfile.chain-test":
        return "full"
    if name.startswith("src/open_energy_planner/"):
        return _app_source_profile(path, name.removeprefix("src/open_energy_planner/"))
    if name.startswith("custom_components/"):
        return _integration_profile(path, name)
    return "full"


def path_profile(path):
    """Classify explicit ownership boundaries. Unknown or shared infrastructure remains full."""
    name = str(path)
    early_profile = _early_path_profile(path, name)
    if early_profile is not None:
        return early_profile
    if name == "src/open_energy_planner/installation/forecast_policy.py":
        return focused_profile("unit-app")
    if name_is_shared_root(path) and (root_profile := APP_ROOT_PROFILES.get(path.name)):
        return root_profile
    if name in FOCUSED_CI_FILES:
        return "ci"
    if name in HA_CI_FILES:
        return focused_profile("ha")
    directory_profile = _directory_profile(name)
    return (
        directory_profile if directory_profile is not None else _remaining_path_profile(path, name)
    )


def _directory_profile(name):
    """Use the longest declared directory prefix so specific owners take precedence."""
    for directory in sorted(DIRECTORY_PROFILES, key=len, reverse=True):
        if name.startswith(directory):
            return DIRECTORY_PROFILES[directory]
    return None


def name_is_shared_root(path):
    """New flat app modules have no declared domain owner and must fail closed."""
    return str(path).startswith("src/open_energy_planner/") and len(path.parts) == 3


def _is_workflow_step_field(parents, indentation):
    """Require a field directly on an item in a job's step list."""
    return (
        len(parents) == 4
        and [parent[1] for parent in parents][::2] == ["jobs", "steps"]
        and parents[-1][1] == "-"
        and indentation == parents[-1][0] + 2
    )


def _supported_workflow_value(value):
    """Keep ambiguous quoted, tagged or flow prefixes on full CI."""
    if value.startswith(("'", '"', "&", "*", "!", "{")):
        return False
    if value.startswith("["):
        return re.fullmatch(r"\[[A-Za-z0-9_, .-]*\](?: +#.*)?", value) is not None
    return True


def _push_workflow_field(parents, indentation, line):
    """Track accepted plain fields and whether each owns an opaque value."""
    field = re.fullmatch(
        r" *(?P<item>- )?(?P<key>[A-Za-z_][A-Za-z0-9_-]*):(?P<value>[^\r\n]*)[\r\n]*", line
    )
    if field is None:
        return False
    value = field["value"].strip()
    if not _supported_workflow_value(value):
        return False
    if field["item"]:
        parents.append((indentation, "-", False))
        indentation += 2
    parents.append((indentation, field["key"], bool(value and not value.startswith("#"))))
    return True


def _workflow_field_lines(text):
    """Yield the original offsets of nonempty, noncomment workflow lines."""
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.strip() and not line.lstrip().startswith("#"):
            yield offset, line
        offset += len(line)


def _discard_closed_workflow_fields(parents, indentation):
    """End prior fields when the next line returns to their indentation."""
    while parents and parents[-1][0] >= indentation:
        parents.pop()


def workflow_step_reference(text, position):
    """Recognize a block-style step field, conservatively rejecting ambiguous YAML prefixes."""
    parents = []
    for offset, line in _workflow_field_lines(text):
        if "\t" in line:
            return False
        indentation = len(line) - len(line.lstrip(" "))
        _discard_closed_workflow_fields(parents, indentation)
        if parents and parents[-1][2]:
            continue
        if offset == position:
            return _is_workflow_step_field(parents, indentation)
        if not _push_workflow_field(parents, indentation, line):
            return False
    return False


def setup_python_reference_only(old_blob, new_blob, root):
    """Recognize one pinned setup action update in otherwise identical immutable workflow text."""
    normalized = []
    for blob in (old_blob, new_blob):
        text = immutable_blob(blob.decode("ascii"), root).decode("utf-8")
        matches = list(re.finditer(SETUP_PYTHON_REFERENCE, text))
        if len(matches) != 1 or not workflow_step_reference(text, matches[0].start()):
            return False
        normalized.append(re.subn(SETUP_PYTHON_REFERENCE, r"\1PIN", text))
    return normalized[0] == normalized[1] and normalized[0][1] == 1


class _UncertainDiff(ValueError):
    """Keep an exact diagnostic for a diff intentionally routed to full CI."""


def _validate_change_record(old_mode, new_mode, status):
    """Reject diff records outside the regular-file ownership model."""
    if (
        old_mode.removeprefix(b":") not in REGULAR_FILE_MODES
        or new_mode not in REGULAR_FILE_MODES
        or status not in (b"A", b"M", b"D")
    ):
        raise _UncertainDiff("Unsupported file mode or change status")


def _changed_regular_paths(output):
    """Validate immutable diff records in order before applying any ownership rules."""
    fields = output.split(b"\0")
    if not output or fields.pop() != b"" or len(fields) % 2:
        raise _UncertainDiff("Empty or malformed complete PR diff")
    for metadata, raw_path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, old_blob, new_blob, status = metadata.split()
        _validate_change_record(old_mode, new_mode, status)
        yield PurePosixPath(raw_path.decode("utf-8")), status, old_blob, new_blob


def _changed_path_profiles(output, root):
    """Yield the functional owner, honoring the single workflow pin exception."""
    for path, status, old_blob, new_blob in _changed_regular_paths(output):
        if str(path) == CHECKS_WORKFLOW and status == b"M":
            profile = "ci" if setup_python_reference_only(old_blob, new_blob, root) else "full"
        elif status != b"M" and name_is_shared_root(path):
            # Additions and deletions in the flat app root have no proven owner.
            profile = "full"
        else:
            profile = path_profile(path)
        yield path, profile


def _changed_test_consumers(base, tested, root, changed_helpers):
    """Retain static ownership and conservative consumer coverage on both trees."""
    static_by_helper = {helper: set() for helper in changed_helpers}
    consumers = set()
    for revision in (base, tested):
        scenarios_for = test_consumer_graph(immutable_test_sources(revision, root))
        for helper, static_consumers in static_by_helper.items():
            static_consumers.update(scenarios_for(helper, include_dynamic=False))
            consumers.update(scenarios_for(helper))
    if any(not owned for owned in static_by_helper.values()):
        raise _UncertainDiff("Changed test helper has no statically known scenario consumers")
    return sorted(consumers)


def _required_suite_profile(required):
    """Choose the narrowest supported profile containing the full suite union."""
    # Native checks already execute the CI policy tests.
    if "native" in required:
        required.discard("ci")
    if not required:
        return "documentation"
    if required == {"ci"}:
        return "ci"
    if not required <= ATOMIC_SUITES:
        return next((profile for profile, suites in PROFILES.items() if required <= suites), "full")
    return focused_profile(*required)


def _directly_changed_suites(base, tested, root, reasons):
    """Collect suites and Python test helpers from the immutable Git diff."""
    required = set()
    changed_helpers = set()
    for path, profile in _changed_path_profiles(raw_changes(base, tested, root), root):
        reasons.append((profile, str(path)))
        required.update(selected_suites(profile))
        if path.parts[0] == "tests" and path.suffix == ".py":
            changed_helpers.add(str(path))
    return required, changed_helpers


def _include_consumer_suites(consumers, required, reasons):
    """Add ordered test-helper evidence until a consumer requires full CI."""
    for consumer in consumers:
        profile = path_profile(PurePosixPath(consumer))
        reasons.append((profile, "Test helper consumer: " + consumer))
        if profile == "full":
            return False
        required.update(selected_suites(profile))
    return True


def _valid_ci_revisions(*revisions):
    """Require immutable lowercase SHA values before looking at any Git evidence."""
    return all(
        isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision)
        for revision in revisions
    )


def _select_functional_profile(base, tested, root=".", *, reasons=None, fallback=None):
    """Union required checks for immutable input, defaulting to full CI on uncertainty."""
    if reasons is None:
        reasons = []

    def full(reason):
        """Retain an explicit uncertainty reason rather than silently widening coverage."""
        if fallback is not None:
            fallback.append(True)
        reasons.append(("full", reason))
        return "full"

    if not _valid_ci_revisions(base, tested):
        return full("Invalid or unavailable immutable comparison revisions")
    try:
        required, changed_helpers = _directly_changed_suites(base, tested, root, reasons)
        if any(route == "full" for route, _ in reasons):
            return "full"
        if changed_helpers and not _include_consumer_suites(
            _changed_test_consumers(base, tested, root, changed_helpers), required, reasons
        ):
            return "full"
    except _UncertainDiff as error:
        return full(str(error))
    except (OSError, SubprocessError, UnicodeError, ValueError, SyntaxError):
        return full("Unreadable or malformed complete PR diff")
    return _required_suite_profile(required)


def performance_queries_path(path):
    """Add volume proof for measured query code, fixtures and runtime environments, not CI control."""
    name = str(path)
    if name in {
        "Dockerfile.native-test",
        "requirements.txt",
        "requirements-ci.txt",
        "pyproject.toml",
        "compose.yaml",
    }:
        return True
    if name.startswith(("tests/database/performance/", "tests/database/support/")) or name == (
        "tests/database/conftest.py"
    ):
        return True
    if name.startswith("src/open_energy_planner/"):
        module = path.parts[2:]
        if path_profile(path) != "full" and ("storage" in module[:-1] or path.stem == "storage"):
            return True
    return False


def select_profile(base, tested, root=".", *, reasons=None):
    """Select functional coverage, then independently add query-volume validation."""
    if reasons is None:
        reasons = []
    fallback = []
    profile = _select_functional_profile(base, tested, root, reasons=reasons, fallback=fallback)
    if fallback:
        return profile
    volume_paths = [
        path
        for _route, path in reasons
        if performance_queries_path(PurePosixPath(path.removeprefix("Test helper consumer: ")))
    ]
    if volume_paths:
        reasons.extend((focused_profile("performance-queries"), path) for path in volume_paths)
        return add_performance_queries(profile)
    return profile


def performance_queries_required(base, tested, root="."):
    """Expose the immutable policy's independent performance decision for main reuse."""
    return "performance-queries" in selected_suites(select_profile(base, tested, root))


def documentation_only(base, tested, root="."):
    """Retain the documentation eligibility contract for existing callers and regressions."""
    return select_profile(base, tested, root) == "documentation"


def test_only_profile(base, tested, root=".", *, profile=None, reasons=None):
    """Admit only owned Python tests and their known consumers, never policy or runtime inputs.

    The complete diff must contain at least one test and no other changed path.
    Unknown areas, non-Python fixtures and uncertain imports retain ordinary CI.
    Tests are excluded from the shipped app and integration packaging contracts.
    """
    if profile is None or reasons is None:
        reasons = []
        profile = select_profile(base, tested, root, reasons=reasons)
    changed = [path for _, path in reasons if not path.startswith("Test helper consumer: ")]
    if matrix_profile(profile) in {"full", "documentation"} or not changed:
        return None
    if all(path.startswith("tests/") and PurePosixPath(path).suffix == ".py" for path in changed):
        return profile
    return None


def candidate_reuse_profile(base, tested, root="."):
    """Identify exact focused coverage for product or test changes using immutable base policy."""
    profile = select_profile(base, tested, root)
    return profile if matrix_profile(profile) == "ci" or profile.startswith("selected:") else None


def selection_summary(profile, reasons):
    """Capture authoritative suite decisions and reasons without importing a report renderer."""

    def reported_suites(route):
        """Expose subgroups inside legacy parent commands without double-counting execution."""
        result = set(selected_suites(route))
        if "native" in result:
            result.update(suite for suite in PYTEST_AREAS if suite.startswith("unit-"))
        for parent, children in CONTAINED_SUITES.items():
            if parent in result:
                result.update(children)
        if "ha" in result:
            result.update(suite for suite in PYTEST_AREAS if suite.startswith("ha-"))
            result.add("provisioning")
        return result

    selected = reported_suites(profile)
    rows = []
    for suite in (
        *PYTEST_AREAS,
        "documentation",
        "ci",
        "native",
        "browser",
        "ha",
        "provisioning",
        "databases",
        "database-contracts",
        "database-migrations",
        "performance-queries",
        "supervisor",
        "container",
    ):
        owner = suite
        evidence = [
            path
            for route, path in reasons
            if (
                route == "documentation"
                if suite == "documentation"
                else owner in reported_suites(route)
                or suite == "ci"
                and "native" in reported_suites(route)
            )
        ]
        required = profile == "documentation" if suite == "documentation" else owner in selected
        included_in = None
        if suite.startswith("unit-") and "native" in selected:
            included_in = "native"
        elif suite.startswith("ha-") and suite != "ha-contracts" and "ha" in selected:
            included_in = "ha"
        elif suite == "ci" and "native" in selected:
            included_in = "native"
        elif suite in APP_UNIT_SUITES and "unit-app" in selected:
            included_in = "unit-app"
        elif suite in {"database-contracts", "database-migrations"} and "databases" in selected:
            included_in = "databases"
        elif suite == "ha-solver" and "ha-controls" in selected:
            included_in = "ha-controls"
        elif suite == "documentation" and "native" in selected:
            included_in = "native"
        elif suite == "documentation" and "ci" in selected:
            included_in = "ci"
        rows.append(
            {"suite": suite, "required": required, "included_in": included_in, "reasons": evidence}
        )
    return {
        "profile": profile,
        "policy_base": environ.get("PR_BASE_SHA"),
        "tested_commit": environ.get("GITHUB_SHA"),
        "suites": rows,
    }


def _event_selection():
    """Resolve pull request or push scope and retain a full fallback."""
    profile = "full"
    reasons = []
    event_name = environ.get("GITHUB_EVENT_NAME")
    if event_name in {"pull_request", "push"}:
        try:
            event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            base = (
                event["pull_request"]["base"]["sha"]
                if event_name == "pull_request"
                else event["before"]
            )
            selection = select_profile(base, environ.get("GITHUB_SHA"), reasons=reasons)
            profile = (
                selection
                if event_name == "pull_request"
                else add_performance_queries("full")
                if "performance-queries" in selected_suites(selection)
                else "full"
            )
        except (OSError, KeyError, TypeError, ValueError):
            return "full", reasons
    return profile, reasons


def _image_targets(profile):
    """Select the packaged images that support the requested suites."""
    suites = selected_suites(profile)
    targets = ["native"]
    if (
        "ha" in suites
        or "ha-controls" in suites
        or "ha-solver" in suites
        or "provisioning" in suites
    ):
        targets.append("app")
    if "ha" in suites or any(suite.startswith("ha-") for suite in suites):
        targets.append("ha-tests")
    if "browser" in suites:
        targets.append("ui-tests")
    return targets


def main():
    """Emit one Actions output. Pushes, manual runs and unreadable event/Git data use full checks."""
    profile, reasons = _event_selection()
    tests_only = test_only_profile(None, None, profile=profile, reasons=reasons) is not None
    with Path(environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"documentation_only={str(profile == 'documentation').lower()}\n")
        output.write(f"test_only={str(tests_only).lower()}\n")
        output.write(f"profile={profile}\n")
        output.write(f"matrix_profile={matrix_profile(profile)}\n")
        targets = _image_targets(profile)
        output.write(f"targets={','.join(targets)}\n")
    print(f"CI scope: {profile} checks")
    report = Path("results/ci/selection.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {
                "profile": profile,
                "summary": selection_summary(profile, reasons),
                "matrix_profile": matrix_profile(profile),
                "performance_queries": "performance-queries" in selected_suites(profile),
                "test_only": tests_only,
                "selected": sorted(selected_suites(profile)),
                "policy_base": environ.get("PR_BASE_SHA"),
                "tested_commit": environ.get("GITHUB_SHA"),
                "reasons": [
                    {"profile": route, "path_or_reason": reason} for route, reason in reasons
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
