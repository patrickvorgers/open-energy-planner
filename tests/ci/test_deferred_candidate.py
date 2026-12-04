"""Regression tests for the exact native continuation and its durable claim."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Lock

import pytest

from script.ci import candidate_controller as controller
from script.ci import candidate_evidence as evidence
from script.ci.candidate_claim import EMPTY_OID, read_claim, reserve
from script.ci.check_main_ci_reuse import PARKED_STEP, _latest_candidate_run
from script.ci.proof_git import VerificationError

HEAD = "a" * 40
BASE = "b" * 40
MERGE = "d" * 40
BASE_TREE = "e" * 40
HEAD_TREE = "f" * 40
WORKFLOW_ID = 405520375
PULL = 502
READY_TIME = "2026-12-04T06:37:43Z"
SCAN_TIME = "2026-12-04T06:37:47Z"
SCAN_END = "2026-12-04T06:38:20Z"
COMMENT_TIME = "2026-12-04T06:43:00Z"
OWNER = 10108665
REPOSITORY_ID = 144
ROOT = evidence.ROOT
RUN = 47282800660

READY = {
    "event": "ready_for_review",
    "node_id": "RFRE_initial",
    "actor": {"id": OWNER},
    "created_at": READY_TIME,
}
PR = {
    "number": PULL,
    "state": "open",
    "draft": False,
    "changed_files": 1,
    "updated_at": READY_TIME,
    "base": {
        "ref": "main",
        "sha": BASE,
        "repo": {"id": REPOSITORY_ID, "full_name": controller.REPOSITORY, "owner": {"id": OWNER}},
    },
    "head": {"ref": "codex/example", "sha": HEAD, "repo": {"id": REPOSITORY_ID}},
    "user": {"id": OWNER, "login": "patrickvorgers"},
    "labels": [],
}
NATIVE = {
    "id": RUN,
    "run_number": 1248,
    "workflow_id": WORKFLOW_ID,
    "path": evidence.WORKFLOW,
    "event": "pull_request",
    "head_sha": HEAD,
    "head_branch": "codex/example",
    "repository": {"id": REPOSITORY_ID},
    "head_repository": {"id": REPOSITORY_ID},
    "pull_requests": [
        {"number": PULL, "head": {"sha": HEAD}, "base": {"sha": BASE, "ref": "main"}}
    ],
    "referenced_workflows": [
        {
            "path": f"{controller.REPOSITORY}/{evidence.ADMISSION_WORKFLOW}@{MERGE}",
            "ref": f"refs/pull/{PULL}/merge",
            "sha": MERGE,
        }
    ],
    "actor": {"id": OWNER},
    "run_attempt": 1,
    "display_title": f"OEP candidate v1: {PULL} ready_for_review {HEAD} {BASE} {READY_TIME}",
    "status": "completed",
    "conclusion": "success",
    "created_at": READY_TIME,
    "updated_at": "2026-12-04T06:37:51Z",
}
SCAN = {
    "id": 144872227505,
    "head_sha": HEAD,
    "name": "Repowise review",
    "app": {"id": 3768688},
    "status": "completed",
    "conclusion": "success",
    "started_at": SCAN_TIME,
    "completed_at": SCAN_END,
    "output": {
        "text": "```json\n"
        + json.dumps({"run": 144872227505, "head": HEAD, "base": BASE})
        + "\n```"
    },
}
DISPOSITION = {
    "id": 7403771963,
    "user": {"type": "User", "id": OWNER},
    "created_at": COMMENT_TIME,
    "body": f"<!-- oep-repowise-disposition:{HEAD}:{BASE}:144872227505 -->\nReviewed current findings.",
}


def _jobs(run, step, *extras):
    """Report one completed admission job and any actual preparation job."""
    return [
        {
            "run_id": run["id"],
            "run_attempt": run["run_attempt"],
            "name": "candidate / Candidate and pre-build checks",
            "conclusion": "success",
            "steps": [{"name": step, "conclusion": "success"}],
        },
        *[
            {
                "run_id": run["id"],
                "run_attempt": run["run_attempt"],
                "name": name,
                "conclusion": result,
            }
            for name, result in extras
        ],
    ]


def _inventory(field, rows):
    """Create one faithful complete GitHub list response."""
    return {"total_count": len(rows), field: rows}


class GitHubFake:
    """Supply authoritative API rows and a thread-safe multi-ref compare-and-set."""

    def __init__(self):
        """Install fixed independent Ready, scan and job evidence."""
        self.pr = deepcopy(PR)
        self.timeline = [deepcopy(READY)]
        self.scans = [deepcopy(SCAN)]
        self.comments = [deepcopy(DISPOSITION)]
        self.main = BASE
        self.comparison = {
            "status": "ahead",
            "merge_base_commit": {"sha": BASE},
            "files": [{"filename": "README.md", "status": "modified"}],
        }
        self.readme_trees = {
            BASE: [{"path": "README.md", "type": "blob", "mode": "100644", "sha": "1" * 40}],
            HEAD: [{"path": "README.md", "type": "blob", "mode": "100644", "sha": "2" * 40}],
        }
        self.runs = {RUN: deepcopy(NATIVE)}
        self.jobs = {(RUN, 1): _jobs(NATIVE, PARKED_STEP)}
        self.objects = {}
        self.refs = {}
        self.guard = Lock()
        self.reruns = []
        self.remove_ack = None
        self.rerun_ack = None
        self.changed_envelope = False

    def get(self, path):
        """Return the exact GitHub resource requested by admission."""
        assert path.startswith(f"{ROOT}/")
        route = path.removeprefix(f"{ROOT}/")
        if route == f"pulls/{PULL}":
            return deepcopy(self.pr)
        if route == f"git/commits/{MERGE}":
            return {
                "sha": MERGE,
                "parents": [{"sha": BASE}, {"sha": HEAD}],
                "verification": {"verified": True, "reason": "valid"},
            }
        if route == f"compare/{BASE}...{HEAD}?per_page=1":
            return deepcopy(self.comparison)
        if route == f"git/commits/{BASE}":
            return {"sha": BASE, "tree": {"sha": BASE_TREE}}
        if route == f"git/commits/{HEAD}":
            return {"sha": HEAD, "tree": {"sha": HEAD_TREE}}
        if route == f"git/trees/{BASE_TREE}":
            return {"sha": BASE_TREE, "truncated": False, "tree": deepcopy(self.readme_trees[BASE])}
        if route == f"git/trees/{HEAD_TREE}":
            return {"sha": HEAD_TREE, "truncated": False, "tree": deepcopy(self.readme_trees[HEAD])}
        if route == "git/ref/heads/main":
            return {"object": {"sha": self.main}}
        if route == "actions/workflows/checks.yaml":
            return {"path": evidence.WORKFLOW, "id": WORKFLOW_ID}
        if route.startswith("actions/workflows/checks.yaml/runs?"):
            page = int(route.partition("&page=")[2] or 1)
            offset = (page - 1) * 100
            runs = list(self.runs.values())
            return {
                "total_count": len(runs),
                "workflow_runs": deepcopy(runs[offset : offset + 100]),
            }
        if route.startswith("actions/runs/"):
            _, _, run_id, *job = route.split("/")
            if not job:
                return deepcopy(self.runs[int(run_id)])
            assert job == ["attempts", job[1], "jobs?per_page=100"]
            return _inventory("jobs", self.jobs[(int(run_id), int(job[1]))])
        if route.startswith("contents/"):
            return {"sha": HEAD if self.changed_envelope and route.endswith(HEAD) else BASE}
        if route.startswith(f"commits/{HEAD}/check-runs?"):
            return _inventory("check_runs", self.scans)
        if route.startswith("git/tags/"):
            return self.objects[route.removeprefix("git/tags/")]
        raise AssertionError(path)

    def get_list(self, path):
        """Return the bounded PR timeline or verified conversation comments."""
        if path == f"{ROOT}/issues/{PULL}/timeline?per_page=100&page=1":
            return self.timeline
        if path == f"{ROOT}/issues/{PULL}/comments?per_page=100&page=1":
            return self.comments
        raise AssertionError(path)

    def post(self, path, payload):
        """Make both refs appear together or leave both unchanged."""
        assert path == "graphql"
        with self.guard:
            variables = payload["variables"]
            if "claim" in variables:
                refs = {
                    field: {"target": {"__typename": "Tag", "oid": self.refs[ref]}}
                    if ref in self.refs
                    else None
                    for field, ref in variables.items()
                    if field in {"claim", "run"}
                }
                return {"data": {"repository": refs}}
            updates = variables["input"]["refUpdates"]
            assert len(updates) == 2
            assert all(row["beforeOid"] == EMPTY_OID for row in updates)
            if any(row["name"] in self.refs for row in updates):
                return {"errors": [{"message": "already exists"}]}
            if self.remove_ack != "before":
                self.refs.update({row["name"]: row["afterOid"] for row in updates})
            if self.remove_ack:
                raise VerificationError("uncertain mutation")
            return {"data": {"updateRefs": {}}}

    def create_candidate_tag(self, payload):
        """Create a unique immutable object for one sequence of claim values."""
        with self.guard:
            oid = f"{len(self.objects) + 1:040x}"
            self.objects[oid] = {
                **payload,
                "object": {"sha": payload["object"], "type": "commit"},
                "sha": oid,
            }
        return {"sha": oid}

    def request_rerun(self, run_id):
        """Observe exactly one scoped request and exercise both acknowledgement failures."""
        self.reruns.append(run_id)
        if self.rerun_ack != "before":
            run = self.runs[run_id]
            run.update(
                run_attempt=2, status="queued", triggering_actor={"id": controller.ACTIONS_ACTOR}
            )
        if self.rerun_ack:
            raise VerificationError("request acknowledgement lost")


@pytest.fixture
def github():
    """Give each test a clean GitHub snapshot."""
    client = GitHubFake()
    original_get = client.get
    client.get = lambda path: {"node_id": "R_oep"} if path == ROOT else original_get(path)
    return client


def _event():
    """Return the immutable original pull request webhook payload."""
    return {
        "repository": {"full_name": controller.REPOSITORY},
        "number": PULL,
        "action": "ready_for_review",
        "pull_request": deepcopy(PR),
    }


LABEL_TIME = "2026-12-04T07:02:06Z"


def _label(github, *, created_at=LABEL_TIME, run_id=RUN + 1):
    """Add an actual label application and its independently parked native run."""
    github.pr["labels"] = [{"name": "ci: run"}]
    github.timeline.append(
        {
            "event": "labeled",
            "node_id": f"LE_{run_id}",
            "actor": {"id": OWNER},
            "created_at": created_at,
            "label": {"name": "ci: run"},
        }
    )
    run = deepcopy(NATIVE)
    run.update(
        id=run_id,
        run_number=NATIVE["run_number"] + run_id - RUN,
        display_title=f"OEP candidate v1: {PULL} labeled {HEAD} {BASE} {created_at}",
        created_at=created_at,
    )
    github.runs[run_id] = run
    github.jobs[(run_id, 1)] = _jobs(run, PARKED_STEP)
    return run_id


def test_native_ready_parks_with_no_claim_or_write(github):
    """The initial native attempt proves its source and stops before review admission."""
    assert controller.native_candidate(_event(), github, RUN, 1)
    assert github.refs == {}
    assert github.reruns == []


@pytest.mark.parametrize("old_scan", ["older", "no_human", "bot", "replaced", "pending"])
def test_wake_requires_latest_post_ready_scan_and_human_disposition(github, old_scan):
    """A marker or old green check cannot reserve a candidate prematurely."""
    if old_scan == "older":
        github.scans[0]["started_at"] = READY_TIME
    elif old_scan == "no_human":
        github.comments.clear()
    elif old_scan == "bot":
        github.comments[0]["user"]["type"] = "Bot"
    elif old_scan == "replaced":
        github.scans.append({**github.scans[0], "id": 144872227506})
    else:
        github.scans[0].update(status="in_progress", conclusion=None)
    if old_scan == "older":
        assert controller.create_claim(github, PULL, 100) is None
        assert github.refs == {}
        return
    with pytest.raises(VerificationError):
        controller.create_claim(github, PULL, 100)
    assert github.refs == {}


def test_concurrent_ready_label_and_comment_contenders_share_one_slot(github):
    """One claimant wins even when a deliberate label and two wakes race."""
    _label(github)
    with ThreadPoolExecutor(max_workers=8) as executor:
        claims = list(
            executor.map(
                lambda actor: controller.create_claim(github, PULL, actor), range(100, 108)
            )
        )
    [claim] = [claim for claim in claims if claim]
    assert claim.run == RUN and claim.attempt == 2
    assert len(github.refs) == 2
    assert read_claim(RUN, 2, github) == claim
    assert controller.launch_claim(github, RUN, 2, claim.publisher)
    assert not controller.launch_claim(github, RUN, 2, claim.publisher)
    assert github.reruns == [RUN]


@pytest.mark.parametrize("moment", ["before", "after"])
def test_cas_lost_ack_is_resolved_only_to_exact_claim(github, moment):
    """No other publisher may adopt a winner or a missing claim."""
    github.remove_ack = moment
    if moment == "after":
        claim = controller.create_claim(github, PULL, 201)
        assert claim and read_claim(RUN, 2, github).publisher == 201
        assert not reserve(replace(claim, publisher=202), github)
    else:
        with pytest.raises(VerificationError, match="claim was not confirmed"):
            controller.create_claim(github, PULL, 201)
        assert github.refs == {}


@pytest.mark.parametrize("moment", ["before", "after"])
def test_rerun_lost_ack_does_not_repeat_the_post(github, moment):
    """Reconcile the exact original run and expected increment once."""
    claim = controller.create_claim(github, PULL, 100)
    github.rerun_ack = moment
    if moment == "after":
        assert controller.launch_claim(github, RUN, 2, claim.publisher)
    else:
        with pytest.raises(VerificationError, match="did not confirm"):
            controller.launch_claim(github, RUN, 2, claim.publisher)
    assert github.reruns == [RUN]


def test_frozen_ready_generation_and_main_are_verified_before_claim_and_launch(github):
    """Same-head re-Ready or main advancement invalidates the previously reserved attempt."""
    claim = controller.create_claim(github, PULL, 100)
    github.timeline.append(
        {**READY, "node_id": "RFRE_reopened", "created_at": "2026-12-04T06:49:43Z"}
    )
    with pytest.raises(VerificationError, match="revisions changed"):
        controller.launch_claim(github, RUN, 2, claim.publisher)
    github.timeline.pop()
    github.main = "c" * 40
    with pytest.raises(VerificationError, match="current upstream main"):
        controller.launch_claim(github, RUN, 2, claim.publisher)
    assert github.reruns == []


@pytest.mark.parametrize(
    "field,value",
    [("workflow_id", 9), ("event", "workflow_dispatch"), ("head_sha", BASE), ("pull_requests", [])],
)
def test_untrusted_display_title_cannot_substitute_run_provenance(github, field, value):
    """A convincing run title cannot authorize a different workflow, head or PR."""
    github.runs[RUN][field] = value
    with pytest.raises(VerificationError):
        controller.create_claim(github, PULL, 100)
    assert github.refs == {}


def test_github_ui_rerun_cannot_consume_the_controller_claim(github, monkeypatch):
    """The claimed attempt is admitted only by the expected scoped Actions identity."""
    claim = controller.create_claim(github, PULL, 100)
    assert controller.launch_claim(github, RUN, 2, claim.publisher)
    run = github.runs[RUN]
    run["triggering_actor"] = {"id": OWNER}
    with pytest.raises(VerificationError, match="trusted RepoWise"):
        controller.native_candidate(_event(), github, RUN, 2)
    run["triggering_actor"] = {"id": controller.ACTIONS_ACTOR}
    checks = []
    monkeypatch.setattr(controller.admission, "check", lambda *args: checks.append(args))
    assert not controller.native_candidate(_event(), github, RUN, 2)
    assert len(checks) == 1
    run["run_attempt"] = 3
    with pytest.raises(VerificationError, match="trusted RepoWise"):
        controller.native_candidate(_event(), github, RUN, 3)


def test_deliberate_retry_after_real_failure_uses_new_claim_and_native_label_run(github):
    """A healthy or pending candidate never permits an automatic or label fork."""
    claim = controller.create_claim(github, PULL, 100)
    assert controller.launch_claim(github, RUN, 2, claim.publisher)
    retry_run = _label(github)
    assert not controller.create_claim(github, PULL, 101)
    run = github.runs[RUN]
    run.update(status="completed", conclusion="failure", updated_at="2026-12-04T07:01:08Z")
    github.jobs[(RUN, 2)] = _jobs(run, evidence.ADMISSION_STEP, (evidence.PREPARE_STEP, "success"))
    retry = controller.create_claim(github, PULL, 102)
    assert retry.run == retry_run and retry.retry_of == RUN
    assert controller.launch_claim(github, retry_run, 2, retry.publisher)
    assert github.reruns == [RUN, retry_run]
    assert not controller.create_claim(github, PULL, 103)


def test_main_reuse_skips_only_proven_dormant_attempts(github):
    """A later parked intent cannot hide a prior actual candidate or a real failure."""
    run = github.runs[RUN]
    run.update(run_attempt=2)
    retry_run = _label(github)
    assert _latest_candidate_run(github, ROOT, HEAD)["id"] == RUN
    github.runs[retry_run]["conclusion"] = "failure"
    assert _latest_candidate_run(github, ROOT, HEAD)["id"] == retry_run


def test_heavy_jobs_require_same_admitted_attempt_and_treat_intents_as_separate():
    """A UI partial rerun may retain previous outputs but cannot use them in a new attempt."""
    repo = Path(__file__).resolve().parents[2]
    workflow = (repo / ".github/workflows/checks.yaml").read_text()
    assert "format('candidate-intent-{0}', github.run_id)" in workflow
    assert "github.event.action != 'converted_to_draft'" in workflow
    assert (
        "(github.event_name != 'pull_request' || needs.candidate.outputs.admitted_attempt == github.run_attempt)"
        in workflow
    )
    assert "needs.prepare.outputs.admitted_attempt == github.run_attempt" in workflow
    assert workflow.count("needs.candidate.outputs.admitted_attempt == github.run_attempt") == 2


def _label_event():
    """Return one immutable ci: run webhook after Ready."""
    event = _event()
    event.update(action="labeled", label={"name": "ci: run"})
    event["pull_request"]["updated_at"] = LABEL_TIME
    return event


def test_recovery_after_missing_ready_run_keeps_delayed_ready_out_of_shared_slot(github):
    """A later automatic trigger neither cancels nor steals an already reserved manual intent."""
    delayed = github.runs.pop(RUN)
    label_run = _label(github)
    claim = controller.create_claim(github, PULL, 100)
    assert claim.manual and claim.retry_of == 0 and claim.run == label_run
    github.runs[RUN] = delayed
    assert controller.create_claim(github, PULL, 101) is None
    with pytest.raises(VerificationError, match="did not publish"):
        controller.launch_claim(github, label_run, 2, 101)
    assert controller.launch_claim(github, label_run, 2, 100)
    assert github.reruns == [label_run]


def test_nonscanning_ready_requires_a_fresh_disposition_then_new_label(github):
    """Existing evidence may be renewed by a human, with no silent pre-Ready bypass."""
    github.scans[0].update(started_at="2026-12-04T06:35:10Z", completed_at="2026-12-04T06:36:20Z")
    github.comments[0]["created_at"] = "2026-12-04T06:37:31Z"
    label_run = _label(github)
    with pytest.raises(VerificationError, match="after Ready"):
        controller.create_claim(github, PULL, 100)
    github.comments[0]["created_at"] = "2026-12-04T07:01:14Z"
    claim = controller.create_claim(github, PULL, 101)
    assert claim.manual and claim.run == label_run and claim.retry_of == 0
    assert controller.launch_claim(github, label_run, 2, claim.publisher)


def test_native_run_must_wait_for_changed_scan_resolution_even_after_cas(github):
    """A newer scan invalidates the occupied slot and does not authorize another matrix."""
    claim = controller.create_claim(github, PULL, 100)
    newer = deepcopy(github.scans[0])
    newer["id"] += 1
    newer["output"]["text"] = newer["output"]["text"].replace(str(claim.scan), str(newer["id"]))
    github.scans.append(newer)
    with pytest.raises(VerificationError, match="disposition"):
        controller.launch_claim(github, RUN, 2, claim.publisher)
    github.comments[0]["body"] = github.comments[0]["body"].replace(
        str(claim.scan), str(newer["id"])
    )
    with pytest.raises(VerificationError, match="evidence changed"):
        controller.launch_claim(github, RUN, 2, claim.publisher)
    assert controller.create_claim(github, PULL, 102) is None
    assert github.reruns == []


def test_changed_workflow_needs_owner_label_but_still_passes_same_claim_and_review(
    github, monkeypatch
):
    """An ordinary envelope edit retains native provenance and runs via the explicit owner path."""
    github.changed_envelope = True
    github.pr["user"]["id"] = 42
    with pytest.raises(VerificationError, match="repository owner"):
        controller.native_candidate(_event(), github, RUN, 1)
    github.runs[RUN]["conclusion"] = "failure"
    label_run = _label(github)
    github.timeline[-1]["actor"]["id"] = 42
    github.runs[label_run]["actor"]["id"] = 42
    assert controller.create_claim(github, PULL, 100) is None
    with pytest.raises(VerificationError, match="current Ready intent"):
        controller.native_candidate(_label_event(), github, label_run, 1)
    github.timeline[-1]["actor"]["id"] = OWNER
    github.runs[label_run]["actor"]["id"] = OWNER
    assert controller.native_candidate(_label_event(), github, label_run, 1)
    claim = controller.create_claim(github, PULL, 101)
    assert claim.manual and claim.run == label_run
    assert controller.launch_claim(github, label_run, 2, claim.publisher)
    checks = []
    monkeypatch.setattr(controller.admission, "check", lambda *args: checks.append(args))
    assert not controller.native_candidate(_label_event(), github, label_run, 2)
    assert len(checks) == 1
    assert github.reruns == [label_run]


def test_retry_cancelled_candidate_only_if_native_admission_and_prepare_really_ran(github):
    """A cancelled deferred or never-started job does not qualify as an admitted prior candidate."""
    initial = controller.create_claim(github, PULL, 100)
    assert controller.launch_claim(github, RUN, 2, initial.publisher)
    run = github.runs[RUN]
    run.update(status="completed", conclusion="cancelled", updated_at="2026-12-04T07:01:08Z")
    label_run = _label(github)
    jobs = _jobs(run, evidence.ADMISSION_STEP, (evidence.PREPARE_STEP, "cancelled"))
    github.jobs[(RUN, 2)] = jobs
    assert controller.create_claim(github, PULL, 101) is None
    jobs[1]["steps"] = [{"name": "Capture the checked-out source tree", "conclusion": "success"}]
    retry = controller.create_claim(github, PULL, 102)
    assert retry.run == label_run and retry.retry_of == RUN


@pytest.mark.parametrize("route", ["fork", "dependabot", "external-repository"])
def test_legacy_entries_keep_current_admission_without_claims(github, monkeypatch, route):
    """The currently supported non-deferred populations use the unchanged full legacy gate."""
    event = _event()
    if route == "fork":
        event["pull_request"]["head"]["repo"]["id"] = 999
    elif route == "dependabot":
        event["pull_request"]["user"]["login"] = "dependabot[bot]"
    else:
        event["repository"]["full_name"] = "example/rehearsal"
    checks = []
    monkeypatch.setattr(controller.admission, "check", lambda *args: checks.append(args))
    assert not controller.native_candidate(event, github, RUN, 1)
    assert checks == [(event, event["repository"]["full_name"], github)]
    assert github.refs == {}


def test_late_ready_does_not_hide_failed_manual_initial_candidate(github):
    """Retry a real failed fallback even if its missing Ready run eventually appears."""
    delayed = github.runs.pop(RUN)
    initial_run = _label(github)
    initial = controller.create_claim(github, PULL, 100)
    assert controller.launch_claim(github, initial_run, 2, initial.publisher)
    run = github.runs[initial_run]
    run.update(status="completed", conclusion="failure", updated_at="2026-12-04T07:04:01Z")
    github.jobs[(initial_run, 2)] = _jobs(
        run, evidence.ADMISSION_STEP, (evidence.PREPARE_STEP, "success")
    )
    github.runs[RUN] = delayed
    retry_run = _label(github, created_at="2026-12-04T07:07:04Z", run_id=RUN + 2)
    retry = controller.create_claim(github, PULL, 101)
    assert retry.run == retry_run and retry.retry_of == initial_run
    assert controller.launch_claim(github, retry_run, 2, retry.publisher)
    assert github.reruns == [initial_run, retry_run]


def test_privileged_jobs_have_separate_write_scopes_and_only_run_trusted_main():
    """Neither job may execute a PR artifact, forward a secret or borrow the other scope."""
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".github/workflows/deferred-candidate.yaml").read_text()
    claim, launch = workflow.split("  launch:", 1)
    assert "permissions: {}" in claim and "contents: write" in claim
    assert "actions: write" not in claim and "contents: write" not in launch
    assert "actions: write" in launch
    assert workflow.count("ref: ${{ github.sha }}") == 2
    assert workflow.count("github.run_attempt == '1'") == 2
    assert "branches:" not in workflow
    assert "secrets." not in workflow and "download-artifact" not in workflow
    assert "python3 -I -S script/ci/candidate_controller.py claim" in claim
    assert "python3 -I -S script/ci/candidate_controller.py launch" in launch
    assert "types: [created]" in claim
    assert "github.event.workflow_run.run_attempt == 1" in claim
    assert "github.event.workflow_run.event == 'pull_request'" in claim


@pytest.fixture
def run_cli(github, tmp_path, monkeypatch):
    """Run the actual entrypoint with synthetic webhook files and no network."""
    monkeypatch.setattr(controller, "CandidateGitHub", lambda token: github)
    monkeypatch.setattr(controller.admission, "check", lambda *args: None)
    event_path = tmp_path / "event.json"
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_TOKEN", "local-placeholder")

    def invoke(mode, event_name, event, *, run_id=130, attempt=1):
        output.write_text("", encoding="utf-8")
        event_path.write_text(json.dumps(event), encoding="utf-8")
        monkeypatch.setattr(sys, "argv", [str(controller.__file__), mode])
        monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
        monkeypatch.setenv("GITHUB_RUN_ID", str(run_id))
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
        return controller.main(), output.read_text(encoding="utf-8").splitlines()

    return invoke


def _comment_wake():
    """Represent a GitHub conversation wake with a disposition marker."""
    return {
        "repository": {"full_name": controller.REPOSITORY},
        "action": "created",
        "issue": {"number": PULL, "pull_request": {"url": "pr"}},
        "comment": {"body": DISPOSITION["body"]},
    }


def _parked_wake():
    """Represent the GitHub completion wake for an original native run."""
    return {
        "repository": {"full_name": controller.REPOSITORY},
        "action": "completed",
        "workflow_run": NATIVE,
    }


@pytest.mark.parametrize(
    ("event_name", "event"),
    [("issue_comment", _comment_wake()), ("workflow_run", _parked_wake())],
)
def test_cli_claim_launch_and_admitted_output(github, run_cli, monkeypatch, event_name, event):
    """Both wakes use fixed outputs and a replay cannot relaunch the attempt."""
    assert run_cli("claim", event_name, event) == (
        0,
        [f"candidate_run={RUN}", "candidate_attempt=2"],
    )
    monkeypatch.setenv("OEP_CANDIDATE_RUN", str(RUN))
    monkeypatch.setenv("OEP_CANDIDATE_ATTEMPT", "2")
    assert run_cli("launch", event_name, event, attempt=2) == (1, [])
    assert github.reruns == []
    assert run_cli("launch", event_name, event) == (0, [])
    assert run_cli("launch", event_name, event) == (0, [])
    assert run_cli("claim", event_name, event, run_id=131) == (0, [])
    assert github.reruns == [RUN]
    assert run_cli("native", "pull_request", _event(), run_id=RUN, attempt=2) == (
        0,
        ["deferred=false", "admitted_attempt=2"],
    )


def test_cli_park_has_no_admitted_attempt(run_cli):
    """A successful parked job cannot authorize preparation."""
    assert run_cli("native", "pull_request", _event(), run_id=RUN) == (0, ["deferred=true"])


@pytest.mark.parametrize(
    ("event_name", "event"),
    [
        ("issue_comment", {**_comment_wake(), "comment": {"body": "ordinary conversation"}}),
        ("issue_comment", {**_comment_wake(), "issue": {"number": PULL}}),
        ("issue_comment", {**_comment_wake(), "action": "edited"}),
        ("workflow_run", {**_parked_wake(), "workflow_run": {**NATIVE, "run_attempt": 2}}),
        (
            "workflow_run",
            {**_parked_wake(), "workflow_run": {**NATIVE, "display_title": "unrelated"}},
        ),
        (
            "workflow_dispatch",
            {"repository": {"full_name": controller.REPOSITORY}, "action": "completed"},
        ),
    ],
)
def test_cli_ignores_irrelevant_wakes(github, run_cli, event_name, event):
    """Irrelevant wakes publish no claim and perform no rerun."""
    assert run_cli("claim", event_name, event) == (0, [])
    assert github.refs == {} and github.reruns == []


def test_cli_invalid_or_unconfirmed_input_fails_closed(github, run_cli, monkeypatch):
    """Invalid input and a missing claim cannot start work."""
    github.comments.clear()
    assert run_cli("claim", "issue_comment", _comment_wake()) == (0, [])
    assert run_cli("native", "pull_request", {}, run_id=RUN) == (1, [])
    monkeypatch.setenv("OEP_CANDIDATE_RUN", str(RUN))
    monkeypatch.setenv("OEP_CANDIDATE_ATTEMPT", "2")
    assert run_cli("launch", "issue_comment", _comment_wake()) == (1, [])
    assert github.refs == {} and github.reruns == []


@pytest.mark.parametrize(
    "kind", ["missing", "null", "ambiguous", "ref", "sha", "signature", "parents"]
)
def test_claim_requires_the_reusable_workflows_exact_signed_merge(github, monkeypatch, kind):
    """A valid PR title and head cannot substitute for signed reusable-workflow provenance."""
    candidates = github.runs[RUN]["referenced_workflows"]
    if kind == "missing":
        candidates.clear()
    elif kind == "null":
        github.runs[RUN]["referenced_workflows"] = None
    elif kind == "ambiguous":
        candidates.append(deepcopy(candidates[0]))
    elif kind == "ref":
        candidates[0]["ref"] = "refs/pull/999/merge"
    elif kind == "sha":
        candidates[0]["sha"] = HEAD
    else:
        original = github.get

        def forged_merge(path):
            result = original(path)
            if path == f"{ROOT}/git/commits/{MERGE}":
                if kind == "signature":
                    result["verification"]["verified"] = False
                else:
                    result["parents"].reverse()
            return result

        monkeypatch.setattr(github, "get", forged_merge)

    with pytest.raises(VerificationError):
        controller.create_claim(github, PULL, 100)
    assert github.refs == {}
    assert github.reruns == []


def _use_readme_neutral_scan(github):
    """Model the authenticated neutral result actually published on README-only #508."""
    state = {
        "head": HEAD,
        "base": BASE,
        "tier": None,
        "status": "skipped",
        "open": {"p0": 0, "p1": 0, "p2": 0, "p3": 0},
        "threads": [],
        "run": SCAN["id"],
        "setup_state": "ok",
        "next_action": "",
        "action_url": None,
        "actor": None,
        "ai": "none",
        "effort": {"depth": None, "source": "default", "label": None, "ignored": None},
    }
    fence = chr(96) * 3
    github.scans[0].update(
        conclusion="neutral",
        output={
            "title": "Not reviewed: no changed files in scope",
            "summary": "Every changed file is ignored or not code.",
            "text": f"{fence}json\n{json.dumps(state, indent=2)}\n{fence}",
        },
    )
    return state


