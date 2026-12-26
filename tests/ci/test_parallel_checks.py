"""Prove selected-machine distribution, image transfer and fail-closed report aggregation."""

import io
import json
import runpy
import subprocess
import sys
import zipfile
from pathlib import Path
from textwrap import dedent

import pytest

from script.ci import check_suite_completion as completion
from script.ci import parallel_checks as parallel
from script.ci.ci_groups import ATOMIC_SUITES, PROFILES, focused_profile
from tests.ci.browser_evidence import write_browser_evidence

ROOT = Path(__file__).resolve().parents[2]
BACKEND_LANES = (
    "database-contracts-sqlite",
    "database-contracts-postgresql",
    "database-contracts-mariadb",
    "database-contracts-mysql",
)
BACKEND_IMAGES = {lane: ["native"] for lane in BACKEND_LANES}


def test_preparation_normalizes_legacy_documentation_scope_once_for_all_consumers():
    """Native Actions bindings preserve legacy docs fallback and share one profile across machines."""
    workflow = (ROOT / ".github/workflows/checks.yaml").read_text(encoding="utf-8")
    preparation = workflow.split("  prepare:\n", 1)[1].split("\n  tests:\n", 1)[0]
    expression = "${{ steps.scope.outputs.profile || (steps.scope.outputs.documentation_only == 'true' && 'documentation' || 'full') }}"
    # Actions expression and cross-job output wiring require structural coverage.
    assert "profile: ${{ steps.selection.outputs.profile }}" in preparation
    normalization = preparation.split("      - name: Normalize selected CI profile\n", 1)[1]
    normalization = normalization.split("      - name:", 1)[0]
    assert "id: selection" in normalization
    assert f"OEP_CI_PROFILE: {expression}" in normalization
    assert 'run: echo "profile=$OEP_CI_PROFILE" >> "$GITHUB_OUTPUT"' in normalization
    assert preparation.count(expression) == 1
    for name in (
        "Packaged test images, collection and provisioning imports",
        "Export each prepared test image once",
    ):
        consumer = preparation.split(f"      - name: {name}\n", 1)[1]
        consumer = consumer.split("      - name:", 1)[0]
        assert "OEP_CI_PROFILE: ${{ steps.selection.outputs.profile }}" in consumer


def test_hosted_images_share_one_storage_setup_and_failed_machines_cancel_peers():
    """Exporter and consumers use one backend before image operations and cancellation cannot package."""
    workflow = (ROOT / ".github/workflows/checks.yaml").read_text(encoding="utf-8")
    preparation = workflow.split("  prepare:\n", 1)[1].split("\n  tests:\n", 1)[0]
    tests = workflow.split("  tests:\n", 1)[1].split("\n  quality:\n", 1)[0]
    quality = workflow.split("  quality:\n", 1)[1].split("\n  publish-release:\n", 1)[0]
    action = "uses: ./.github/actions/shared-image-storage"
    assert preparation.count(action) == tests.count(action) == 1
    assert preparation.index(action) < preparation.index("uses: docker/bake-action@")
    setup = tests.split(action, 1)[1].split("      - name:", 1)[0]
    assert "if: matrix.lane != 'supervisor'" in setup
    assert tests.index(action) < tests.index("script.ci.parallel_checks load")
    assert "fail-fast: true" in tests
    assert "if: always()" in tests and "ci-reports-${{ matrix.name }}" in tests
    assert "needs.tests.result == 'success'" in quality
    assert "report_download_path: ${{ steps.parallel.outputs.report_download_path }}" in preparation
    download = quality.split(
        "      - name: Download each machine's original reports separately\n", 1
    )[1]
    download = download.split("      - name:", 1)[0]
    assert "path: ${{ needs.prepare.outputs.report_download_path }}" in download
    assert quality.index("script.ci.parallel_checks join") < quality.index(
        "script.release.package_release"
    )
    stable_project = "COMPOSE_PROJECT_NAME: oep-check-${{ github.run_id }}"
    assert preparation.count(stable_project) == 1
    assert tests.count(stable_project) == 1
    assert "github.run_attempt" not in preparation
    assert "github.run_attempt" not in tests


def test_release_notes_use_an_isolated_tagged_job_and_attempt_matched_artifact():
    """Untrusted candidates keep read-only permissions and never query draft notes."""
    workflow = (ROOT / ".github/workflows/checks.yaml").read_text(encoding="utf-8")
    metadata, quality = workflow.split("  read-release-notes:\n", 1)[1].split("\n  quality:\n", 1)
    quality = quality.split("\n  publish-release:\n", 1)[0]
    assert "github.event_name == 'workflow_dispatch' && inputs.release_tag != ''" in metadata
    assert "needs: prepare" in metadata
    assert "contents: write" in metadata and "actions/checkout" not in metadata
    assert 'test "$GITHUB_REF" = "refs/tags/$OEP_RELEASE_TAG"' in metadata
    assert "contents: write" not in quality and "GH_TOKEN" not in quality
    assert "release-notes-${{ steps.notes.outputs.attempt }}" in metadata
    assert "release-notes-${{ needs.read-release-notes.outputs.attempt }}" in quality
    assert "needs.read-release-notes.result == 'success'" in quality


