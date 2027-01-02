"""Verify dev deployment bundle selection against mocked GitHub API evidence."""

import io
import os
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest

from tools.select_deploy_bundle import (
    BundleSelectionError,
    github_get,
    select_latest_bundle,
)

API = "https://api.github.com/repos/patrickvorgers/open-energy-planner"
UPSTREAM_ID = 1444075572
FORK_ID = 9244075572
MAIN_SHA = "1" * 40
MAIN_TREE = "a" * 40
CANDIDATE_SHA = "2" * 40
OTHER_TREE = "b" * 40
BUNDLE = "installation-bundle-amd64"
QUALITY_JOB = "Quality and integration (AMD64)"
MAIN_PUSH_RUNS = (
    f"{API}/actions/workflows/checks.yaml/runs"
    f"?branch=main&event=push&head_sha={MAIN_SHA}&status=success&per_page=30"
)
JOB_START = "2026-12-26T12:00:00Z"
JOB_END = "2026-12-26T12:05:00Z"
ARTIFACT_CREATED = "2026-12-26T12:04:00Z"


def _documents(*runs):
    """Build main and first-page successful workflow run evidence."""
    return {
        f"{API}/commits/main": {"sha": MAIN_SHA},
        f"{API}/git/commits/{MAIN_SHA}": {"tree": {"sha": MAIN_TREE}},
        MAIN_PUSH_RUNS: {"total_count": 0, "workflow_runs": []},
        f"{API}/actions/workflows/checks.yaml/runs?status=success&per_page=30&page=1": {
            "total_count": len(runs),
            "workflow_runs": list(runs),
        },
    }


def _run(run_id, *, attempt=1, source_id=UPSTREAM_ID, topic=False):
    """Build a successful Checks run on main or an upstream topic branch."""
    return {
        "id": run_id,
        "head_sha": CANDIDATE_SHA if topic else MAIN_SHA,
        "head_branch": "codex/example" if topic else "main",
        "event": "pull_request" if topic else "workflow_dispatch",
        "repository": {"id": UPSTREAM_ID},
        "head_repository": {"id": source_id},
        "run_attempt": attempt,
        "run_number": run_id,
    }


def _quality_job(run, *, tree=MAIN_TREE, steps=None, conclusion="success"):
    """Build one successful quality job carrying bundle and tested-tree evidence."""
    if steps is None:
        steps = [
            {
                "name": "Build matched private installation bundle",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "name": "Preserve matched installation artifacts",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "name": f"Full CI source tree: {tree} (full)",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "name": f"Selected CI source tree: {tree} (selected:ci)",
                "status": "completed",
                "conclusion": "skipped",
            },
        ]
    return {
        "name": QUALITY_JOB,
        "run_id": run["id"],
        "run_attempt": run["run_attempt"],
        "head_sha": run["head_sha"],
        "status": "completed",
        "conclusion": conclusion,
        "started_at": JOB_START,
        "completed_at": JOB_END,
        "steps": steps,
    }


def _artifact(artifact_id, run, *, expired=False, created_at=ARTIFACT_CREATED):
    """Build one artifact bound to the given run and attempt window."""
    return {
        "id": artifact_id,
        "name": BUNDLE,
        "expired": expired,
        "created_at": created_at,
        "workflow_run": {
            "id": run["id"],
            "head_sha": run["head_sha"],
            "repository_id": run["repository"]["id"],
            "head_repository_id": run["head_repository"]["id"],
        },
    }


def _add_run(documents, run, *, artifacts=(), jobs=None):
    """Register one run's complete artifact and job evidence."""
    documents[f"{API}/actions/runs/{run['id']}/artifacts?per_page=100"] = {
        "total_count": len(artifacts),
        "artifacts": list(artifacts),
    }
    if jobs is None:
        jobs = [_quality_job(run)]
    documents[f"{API}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"] = {
        "total_count": len(jobs),
        "jobs": jobs,
    }