def test_readme_neutral_scan_can_admit_one_claim_and_one_native_rerun(github, monkeypatch):
    """Both the launcher and native continuation use the exact README proof."""
    _use_readme_neutral_scan(github)
    claim = controller.create_claim(github, PULL, 100)
    assert claim is not None and claim.scan == SCAN["id"]
    assert controller.launch_claim(github, RUN, 2, claim.publisher)
    calls = []
    monkeypatch.setattr(controller.admission, "check", lambda *args: calls.append(args))
    assert not controller.native_candidate(_event(), github, RUN, 2)
    assert len(calls) == 1
    assert github.reruns == [RUN]


@pytest.mark.parametrize("fault", ["mixed", "other-file", "same-blob"])
def test_neutral_scan_without_exact_readme_scope_cannot_reserve(github, fault):
    """A provider scope-skip marker cannot establish an unrelated source change."""
    _use_readme_neutral_scan(github)
    if fault == "mixed":
        github.pr["changed_files"] = 2
    elif fault == "other-file":
        github.comparison["files"][0]["filename"] = "docs/README.md"
    else:
        github.readme_trees[HEAD][0]["sha"] = github.readme_trees[BASE][0]["sha"]
    with pytest.raises(VerificationError, match="README"):
        controller.create_claim(github, PULL, 100)
    assert github.refs == {}
    assert github.reruns == []