@pytest.mark.parametrize("state", ["missing", "existing", "invalid"])
def test_shared_storage_setup_preserves_configuration_and_rejects_invalid_json(tmp_path, state):
    """The extracted real setup changes only its feature flag and never overwrites malformed settings."""
    action = (ROOT / ".github/actions/shared-image-storage/action.yaml").read_text(encoding="utf-8")
    setup = dedent(action.split("sudo python3 - <<'PY'\n", 1)[1].split("\n        PY", 1)[0])
    configuration = tmp_path / "daemon.json"
    if state == "existing":
        configuration.write_text(
            json.dumps({"log-driver": "json-file", "features": {"retained": True}})
        )
    elif state == "invalid":
        configuration.write_text("invalid existing configuration")

    # Redirect only the fixed system path, leaving the extracted setup executable unchanged.
    assert setup.count("Path('/etc/docker/daemon.json')") == 1
    script = tmp_path / "storage-setup.py"
    script.write_text(
        setup.replace("Path('/etc/docker/daemon.json')", f"Path({str(configuration)!r})")
    )
    result = subprocess.run([sys.executable, str(script)], capture_output=True, check=False)
    if state == "invalid":
        assert result.returncode != 0
        assert configuration.read_text() == "invalid existing configuration"
    elif state == "existing":
        assert result.returncode == 0
        assert json.loads(configuration.read_text()) == {
            "log-driver": "json-file",
            "features": {"retained": True, "containerd-snapshotter": True},
        }
    else:
        assert result.returncode == 0
        assert json.loads(configuration.read_text()) == {
            "features": {"containerd-snapshotter": True}
        }


@pytest.mark.parametrize(
    "profile", [*PROFILES, "full+performance-queries", *map(focused_profile, sorted(ATOMIC_SUITES))]
)
def test_every_selection_partitions_without_expansion_or_duplicate_suites(profile):
    """Legacy parents and each independently selected group have exactly one machine owner."""
    assignments = parallel.lane_suites(profile)
    flattened = [suite for suites in assignments.values() for suite in suites]
    contract_owners = {lane for lane in assignments if lane.startswith("database-contracts-")}
    assert contract_owners == (
        set(BACKEND_LANES) if {"databases", "database-contracts"} & set(flattened) else set()
    )
    for suite in set(flattened) - {"databases", "database-contracts"}:
        assert flattened.count(suite) == 1
    assert set(flattened) == completion.required_suites(profile)
    assert assignments.get("performance-queries", set()) == (
        {"performance-queries"} if "performance-queries" in flattened else set()
    )
    assert "performance-queries" not in assignments.get("databases", set())
    machines = parallel.machine_matrix(profile)
    assert len(machines) <= 12
    assert len({machine["name"] for machine in machines}) == len(machines)
    assert {machine["lane"] for machine in machines} == set(assignments)
    assert [machine["browser_machine"] for machine in machines if machine["lane"] == "browser"] == (
        [0, 1, 2] if "browser" in assignments else []
    )
    for lane in set(assignments) - {"browser"}:
        assert sum(machine["lane"] == lane for machine in machines) == 1


@pytest.mark.parametrize(
    "profile,expected",
    [
        ("documentation", {"native": ["native"]}),
        ("selected:ci,unit-supervisor", {"native": ["native"]}),
        (
            "selected:browser,ci,unit-frontend",
            {"native": ["native"], "browser": ["ui-tests"]},
        ),
        (
            "selected:ci,databases,supervisor",
            {"native": ["native"], **BACKEND_IMAGES, "databases": ["native"], "supervisor": []},
        ),
        (
            "selected:ci,container",
            {"native": ["native"], "supervisor": []},
        ),
        (
            "selected:ci,databases,performance-queries",
            {
                "native": ["native"],
                **BACKEND_IMAGES,
                "databases": ["native"],
                "performance-queries": ["native"],
            },
        ),
        (
            "selected:ci,performance-queries",
            {"native": ["native"], "performance-queries": ["native"]},
        ),
        ("selected:ci,ha-controls", {"native": ["native"], "ha": ["ha-tests", "app"]}),
        ("selected:ci,ha-history", {"native": ["native"], "ha": ["ha-tests"]}),
    ],
)
def test_selected_machines_download_only_the_images_their_commands_use(profile, expected):
    """Browser-only changes never prepare databases or actual Supervisor acceptance machines."""
    assert {
        lane: parallel.lane_images(profile, lane) for lane in parallel.lane_suites(profile)
    } == expected


