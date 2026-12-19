"""Cover the real Docker acceptance controller without starting Docker in unit tests."""

import json
import subprocess
import urllib.error
from pathlib import PurePosixPath
from xml.etree import ElementTree

import pytest

from script.ci.ci_scope import path_profile, selected_suites
from script.ha_container import check_ha_container as acceptance


def test_container_route_owner_selects_the_live_docker_acceptance():
    """Controller changes keep control checks and the real Docker acceptance together."""
    script = PurePosixPath("script/ha_container/check_ha_container.py")
    assert selected_suites(path_profile(script)) == {"ci", "container"}
    assert path_profile(PurePosixPath("compose.ha-container.yaml")) == "full"
    assert path_profile(PurePosixPath("Dockerfile.container")) == "full"


def test_release_version_accepts_supported_tags():
    """Release tags map to the stamped application version used by the bundle."""
    assert acceptance.release_version("v0.4.0") == "0.4.0"
    assert acceptance.release_version("0.5.1") == "0.5.1"


@pytest.mark.parametrize("tag", ["", "latest", "v0.4", "v0.4.0-beta", "../v0.4.0", None])
def test_release_version_rejects_unsafe_tags(tag):
    """The acceptance build cannot accept arbitrary Docker or URL input."""
    with pytest.raises(RuntimeError, match="Invalid release tag"):
        acceptance.release_version(tag)


def test_latest_release_tag_uses_explicit_override_without_network(monkeypatch):
    """An explicit release tag skips the GitHub release lookup."""
    monkeypatch.setenv("OEP_RELEASE_TAG", "v0.4.0")
    monkeypatch.setattr(
        acceptance.urllib.request,
        "urlopen",
        lambda *arguments, **options: pytest.fail("network request not expected"),
    )
    assert acceptance.latest_release_tag() == "v0.4.0"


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
    assert acceptance.latest_release_tag() == "v0.4.0"
    request, timeout = requests[0]
    assert request.full_url == acceptance.RELEASE_API
    assert request.get_header("Authorization") == "Bearer fixture-token"
    assert timeout == acceptance.API_TIMEOUT_SECONDS


def test_latest_release_tag_reports_lookup_failure_without_secret(monkeypatch):
    """A failed release lookup has a safe error that cannot leak a token."""
    monkeypatch.delenv("OEP_RELEASE_TAG", raising=False)

    def fail(*_arguments, **_options):
        """Simulate an unavailable release API."""
        raise urllib.error.HTTPError(acceptance.RELEASE_API, 503, "unavailable", {}, None)

    monkeypatch.setattr(acceptance.urllib.request, "urlopen", fail)
    with pytest.raises(RuntimeError, match="latest published release"):
        acceptance.latest_release_tag()


def test_healthcheck_config_requires_authenticated_readiness_probe():
    """The effective probe must target readiness with the local token file."""
    valid = {
        "Config": {
            "Healthcheck": {
                "Test": [
                    "CMD",
                    "python",
                    "-c",
                    (
                        "open('/data/administration-token')\n"
                        "urllib.request.urlopen('http://127.0.0.1:8099/v1/planning-readiness')"
                    ),
                ]
            }
        }
    }
    acceptance.verify_healthcheck_config(valid)
    with pytest.raises(RuntimeError, match="authenticated planner readiness"):
        acceptance.verify_healthcheck_config({"Config": {"Healthcheck": {"Test": ["CMD", "true"]}}})


def test_wait_for_healthy_accepts_successful_probe(monkeypatch):
    """A running healthy container with a successful probe passes verification."""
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
        },
        "State": {
            "Status": "running",
            "Health": {
                "Status": "healthy",
                "FailingStreak": 0,
                "Log": [{"ExitCode": 0}],
            },
        },
    }
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: document)
    acceptance.wait_for_healthy(["compose"], {}, "container-id")


def test_wait_for_healthy_rejects_stopped_or_failing_container(monkeypatch):
    """Stopped containers and unhealthy probe state fail the acceptance case."""
    stopped = {"State": {"Status": "exited", "Health": {"Status": "unhealthy"}}}
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: stopped)
    with pytest.raises(RuntimeError, match="stopped with status exited"):
        acceptance.wait_for_healthy(["compose"], {}, "container-id")

    starting = {
        "Config": {
            "Healthcheck": {
                "Test": ["open('/data/administration-token')", "/v1/planning-readiness"]
            }
        },
        "State": {"Status": "running", "Health": {"Status": "starting", "FailingStreak": 0}},
    }
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: starting)
    clock = iter([0.0, 1.0, 200.0])
    monkeypatch.setattr(acceptance, "monotonic", lambda: next(clock))
    monkeypatch.setattr(acceptance, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="did not become healthy"):
        acceptance.wait_for_healthy(["compose"], {}, "container-id")