@pytest.mark.parametrize("phase", ["launch", "native"])
def test_same_id_report_drift_invalidates_reserved_evidence(github, monkeypatch, phase):
    """The durable claim binds the accepted normalized report across GitHub jobs."""
    _use_readme_neutral_scan(github)
    claim = controller.create_claim(github, PULL, 100)
    if phase == "native":
        assert controller.launch_claim(github, RUN, 2, claim.publisher)

    row = github.scans[0]
    row["output"]["text"] = "A new substantive observation.\n\n" + row["output"]["text"]
    with pytest.raises(VerificationError, match="RepoWise evidence changed"):
        if phase == "launch":
            controller.launch_claim(github, RUN, 2, claim.publisher)
        else:
            monkeypatch.setattr(
                controller.admission, "check", lambda *args: pytest.fail("stale claim admitted")
            )
            controller.native_candidate(_event(), github, RUN, 2)
    assert github.reruns == ([RUN] if phase == "native" else [])


def test_same_id_report_drift_during_validation_does_not_create_claim(github, monkeypatch):
    """The scope-aware final reread must succeed before the claim can be saved."""
    _use_readme_neutral_scan(github)
    original = github.get
    reads = 0

    def change_report(path):
        """Return different authenticated output on the final read with the same app ID."""
        nonlocal reads
        data = original(path)
        if "/check-runs?" in path:
            reads += 1
            if reads == 2:
                data = deepcopy(data)
                row = data["check_runs"][0]
                row["output"]["text"] = "Changed observations.\n\n" + row["output"]["text"]
        return data

    monkeypatch.setattr(github, "get", change_report)
    with pytest.raises(VerificationError, match="RepoWise report changed"):
        controller.create_claim(github, PULL, 100)
    assert reads == 2
    assert github.refs == {}


