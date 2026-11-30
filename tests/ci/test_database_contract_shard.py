"""Prove database test routing without app dependencies or database services."""

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

ROOT = Path(__file__).resolve().parents[2]


def test_database_contract_shards_partition_a_complete_collection(tmp_path):
    """Direct and fixture parameters select their backend and shared cases run once."""
    path = tmp_path / "test_contract_fixture.py"
    path.write_text(
        dedent("""
            import pytest
            from tests.database.support.backends import BACKENDS

            @pytest.mark.parametrize("backend,url", BACKENDS, ids=[name for name, _ in BACKENDS])
            def test_direct(backend, url):
                pass

            @pytest.fixture(params=BACKENDS, ids=[name for name, _ in BACKENDS])
            def store(request):
                return request.param

            def test_with_fixture(store):
                pass

            def test_shared():
                pass
        """),
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "OEP_REQUIRE_EXTERNAL_DATABASE_TESTS": "1",
        "OEP_TEST_POSTGRES_URL": "postgresql+psycopg://",
        "OEP_TEST_MARIADB_URL": "mariadb+pymysql://",
        "OEP_TEST_MYSQL_URL": "mysql+pymysql://",
    }

    def collect(*arguments):
        """Run the real plugin with an independent pytest fixture."""
        result = subprocess.run(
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
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return [line for line in result.stdout.splitlines() if line.startswith(f"{path.name}::")]

    complete = collect()
    collected = []
    for backend in ("sqlite", "postgresql", "mariadb", "mysql"):
        cases = collect(
            "-p", "tests.database.support.contract_shard", "--contract-backend", backend
        )
        expected = [
            f"{path.name}::test_direct[{backend}]",
            f"{path.name}::test_with_fixture[{backend}]",
        ]
        if backend == "sqlite":
            expected.append(f"{path.name}::test_shared")
        assert cases == expected
        collected.extend(cases)
    assert sorted(collected) == sorted(complete)