def _add_main_reuse(documents, *, tree=MAIN_TREE, artifact_id=4304):
    """Record the existing main Checks log format for reuse of candidate build 304.2."""
    main_push = {**_run(306), "event": "push"}
    documents[MAIN_PUSH_RUNS] = {"total_count": 1, "workflow_runs": [main_push]}
    job = {
        **_quality_job(
            main_push,
            steps=[
                {
                    "name": "Reuse an identical validated main merge when proven",
                    "status": "completed",
                    "conclusion": "success",
                }
            ],
        ),
        "id": 6306,
        "name": "candidate / Candidate and pre-build checks",
    }
    _add_run(documents, main_push, jobs=[job])
    run_url = "https://github.com/patrickvorgers/open-energy-planner/actions/runs/304"
    documents[f"{API}/actions/jobs/6306/logs"] = (
        f"2026-12-26T12:06:01.0000000Z Identical tested Git tree: `{tree}`.\n"
        "2026-12-26T12:06:01.0000100Z \n"
        "2026-12-26T12:06:01.0000200Z "
        f"Reuse [successful candidate run 304]({run_url}) and its "
        f"[original installation bundle 304.2]({run_url}/artifacts/{artifact_id}). "
        "No new installation build was created.\n"
    )


def test_selects_newest_bundle_from_tested_tree_and_pins_artifact():
    """Newest run without an unexpired matching tested tree is skipped for exact asset proof."""
    no_bundle = _run(301)
    expired_bundle = _run(302)
    wrong_tree = _run(303)
    matching = _run(304, attempt=2, topic=True)
    older_match = _run(305)
    documents = _documents(no_bundle, expired_bundle, wrong_tree, matching, older_match)
    _add_run(documents, no_bundle)
    _add_run(
        documents,
        expired_bundle,
        artifacts=[_artifact(4302, expired_bundle, expired=True)],
    )
    _add_run(
        documents,
        wrong_tree,
        artifacts=[_artifact(4303, wrong_tree)],
        jobs=[_quality_job(wrong_tree, tree=OTHER_TREE)],
    )
    _add_run(documents, matching, artifacts=[_artifact(4304, matching)])
    _add_main_reuse(documents)
    requested = []

    def get(url):
        """Serve only mocked API responses and record requested URLs."""
        requested.append(url)
        return documents[url]

    assert select_latest_bundle(get) == (304, 4304, "304.2")
    assert any("status=success&per_page=30&page=1" in url for url in requested)
    assert f"{API}/git/commits/{CANDIDATE_SHA}" not in requested
    assert not any("/actions/runs/305/artifacts" in url for url in requested)


def test_upstream_topic_bundle_requires_main_reuse_proof():
    """An upstream topic wrapper cannot authorize its own matching artifact."""
    topic = _run(304, attempt=2, topic=True)
    documents = _documents(topic)
    _add_run(documents, topic, artifacts=[_artifact(4304, topic)])

    with pytest.raises(BundleSelectionError, match=f"current main commit {MAIN_SHA}"):
        select_latest_bundle(documents.__getitem__)


@pytest.mark.parametrize(
    ("tree", "artifact_id", "error"),
    [
        (OTHER_TREE, 4304, "Invalid main Checks reuse evidence"),
        (MAIN_TREE, 4305, "differs from main's reuse evidence"),
    ],
)
def test_main_reuse_proof_must_match_tree_and_artifact(tree, artifact_id, error):
    """A trusted receipt cannot authorize a different tree or artifact."""
    topic = _run(304, attempt=2, topic=True)
    documents = _documents(topic)
    _add_run(documents, topic, artifacts=[_artifact(4304, topic)])
    _add_main_reuse(documents, tree=tree, artifact_id=artifact_id)

    with pytest.raises(BundleSelectionError, match=error):
        select_latest_bundle(documents.__getitem__)