@pytest.fixture
def hosted_identity(monkeypatch, tmp_path):
    """Give each transfer an independent checkout identity and disposable filesystem."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_SHA", "1" * 40)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "oep-check-123")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setattr(parallel, "checkout_tree", lambda: "2" * 40)
    monkeypatch.setattr(completion, "checkout_tree", lambda: "2" * 40)
    monkeypatch.setattr(completion, "REPORT", tmp_path / "results/ci/suite-completion.json")
    return tmp_path


def prepare_plan(profile):
    """Write a captured selection independently from the transfer or aggregation operations."""
    document = parallel.identity(profile)
    document["machines"] = parallel.machine_matrix(profile)
    document["lanes"] = {
        lane: sorted(suites) for lane, suites in parallel.lane_suites(profile).items()
    }
    parallel.PREPARED.mkdir(parents=True)
    (parallel.PREPARED / "parallel-plan.json").write_text(json.dumps(document))
    (parallel.PREPARED / "preflight").mkdir()
    return document


@pytest.mark.parametrize(
    "fault",
    [None, "run_id", "tested_commit", "source_tree", "profile", "lanes", "machines"],
)
def test_read_plan_accepts_original_attempt_and_rejects_candidate_mismatches(
    hosted_identity, monkeypatch, fault
):
    """A targeted rerun reuses its prepared plan while candidate and assignment mismatches fail."""
    profile = "selected:browser,ci"
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    plan = prepare_plan(profile)
    plan["run_attempt"] = "1"
    if fault == "run_id":
        plan["run_id"] = "456"
    elif fault == "tested_commit":
        plan["tested_commit"] = "3" * 40
    elif fault == "source_tree":
        plan["source_tree"] = "4" * 40
    elif fault == "profile":
        plan["profile"] = "selected:browser,ci,unit-app"
    elif fault == "lanes":
        plan["lanes"]["native"] = ["ci", "browser"]
    elif fault == "machines":
        plan["machines"][0]["images"] = ["unexpected"]
    (parallel.PREPARED / "parallel-plan.json").write_text(json.dumps(plan))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert "run_attempt" not in parallel.identity(profile)
    if fault is None:
        assert parallel.read_plan(profile) == plan
    else:
        with pytest.raises(RuntimeError, match="Parallel plan does not match this candidate"):
            parallel.read_plan(profile)


@pytest.mark.parametrize(
    "profile,images,expected_lanes,collected_suites",
    [
        ("documentation", {"native"}, {"native"}, set()),
        (
            "full",
            {"native", "app", "ha-tests", "ui-tests"},
            {"native", "ha", "browser", *BACKEND_LANES, "databases", "supervisor"},
            {"native", "ha", "browser", "databases", "supervisor", "container"},
        ),
        (
            "full+performance-queries",
            {"native", "app", "ha-tests", "ui-tests"},
            {
                "native",
                "ha",
                "browser",
                *BACKEND_LANES,
                "databases",
                "performance-queries",
                "supervisor",
            },
            {
                "native",
                "ha",
                "browser",
                "databases",
                "performance-queries",
                "supervisor",
                "container",
            },
        ),
        (
            "selected:ci,performance-queries",
            {"native"},
            {"native", "performance-queries"},
            {"ci", "performance-queries"},
        ),
        (
            "selected:browser,ci",
            {"native", "ui-tests"},
            {"native", "browser"},
            {"browser", "ci"},
        ),
    ],
)
def test_preflight_and_export_share_profile_without_requesting_unbuilt_images(
    hosted_identity, monkeypatch, profile, images, expected_lanes, collected_suites
):
    """Docs-only, full and focused preparation export only images available from their own build."""
    from script.ci import check_images

    collected = []
    export_inspections = []
    available = {f"oep-check-123-{image}" for image in images}
    available.update({"oep-check-123-db-tests", "oep-check-123-provision-tests"})

    def run(command, **options):
        """Reject unbuilt image use at real inspect boundaries and write requested image archives."""
        if command[:3] == ["docker", "image", "inspect"]:
            assert set(command[3:]) <= available
        elif command[:3] == ["docker", "image", "save"]:
            Path(command[command.index("-o") + 1]).write_bytes(b"prepared image")
        elif command[:2] == ["docker", "compose"] and (
            command[-3:] == ["down", "--volumes", "--remove-orphans"]
            or command[-2:] == ["logs", "--no-color"]
        ):
            pass
        else:
            pytest.fail(f"Unexpected preparation command: {command}")

    def inspect(command):
        """Return Docker's per-tag metadata out of order to check tag-based grouping."""
        run(command)
        export_inspections.append(command[3:])
        metadata = []
        for tag in reversed(command[3:]):
            target = tag.removeprefix("oep-check-123-")
            if target in {"db-tests", "provision-tests"}:
                target = "native"
            metadata.append({"Id": f"sha256:{target}", "RepoTags": [f"{tag}:latest"]})
        return json.dumps(metadata).encode()

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", inspect)
    monkeypatch.setattr(
        check_images,
        "check_images",
        lambda compose, project, selected, suites: collected.append((selected, suites)),
    )
    monkeypatch.setattr(
        sys, "argv", ["ci.py", "--prebuilt", "--stage", "preflight", "--profile", profile]
    )
    runpy.run_path(str(ROOT / "script/ci/ci.py"), run_name="__main__")
    monkeypatch.chdir(hosted_identity)
    Path("results/ci").mkdir(parents=True)
    parallel.export_images(profile)
    plan = json.loads((parallel.PREPARED / "parallel-plan.json").read_text())
    assert collected == [(profile, collected_suites)]
    assert plan["profile"] == profile
    assert {target: image["image_id"] for target, image in plan["images"].items()} == {
        target: f"sha256:{target}" for target in images
    }
    assert len(export_inspections) == 1
    assert set(export_inspections[0]) == available
    assert set(plan["lanes"]) == expected_lanes


