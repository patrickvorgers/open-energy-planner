"""Exercise the hosted release workflow shell against isolated Git and a stub GitHub CLI."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TAG = "v0.3.2"
REPOSITORY = "example/private-repository"
RAW_FAILURE = "raw-private-diagnostic"
GH_STUB = """
import json
import os
import sys
from pathlib import Path

if sys.argv[1:] == ["api", "repos/example/private-repository/actions/runs/456/attempts/1"]:
    print(os.environ["OEP_STUB_RELEASE_REQUEST"])
    print("raw-private-diagnostic", file=sys.stderr)
    raise SystemExit(int(os.environ["OEP_STUB_EXIT"]))

expected = [
    "api", "--method", "POST",
    "repos/example/private-repository/actions/workflows/checks.yaml/dispatches",
    "--input", "-", "--jq", ".workflow_run_id",
]
if sys.argv[1:] != expected:
    raise SystemExit(2)
Path(os.environ["OEP_REQUEST_LOG"]).write_text(json.dumps(json.load(sys.stdin)))
print(os.environ["OEP_STUB_RUN_ID"])
print("raw-private-diagnostic", file=sys.stderr)
raise SystemExit(int(os.environ["OEP_STUB_EXIT"]))
"""


def workflow_step(workflow, name):
    """Load a single actual Bash block from its uniquely named workflow step."""
    contents = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    step = contents.split(f"      - name: {name}\n", 1)[1]
    return textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0])


class ReleaseWorkflowStepsTest(unittest.TestCase):
    """Run the same shell commands as the release workflows without network access."""

    def setUp(self):
        """Use an isolated working directory, environment and stub GitHub CLI."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.request = self.directory / "request.json"
        self.summary = self.directory / "summary"
        stub = self.directory / "gh"
        stub.write_text(f"#!{sys.executable}\n{GH_STUB}", encoding="utf-8")
        stub.chmod(0o755)
        self.env = {
            "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(ROOT),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REPOSITORY_ID": "789",
            "GITHUB_RUN_ID": "456",
            "GITHUB_REF_TYPE": "tag",
            "GITHUB_REF_NAME": TAG,
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "OEP_REQUEST_LOG": str(self.request),
            "OEP_STUB_RUN_ID": "123",
            "OEP_STUB_EXIT": "0",
        }

    def run_step(self, workflow, name, *, inputs=None, **overrides):
        """Execute with the same fail-fast Bash and event JSON as Actions."""
        event = self.directory / "event.json"
        event.write_text(json.dumps({"inputs": inputs or {}}), encoding="utf-8")
        return subprocess.run(
            [
                shutil.which("bash"),
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                "-c",
                workflow_step(workflow, name),
            ],
            cwd=self.directory,
            env=self.env | {"GITHUB_EVENT_PATH": str(event)} | overrides,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def git(self, *arguments):
        """Run real Git in the test repository with known identity and no signing."""
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments],
            cwd=self.directory,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()

    def test_release_dispatches_the_bound_tag_and_reports_only_the_run_id(self):
        """A valid release request sends its exact identity and reports the child run."""
        result = self.run_step("release.yaml", "Dispatch Checks directly")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.request.read_text(encoding="utf-8")),
            {
                "ref": TAG,
                "inputs": {
                    "release_tag": TAG,
                    "release_revision": "a" * 40,
                    "release_request_id": "456",
                },
                "return_run_details": True,
            },
        )
        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("Checks run ID: 123", summary)
        self.assertIn("`gh run view 123 --web`", summary)
        self.assertNotIn(REPOSITORY, summary)
        self.assertNotIn(RAW_FAILURE, result.stdout + result.stderr)

    def test_branch_and_repeated_dispatch_stop_before_the_api(self):
        """Branch selections and retry attempts never send a dispatch."""
        result = self.run_step("release.yaml", "Dispatch Checks directly", GITHUB_REF_TYPE="branch")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gh workflow run release.yaml --ref <tag>", result.stderr)
        self.assertFalse(self.request.exists())
        result = self.run_step("release.yaml", "Dispatch Checks directly", GITHUB_RUN_ATTEMPT="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("canceled before dispatch, start a new Release request", result.stderr)
        self.assertIn("check Actions for the original Checks run before retrying", result.stderr)
        self.assertFalse(self.request.exists())

    def test_checks_preflight_rejects_each_missing_tool(self):
        """One visible tool cannot mask another missing host test dependency."""
        tools = ("bash", "git", "jq")
        for missing in tools:
            with self.subTest(missing=missing):
                executable_path = self.directory / missing
                executable_path.mkdir()
                for installed in set(tools) - {missing}:
                    (executable_path / installed).symlink_to(shutil.which(installed))
                result = self.run_step(
                    "checks.yaml",
                    "Exercise release workflow dispatch and source guards",
                    PATH=str(executable_path),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    f"Required release test executable is unavailable: {missing}", result.stderr
                )

    def test_failed_dispatch_never_reports_a_run_and_redacts_raw_errors(self):
        """Missing or invalid IDs and unsuccessful requests report a fixed failure."""
        for run_id, status in (("", "0"), ("unexpected", "0"), ("123", "1")):
            with self.subTest(run_id=run_id, status=status):
                result = self.run_step(
                    "release.yaml",
                    "Dispatch Checks directly",
                    OEP_STUB_RUN_ID=run_id,
                    OEP_STUB_EXIT=status,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unable to confirm the release Checks run.", result.stderr)
                self.assertNotIn(RAW_FAILURE, result.stdout + result.stderr)
                self.assertFalse(self.summary.exists())

    def test_checks_verifies_github_metadata_for_the_first_release_attempt(self):
        """Check authenticated response fields for the specified Release request."""
        request = {
            "id": 456,
            "repository": {"id": 789},
            "head_repository": {"id": 789},
            "path": ".github/workflows/release.yaml",
            "event": "workflow_dispatch",
            "run_attempt": 1,
            "head_branch": TAG,
            "head_sha": "a" * 40,
        }
        valid = self.run_step(
            "checks.yaml",
            "Verify the originating Release request",
            inputs={"release_request_id": "456"},
            OEP_STUB_RELEASE_REQUEST=json.dumps(request),
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)
        mismatches = {
            "id": 457,
            "repository": {"id": 790},
            "head_repository": {"id": 790},
            "path": ".github/workflows/checks.yaml",
            "event": "push",
            "run_attempt": 2,
            "head_branch": "v0.3.3",
            "head_sha": "b" * 40,
        }
        for field, value in mismatches.items():
            with self.subTest(field=field):
                self.check_request_is_rejected("456", json.dumps(request | {field: value}))
        self.check_request_is_rejected("456", "malformed")
        self.check_request_is_rejected("", json.dumps(request))
        self.check_request_is_rejected("456\n", json.dumps(request))
        self.check_request_is_rejected(f"456\n{RAW_FAILURE}", json.dumps(request))
        self.check_request_is_rejected("456", json.dumps(request), status="1")

    def check_request_is_rejected(self, run_id, response, *, status="0"):
        """Fail closed with a fixed message on invalid or failed metadata."""
        result = self.run_step(
            "checks.yaml",
            "Verify the originating Release request",
            inputs={"release_request_id": run_id},
            OEP_STUB_RELEASE_REQUEST=response,
            OEP_STUB_EXIT=status,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unable to verify the original Release request", result.stderr)
        self.assertNotIn(RAW_FAILURE, result.stdout + result.stderr)

    def test_checks_accepts_only_the_requested_commit_and_tag(self):
        """Require one commit across the launcher, checkout and either form of tag."""
        self.git("init")
        self.git("commit", "--allow-empty", "-m", "Original")
        original = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-m", "Different")
        different = self.git("rev-parse", "HEAD")
        self.git("checkout", "--detach", original)
        for tag_arguments in ((), ("-a", "-m", "Annotated")):
            self.git("tag", "-f", *tag_arguments, TAG, original)
            for requested in (
                original,
                different,
                "",
                f"{original}\n",
                f"{original}\n{RAW_FAILURE}",
            ):
                with self.subTest(tag_arguments=tag_arguments, requested=requested):
                    self.check_release_source(requested, original, succeeds=requested == original)
            self.git("tag", "-f", *tag_arguments, TAG, different)
            self.check_release_source(original, original, succeeds=False)
        self.git("tag", "-d", TAG)
        self.check_release_source(original, original, succeeds=False)

    def check_release_source(self, requested, checkout, *, succeeds):
        """Assert the tag gate result and verify it never surfaces raw Git errors."""
        result = self.run_step(
            "checks.yaml",
            "Validate the requested draft release source",
            GITHUB_REF=f"refs/tags/{TAG}",
            GITHUB_SHA=checkout,
            inputs={"release_tag": TAG, "release_revision": requested},
        )
        self.assertEqual(result.returncode == 0, succeeds, result.stderr)
        self.assertNotIn("fatal:", result.stderr)
        self.assertNotIn(RAW_FAILURE, result.stdout + result.stderr)
        if not succeeds:
            self.assertIn("Release source differs from the requested commit.", result.stderr)