def test_fork_run_cannot_claim_current_main_tree():
    """Only upstream candidates qualify even when a newer fork claims matching evidence."""
    fork_run = _run(391, source_id=FORK_ID)
    upstream_run = _run(390)
    documents = _documents(fork_run, upstream_run)
    _add_run(documents, fork_run, artifacts=[_artifact(4391, fork_run)])
    _add_run(documents, upstream_run, artifacts=[_artifact(4390, upstream_run)])
    del documents[f"{API}/actions/runs/391/artifacts?per_page=100"]

    assert select_latest_bundle(documents.__getitem__) == (390, 4390, "390.1")


def test_bundle_artifact_must_also_identify_upstream_repository():
    """Reject an artifact with a fork identity even when its run and tree match."""
    run = _run(392)
    documents = _documents(run)
    artifact = _artifact(4392, run)
    artifact["workflow_run"]["head_repository_id"] = FORK_ID
    _add_run(documents, run, artifacts=[artifact])

    with pytest.raises(BundleSelectionError, match="not bound to the selected Checks run"):
        select_latest_bundle(documents.__getitem__)


def test_evidence_lookup_failure_stops_instead_of_falling_back():
    """An API failure for the newest bundle cannot silently select an older run."""
    newer = _run(401)
    older = _run(402)
    documents = _documents(newer, older)
    _add_run(documents, newer, artifacts=[_artifact(4501, newer)])
    _add_run(documents, older, artifacts=[_artifact(4502, older)])
    jobs_url = f"{API}/actions/runs/401/attempts/1/jobs?per_page=100"
    requested = []

    def get(url):
        """Fail the newest run's quality evidence while retaining older responses."""
        requested.append(url)
        if url == jobs_url:
            raise OSError("HTTP 503")
        return documents[url]

    with pytest.raises(BundleSelectionError, match="Could not read Checks jobs for run 401"):
        select_latest_bundle(get)
    assert not any("/actions/runs/402/artifacts" in url for url in requested)


def test_missing_tested_tree_evidence_fails_closed():
    """A bundle without a unique successful tested-tree marker is never installed."""
    run = _run(451)
    documents = _documents(run)
    steps = [
        {
            "name": "Build matched private installation bundle",
            "status": "completed",
            "conclusion": "success",
        },
        {
            "name": "Preserve matched installation artifacts",
            "status": "completed",
            "conclusion": "success",
        },
    ]
    _add_run(
        documents,
        run,
        artifacts=[_artifact(4551, run)],
        jobs=[_quality_job(run, steps=steps)],
    )

    with pytest.raises(BundleSelectionError, match="missing or ambiguous tested tree evidence"):
        select_latest_bundle(documents.__getitem__)


def test_bundle_must_be_created_by_the_current_quality_job_attempt():
    """An unexpired artifact from another run attempt does not qualify for the current job."""
    stale = _run(471)
    current = _run(472)
    documents = _documents(stale, current)
    _add_run(
        documents,
        stale,
        artifacts=[_artifact(4701, stale, created_at="2026-12-26T11:59:00Z")],
    )
    _add_run(documents, current, artifacts=[_artifact(4702, current)])

    assert select_latest_bundle(documents.__getitem__) == (472, 4702, "472.1")


def test_ambiguous_current_bundle_artifacts_fail_closed():
    """Two current bundle artifacts for one attempt cannot be selected deterministically."""
    run = _run(501)
    documents = _documents(run)
    _add_run(documents, run, artifacts=[_artifact(5501, run), _artifact(5502, run)])

    with pytest.raises(BundleSelectionError, match="ambiguous current installation bundle"):
        select_latest_bundle(documents.__getitem__)


