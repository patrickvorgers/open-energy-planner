"""Cover the real Docker acceptance controller without starting Docker in unit tests."""

import json
import subprocess
import urllib.error
from pathlib import PurePosixPath
from xml.etree import ElementTree

import pytest

from script.ci.ci_scope import path_profile, selected_suites
from script.ha_container import check_ha_container as acceptance
from script.ha_container.check_ha_container import (
    API_TIMEOUT_SECONDS,
    APP_URL,
    RELEASE_API,
    AcceptanceReport,
    AcceptanceRun,
    check_planning_readiness,
    check_session_version,
    finish_acceptance,
    http_status,
    inspect_container,
    latest_release_tag,
    read_token,
    release_version,
    verify_healthcheck_config,
    wait_for_healthy,
)


def _healthcheck_document(health, version=None):
    """Build an inspect document with a readiness probe and optional health details."""
    document = {
        "Config": {
            "Healthcheck": {
                "Test": [
                    "CMD",
                    "python",
                    "-c",
                    (
                        "open('/data/administration-token'); "
                        "urlopen('http://127.0.0.1:8099/v1/planning-readiness')"
                    ),
                ]
            }
        }
    }
    if health is not None:
        document["State"] = {"Status": "running", "Health": health}
    if version is not None:
        document["Version"] = version
    return document


def _acceptance_run(tmp_path, report, timings=None, env=None, compose=None):
    """Build the owned run state used by cleanup tests."""
    return AcceptanceRun(
        compose or ["docker", "compose", "-p", "project", "-f", "compose.ha-container.yaml"],
        "project",
        report,
        env or {"OEP_RELEASE_TAG": "v0.4.0"},
        timings or {"build_and_start": 1.0},
    )


def test_container_route_owner_selects_the_live_docker_acceptance():
    """Controller changes keep control checks and the real Docker acceptance together."""
    script = PurePosixPath("script/ha_container/check_ha_container.py")
    assert selected_suites(path_profile(script)) == {"ci", "container"}
    assert path_profile(PurePosixPath("compose.ha-container.yaml")) == "full"
    assert path_profile(PurePosixPath("Dockerfile.container")) == "full"


def test_release_version_accepts_supported_tags():
    """Release tags map to the stamped application version used by the bundle."""
    assert release_version("v0.4.0") == "0.4.0"
    assert release_version("0.5.1") == "0.5.1"


@pytest.mark.parametrize("tag", ["", "latest", "v0.4", "v0.4.0-beta", "../v0.4.0", None])
def test_release_version_rejects_unsafe_tags(tag):
    """The acceptance build cannot accept arbitrary Docker or URL input."""
    with pytest.raises(RuntimeError, match="Invalid release tag"):
        release_version(tag)


def test_latest_release_tag_uses_explicit_override_without_network(monkeypatch):
    """An explicit release tag skips the GitHub release lookup."""
    monkeypatch.setenv("OEP_RELEASE_TAG", "v0.4.0")
    monkeypatch.setattr(
        acceptance.urllib.request,
        "urlopen",
        lambda *arguments, **options: pytest.fail("network request not expected"),
    )
    assert latest_release_tag() == "v0.4.0"


