"""Validate real query-suite partitioning only where application dependencies are installed."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

from script.ci.pytest_suites import pytest_arguments
from tests.ci.partition_collection import node_identifiers

ROOT = Path(__file__).resolve().parents[3]


def _collected_suite(suite, environment):
    """Use the hosted argument owner to gather case IDs without starting database services."""
    result = subprocess.run(
        [sys.executable, *pytest_arguments(suite, collect_only=True)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return set(node_identifiers(result.stdout, "tests/"))


def _expected_volume_cases():
    """Name the eight price and four Savings volume cases independently."""
    backends = ("sqlite", "postgresql", "mariadb", "mysql")
    return {
        f"tests/database/performance/test_price_queries.py::test_five_year_history_uses_bounded_reads_and_recent_scoring[{backend}-{identified}]"
        for backend in backends
        for identified in (False, True)
    } | {
        f"tests/database/performance/test_savings_queries.py::test_three_year_period_query_aggregates_without_loading_all_detail[{backend}]"
        for backend in backends
    }


def _functional_variants(cases):
    """Count parametrized variants under their exact functional test names."""
    return Counter(case.partition("[")[0].rsplit("::", 1)[1] for case in cases if "[" in case)


def test_real_collection_partitions_volume_cases_without_losing_index_repair():
    """All twelve four-backend volume variants collect only in performance while small index repairs stay functional."""
    environment = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "OEP_REQUIRE_EXTERNAL_DATABASE_TESTS": "1",
        "OEP_TEST_POSTGRES_URL": "postgresql://unused/unused",
        "OEP_TEST_MARIADB_URL": "mariadb+pymysql://unused/unused",
        "OEP_TEST_MYSQL_URL": "mysql+pymysql://unused/unused",
    }
    functional = _collected_suite("databases", environment)
    performance = _collected_suite("performance-queries", environment)

    assert _expected_volume_cases() <= performance
    assert all("/performance/" in case for case in performance)
    assert not any("/performance/" in case for case in functional)
    assert functional.isdisjoint(performance)

    variants = _functional_variants(functional)
    assert variants["test_existing_scoring_index_is_repaired_without_changing_evidence"] == 8
    assert variants["test_compact_price_history_keeps_latest_buckets_and_excludes_old_errors"] == 8
    assert variants["test_sparse_multi_year_query_preserves_year_bounds_and_bounded_details"] == 4