def test_preparation_exports_shared_native_image_once_and_retains_all_aliases(
    hosted_identity, monkeypatch
):
    """Native and database machines consume one built image without a second build or save."""
    calls = []
    Path("results/ci").mkdir(parents=True)
    Path("results/ci/selection.json").write_text("{}")

    def inspect(command):
        """Return one image identity for independently provided native aliases."""
        calls.append(command)
        return json.dumps(
            [{"Id": "sha256:fixture", "RepoTags": [f"{tag}:latest" for tag in command[3:]]}]
        ).encode()

    def save(command, **options):
        """Record the actual save boundary and provide nonempty transferable bytes."""
        calls.append(command)
        Path(command[command.index("-o") + 1]).write_bytes(b"saved native layers")

    monkeypatch.setattr(subprocess, "check_output", inspect)
    monkeypatch.setattr(subprocess, "run", save)
    parallel.export_images("selected:ci,databases,supervisor")
    saved = [command for command in calls if "save" in command]
    assert len(saved) == 1
    assert saved[0][-3:] == [
        "oep-check-123-native",
        "oep-check-123-db-tests",
        "oep-check-123-provision-tests",
    ]
    outputs = dict(line.split("=", 1) for line in Path("outputs").read_text().splitlines())
    matrix = json.loads(outputs["matrix"])
    assert matrix == {
        "include": [
            {"lane": "native", "name": "native", "browser_machine": None, "images": ["native"]},
            *(
                {"lane": lane, "name": lane, "browser_machine": None, "images": ["native"]}
                for lane in BACKEND_LANES
            ),
            {
                "lane": "databases",
                "name": "databases",
                "browser_machine": None,
                "images": ["native"],
            },
            {"lane": "supervisor", "name": "supervisor", "browser_machine": None, "images": []},
        ]
    }


@pytest.mark.parametrize("fault", ["wrong-id", "missing-alias"])
def test_export_rejects_bad_image_alias_before_saving_any_archive(
    hosted_identity, monkeypatch, fault
):
    """An invalid shared native alias aborts preparation even when another image is valid."""
    project = "oep-check-123"
    images = [
        {"Id": "sha256:app", "RepoTags": [f"{project}-app:latest"]},
        {"Id": "sha256:ha", "RepoTags": [f"{project}-ha-tests:latest"]},
        {
            "Id": "sha256:native",
            "RepoTags": [f"{project}-{tag}:latest" for tag in ("native", "db-tests")],
        },
    ]
    if fault == "wrong-id":
        images.append({"Id": "sha256:wrong", "RepoTags": [f"{project}-provision-tests:latest"]})
    monkeypatch.setattr(subprocess, "check_output", lambda command: json.dumps(images))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected save"))
    with pytest.raises(RuntimeError, match="Shared image aliases"):
        parallel.export_images("selected:ci,ha-solver")
    assert not (parallel.PREPARED / "parallel-plan.json").exists()


def _lane_report_zip(profile, machine, fault):
    """Create the same completion receipt and JUnit files uploaded by one machine."""
    lane = machine["lane"]
    suites = parallel.lane_suites(profile)[lane]
    receipt = {
        "profile": profile,
        "source_tree": "2" * 40,
        "run_id": "123",
        "tested_commit": "1" * 40,
        "lane": lane,
        "completed": sorted(suites),
        "executed_tests": {suite: 1 for suite in suites},
    }
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr(f"lane-completion-{machine['name']}.json", json.dumps(receipt))
        for suite in suites:
            name = "supervisor-replay" if suite == "supervisor" else suite
            failure = "<failure />" if fault == "failed" else ""
            archive.writestr(
                f"{name}.xml",
                f'<testsuite tests="1"><testcase classname="{suite}" name="known">'
                f"{failure}</testcase></testsuite>",
            )
    return content.getvalue()


def _restore_lane_artifacts(download_path, archives):
    """Model the downloader's observed single-result and named multi-result layouts."""
    for name, content in archives.items():
        # The pinned v8 action flattens one match even when merge-multiple is false.
        destination = download_path if len(archives) == 1 else download_path / name
        destination.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            archive.extractall(destination)


@pytest.mark.parametrize("fault", ["none", "missing", "extra", "failed"])
@pytest.mark.parametrize(
    "profile,names,expected_download_path",
    [
        ("documentation", ["native"], ".local/ci-lanes/ci-reports-native"),
        ("ci", ["native"], ".local/ci-lanes/ci-reports-native"),
        ("native", ["native"], ".local/ci-lanes/ci-reports-native"),
        ("selected:ci,unit-app", ["native"], ".local/ci-lanes/ci-reports-native"),
        (
            "selected:ci,supervisor,unit-supervisor",
            ["native", "supervisor"],
            ".local/ci-lanes",
        ),
    ],
)
def test_exported_report_path_joins_single_and_multiple_downloads_without_relaxing_guards(
    hosted_identity, monkeypatch, profile, names, expected_download_path, fault
):
    """One-match flat ZIPs and multiple named ZIPs join only complete, passing, candidate-bound reports."""
    Path("results/ci").mkdir(parents=True)

    def save(command, **options):
        """Provide nonempty already-built image bytes without launching Docker."""
        Path(command[command.index("-o") + 1]).write_bytes(b"prepared image layers")

    monkeypatch.setattr(subprocess, "run", save)
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda command: json.dumps(
            [{"Id": "sha256:prepared", "RepoTags": [f"{tag}:latest" for tag in command[3:]]}]
        ).encode(),
    )
    parallel.export_images(profile)
    outputs = dict(line.split("=", 1) for line in Path("outputs").read_text().splitlines())
    assert outputs["report_download_path"] == expected_download_path
    machines = json.loads(outputs["matrix"])["include"]
    assert [machine["name"] for machine in machines] == names
    archives = {
        f"ci-reports-{machine['name']}": _lane_report_zip(profile, machine, fault)
        for machine in machines
    }
    if fault == "missing":
        archives.pop(next(iter(archives)))
    elif fault == "extra":
        archives["ci-reports-unselected"] = next(iter(archives.values()))
    _restore_lane_artifacts(Path(outputs["report_download_path"]), archives)
    if fault == "none":
        parallel.join_reports(profile, Path(".local/ci-lanes"))
        completion.verify_completion(profile, "2" * 40)
    else:
        with pytest.raises((RuntimeError, FileNotFoundError)):
            parallel.join_reports(profile, Path(".local/ci-lanes"))
        assert not completion.REPORT.exists()