def test_paginates_successful_runs_until_a_matching_bundle_is_found():
    """A full first page without a match continues with the next successful-run page."""
    first_page = [_run(1000 + index) for index in range(30)]
    matching = _run(2000)
    documents = _documents(*first_page)
    first_url = f"{API}/actions/workflows/checks.yaml/runs?status=success&per_page=30&page=1"
    documents[first_url]["total_count"] = 31
    documents[f"{API}/actions/workflows/checks.yaml/runs?status=success&per_page=30&page=2"] = {
        "total_count": 31,
        "workflow_runs": [matching],
    }
    _add_run(documents, matching, artifacts=[_artifact(6500, matching)])

    def get(url):
        """Treat all first-page runs as bundleless and return the matching second page."""
        if url.startswith(f"{API}/actions/runs/10") and url.endswith("/artifacts?per_page=100"):
            return {"total_count": 0, "artifacts": []}
        return documents[url]

    assert select_latest_bundle(get) == (2000, 6500, "2000.1")


def test_no_matching_bundle_fails_with_current_main_sha():
    """Expired and different-tree bundles never stand in for the current main tree."""
    wrong_tree = _run(401)
    expired_bundle = _run(402)
    documents = _documents(wrong_tree, expired_bundle)
    _add_run(
        documents,
        wrong_tree,
        artifacts=[_artifact(4401, wrong_tree)],
        jobs=[_quality_job(wrong_tree, tree=OTHER_TREE)],
    )
    _add_run(
        documents,
        expired_bundle,
        artifacts=[_artifact(4402, expired_bundle, expired=True)],
    )

    with pytest.raises(BundleSelectionError, match=f"current main commit {MAIN_SHA}"):
        select_latest_bundle(documents.__getitem__)