def test_latest_release_tag_resolves_published_release(monkeypatch):
    """The published release supplies the matching tag and authenticated header."""
    requests = []

    class Response:
        """Provide a minimal JSON response context manager."""

        def __enter__(self):
            """Return the response for the context manager."""
            return self

        def __exit__(self, *_error):
            """Close the response without suppressing errors."""
            return False

        def read(self):
            """Return the release document as JSON bytes."""
            return json.dumps({"tag_name": "v0.4.0"}).encode()

    def open_request(request, timeout):
        """Capture the release request headers and timeout."""
        requests.append((request, timeout))
        return Response()

    monkeypatch.delenv("OEP_RELEASE_TAG", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    monkeypatch.setattr(acceptance.urllib.request, "urlopen", open_request)
    assert latest_release_tag() == "v0.4.0"
    request, timeout = requests[0]
    assert request.full_url == RELEASE_API
    assert request.get_header("Authorization") == "Bearer fixture-token"
    assert timeout == API_TIMEOUT_SECONDS


def test_latest_release_tag_omits_authorization_without_token(monkeypatch):
    """Unauthenticated release lookup still identifies the client safely."""
    requests = []

    class Response:
        """Provide a minimal release document context manager."""

        def __enter__(self):
            """Return the response for the context manager."""
            return self

        def __exit__(self, *_error):
            """Close the response without suppressing errors."""
            return False

        def read(self):
            """Return the release tag document."""
            return json.dumps({"tag_name": "v0.4.0"}).encode()

    def open_request(request, timeout):
        """Capture the release request without network access."""
        requests.append((request, timeout))
        return Response()

    monkeypatch.delenv("OEP_RELEASE_TAG", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(acceptance.urllib.request, "urlopen", open_request)
    assert latest_release_tag() == "v0.4.0"
    assert requests[0][0].get_header("Authorization") is None


def test_latest_release_tag_rejects_invalid_override_and_missing_release_tag(monkeypatch):
    """Invalid overrides and incomplete release metadata fail before build input."""
    monkeypatch.setenv("OEP_RELEASE_TAG", "../v0.4.0")
    with pytest.raises(RuntimeError, match="Invalid release tag"):
        latest_release_tag()

    class Response:
        """Provide a release document without a tag."""

        def __enter__(self):
            """Return the response for the context manager."""
            return self

        def __exit__(self, *_error):
            """Close the response without suppressing errors."""
            return False

        def read(self):
            """Return an incomplete release document."""
            return b"{}"

    monkeypatch.delenv("OEP_RELEASE_TAG")
    monkeypatch.setattr(acceptance.urllib.request, "urlopen", lambda *a, **k: Response())
    with pytest.raises(RuntimeError, match="Invalid release tag"):
        latest_release_tag()


def test_latest_release_tag_reports_lookup_failure_without_secret(monkeypatch):
    """A failed release lookup has a safe error that cannot leak a token."""
    monkeypatch.delenv("OEP_RELEASE_TAG", raising=False)

    def fail(*_arguments, **_options):
        """Simulate an unavailable release API."""
        raise urllib.error.HTTPError(RELEASE_API, 503, "unavailable", {}, None)

    monkeypatch.setattr(acceptance.urllib.request, "urlopen", fail)
    with pytest.raises(RuntimeError, match="latest published release"):
        latest_release_tag()


def test_healthcheck_config_requires_authenticated_readiness_probe():
    """The effective probe must target readiness with the local token file."""
    valid = _healthcheck_document(None)
    verify_healthcheck_config(valid)
    with pytest.raises(RuntimeError, match="authenticated planner readiness"):
        verify_healthcheck_config({"Config": {"Healthcheck": {"Test": ["CMD", "true"]}}})
    with pytest.raises(RuntimeError, match="authenticated planner readiness"):
        verify_healthcheck_config({})


def test_inspect_container_reads_live_document_and_rejects_bad_results(monkeypatch):
    """Docker inspection returns one record and fails safely on errors or bad shape."""
    success = subprocess.CompletedProcess([], 0, stdout=json.dumps([{"Id": "abc"}]), stderr="")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda *a, **k: success)
    assert inspect_container("abc") == {"Id": "abc"}

    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="unavailable")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda *a, **k: failed)
    with pytest.raises(RuntimeError, match="Could not inspect"):
        inspect_container("abc")

    malformed = subprocess.CompletedProcess([], 0, stdout="[]", stderr="")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda *a, **k: malformed)
    with pytest.raises(RuntimeError, match="Unexpected Home Assistant Container inspection"):
        inspect_container("abc")


def test_wait_for_healthy_accepts_successful_probe(monkeypatch):
    """A running healthy container with a successful probe passes verification."""
    document = _healthcheck_document(
        {"Status": "healthy", "FailingStreak": 0, "Log": [{"ExitCode": 0}]}
    )
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: document)
    wait_for_healthy("container-id")