def test_equivalent_report_formatting_keeps_reserved_evidence_valid(github):
    """The shared snapshot ignores JSON layout and line endings across the handoff."""
    state = _use_readme_neutral_scan(github)
    claim = controller.create_claim(github, PULL, 100)
    rendered = json.dumps(state, sort_keys=True, separators=(",", ":"))
    fence = chr(96) * 3
    github.scans[0]["output"]["text"] = f"\r\n{fence}json\r\n{rendered}\r\n{fence}\r\n"
    assert controller.launch_claim(github, RUN, 2, claim.publisher)


def test_replacement_neutral_scan_needs_its_own_human_disposition(github):
    """An old same-revision marker does not authorize the newly completed scan."""
    state = _use_readme_neutral_scan(github)
    newer = deepcopy(github.scans[0])
    newer["id"] += 1
    newer["started_at"] = "2026-12-04T06:42:00Z"
    newer["completed_at"] = "2026-12-04T06:43:01Z"
    newer["output"]["text"] = newer["output"]["text"].replace(str(state["run"]), str(newer["id"]))
    github.scans.append(newer)
    with pytest.raises(VerificationError, match="disposition"):
        controller.create_claim(github, PULL, 100)
    github.comments.append(
        {
            **DISPOSITION,
            "id": DISPOSITION["id"] + 1,
            "created_at": "2026-12-04T06:43:02Z",
            "body": DISPOSITION["body"].replace(str(state["run"]), str(newer["id"])),
        }
    )
    claim = controller.create_claim(github, PULL, 100)
    assert claim is not None and claim.scan == newer["id"]
    assert claim.disposition == DISPOSITION["id"] + 1