@pytest.mark.parametrize("fault", ["none", "checksum", "image", "assignment"])
def test_image_load_requires_exact_archive_build_and_candidate_identity(
    hosted_identity, monkeypatch, fault
):
    """Corrupt bytes, wrong loaded images and stale plans cannot reach test execution."""
    profile = "selected:ci,unit-supervisor"
    plan = prepare_plan(profile)
    archive = parallel.PREPARED / "native.tar"
    archive.write_bytes(b"original image")
    plan["images"] = {
        "native": {
            "sha256": parallel.file_digest(archive),
            "image_id": "sha256:expected",
            "tags": ["oep-check-123-native"],
        }
    }
    if fault == "checksum":
        archive.write_bytes(b"altered image")
    elif fault == "assignment":
        plan["lanes"]["supervisor"] = ["supervisor"]
    (parallel.PREPARED / "parallel-plan.json").write_text(json.dumps(plan))
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda command, **options: calls.append(command))
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda command: json.dumps(
            [{"Id": "sha256:wrong" if fault == "image" else "sha256:expected"}]
        ).encode(),
    )
    if fault != "none":
        with pytest.raises(RuntimeError):
            parallel.load_images(profile, "native")
        assert not calls or fault == "image"
    else:
        parallel.load_images(profile, "native")
        assert len(calls) == 1 and calls[0][1:3] == ["image", "load"]
        assert not archive.exists()


def test_browser_image_load_copies_only_its_original_worker_inventory(hosted_identity, monkeypatch):
    """Restore the selected machine's own preflight proof into the browser worker report paths."""
    profile = "selected:browser,ci"
    plan = prepare_plan(profile)
    archive = parallel.PREPARED / "ui-tests.tar"
    archive.write_bytes(b"prepared browser image")
    plan["images"] = {
        "ui-tests": {
            "sha256": parallel.file_digest(archive),
            "image_id": "sha256:expected",
            "tags": ["oep-check-123-ui-tests"],
        }
    }
    (parallel.PREPARED / "parallel-plan.json").write_text(json.dumps(plan))
    preflight = parallel.PREPARED / "preflight"
    write_browser_evidence(preflight, collected_only=True)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(subprocess, "check_output", lambda *args: b'[{"Id": "sha256:expected"}]')
    monkeypatch.setattr(completion, "REPORT", hosted_identity / "results/ci/suite-completion.json")

    parallel.load_images(profile, "browser", browser_machine=1)

    copied = {
        path.relative_to(completion.REPORT.parent)
        for path in completion.REPORT.parent.rglob("browser-collected.json")
    }
    worker_two = Path("browser-2/browser-collected.json")
    worker_three = Path("browser-3/browser-collected.json")
    assert copied == {worker_two, worker_three}
    assert (completion.REPORT.parent / worker_two).read_bytes() == (
        preflight / worker_two
    ).read_bytes()
    assert (completion.REPORT.parent / worker_three).read_bytes() == (
        preflight / worker_three
    ).read_bytes()


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "missing",
        "extra",
        "tree",
        "suite",
        "count",
        "failed",
        "foreign-report",
    ],
)
def test_join_requires_every_original_lane_and_rechecks_actual_reports(
    hosted_identity, monkeypatch, fault
):
    """Only matching complete successful lane evidence can publish the existing package gate."""
    profile = "selected:ci,supervisor,unit-supervisor"
    prepare_plan(profile)
    lanes = Path(".local/ci-lanes")
    native = lanes / "ci-reports-native"
    supervisor = lanes / "ci-reports-supervisor"
    native.mkdir(parents=True)
    supervisor.mkdir()
    for report in (
        native / "ci.xml",
        native / "unit-supervisor.xml",
        supervisor / "supervisor-replay.xml",
    ):
        report.write_text(f'<testsuite><testcase name="{report.stem}" /></testsuite>')
    monkeypatch.setattr(completion, "REPORT", native / "suite-completion.json")
    parallel.write_lane_completion(profile, "native", {"ci", "unit-supervisor"})
    monkeypatch.setattr(completion, "REPORT", supervisor / "suite-completion.json")
    parallel.write_lane_completion(profile, "supervisor", {"supervisor"})
    monkeypatch.setattr(completion, "REPORT", hosted_identity / "results/ci/suite-completion.json")
    location = lanes / "ci-reports-supervisor"
    receipt = location / "lane-completion-supervisor.json"
    document = json.loads(receipt.read_text())
    if fault == "missing":
        receipt.unlink()
    elif fault == "extra":
        (lanes / "ci-reports-browser").mkdir()
    elif fault == "tree":
        document["source_tree"] = "3" * 40
    elif fault == "suite":
        document["completed"] = ["ci"]
    elif fault == "count":
        document["executed_tests"]["supervisor"] = 2
    elif fault == "failed":
        (location / "supervisor-replay.xml").write_text(
            '<testsuite><testcase name="bad"><failure /></testcase></testsuite>'
        )
    elif fault == "foreign-report":
        (location / "ci.xml").write_text('<testsuite><testcase name="duplicate" /></testsuite>')
    if fault != "missing":
        receipt.write_text(json.dumps(document))
    if fault != "none":
        with pytest.raises((RuntimeError, FileNotFoundError)):
            parallel.join_reports(profile, lanes)
        assert not completion.REPORT.exists()
    else:
        parallel.join_reports(profile, lanes)
        completion.verify_completion(profile, "2" * 40)
        assert json.loads(completion.REPORT.read_text())["executed_tests"] == {
            "ci": 1,
            "unit-supervisor": 1,
            "supervisor": 1,
        }