def test_healthcheck_requires_zero_failing_streak_and_successful_probe(monkeypatch):
    """A stale unhealthy probe log cannot qualify as passing health evidence."""
    document = {
        "Config": {
            "Healthcheck": {
                "Test": ["open('/data/administration-token')", "/v1/planning-readiness"]
            }
        },
        "State": {
            "Status": "running",
            "Health": {
                "Status": "healthy",
                "FailingStreak": 1,
                "Log": [{"ExitCode": 0}],
            },
        },
    }
    monkeypatch.setattr(acceptance, "inspect_container", lambda _identifier: document)
    with pytest.raises(RuntimeError, match="failing healthcheck streak"):
        acceptance.wait_for_healthy(["compose"], {}, "container-id")


def test_read_token_validates_secret_without_exposing_value(monkeypatch):
    """The token check accepts a long secret and rejects malformed output safely."""
    secret = "a" * 40
    result = subprocess.CompletedProcess([], 0, stdout=secret + "\n", stderr="")
    monkeypatch.setattr(acceptance, "_compose_run", lambda *arguments, **options: result)
    assert acceptance.read_token(["compose"], {}) == secret

    invalid = subprocess.CompletedProcess([], 0, stdout="short\ntoken\n", stderr="")
    monkeypatch.setattr(acceptance, "_compose_run", lambda *arguments, **options: invalid)
    with pytest.raises(RuntimeError, match="missing or invalid") as caught:
        acceptance.read_token(["compose"], {})
    assert "short" not in str(caught.value)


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
    status, body = acceptance.http_status(acceptance.APP_URL + "/v1/planning-readiness", "secret")
    assert (status, body) == (200, b'{"message": null}')
    assert requests[0][0].get_header("Authorization") == "Bearer secret"

    def fail(*_arguments, **_options):
        """Simulate a protected endpoint refusal."""
        raise urllib.error.HTTPError(acceptance.APP_URL, 401, "unauthorized", {}, None)

    monkeypatch.setattr(
        acceptance.urllib.request,
        "build_opener",
        lambda *_handlers: type(
            "FailingOpener",
            (),
            {"open": staticmethod(fail)},
        )(),
    )
    assert acceptance.http_status(acceptance.APP_URL) == (401, b"")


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
    acceptance.check_session_version("0.4.0")
    acceptance.check_planning_readiness("secret")

    monkeypatch.setattr(
        acceptance,
        "http_status",
        lambda *_arguments, **_options: (
            200,
            json.dumps({"build_info": {"app": {"version": "9.9.9", "build": "1"}}}).encode(),
        ),
    )
    with pytest.raises(RuntimeError, match="does not match"):
        acceptance.check_session_version("0.4.0")


def test_acceptance_report_writes_passed_and_failed_cases(tmp_path):
    """JUnit evidence includes every executed case and a failure detail."""
    report = acceptance.AcceptanceReport(tmp_path / "container.xml")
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
    report = acceptance.AcceptanceReport(tmp_path / "container.xml")
    report.record("build_release_container", False, "RuntimeError: build failed")
    acceptance.finish_acceptance(
        ["docker", "compose", "-p", "project", "-f", "compose.ha-container.yaml"],
        "project",
        report,
        {"OEP_RELEASE_TAG": "v0.4.0"},
        {"build_and_start": 1.0},
        RuntimeError("build failed"),
    )
    commands = [command for command, _options in calls]
    assert any("logs" in command and "--tail" in command for command in commands)
    assert any("down" in command and "--volumes" in command for command in commands)
    assert ["docker", "image", "rm", "project-app"] in commands
    assert (tmp_path / "container.xml").exists()
    assert (tmp_path / "container-timings.json").exists()
    assert (tmp_path / "container-failure.log").exists()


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

    def finish(compose, project, report, env, timings, primary_error):
        """Capture the generated report instead of running Docker cleanup."""
        state["report"] = report
        state["timings"] = timings
        state["primary_error"] = primary_error
        report.write()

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