def test_wait_for_healthy_rejects_stopped_or_failing_container(monkeypatch):
    """Stopped containers and unhealthy probe state fail the acceptance case."""
    stopped = {"State": {"Status": "exited", "Health": {"Status": "unhealthy"}}}
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: stopped)
    with pytest.raises(RuntimeError, match="stopped with status exited"):
        wait_for_healthy("container-id")

    starting = _healthcheck_document({"Status": "starting", "FailingStreak": 0})
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: starting)
    clock = iter([0.0, 1.0, 200.0])
    monkeypatch.setattr(acceptance, "monotonic", lambda: next(clock))
    monkeypatch.setattr(acceptance, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="did not become healthy"):
        wait_for_healthy("container-id")


def test_healthcheck_requires_zero_failing_streak_and_successful_probe(monkeypatch):
    """A stale unhealthy probe log cannot qualify as passing health evidence."""
    document = _healthcheck_document(
        {"Status": "healthy", "FailingStreak": 1, "Log": [{"ExitCode": 0}]}
    )
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: document)
    with pytest.raises(RuntimeError, match="failing healthcheck streak"):
        wait_for_healthy("container-id")

    for logs in ([], [{"ExitCode": 1}]):
        document = _healthcheck_document({"Status": "healthy", "FailingStreak": 0, "Log": logs})
        monkeypatch.setattr(
            acceptance, "inspect_container", lambda _identifier, _doc=document: _doc
        )
        with pytest.raises(RuntimeError, match="no successful probe result"):
            wait_for_healthy("container-id")


def test_read_token_validates_secret_without_exposing_value(monkeypatch):
    """The token check accepts a long secret and rejects malformed output safely."""
    secret = "a" * 40
    result = subprocess.CompletedProcess([], 0, stdout=secret + "\n", stderr="")
    monkeypatch.setattr(acceptance, "_compose_run", lambda *arguments, **options: result)
    assert read_token(["compose"], {}) == secret

    invalid = subprocess.CompletedProcess([], 0, stdout="short\ntoken\n", stderr="")
    monkeypatch.setattr(acceptance, "_compose_run", lambda *arguments, **options: invalid)
    with pytest.raises(RuntimeError, match="missing or invalid") as caught:
        read_token(["compose"], {})
    assert "short" not in str(caught.value)

    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="denied")
    monkeypatch.setattr(acceptance, "_compose_run", lambda *arguments, **options: failed)
    with pytest.raises(RuntimeError, match="Could not read the local API token"):
        read_token(["compose"], {})


def test_http_status_sends_bearer_token_and_handles_http_errors(monkeypatch):
    """Local HTTP checks authenticate only when requested and return error statuses."""
    requests = []

    class Opener:
        """Return a fixed successful response and capture the request."""

        def open(self, request, timeout):
            """Record the request and return a successful JSON response."""
            requests.append((request, timeout))
            response = type(
                "Response",
                (),
                {
                    "__enter__": lambda self: self,
                    "__exit__": lambda self, *_error: False,
                    "status": 200,
                    "read": lambda self: b'{"message": null}',
                },
            )()
            return response

    monkeypatch.setattr(acceptance.urllib.request, "build_opener", lambda *_handlers: Opener())
    status, body = http_status(APP_URL + "/v1/planning-readiness", "secret")
    assert (status, body) == (200, b'{"message": null}')
    assert requests[0][0].get_header("Authorization") == "Bearer secret"

    def fail(*_arguments, **_options):
        """Simulate a protected endpoint refusal."""
        raise urllib.error.HTTPError(APP_URL, 401, "unauthorized", {}, None)

    monkeypatch.setattr(
        acceptance.urllib.request,
        "build_opener",
        lambda *_handlers: type(
            "FailingOpener",
            (),
            {"open": staticmethod(fail)},
        )(),
    )
    assert http_status(APP_URL) == (401, b"")