def test_changed_checkout_cannot_publish_completion(hosted_identity, monkeypatch):
    """A checkout change after successful lane validation leaves no completion receipt."""
    profile = "ci"
    plan = prepare_plan(profile)
    (native,) = plan["machines"]
    lanes = Path(".local/ci-lanes")
    artifact = "ci-reports-native"
    _restore_lane_artifacts(lanes / artifact, {artifact: _lane_report_zip(profile, native, "none")})
    original_copy = parallel._copy_preflight_reports

    def copy_then_change_checkout(destination):
        """Move the checkout after validating the original lane evidence."""
        original_copy(destination)
        monkeypatch.setattr(parallel, "checkout_tree", lambda: "3" * 40)
        monkeypatch.setattr(completion, "checkout_tree", lambda: "3" * 40)

    monkeypatch.setattr(parallel, "_copy_preflight_reports", copy_then_change_checkout)
    with pytest.raises(RuntimeError, match="Checkout changed while joining parallel evidence"):
        parallel.join_reports(profile, lanes)
    assert not completion.REPORT.exists()
    assert (completion.REPORT.parent / "ci.xml").is_file()


def _write_browser_join_lanes(profile, lanes, monkeypatch):
    """Provide one receipt and the selected XML from every assigned machine."""
    for machine in parallel.machine_matrix(profile):
        lane = machine["lane"]
        location = lanes / f"ci-reports-{machine['name']}"
        location.mkdir(parents=True)
        if lane == "browser":
            write_browser_evidence(location, machine=machine["browser_machine"])
        else:
            (location / "ci.xml").write_text('<testsuite><testcase name="ci" /></testsuite>')
        monkeypatch.setattr(completion, "REPORT", location / "suite-completion.json")
        parallel.write_lane_completion(
            profile,
            lane,
            {"ci"} if lane == "native" else {"browser"},
            browser_machine=machine["browser_machine"],
        )


