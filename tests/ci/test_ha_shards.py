"""Prove HA partitions preserve every scenario, shared-app serialization and process failures."""

from pathlib import Path
from textwrap import dedent
from threading import Event
from types import SimpleNamespace

import pytest

from script.ci import check_ha
from tests.ci.ha_partition_safety import energy_startup_calls, source_functions, uses_shared_app
from tests.ci.partition_collection import assert_complete_partition, collected_nodes


def test_two_ha_partitions_cover_each_case_once_and_keep_remote_app_serial(tmp_path):
    """Use the actual plugin to route four history cases and serialize two shared-app cases."""
    path = tmp_path / "test_ha_partition.py"
    path.write_text(
        dedent("""
            import pytest

            @pytest.mark.parametrize("variant", ["A", "B", "C", "D"])
            def test_native_test_data_reuses_energy_ids_units_and_preferences(variant):
                pass

            def test_remote_plan():
                pass

            def test_remote_pause():
                pass

            def test_thermal_case():
                pass

            def test_other_case():
                pass
        """),
        encoding="utf-8",
    )
    complete = collected_nodes(path)
    partitions = [
        collected_nodes(path, ("-p", "script.ci.ha_shard", "--ha-shard", str(worker)))
        for worker in (0, 1)
    ]
    assert len(complete) == 8
    assert_complete_partition(complete, partitions)
    assert [sum("test_native_test_data" in case for case in part) for part in partitions] == [
        2,
        2,
    ]
    assert [case for case in partitions[0] if "::test_remote_" in case] == [
        f"{path.name}::test_remote_pause",
        f"{path.name}::test_remote_plan",
    ]
    assert all("::test_remote_" not in case for case in partitions[1])


@pytest.mark.parametrize("failed_worker", [None, 0, 1])
def test_ha_processes_overlap_join_and_propagate_failure(monkeypatch, failed_worker):
    """Barriers require concurrent pytest processes. Every original file and independent report reaches both workers."""
    started = [Event(), Event()]
    finished = [Event(), Event()]

    def run(command, **kwargs):
        """Emulate two cooperating pytest children without running HA in the native image."""
        worker = int(command[command.index("--ha-shard") + 1])
        assert kwargs == {"check": False}
        assert "tests/custom_component/integration" in command
        assert f"--junitxml=results/ci/ha-{worker}.xml" in command
        started[worker].set()
        assert started[1 - worker].wait(5)
        finished[worker].set()
        return SimpleNamespace(returncode=1 if worker == failed_worker else 0)

    monkeypatch.setattr(check_ha.subprocess, "run", run)
    monkeypatch.setattr(check_ha.sys, "argv", ["check_ha.py"])
    assert check_ha.main() == (0 if failed_worker is None else 1)
    assert all(event.is_set() for event in finished)


@pytest.fixture(scope="module")
def native_ha_source():
    """Share one scan of HA scenario sources between the two isolation checks."""
    return source_functions(Path(__file__).resolve().parents[1] / "custom_component")


def test_shared_remote_app_users_keep_serial_partition_contract(native_ha_source):
    """Guard the concurrency boundary when adding scenarios that mutate the shared solver app."""
    for path, functions in native_ha_source:
        if path.parts[0] != "integration" or not path.name.startswith("test_"):
            continue
        for scenario in functions:
            if uses_shared_app(scenario):
                assert scenario.name.startswith("test_remote_"), scenario.name


@pytest.mark.parametrize(
    "results,expected",
    [
        ((0, 5), 0),
        ((5, 0), 0),
        ((5, 5), 1),
        ((1, 5), 1),
        ((5, 1), 1),
        ((2, 0), 1),
        ((0, 3), 1),
        ((4, 5), 1),
        ((-9, 0), 1),
    ],
)
def test_filtered_ha_run_allows_only_empty_peer_of_a_successful_worker(
    monkeypatch, results, expected
):
    """One passing filtered shard can have an empty peer. No tests, collection errors, interruption and killed processes still fail."""
    seen = []

    def run(command, **kwargs):
        """Return independently specified pytest process statuses for each actually launched worker."""
        worker = int(command[command.index("--ha-shard") + 1])
        seen.append(worker)
        return SimpleNamespace(returncode=results[worker])

    monkeypatch.setattr(check_ha.subprocess, "run", run)
    monkeypatch.setattr(check_ha.sys, "argv", ["check_ha.py", "-k", "test_remote_plan"])
    assert check_ha.main() == expected
    assert sorted(seen) == [0, 1]


def test_energy_http_startup_cannot_bypass_the_isolated_port_owner(native_ha_source):
    """Every direct native Energy setup uses the central helper instead of the shared default port."""
    owners = [
        (path.as_posix(), function.name)
        for path, functions in native_ha_source
        for function in functions
        for _ in energy_startup_calls(function)
    ]
    assert owners == [("support/chain.py", "setup_energy")]