def test_session_and_readiness_require_release_identity_and_authentication(monkeypatch):
    """Session build identity, readiness response and anonymous refusal are checked."""
    responses = iter(
        [
            (
                200,
                json.dumps(
                    {"build_info": {"app": {"version": "0.4.0", "build": "1988.1"}}}
                ).encode(),
            ),
            (200, b'{"message": {"phase": "waiting"}}'),
            (401, b""),
        ]
    )
    monkeypatch.setattr(acceptance, "http_status", lambda *_arguments, **_options: next(responses))
    check_session_version("0.4.0")
    check_planning_readiness("secret")

    monkeypatch.setattr(
        acceptance,
        "http_status",
        lambda *_arguments, **_options: (
            200,
            json.dumps({"build_info": {"app": {"version": "9.9.9", "build": "1"}}}).encode(),
        ),
    )
    with pytest.raises(RuntimeError, match="does not match"):
        check_session_version("0.4.0")


def test_session_version_rejects_http_and_incomplete_build_identity(monkeypatch):
    """Session failures distinguish HTTP, malformed and unstamped build information."""
    monkeypatch.setattr(acceptance, "http_status", lambda *_arguments, **_options: (503, b""))
    with pytest.raises(RuntimeError, match="Setup session returned HTTP 503"):
        check_session_version("0.4.0")

    monkeypatch.setattr(acceptance, "http_status", lambda *_arguments, **_options: (200, b"[]"))
    with pytest.raises(TypeError, match="unexpected response"):
        check_session_version("0.4.0")

    monkeypatch.setattr(
        acceptance,
        "http_status",
        lambda *_arguments, **_options: (200, b'{"build_info": {}}'),
    )
    with pytest.raises(TypeError, match="stamped release build information"):
        check_session_version("0.4.0")

    for document in (
        {"build_info": {"app": {"version": "0.4.0"}}},
        {"build_info": {"app": {"build": "1988.1"}}},
    ):
        monkeypatch.setattr(
            acceptance,
            "http_status",
            lambda *_arguments, _doc=document, **_options: (200, json.dumps(_doc).encode()),
        )
        with pytest.raises(RuntimeError, match="stamped release build information"):
            check_session_version("0.4.0")


def test_planning_readiness_rejects_http_shape_and_anonymous_access(monkeypatch):
    """Readiness requires HTTP 200 with a message and HTTP 401 without the token."""
    monkeypatch.setattr(acceptance, "http_status", lambda *_arguments, **_options: (503, b""))
    with pytest.raises(RuntimeError, match="Planning readiness returned HTTP 503"):
        check_planning_readiness("secret")

    monkeypatch.setattr(acceptance, "http_status", lambda *_arguments, **_options: (200, b"[]"))
    with pytest.raises(RuntimeError, match="unexpected response"):
        check_planning_readiness("secret")

    responses = iter([(200, b'{"message": null}'), (200, b"")])
    monkeypatch.setattr(acceptance, "http_status", lambda *_arguments, **_options: next(responses))
    with pytest.raises(RuntimeError, match="Anonymous planning readiness returned HTTP 200"):
        check_planning_readiness("secret")


def test_acceptance_report_writes_passed_and_failed_cases(tmp_path):
    """JUnit evidence includes every executed case and a failure detail."""
    report = AcceptanceReport(tmp_path / "container.xml")
    report.record("build_release_container", True)
    report.record("planner_readiness", False, "RuntimeError: HTTP 503")
    report.write()
    suite = ElementTree.parse(tmp_path / "container.xml").getroot()
    assert suite.get("tests") == "2"
    assert suite.get("failures") == "1"
    assert [case.get("name") for case in suite.findall("testcase")] == [
        "build_release_container",
        "planner_readiness",
    ]
    assert suite.find("testcase/failure").text == "RuntimeError: HTTP 503"


