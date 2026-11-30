"""Keep backend sharding equivalent to the independently collected contract suite."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_database_contract_shards_partition_the_full_real_collection():
    """Every original test identity belongs to exactly one backend job."""
    environment = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "OEP_REQUIRE_EXTERNAL_DATABASE_TESTS": "1",
        "OEP_TEST_POSTGRES_URL": "postgresql+psycopg://",
        "OEP_TEST_MARIADB_URL": "mariadb+pymysql://",
        "OEP_TEST_MYSQL_URL": "mysql+pymysql://",
    }

    def collect(*arguments):
        """Collect packaged fixtures without opening database connections."""
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--collect-only",
                "-p",
                "no:cacheprovider",
                *arguments,
                "tests/database/contracts",
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return Counter(line for line in result.stdout.splitlines() if "::" in line)

    complete = collect()
    shards = Counter()
    for backend in ("sqlite", "postgresql", "mariadb", "mysql"):
        collection = collect(
            "-p", "tests.database.support.contract_shard", "--contract-backend", backend
        )
        assert collection
        shards.update(collection)
    assert shards == complete
