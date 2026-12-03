"""Measure the actual pytest node inventory across test partition plugins."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run_collection(path, arguments=(), *, environment=None):
    """Run collection in the fixture directory with the repository plugins available."""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--rootdir=.",
            "-q",
            "--collect-only",
            "-p",
            "no:cacheprovider",
            *arguments,
            path.name,
        ],
        cwd=path.parent,
        env={**os.environ, "PYTHONPATH": str(ROOT), **(environment or {})},
        capture_output=True,
        text=True,
        check=False,
    )


def collected_nodes(path, arguments=(), *, environment=None):
    """Read node IDs only after pytest has proved successful collection."""
    result = run_collection(path, arguments, environment=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    return node_identifiers(result.stdout, f"{path.name}::")


def node_identifiers(output, prefix):
    """Read only pytest node IDs from one expected source path or suite prefix."""
    return [line for line in output.splitlines() if line.startswith(prefix) and "::" in line]


def assert_complete_partition(complete, partitions):
    """Require each original case to appear once across all workers."""
    routed = [case for partition in partitions for case in partition]
    assert len(complete) == len(set(complete))
    assert sorted(routed) == sorted(complete)