def test_finish_acceptance_cleans_project_and_records_failure_log(tmp_path, monkeypatch):
    """Cleanup removes the disposable project and image and writes failure evidence."""
    monkeypatch.setattr(acceptance, "RESULTS", tmp_path)
    calls = []

    def run(command, **options):
        """Record cleanup commands and return a generic result."""
        calls.append((command, options))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(acceptance.subprocess, "run", run)
    report = AcceptanceReport(tmp_path / "container.xml")
    report.record("build_release_container", False, "RuntimeError: build failed")
    run_state = _acceptance_run(tmp_path, report)
    finish_acceptance(run_state, RuntimeError("build failed"))
    commands = [command for command, _options in calls]
    assert any("logs" in command and "--tail" in command for command in commands)
    assert any("down" in command and "--volumes" in command for command in commands)
    assert ["docker", "image", "rm", "project-app"] in commands
    assert (tmp_path / "container.xml").exists()
    assert (tmp_path / "container-timings.json").exists()
    assert (tmp_path / "container-failure.log").exists()


def test_finish_acceptance_reports_cleanup_failure_without_hiding_primary(tmp_path, monkeypatch):
    """Cleanup errors are attached as notes when the acceptance already failed."""
    monkeypatch.setattr(acceptance, "RESULTS", tmp_path)

    def run(command, **options):
        """Fail only the Compose teardown command."""
        if "down" in command:
            raise OSError("down failed")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(acceptance.subprocess, "run", run)
    report = AcceptanceReport(tmp_path / "container.xml")
    run_state = _acceptance_run(tmp_path, report)
    primary = RuntimeError("build failed")
    finish_acceptance(run_state, primary)
    assert any("cleanup failed: down failed" in note for note in primary.__notes__)


def test_finish_acceptance_raises_cleanup_failure_after_success(tmp_path, monkeypatch):
    """A cleanup failure becomes the reported error when every case succeeded."""
    monkeypatch.setattr(acceptance, "RESULTS", tmp_path)

    def run(command, **options):
        """Fail the Compose teardown command."""
        if "down" in command:
            raise OSError("down failed")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(acceptance.subprocess, "run", run)
    report = AcceptanceReport(tmp_path / "container.xml")
    report.record("build_release_container", True)
    run_state = _acceptance_run(tmp_path, report)
    with pytest.raises(OSError, match="down failed"):
        finish_acceptance(run_state, None)
    assert (tmp_path / "container.xml").exists()


def test_main_records_all_acceptance_cases_and_cleans_up(monkeypatch, tmp_path):
    """The controller records four passing cases after all live checks succeed."""
    monkeypatch.setattr(acceptance, "RESULTS", tmp_path)
    state = {}

    monkeypatch.setattr(acceptance, "latest_release_tag", lambda: "v0.4.0")
    monkeypatch.setattr(acceptance, "_compose_run", lambda *arguments, **options: None)
    monkeypatch.setattr(acceptance, "container_id", lambda *_arguments: "container-id")
    monkeypatch.setattr(acceptance, "wait_for_healthy", lambda *_arguments: None)
    monkeypatch.setattr(acceptance, "read_token", lambda *_arguments: "a" * 40)
    monkeypatch.setattr(acceptance, "check_session_version", lambda version: None)
    monkeypatch.setattr(acceptance, "check_planning_readiness", lambda token: None)

    def finish(run_state, primary_error):
        """Capture the generated report instead of running Docker cleanup."""
        state["report"] = run_state.report
        state["timings"] = run_state.timings
        state["primary_error"] = primary_error
        run_state.report.write()

    monkeypatch.setattr(acceptance, "finish_acceptance", finish)
    acceptance.main()
    assert state["primary_error"] is None
    assert [name for name, _passed, _message in state["report"].cases] == [
        "build_release_container",
        "container_healthcheck",
        "local_api_token",
        "planner_readiness",
    ]
    assert all(passed for _name, passed, _message in state["report"].cases)
    assert set(state["timings"]) == {"build_and_start", "healthcheck"}
    assert (tmp_path / "container.xml").exists()