@pytest.mark.parametrize("old_attempt", [1, 2])
def test_unrelated_cancelled_ready_run_does_not_block_current_ready(github, old_attempt):
    """Select the active transition before asking its run to prove workflow linkage."""
    old_time = "2026-12-04T06:34:43Z"
    old = {
        **NATIVE,
        "id": RUN - 1,
        "run_number": NATIVE["run_number"] - 1,
        "created_at": old_time,
        "display_title": NATIVE["display_title"].replace(READY_TIME, old_time),
        "run_attempt": old_attempt,
        "conclusion": "cancelled",
        "referenced_workflows": None,
        "pull_requests": [],
    }
    github.runs = {old["id"]: old, **github.runs}
    _label(github)
    claim = controller.create_claim(github, PULL, 100)
    assert claim is not None and claim.run == RUN


def _put_ready_after_first_page(github):
    """Keep 100 unrelated newer Checks records before the active Ready run."""
    newer = {
        RUN + offset: {
            **NATIVE,
            "id": RUN + offset,
            "run_number": NATIVE["run_number"] + offset,
            "display_title": "A later unrelated label event",
        }
        for offset in range(1, 101)
    }
    github.runs = {**newer, **github.runs}


def test_current_ready_run_can_be_found_after_first_page(github):
    """A complete second page can contain the only current native intent."""
    _put_ready_after_first_page(github)
    assert evidence.native_runs(github, HEAD)[1][-1]["id"] == RUN
    claim = controller.create_claim(github, PULL, 100)
    assert claim is not None and claim.run == RUN
    assert controller.launch_claim(github, RUN, 2, claim.publisher)