def test_join_reads_each_original_and_transferred_browser_inventory_once(
    hosted_identity, monkeypatch
):
    """Join counts the same passing cases whose inventory is checked against preflight."""
    profile = "selected:browser,ci"
    prepare_plan(profile)
    preflight = parallel.PREPARED / "preflight"
    write_browser_evidence(preflight, collected_only=True)
    lanes = Path(".local/ci-lanes")
    _write_browser_join_lanes(profile, lanes, monkeypatch)
    monkeypatch.setattr(completion, "REPORT", hosted_identity / "results/ci/suite-completion.json")
    inventories = {
        parent / f"browser-{worker}" / "browser-collected.json": 0
        for worker in range(6)
        for parent in (preflight, lanes / f"ci-reports-browser-{worker // 2}")
    }
    read_text = Path.read_text

    def observe(path, *args, **kwargs):
        """Count real reads of original artifacts separately from assembled suite files."""
        if path in inventories:
            inventories[path] += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", observe)
    parallel.join_reports(profile, lanes)
    assert set(inventories.values()) == {1}, inventories
    assert json.loads(completion.REPORT.read_text())["executed_tests"] == {"ci": 1, "browser": 1}


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "browser-extra",
        "native-extra",
        "missing-worker",
        "missing-machine",
        "machine-swap",
        "preflight-inventory",
        "preflight-collision",
    ],
)
def test_join_validates_nested_xml_without_rejecting_proven_browser_worker_reports(
    hosted_identity, monkeypatch, fault
):
    """Expected worker reports retain identity proof while any unassigned nested XML blocks packaging."""
    profile = "selected:browser,ci"
    prepare_plan(profile)
    lanes = Path(".local/ci-lanes")
    preflight = parallel.PREPARED / "preflight"
    write_browser_evidence(preflight, collected_only=True)
    (preflight / "browser-0/preflight.log").write_text(
        "browser inventory checked", encoding="utf-8"
    )
    _write_browser_join_lanes(profile, lanes, monkeypatch)
    monkeypatch.setattr(completion, "REPORT", hosted_identity / "results/ci/suite-completion.json")
    if fault == "browser-extra":
        (lanes / "ci-reports-browser-0/browser-0/extra.xml").write_text(
            '<testsuite><testcase name="unassigned" /></testsuite>'
        )
    elif fault == "native-extra":
        extra = lanes / "ci-reports-native/unexpected/nested.xml"
        extra.parent.mkdir()
        extra.write_text('<testsuite><testcase name="unassigned" /></testsuite>')
    elif fault == "missing-worker":
        (lanes / "ci-reports-browser-1/browser-2/ui.xml").unlink()
    elif fault == "missing-machine":
        (lanes / "ci-reports-browser-1").rename(lanes / "ci-reports-unexpected")
    elif fault == "machine-swap":
        receipt = lanes / "ci-reports-browser-1/lane-completion-browser-1.json"
        record = json.loads(receipt.read_text())
        record["browser_machine"] = 0
        receipt.write_text(json.dumps(record))
    elif fault == "preflight-inventory":
        other_case = "tests/frontend/browser/test_other.py::test_other"
        for worker in (0, 1):
            original = preflight / f"browser-{worker}" / "browser-collected.json"
            record = {
                "worker": worker,
                "all": [other_case],
                "selected": [other_case] if worker == 0 else [],
            }
            original.write_text(json.dumps(record))
    elif fault == "preflight-collision":
        (preflight / "browser-0/ui.xml").write_text("conflicting report", encoding="utf-8")
    if fault != "none":
        mismatch = "Browser execution inventory differs from original preflight"
        with pytest.raises(
            RuntimeError, match=mismatch if fault == "preflight-inventory" else None
        ):
            parallel.join_reports(profile, lanes)
        assert not completion.REPORT.exists()
    else:
        parallel.join_reports(profile, lanes)
        completion.verify_completion(profile, "2" * 40)
        assert json.loads(completion.REPORT.read_text())["executed_tests"] == {
            "ci": 1,
            "browser": 1,
        }
        assert (completion.REPORT.parent / "browser-0/preflight.log").read_text(
            encoding="utf-8"
        ) == "browser inventory checked"
        for worker in (0, 1, 2, 3, 4, 5):
            assert (completion.REPORT.parent / f"browser-{worker}/ui.xml").is_file()


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "missing-machine",
        "missing-receipt",
        "failed",
        "skipped",
        "missing-backend",
        "swapped-backend",
    ],
)
def test_query_performance_has_separate_required_source_bound_completion(
    hosted_identity, monkeypatch, fault
):
    """Both database machines must pass independently before their original selected suites can join."""
    profile = "selected:ci,databases,performance-queries"
    prepare_plan(profile)
    lanes = Path(".local/ci-lanes")
    for lane, suite, count in (
        ("native", "ci", 1),
        ("databases", "databases", 1),
        *((lane, "databases", 1) for lane in BACKEND_LANES),
        ("performance-queries", "performance-queries", 12),
    ):
        location = lanes / f"ci-reports-{lane}"
        location.mkdir(parents=True)
        cases = "".join(f'<testcase name="{lane}-{index}" />' for index in range(count))
        (location / f"{suite}.xml").write_text(f"<testsuite>{cases}</testsuite>")
        monkeypatch.setattr(completion, "REPORT", location / "suite-completion.json")
        parallel.write_lane_completion(profile, lane, {suite})
    monkeypatch.setattr(completion, "REPORT", hosted_identity / "results/ci/suite-completion.json")
    performance = lanes / "ci-reports-performance-queries"
    if fault == "missing-machine":
        performance.rename(lanes / "ci-reports-unassigned")
    elif fault == "missing-receipt":
        (performance / "lane-completion-performance-queries.json").unlink()
    elif fault == "missing-backend":
        (lanes / "ci-reports-database-contracts-mysql/databases.xml").unlink()
    elif fault == "swapped-backend":
        receipt = (
            lanes
            / "ci-reports-database-contracts-mysql/lane-completion-database-contracts-mysql.json"
        )
        receipt.write_text(
            (
                lanes
                / "ci-reports-database-contracts-mariadb/lane-completion-database-contracts-mariadb.json"
            ).read_text()
        )
    elif fault in {"failed", "skipped"}:
        outcome = "failure" if fault == "failed" else "skipped"
        (performance / "performance-queries.xml").write_text(
            f'<testsuite><testcase name="unsuccessful"><{outcome} /></testcase></testsuite>'
        )
    if fault != "none":
        with pytest.raises((RuntimeError, FileNotFoundError)):
            parallel.join_reports(profile, lanes)
        assert not completion.REPORT.exists()
    else:
        parallel.join_reports(profile, lanes)
        completion.verify_completion(profile, "2" * 40)
        assert json.loads(completion.REPORT.read_text())["executed_tests"] == {
            "ci": 1,
            "databases": 5,
            "performance-queries": 12,
        }