def test_github_get_bounds_request_timeout(monkeypatch):
    """The GitHub REST reader uses the same finite request timeout as the sibling client."""
    seen = {}

    class Response:
        """Expose one JSON response body as a context manager."""

        def __enter__(self):
            """Return the mocked response body."""
            return io.StringIO('{"ok": true}')

        def __exit__(self, *_arguments):
            """Close without suppressing exceptions."""
            return False

    def urlopen(request, timeout=None):
        """Verify the read timeout and credential scope on a storage redirect."""
        seen["timeout"] = timeout
        redirect = urllib.request.HTTPRedirectHandler().redirect_request(
            request, None, 302, "Found", {}, "https://storage.example.invalid/job-log"
        )
        assert request.get_header("Authorization") == "Bearer token"
        assert not redirect.has_header("Authorization")
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert github_get("token")("https://api.github.com/example") == {"ok": True}
    assert seen == {"timeout": 20}


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires Bash on POSIX")
@pytest.mark.parametrize(
    ("names", "override", "running", "docker_error", "exit_code", "message"),
    [
        (
            "app_35c3ba25_open_energy_planner",
            "",
            "true",
            "",
            78,
            "Container: app_35c3ba25_open_energy_planner",
        ),
        (
            "addon_35c3ba25_open_energy_planner",
            "",
            "true",
            "",
            78,
            "Container: addon_35c3ba25_open_energy_planner",
        ),
        (
            "app_local_open_energy_planner",
            "",
            "true",
            "",
            78,
            "Container: app_local_open_energy_planner",
        ),
        ("open-energy-planner", "", "true", "", 78, "Container: open-energy-planner"),
        ("oep", "", "true", "", 78, "Container: oep"),
        ("app_35c3ba25_open_energy_planner_backup", "", "true", "", 1, "OEP container not found."),
        (
            "app_35c3ba25_open_energy_planner\noep",
            "",
            "false",
            "",
            1,
            "Multiple OEP containers found.",
        ),
        (
            "app_35c3ba25_open_energy_planner",
            "",
            "false",
            "",
            78,
            "Container: app_35c3ba25_open_energy_planner",
        ),
        ("", "custom-oep", "true", "ps", 78, "Container: custom-oep"),
        ("", "custom-oep", "false", "ps", 78, "Container: custom-oep"),
        ("", "", "true", "ps", 42, ""),
        ("app_35c3ba25_open_energy_planner", "", "true", "inspect", 42, ""),
    ],
)
def test_deploy_selects_one_eligible_container_before_download(
    tmp_path, names, override, running, docker_error, exit_code, message
):
    """Run the real entry point, stopping at its first download on a valid target."""
    mocks = tmp_path / "docker-and-download.sh"
    mocks.write_text(
        """\
docker() {
    if [[ "$1" == "$DOCKER_ERROR" ]]; then return 42; fi
    case "$*" in
        "ps -a --format {{.Names}}") printf '%s\\n' "$DOCKER_NAMES" ;;
        "inspect -f {{.Id}} $EXPECTED_CONTAINER") echo old-id ;;
        *) exit 99 ;;
    esac
}
ha() { exit 99; }
mktemp() { printf '%s\\n' "$TEST_TEMP_DIR"; }
curl() { printf '%s\\n' '{"tag_name":"v1"}'; return 78; }
""",
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[2] / "tools" / "deploy_on_ha.sh"
    expected_name = override or names.partition("\n")[0]
    completed = subprocess.run(
        ["bash", str(script)],
        env={
            **os.environ,
            "BASH_ENV": str(mocks),
            "CONTAINER": override,
            "DOCKER_NAMES": names,
            "DOCKER_RUNNING": running,
            "DOCKER_ERROR": docker_error,
            "EXPECTED_CONTAINER": expected_name,
            "TEST_TEMP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == exit_code, completed
    if message:
        assert message in completed.stdout
    else:
        assert not completed.stdout


@pytest.fixture
def deploy_entrypoint(tmp_path):
    """Run the real deploy script against a disposable simulated Docker host."""
    mocks = tmp_path / "deploy.sh"
    mocks.write_text(
        """\
docker() {
    printf '%s\\n' "$*" >>"$TRACE"
    case "$1 $2" in
        "inspect -f")
            case "$3" in
                '{{.Id}}')
                    if [ -e "$SWITCHED" ] && [ "$FAILURE" != reused-container ]; then
                        echo replacement-id
                    else
                        echo container-id
                    fi ;;
                '{{.State.Running}}')
                    if [ -e "$SWITCHED" ]; then echo true; else echo "$DOCKER_RUNNING"; fi ;;
                '{{.Config.Image}}') echo test/oep:2026.12.5 ;;
                '{{.Image}}')
                    if [ -e "$SWITCHED" ] && [ "$FAILURE" != wrong-image ]; then
                        echo sha256:new
                    else
                        echo sha256:old
                    fi ;;
                *Mounts*)
                    if [ "$FAILURE" = changed-mount ] && [ -e "$SWITCHED" ]; then
                        echo 'volume|new|/other/path|true'
                    elif [ "$FAILURE" != no-mount ]; then
                        echo 'bind||/original/data|true'
                    fi ;;
                *compose.project\\\"*) if [ "$MANAGER" = compose ]; then echo project; fi ;;
                *compose.service*) echo app ;;
                *compose.project.working_dir*) echo "$TEST_TEMP_DIR" ;;
                *compose.project.config_files*) echo "$TEST_TEMP_DIR/compose.yaml" ;;
                *compose.config-hash*) echo original ;;
                *) exit 99 ;;
            esac ;;
        "image inspect") echo "$ARCHITECTURE" ;;
        "buildx version")
            case "$BUILDX" in
                available) echo 'github.com/docker/buildx v0.38.1' ;;
                missing) echo 'docker: unknown command: docker buildx' >&2; return 1 ;;
                broken) echo 'buildx: cannot execute binary file' >&2; return 126 ;;
                *) exit 99 ;;
            esac ;;
        "buildx build")
            [[ "$3 $4" == '--load --iidfile' ]] || return 99
            if [ "$FAILURE" = build ]; then return 42; fi
            echo sha256:new >"$5" ;;
        "build --iidfile")
            [[ "$DOCKER_BUILDKIT" == 0 ]] || return 99
            if [ "$FAILURE" = build ]; then return 42; fi
            echo sha256:new >"$3" ;;
        "run --rm")
            if [ "$FAILURE" = wrong-build ]; then echo 41.1; else echo 42.1; fi ;;
        "exec -w") echo 42.1 ;;
        "compose --project-name")
            case "$*" in
                *' config --hash app')
                    if [ "$FAILURE" = changed-config ]; then echo 'app changed'; else echo 'app original'; fi ;;
                *' ps --all --quiet app') echo container-id ;;
                *' up --detach --no-deps --force-recreate --no-build --pull never app')
                    touch "$SWITCHED" ;;
                *) exit 99 ;;
            esac ;;
        tag*) ;;
        *) exit 99 ;;
    esac
}
ha() {
    printf 'ha %s\\n' "$*" >>"$TRACE"
    if [ "$2" = start ]; then touch "$SWITCHED"; fi
}
curl() {
    case "$*" in
        *'/releases/latest') echo '{"tag_name":"v2026.12.6"}' ;;
        *'/artifacts?per_page=100'*)
            echo '{"artifacts":[{"name":"installation-bundle-amd64","expired":false,"id":43}]}' >"${@: -1}" ;;
        *'/actions/artifacts/43/zip'*) touch "${@: -1}" ;;
        *) printf 'hash  ha-app-repository.tar.gz\\n' >"$3" ;;
    esac
}
sha256sum() { cat >/dev/null; }
tar() {
    mkdir -p "$4/src/open_energy_planner"
    echo '{"version":"0.0.0.dev0","build":"42.1"}' >"$4/src/open_energy_planner/build-info.json"
    echo 'FROM scratch' >"$4/Dockerfile"
}
unzip() {
    if [[ "$5" == */artifact ]]; then
        touch "$5/ha-app-repository.tar.gz" "$5/open_energy_planner.zip"
    else
        echo '{"version":"0.0.0.dev0"}' >"$5/manifest.json"
    fi
}
rm() {
    if [[ "${*: -1}" == /config/* ]]; then return 0; fi
    command rm "$@"
}
mkdir() {
    if [[ "${*: -1}" == /config/* ]]; then return 0; fi
    command mkdir "$@"
}
cp() {
    if [[ "${*: -1}" == /config/* ]]; then
        grep -q '"version": "2026.12.6"' "${@: -2:1}/manifest.json"
        printf 'integration installed\\n' >>"$TRACE"
        return
    fi
    if [[ "${@: -2:1}" != /config/* ]]; then command cp "$@"; fi
}
""",
        encoding="utf-8",
    )
    recipe = tmp_path / "recreate"
    recipe.write_text(
        '#!/bin/sh\nprintf "recipe %s %s\\n" "$1" "$2" >>"$TRACE"\ntouch "$SWITCHED"\n',
        encoding="utf-8",
    )
    recipe.chmod(0o700)

    def run(manager, running, *, dev=False, failure="", architecture="amd64", buildx="missing"):
        """Return the process result and sequence of host operations."""
        trace = tmp_path / "trace"
        container = "app_35c3ba25_open_energy_planner" if manager == "supervisor" else "oep"
        script = Path(__file__).resolve().parents[2] / "tools" / "deploy_on_ha.sh"
        completed = subprocess.run(
            ["bash", str(script)],
            env={
                **os.environ,
                "BASH_ENV": str(mocks),
                "CONTAINER": container,
                "DOCKER_RUNNING": running,
                "FAILURE": failure,
                "ARCHITECTURE": architecture,
                "BUILDX": buildx,
                "MANAGER": manager,
                "OEP_RECREATE": "" if failure == "no-recipe" else str(recipe),
                "GITHUB_TOKEN": "fixture-only" if dev else "",
                "RUN_ID": "42",
                "TEST_TEMP_DIR": str(tmp_path),
                "TRACE": str(trace),
                "SWITCHED": str(tmp_path / "switched"),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        commands = trace.read_text(encoding="utf-8")
        return completed, commands

    return run


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires Bash on POSIX")
@pytest.mark.parametrize("buildx", ["available", "missing"])
@pytest.mark.parametrize(
    ("manager", "running", "architecture", "mode"),
    [
        ("supervisor", "true", "amd64", "Dev mode"),
        ("supervisor", "false", "arm64", "Release mode"),
        ("compose", "true", "amd64", "Release mode"),
        ("compose", "false", "amd64", "Dev mode"),
        ("direct", "true", "amd64", "Dev mode"),
        ("direct", "false", "amd64", "Release mode"),
    ],
)
def test_deploy_recreates_target_before_integration(
    deploy_entrypoint, manager, running, architecture, mode, buildx
):
    """Both downloads build once and verify the replacement before integration install."""
    completed, commands = deploy_entrypoint(
        manager, running, dev=mode == "Dev mode", architecture=architecture, buildx=buildx
    )
    assert "\ncp " not in commands
    assert "restart oep" not in commands
    assert completed.returncode == 0, completed
    assert "DEPLOY_DONE" in completed.stdout
    assert mode in completed.stdout
    assert f"--platform linux/{architecture}" in commands
    build_commands = [command for command in commands.splitlines() if "--iidfile" in command]
    assert len(build_commands) == 1
    expected_builder = "buildx build --load" if buildx == "available" else "build"
    assert build_commands[0].startswith(f"{expected_builder} --iidfile ")
    assert commands.index(build_commands[0]) < commands.index("tag sha256:new test/oep:2026.12.5")
    assert commands.index("exec -w /app") < commands.index("integration installed")
    if manager == "supervisor":
        expected_ha_arch = "aarch64" if architecture == "arm64" else "amd64"
        assert f"--label io.hass.arch={expected_ha_arch}" in commands
        assert "ha apps start 35c3ba25_open_energy_planner" in commands
        assert ("ha apps stop 35c3ba25_open_energy_planner" in commands) == (running == "true")
    elif manager == "compose":
        assert "up --detach --no-deps --force-recreate --no-build --pull never app" in commands
    else:
        assert "recipe oep test/oep:2026.12.5" in commands


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires Bash on POSIX")
@pytest.mark.parametrize(("buildx", "exit_code"), [("available", 42), ("broken", 126)])
def test_deploy_does_not_fall_back_or_stop_app_on_buildx_error(
    deploy_entrypoint, buildx, exit_code
):
    """A broken plugin or failed Buildx build leaves the original app running."""
    completed, commands = deploy_entrypoint("supervisor", "true", failure="build", buildx=buildx)
    assert completed.returncode == exit_code, completed
    assert ("buildx build --load" in commands) == (buildx == "available")
    assert "\nbuild --iidfile" not in commands
    assert "\nha apps " not in commands
    assert "\ntag " not in commands
    assert "integration installed" not in commands


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires Bash on POSIX")
@pytest.mark.parametrize(
    ("manager", "failure", "message", "builds", "switches"),
    [
        ("supervisor", "build", "Building replacement image", True, False),
        ("supervisor", "wrong-build", "does not load the expected build", True, False),
        ("supervisor", "no-mount", "persistent, writable /data", False, False),
        ("supervisor", "wrong-image", "expected a running replacement", True, True),
        ("supervisor", "reused-container", "expected a running replacement", True, True),
        ("compose", "changed-mount", "expected a running replacement", True, True),
        ("compose", "changed-config", "original configuration", False, False),
        ("direct", "no-recipe", "Set OEP_RECREATE", False, False),
    ],
)
def test_deploy_rejects_unsafe_replacements(
    tmp_path, deploy_entrypoint, manager, failure, message, builds, switches
):
    """A missing prerequisite or mismatched replacement prevents integration install."""
    completed, commands = deploy_entrypoint(manager, "true", failure=failure)
    assert completed.returncode != 0, completed
    assert message in completed.stdout
    assert "Installing integration" not in completed.stdout
    assert ("build --iidfile" in commands) == builds
    assert (tmp_path / "switched").exists() == switches
    assert ("ha apps stop" in commands) == (manager == "supervisor" and switches)