@pytest.mark.parametrize(
    "fault", ["short", "changed-count", "duplicate-id", "duplicate-number", "over-limit"]
)
def test_candidate_run_pagination_fails_closed(github, monkeypatch, fault):
    """Reject changing, incomplete, duplicate or capped exact-head evidence."""
    _put_ready_after_first_page(github)
    read = github.get

    def mutate(path):
        result = read(path)
        if "/actions/workflows/checks.yaml/runs?" not in path:
            return result
        if fault == "over-limit":
            result["total_count"] = 1001
        if "&page=2" in path:
            if fault == "short":
                result["workflow_runs"].clear()
            elif fault == "changed-count":
                result["total_count"] += 1
            elif fault == "duplicate-id":
                result["workflow_runs"][0]["id"] = RUN + 1
            elif fault == "duplicate-number":
                result["workflow_runs"][0]["run_number"] = NATIVE["run_number"] + 1
        return result

    monkeypatch.setattr(github, "get", mutate)
    with pytest.raises(VerificationError, match="candidate run evidence"):
        controller.create_claim(github, PULL, 100)
    assert github.refs == {}
    assert github.reruns == []


def test_replacement_label_cannot_launch_the_previous_label_run(github):
    """The new effective label does not inherit the original reservation."""
    github.runs.pop(RUN)
    original_run = _label(github)
    claim = controller.create_claim(github, PULL, 100)
    assert claim.label_event == f"LE_{original_run}"
    _label(github, run_id=RUN + 2, created_at="2026-12-04T07:07:04Z")
    with pytest.raises(VerificationError, match="exact candidate label"):
        controller.launch_claim(github, original_run, 2, claim.publisher)
    assert github.reruns == []