def _assert_shared_database_launch(calls):
    """Separate whole-backend startup from the single selected database test launch."""
    launches = [command for command in calls if "run" in command and "db-tests" in command]
    assert len(launches) == 1
    assert any(command[-3:] == ["postgres-test", "mariadb-test", "mysql-test"] for command in calls)


def _assert_backend_database_launch(calls, lane):
    """Keep the original backend-specific test shard and service expectations."""
    backend = lane.removeprefix("database-contracts-")
    assert any(command[-3:-1] == ["--contract-backend", backend] for command in calls)
    services = {
        "sqlite": [],
        "postgresql": ["postgres-test"],
        "mariadb": ["mariadb-test"],
        "mysql": ["mysql-test"],
    }
    starts = [command[command.index("--wait") + 1 :] for command in calls if "--wait" in command]
    assert starts == ([services[backend]] if services[backend] else [])


def _assert_hosted_database_launches(calls, lane):
    """Check that service setup and database scans belong to their exact hosted lane."""
    assert any("db-tests" in command for command in calls) is (
        lane in {"databases", *BACKEND_LANES, "performance-queries"}
    )
    assert any(command[-1] == "performance-queries" for command in calls) is (
        lane == "performance-queries"
    )
    if lane in {"databases", "performance-queries"}:
        _assert_shared_database_launch(calls)
    if lane in BACKEND_LANES:
        _assert_backend_database_launch(calls, lane)
    if lane == "databases":
        assert any("database-migrations" in command for command in calls)
        assert not any("database-contracts" in command for command in calls)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize(
    "lane",
    ["native", "ha", "browser", "databases", *BACKEND_LANES, "performance-queries", "supervisor"],
)
def test_hosted_controller_executes_only_its_assigned_real_command_boundaries(
    hosted_identity, monkeypatch, lane, fails
):
    """The matrix cannot accidentally repeat native tests in browser, DB or Supervisor jobs."""
    profile = "selected:browser,ci,databases,ha-controls,performance-queries,supervisor,unit-app"
    calls = []
    completed = []

    def run(command, **options):
        """Fail workload launches while allowing inspection, diagnostics and cleanup."""
        calls.append(command)
        if fails and ("run" in command or command[-1] == "script.supervisor.check_supervisor"):
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        parallel,
        "write_lane_completion",
        lambda route, owner, suites, **options: completed.append((owner, suites)),
    )
    from script.ci import check_browser

    def browser(compose, *, machine=None):
        """Record the worker controller boundary and model a terminal worker failure."""
        calls.append(["browser"])
        if fails:
            raise subprocess.CalledProcessError(1, ["browser"])

    monkeypatch.setattr(check_browser, "run_workers", browser)
    monkeypatch.setattr(
        sys,
        "argv",
        ["ci.py", "--prebuilt", "--stage", "tests", "--profile", profile, "--lane", lane]
        + (["--browser-machine", "0"] if lane == "browser" else []),
    )
    if fails:
        with pytest.raises(subprocess.CalledProcessError):
            runpy.run_path(str(ROOT / "script/ci/ci.py"), run_name="__main__")
        assert not completed
        assert any("down" in command for command in calls)
        return
    runpy.run_path(str(ROOT / "script/ci/ci.py"), run_name="__main__")
    assert completed == [(lane, parallel.lane_suites(profile)[lane])]
    assert (["browser"] in calls) is (lane == "browser")
    assert any(command[-1] == "script.supervisor.check_supervisor" for command in calls) is (
        lane == "supervisor"
    )
    assert any("--ci-only" in command for command in calls) is (lane == "native")
    assert any("ha-controls" == command[-1] for command in calls) is (lane == "ha")
    _assert_hosted_database_launches(calls, lane)


@pytest.mark.parametrize(
    "profile,lane,expected",
    [
        ("full", "native", {"native"}),
        ("full", "ha", {"ha", "ha-contracts", "provisioning"}),
        ("full", "databases", {"databases"}),
        ("full+performance-queries", "databases", {"databases"}),
        ("full+performance-queries", "performance-queries", {"performance-queries"}),
        ("documentation", "native", {"documentation"}),
    ],
)
def test_legacy_and_documentation_lanes_retain_original_execution_without_repeating_backends(
    hosted_identity, monkeypatch, profile, lane, expected
):
    """Full native excludes separately assigned databases and documentation starts no unrelated suites."""
    calls = []
    completed = []
    monkeypatch.setattr(subprocess, "run", lambda command, **options: calls.append(command))
    monkeypatch.setattr(
        parallel,
        "write_lane_completion",
        lambda route, owner, suites, **options: completed.append((owner, suites)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["ci.py", "--prebuilt", "--stage", "tests", "--profile", profile, "--lane", lane]
        + (["--browser-machine", "0"] if lane == "browser" else []),
    )
    runpy.run_path(str(ROOT / "script/ci/ci.py"), run_name="__main__")
    assert completed == [(lane, expected)]
    if lane == "native" and profile == "full":
        assert sum(command[-1] == "ha-contracts" for command in calls) == (lane == "ha")
        assert sum(command[-1] == "--without-database-contracts" for command in calls) == 1
        assert not any("db-tests" in command or "ui-tests" in command for command in calls)
    if profile == "documentation":
        launches = [command for command in calls if "run" in command]
        assert len(launches) == 1 and launches[0][-1] == "--documentation-only"
