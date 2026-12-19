"""Build and verify the real Home Assistant Container Docker route in CI."""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4
from xml.etree import ElementTree

from script.supervisor.diagnostics import redact_diagnostics

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "results/ci"
RELEASE_API = "https://api.github.com/repos/patrickvorgers/open-energy-planner/releases/latest"
RELEASE_TAG_PATTERN = r"v?\d+\.\d+\.\d+"
APP_URL = "http://127.0.0.1:8099"
TOKEN_PATH = "/data/administration-token"
MIN_TOKEN_LENGTH = 24
PROCESS_TIMEOUT_SECONDS = 1200
QUERY_TIMEOUT_SECONDS = 60
HEALTH_TIMEOUT_SECONDS = 180
HEALTH_POLL_SECONDS = 2
API_TIMEOUT_SECONDS = 30


def release_version(tag):
    """Return the stamped application version for a validated release tag."""
    if not isinstance(tag, str) or re.fullmatch(RELEASE_TAG_PATTERN, tag) is None:
        raise RuntimeError("Invalid release tag for the Container acceptance build")
    return tag.removeprefix("v")


def latest_release_tag():
    """Use an explicit tag or resolve the latest published GitHub release."""
    configured = os.environ.get("OEP_RELEASE_TAG", "").strip()
    if configured:
        release_version(configured)
        return configured
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "open-energy-planner-ha-container-acceptance",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(RELEASE_API, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            release = json.load(response)
    except (OSError, ValueError):
        raise RuntimeError("Could not resolve the latest published release") from None
    tag = release.get("tag_name") if isinstance(release, dict) else None
    release_version(tag)
    return tag


def redact_output(transcript):
    """Keep failure output diagnostic without exposing credentials or identifiers."""
    return redact_diagnostics(transcript)


def capture_failure(compose, env):
    """Keep bounded redacted container logs for a failed acceptance run."""
    result = subprocess.run(
        [*compose, "logs", "--no-color", "--tail", "200"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=QUERY_TIMEOUT_SECONDS,
        env=env,
    )
    transcript = (result.stdout or "") + (result.stderr or "")
    (RESULTS / "container-failure.log").write_text(
        redact_output(transcript) or "Container diagnostic output unavailable.\n",
        encoding="utf-8",
    )


class AcceptanceReport:
    """Collect executed acceptance cases and write JUnit evidence."""

    def __init__(self, path):
        """Keep the report destination and an initially empty case list."""
        self.path = path
        self.cases = []

    def record(self, name, passed, message=None):
        """Keep one executed case, including its safe failure context."""
        self.cases.append((name, passed, message))

    def write(self):
        """Write a JUnit report that completion checks can validate."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        suite = ElementTree.Element(
            "testsuite",
            name="container",
            tests=str(len(self.cases)),
            failures=str(sum(not passed for _, passed, _ in self.cases)),
        )
        for name, passed, message in self.cases:
            case = ElementTree.SubElement(
                suite, "testcase", classname="ha_container_acceptance", name=name
            )
            if not passed:
                failure = ElementTree.SubElement(
                    case, "failure", message=message or "Container acceptance failed"
                )
                failure.text = message or "Container acceptance failed"
        ElementTree.ElementTree(suite).write(self.path, encoding="utf-8", xml_declaration=True)


def run_case(report, name, action):
    """Record a case only after its action actually completes."""
    try:
        action()
    except Exception as error:
        report.record(name, False, f"{type(error).__name__}: {error}")
        raise
    report.record(name, True)


def _compose_run(compose, *arguments, env, capture=False, check=True):
    """Run one bounded Compose operation against the acceptance project."""
    return subprocess.run(
        [*compose, *arguments],
        cwd=ROOT,
        check=check,
        capture_output=capture,
        text=capture,
        timeout=PROCESS_TIMEOUT_SECONDS,
        env=env,
    )


def container_id(compose, env):
    """Resolve the single application container of this acceptance project."""
    result = _compose_run(compose, "ps", "-q", "app", env=env, capture=True, check=False)
    identifiers = result.stdout.strip().splitlines() if result.returncode == 0 else []
    if len(identifiers) != 1 or not identifiers[0].strip():
        raise RuntimeError("Could not resolve the Home Assistant Container app container")
    return identifiers[0].strip()


def inspect_container(identifier):
    """Read the live container state and effective health configuration."""
    result = subprocess.run(
        ["docker", "inspect", identifier],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=QUERY_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeError("Could not inspect the Home Assistant Container app container")
    document = json.loads(result.stdout)
    if not isinstance(document, list) or len(document) != 1 or not isinstance(document[0], dict):
        raise RuntimeError("Unexpected Home Assistant Container inspection result")
    return document[0]


def verify_healthcheck_config(document):
    """Require the effective probe to authenticate against planner readiness."""
    healthcheck = document.get("Config", {}).get("Healthcheck") or {}
    test = healthcheck.get("Test") or []
    command = " ".join(str(part) for part in test)
    if TOKEN_PATH not in command or "/v1/planning-readiness" not in command:
        raise RuntimeError("Container healthcheck does not check authenticated planner readiness")


def wait_for_healthy(compose, env, identifier):
    """Wait until Compose reports healthy with a successful latest health probe."""
    deadline = monotonic() + HEALTH_TIMEOUT_SECONDS
    while True:
        document = inspect_container(identifier)
        state = document.get("State") or {}
        status = state.get("Status")
        health = state.get("Health") or {}
        health_status = health.get("Status")
        if status != "running":
            raise RuntimeError(f"Home Assistant Container app stopped with status {status}")
        if health_status == "healthy":
            break
        if monotonic() >= deadline:
            raise RuntimeError(f"Container did not become healthy, last status {health_status}")
        sleep(HEALTH_POLL_SECONDS)
    verify_healthcheck_config(document)
    if health.get("FailingStreak") != 0:
        raise RuntimeError("Container is healthy with a failing healthcheck streak")
    logs = health.get("Log") or []
    if not logs or logs[-1].get("ExitCode") != 0:
        raise RuntimeError("Container healthcheck has no successful probe result")


def read_token(compose, env):
    """Read and validate the local API token without exposing its value."""
    result = _compose_run(
        compose, "exec", "-T", "app", "cat", TOKEN_PATH, env=env, capture=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError("Could not read the local API token from the container")
    token = result.stdout.strip()
    if len(token) < MIN_TOKEN_LENGTH or any(character.isspace() for character in token):
        raise RuntimeError("The local API token is missing or invalid")
    return token


def http_status(url, token=None):
    """Query a local endpoint without redirects or proxy handling."""
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=API_TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""


def check_session_version(expected_version):
    """Verify the started app was stamped from the matching release bundle."""
    status, body = http_status(APP_URL + "/setup/session")
    if status != 200:
        raise RuntimeError(f"Setup session returned HTTP {status}")
    document = json.loads(body)
    build_info = document.get("build_info") if isinstance(document, dict) else None
    app_info = build_info.get("app") if isinstance(build_info, dict) else None
    if not isinstance(app_info, dict) or not app_info.get("build") or not app_info.get("version"):
        raise RuntimeError("Setup session did not report stamped release build information")
    if app_info["version"] != expected_version:
        raise RuntimeError("Container app version does not match the selected release tag")


def check_planning_readiness(token):
    """Verify the token authenticates planner readiness and anonymous access is refused."""
    status, body = http_status(APP_URL + "/v1/planning-readiness", token=token)
    if status != 200:
        raise RuntimeError(f"Planning readiness returned HTTP {status}")
    document = json.loads(body)
    if not isinstance(document, dict) or "message" not in document:
        raise RuntimeError("Planning readiness returned an unexpected response")
    anonymous_status, _ = http_status(APP_URL + "/v1/planning-readiness")
    if anonymous_status != 401:
        raise RuntimeError(f"Anonymous planning readiness returned HTTP {anonymous_status}")


def finish_acceptance(compose, project, report, env, timings, primary_error):
    """Write evidence and always attempt cleanup of the disposable project and image."""
    cleanup_errors = []

    def cleanup(operation, *arguments, **options):
        """Attempt each owned cleanup without hiding the primary acceptance failure."""
        try:
            operation(*arguments, **options)
        except (OSError, subprocess.SubprocessError) as error:
            cleanup_errors.append(error)

    cleanup(
        (RESULTS / "container-timings.json").write_text,
        json.dumps(timings, indent=2) + "\n",
        encoding="utf-8",
    )
    if primary_error is not None:
        cleanup(capture_failure, compose, env)
    cleanup(
        subprocess.run,
        [*compose, "down", "--volumes", "--remove-orphans"],
        cwd=ROOT,
        check=True,
        timeout=PROCESS_TIMEOUT_SECONDS,
        env=env,
    )
    cleanup(
        subprocess.run,
        ["docker", "image", "rm", project + "-app"],
        capture_output=True,
        check=True,
        timeout=QUERY_TIMEOUT_SECONDS,
    )
    cleanup(report.write)
    if cleanup_errors:
        error = primary_error if primary_error is not None else cleanup_errors.pop(0)
        for cleanup_error in cleanup_errors:
            error.add_note(f"Container acceptance cleanup failed: {cleanup_error}")
        if primary_error is None:
            raise error


def main():
    """Build the release container, verify health, token and readiness, then clean up."""
    RESULTS.mkdir(parents=True, exist_ok=True)
    report = AcceptanceReport(RESULTS / "container.xml")
    project = "oep-ha-container-check-" + uuid4().hex[:12]
    compose = ["docker", "compose", "-p", project, "-f", "compose.ha-container.yaml"]
    env = os.environ.copy()
    env.setdefault("OEP_MARKET_AREA", "NL")
    timings = {}
    primary_error = None
    state = {"container": None, "token": None, "version": None}

    def timed(phase, operation):
        """Record bounded phase duration without printing credentials."""
        started = monotonic()
        try:
            operation()
        finally:
            timings[phase] = round(monotonic() - started, 2)
            print(f"Container timing: {phase}: {timings[phase]}s", flush=True)

    def build_release_container():
        tag = latest_release_tag()
        state["version"] = release_version(tag)
        env["OEP_RELEASE_TAG"] = tag
        timed(
            "build_and_start",
            lambda: _compose_run(compose, "up", "--detach", "--build", env=env),
        )

    def verify_healthcheck():
        state["container"] = container_id(compose, env)
        timed("healthcheck", lambda: wait_for_healthy(compose, env, state["container"]))

    def verify_token():
        state["token"] = read_token(compose, env)

    def verify_readiness():
        check_session_version(state["version"])
        check_planning_readiness(state["token"])

    try:
        run_case(report, "build_release_container", build_release_container)
        run_case(report, "container_healthcheck", verify_healthcheck)
        run_case(report, "local_api_token", verify_token)
        run_case(report, "planner_readiness", verify_readiness)
    except Exception as error:
        primary_error = error
        raise
    finally:
        env.setdefault("OEP_RELEASE_TAG", "v0.0.0")
        finish_acceptance(compose, project, report, env, timings, primary_error)


if __name__ == "__main__":
    sys.exit(main())