def test_label_replaced_during_launch_readback_does_not_post(github, monkeypatch):
    """The controller rechecks the exact label after locating the dormant attempt."""
    github.runs.pop(RUN)
    original_run = _label(github)
    claim = controller.create_claim(github, PULL, 100)
    read = github.get

    def replace_before_post(path):
        if path == f"{ROOT}/actions/runs/{original_run}":
            _label(github, run_id=RUN + 2, created_at="2026-12-04T07:07:04Z")
        return read(path)

    monkeypatch.setattr(github, "get", replace_before_post)
    with pytest.raises(VerificationError, match="exact candidate label"):
        controller.launch_claim(github, original_run, 2, claim.publisher)
    assert github.reruns == []


def test_label_replaced_during_native_review_cannot_admit_old_rerun(github, monkeypatch):
    """An old native label route fails the final guard even if full review passed."""
    github.runs.pop(RUN)
    original_run = _label(github)
    claim = controller.create_claim(github, PULL, 100)
    assert controller.launch_claim(github, original_run, 2, claim.publisher)

    def replace_during_admission(*args):
        _label(github, run_id=RUN + 2, created_at="2026-12-04T07:07:04Z")

    monkeypatch.setattr(controller.admission, "check", replace_during_admission)
    with pytest.raises(VerificationError, match="exact candidate label"):
        controller.native_candidate(_label_event(), github, original_run, 2)
    assert github.reruns == [original_run]


def test_delayed_old_label_cannot_claim_the_reapplied_label(github):
    """The run's own event must match the new label even if GitHub starts it late."""
    github.runs.pop(RUN)
    original_run = _label(github)
    github.timeline.append(
        {
            "event": "unlabeled",
            "node_id": "LE_removed",
            "actor": {"id": OWNER},
            "created_at": "2026-12-04T07:02:18Z",
            "label": {"name": "ci: run"},
        }
    )
    current_time = "2026-12-04T07:02:34Z"
    current_run = _label(github, created_at=current_time, run_id=RUN + 2)
    delayed = github.runs[original_run]
    delayed.update(created_at="2026-12-04T07:02:42Z", referenced_workflows=None)
    delayed["referenced_workflows"] = github.runs[current_run]["referenced_workflows"]
    with pytest.raises(VerificationError, match="current Ready intent"):
        controller.native_candidate(_label_event(), github, original_run, 1)
    delayed["referenced_workflows"] = None
    claim = controller.create_claim(github, PULL, 100)
    assert claim is not None and claim.run == current_run
    assert claim.label_event == f"LE_{current_run}"
    assert controller.launch_claim(github, current_run, 2, claim.publisher)
    assert github.reruns == [current_run]
