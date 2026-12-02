"""Own pytest arguments shared by packaged-image collection and real execution."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from script.ci.browser_suites import BROWSER_WORKERS
from script.ci.ci_groups import FUNCTIONAL_DATABASE_SUITES, PYTEST_AREAS
from script.ci.ha_suites import ha_selection


def _pytest_selection(suite, worker):
    """Resolve the files, plugins and report name for one suite."""
    if suite == "ha" or suite.startswith("ha-"):
        return ha_selection(suite, worker)

    selections = {
        **{
            suite: list(directories)
            for suite, directories in PYTEST_AREAS.items()
            if not suite.startswith("ha-")
        },
        "ci": ["tests/ci", "tests/documentation"],
        "native": [
            "--ignore=tests/custom_component/integration",
            "--ignore=tests/test_environment/integration",
            "--ignore=tests/frontend/browser",
            "--ignore=tests/database/performance",
        ],
        "documentation": [
            "tests/documentation",
            "tests/ci/test_ci_scope.py",
        ],
        "databases": ["tests/database/contracts", "tests/database/migrations"],
        "database-contracts": ["tests/database/contracts"],
        "database-migrations": ["tests/database/migrations"],
        "performance-queries": ["tests/database/performance"],
        "browser": ["tests/frontend/browser"],
    }
    selected = selections[suite]
    if suite == "browser" and worker is not None:
        if worker not in range(BROWSER_WORKERS):
            raise ValueError("Invalid browser worker")
        selected += ["-p", "script.ci.browser_shard", "--browser-shard", str(worker)]
    return selected, "ui" if suite == "browser" else suite


def pytest_arguments(suite, *, worker=None, arguments=(), collect_only=False):
    """Keep selection and plugins identical when only collecting a suite."""
    selected, report = _pytest_selection(suite, worker)
    return [
        "-m",
        "pytest",
        "-q",
        *selected,
        *(["--collect-only"] if collect_only else [f"--junitxml=results/ci/{report}.xml"]),
        "-p",
        "no:cacheprovider",
        *arguments,
    ]


def main():
    """Run a selected suite with matching collection and an app source path inherited by child processes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "suite",
        choices=(
            "native",
            "ci",
            "browser",
            *FUNCTIONAL_DATABASE_SUITES,
            "performance-queries",
            *PYTEST_AREAS,
        ),
    )
    options, arguments = parser.parse_known_args()
    return subprocess.run(
        [sys.executable, *pytest_arguments(options.suite, arguments=arguments)],
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
