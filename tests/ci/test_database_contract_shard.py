"""Prove database test routing without app dependencies or database services."""

from textwrap import dedent

from pytest import ExitCode

from tests.ci.partition_collection import assert_complete_partition, collected_nodes, run_collection

ENVIRONMENT = {
    "OEP_REQUIRE_EXTERNAL_DATABASE_TESTS": "1",
    "OEP_TEST_POSTGRES_URL": "postgresql+psycopg://",
    "OEP_TEST_MARIADB_URL": "mariadb+pymysql://",
    "OEP_TEST_MYSQL_URL": "mysql+pymysql://",
}
PLUGIN = ("-p", "tests.database.support.contract_shard", "--contract-backend")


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

            @pytest.mark.parametrize("opaque", [("postgresql", "synthetic-other-url")], ids=["unmatched"])
            def test_with_unrecognized_pair(opaque):
                pass
        """),
        encoding="utf-8",
    )
    complete = collected_nodes(path, environment=ENVIRONMENT)
    partitions = []
    for backend in ("sqlite", "postgresql", "mariadb", "mysql"):
        cases = collected_nodes(path, (*PLUGIN, backend), environment=ENVIRONMENT)
        expected = [
            f"{path.name}::test_direct[{backend}]",
            f"{path.name}::test_with_fixture[{backend}]",
        ]
        if backend == "sqlite":
            expected.extend(
                [
                    f"{path.name}::test_shared",
                    f"{path.name}::test_with_unrecognized_pair[unmatched]",
                ]
            )
        assert cases == expected
        partitions.append(cases)
    assert_complete_partition(complete, partitions)


def test_database_contract_collection_rejects_cross_backend_cases(tmp_path):
    """A case requiring both backends must stay with migration tests."""
    path = tmp_path / "test_cross_backend.py"
    path.write_text(
        dedent("""
            import pytest
            from tests.database.support.backends import BACKENDS

            @pytest.mark.parametrize("backend", ["postgresql"])
            @pytest.mark.parametrize("sqlite_pair", [pair for pair in BACKENDS if pair[0] == "sqlite"])
            def test_mixed(backend, sqlite_pair):
                pass
        """),
        encoding="utf-8",
    )
    result = run_collection(path, (*PLUGIN, "sqlite"), environment=ENVIRONMENT)
    assert result.returncode == ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "Cross-backend contract belongs in migrations: test_cross_backend.py::test_mixed" in (
        result.stderr
    )
