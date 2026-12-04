"""Reserve, resume and independently admit the original native candidate attempt."""

import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from os import environ
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from script.ci import check_ci_candidate as admission
from script.ci.candidate_claim import (
    REPOSITORY,
    CandidateClaim,
    instant,
    number,
    read_claim,
    require_event_id,
    reserve,
)
from script.ci.candidate_evidence import (
    ROOT,
    NativeIntent,
    current_pull,
    failed_candidate,
    is_dormant,
    matching_disposition,
    native_binding,
    native_runs,
    ready_generation,
    require,
    timeline,
    trusted_envelope,
)
from script.ci.check_commit_signatures import GitHub, identity
from script.ci.proof_git import VerificationError

MAX_NATIVE_EVENT_DELAY = timedelta(minutes=2)
ACTIONS_ACTOR = 41898282
REPOWISE_MARKER = "<!-- oep-repowise-disposition:"


class CandidateGitHub(GitHub):
    """Use only the two fixed endpoints that need a job-specific write scope."""

    def create_candidate_tag(self, payload):
        """Create an annotated object without publishing either reference."""
        return self._read(f"{ROOT}/git/tags", payload, status=201)

    def request_rerun(self, run_id):
        """Resume the original event, commit and workflow rather than dispatching a replacement."""
        self._read(f"{ROOT}/actions/runs/{number(run_id)}/rerun", {}, status=201, empty=True)


@dataclass(frozen=True)
class ReadyContext:
    """Hold one exact upstream revision and the Ready generation that controls it."""

    current: dict
    history: list
    ready: dict

    @classmethod
    def load(cls, client, pull):
        """Read the real upstream state without any source execution."""
        current = current_pull(client, pull)
        history = timeline(client, pull)
        return cls(current, history, ready_generation(history))

    @property
    def head(self):
        """Return the reviewed source revision."""
        return self.current["head"]["sha"]

    @property
    def base(self):
        """Return the trusted main revision."""
        return self.current["base"]["sha"]


def _active_retry_label(context, *, owner_only=False):
    """Return one current label application and ignore retained or ambiguous label state."""
    labels = [
        row
        for row in context.history
        if row.get("label", {}).get("name") == admission.REQUEST_CI_LABEL
        and instant(row["created_at"]) > instant(context.ready["created_at"])
    ]
    if not labels:
        return None
    latest = max(labels, key=lambda row: instant(row["created_at"]))
    if (
        latest["event"] != "labeled"
        or sum(row["created_at"] == latest["created_at"] for row in labels) != 1
    ):
        return None
    if not any(
        item.get("name") == admission.REQUEST_CI_LABEL for item in context.current.get("labels", [])
    ):
        return None
    authors = admission.repowise_disposition_author_ids(context.current)
    if owner_only:
        authors = [context.current["base"]["repo"]["owner"]["id"]]
    return latest if latest.get("actor", {}).get("id") in authors else None


def _same_trigger(run, intent, timeline_event):
    """Join original native event fields to one authentic timeline transition."""
    triggered = instant(timeline_event["created_at"])
    created = instant(run["created_at"])
    if instant(intent.event_time) != triggered:
        return False
    return timedelta() <= created - triggered <= MAX_NATIVE_EVENT_DELAY and run.get(
        "actor", {}
    ).get("id") == timeline_event.get("actor", {}).get("id")


def _current_runs(client, context):
    """Separate exact native Ready and deliberate label events from unrelated runs."""
    workflow_id, runs = native_runs(client, context.head)
    selected = []
    label = _active_retry_label(context)
    for run in runs:
        intent = NativeIntent.from_run(run)
        if not intent or (intent.pull, intent.head, intent.base) != (
            context.current["number"],
            context.head,
            context.base,
        ):
            continue
        transition = context.ready if intent.action == "ready_for_review" else label
        if transition and _same_trigger(run, intent, transition):
            native_binding(client, run, intent, context.current, workflow_id)
            selected.append((run, intent))
    return selected


def _prior_failure(client, context):
    """Return the latest failed admitted run for this generation, regardless of retained labels."""
    workflow_id, runs = native_runs(client, context.head)
    matches = []
    for run in runs:
        intent = NativeIntent.from_run(run)
        if (
            not intent
            or (intent.pull, intent.head, intent.base)
            != (
                context.current["number"],
                context.head,
                context.base,
            )
            or run.get("run_attempt", 0) < 2
        ):
            continue
        claim = read_claim(run["id"], run["run_attempt"], client, missing_ok=True)
        if claim is not None and claim.generation == context.ready["node_id"]:
            native_binding(client, run, intent, context.current, workflow_id)
            matches.append(run)
    if not matches:
        return None
    latest = max(matches, key=lambda run: number(run["run_number"]))
    return latest if failed_candidate(client, latest) else None


def _eligible_label_run(client, runs, label, proof):
    """Match one parked native label request that followed the disposition."""
    if not label or instant(label["created_at"]) <= instant(proof.created_at):
        return None
    labels = [run for run, intent in runs if intent.action == "labeled" and is_dormant(client, run)]
    require(len(labels) <= 1, "Several native runs match this explicit request")
    return labels[0] if labels else None


def _select(client, context, proof, *, owner_only):
    """Choose one proved dormant native attempt and its explicit retry predecessor."""
    runs = _current_runs(client, context)
    ready = [run for run, intent in runs if intent.action == "ready_for_review"]
    require(len(ready) <= 1, "No unique native Ready run for this generation")
    label = _active_retry_label(context, owner_only=owner_only)
    manual = _eligible_label_run(client, runs, label, proof)
    if manual:
        failed = _prior_failure(client, context)
        if failed and instant(label["created_at"]) > instant(failed["updated_at"]):
            return manual, number(failed["id"])

    if ready:
        native = ready[0]
        if not owner_only and proof.post_ready and is_dormant(client, native):
            return native, 0
        if manual and (native["run_attempt"], native["status"]) != (1, "completed"):
            return None, 0
    # A manual recovery claims the same initial slot as a delayed automatic handoff.
    return manual, 0


def create_claim(client, pull, publisher):
    """Reserve shared intent once after checking both authenticated evidence and frozen routing."""
    context = ReadyContext.load(client, pull)
    require(
        context.current["head"]["repo"]["id"] == context.current["base"]["repo"]["id"]
        and context.current["user"]["login"] != "dependabot[bot]",
        "This PR uses the documented native compatibility route",
    )
    proof = matching_disposition(client, context.current, context.ready)
    owner_only = not trusted_envelope(client, context.head, context.base)
    run, retry_of = _select(client, context, proof, owner_only=owner_only)
    if not run:
        return None
    label_event = None
    if NativeIntent.from_run(run).action == "labeled":
        label = _active_retry_label(context, owner_only=owner_only)
        label_event = require_event_id(label.get("node_id"))
    claim = CandidateClaim(
        pull=pull,
        generation=context.ready["node_id"],
        head=context.head,
        base=context.base,
        scan=proof.scan,
        report_sha256=proof.report_sha256,
        disposition=proof.disposition,
        run=number(run["id"]),
        attempt=2,
        retry_of=retry_of,
        label_event=label_event,
        publisher=number(publisher),
        published_at=datetime.now(UTC).isoformat(),
    )
    return claim if reserve(claim, client) else None


def _confirm_claim(client, claim):
    """Revalidate the exact Ready generation, reviewed revisions and current scan."""
    context = ReadyContext.load(client, claim.pull)
    require(
        (context.head, context.base, context.ready["node_id"])
        == (claim.head, claim.base, claim.generation),
        "The Ready generation or its reviewed revisions changed",
    )
    owner_only = not trusted_envelope(client, context.head, context.base)
    require(
        not owner_only or claim.manual, "Only the owner can request changed-workflow candidate CI"
    )
    proof = matching_disposition(client, context.current, context.ready)
    require(
        (proof.scan, proof.report_sha256, proof.disposition)
        == (claim.scan, claim.report_sha256, claim.disposition)
        and (proof.post_ready or claim.manual),
        "The authenticated RepoWise evidence changed",
    )
    if claim.manual:
        label = _active_retry_label(context, owner_only=owner_only)
        require(
            label is not None
            and label.get("node_id") == claim.label_event
            and instant(label["created_at"]) > instant(proof.created_at),
            "The exact candidate label or its reviewed RepoWise evidence changed",
        )
    return context


def launch_claim(client, run, attempt, publisher):
    """Send at most once in the claiming controller run, then resolve only that attempt."""
    claim = read_claim(run, attempt, client)
    require(claim.publisher == publisher, "This job did not publish the exact candidate claim")
    context = _confirm_claim(client, claim)
    selected = [
        run
        for run, intent in _current_runs(client, context)
        if (intent.action == "labeled") == claim.manual
        and run["id"] == claim.run
        and is_dormant(client, run)
    ]
    if len(selected) != 1:
        return False
    if claim.retry_of:
        predecessor = _prior_failure(client, context)
        label = _active_retry_label(context)
        require(
            predecessor is not None
            and predecessor["id"] == claim.retry_of
            and label is not None
            and instant(label["created_at"]) > instant(predecessor["updated_at"]),
            "The confirmed retry predecessor or its new label changed",
        )
    observed = client.get(f"{ROOT}/actions/runs/{claim.run}")
    if (observed.get("id"), observed.get("run_attempt"), observed.get("status")) != (
        claim.run,
        claim.attempt - 1,
        "completed",
    ):
        return False
    _confirm_claim(client, claim)
    try:
        client.request_rerun(claim.run)
    except VerificationError:
        observed = client.get(f"{ROOT}/actions/runs/{claim.run}")
        require(
            (observed.get("id"), observed.get("run_attempt")) == (claim.run, claim.attempt)
            and observed.get("triggering_actor", {}).get("id") == ACTIONS_ACTOR,
            "GitHub did not confirm the requested candidate attempt. Return to Draft and Ready",
        )
    return True


def _match_native_event(client, event, context, run_attempt):
    """Authenticate the original native run and active Ready or label transition."""
    owner_only = not trusted_envelope(client, context.head, context.base)
    require(
        not owner_only or event.get("action") == "labeled",
        "Checks workflow changed. The repository owner must apply ci: run after the current disposition",
    )
    run_id, _ = run_attempt
    run = client.get(f"{ROOT}/actions/runs/{number(run_id)}")
    workflow_id, _ = native_runs(client, context.head)
    intent = NativeIntent.from_run(run)
    require(
        intent is not None
        and (intent.action, intent.event_time)
        == (event.get("action"), event["pull_request"].get("updated_at"))
        and (run.get("id"), run.get("run_attempt")) == run_attempt,
        "Native candidate event identity does not match GitHub's run",
    )
    native_binding(client, run, intent, context.current, workflow_id)
    transition = (
        context.ready
        if intent.action == "ready_for_review"
        else _active_retry_label(context, owner_only=owner_only)
    )
    require(
        transition and _same_trigger(run, intent, transition),
        "Native event no longer matches the current Ready intent",
    )
    return run, intent


def _admit_claimed_candidate(client, event, run, intent):
    """Run all current admission checks around the exact reserved continuation."""
    attempt = run["run_attempt"]
    require(
        attempt == 2 and run.get("triggering_actor", {}).get("id") == ACTIONS_ACTOR,
        "Candidate reruns must originate in the trusted RepoWise continuation",
    )
    claim = read_claim(run["id"], attempt, client)
    require(
        (claim.pull, claim.head, claim.base) == (intent.pull, intent.head, intent.base)
        and claim.manual == (intent.action == "labeled"),
        "Candidate claim belongs to a different candidate",
    )
    _confirm_claim(client, claim)
    admission.check(event, REPOSITORY, client)
    _confirm_claim(client, claim)


def native_candidate(event, client, run_id, attempt):
    """Park an ordinary native intent or recheck every gate on the exclusively claimed rerun."""
    repository = event["repository"]["full_name"]
    pull, base, head = identity(event, repository)
    initial = event["pull_request"]
    if repository != REPOSITORY:
        admission.check(event, repository, client)
        return False
    require(
        event.get("action") == "ready_for_review"
        or (
            event.get("action") == "labeled"
            and event.get("label", {}).get("name") == admission.REQUEST_CI_LABEL
        ),
        "Native candidate requires a Ready or ci: run event",
    )
    if (
        initial["head"]["repo"]["id"] != initial["base"]["repo"]["id"]
        or initial["user"]["login"] == "dependabot[bot]"
    ):
        admission.check(event, REPOSITORY, client)
        return False
    context = ReadyContext.load(client, pull)
    require((base, head) == (context.base, context.head), "Native candidate is stale")
    run, intent = _match_native_event(client, event, context, (run_id, attempt))
    if attempt == 1:
        return True
    _admit_claimed_candidate(client, event, run, intent)
    return False


def _wake_pull(event, event_name):
    """Extract only a narrowly relevant wake from GitHub platform metadata."""
    require(event["repository"]["full_name"] == REPOSITORY, "Unexpected repository")
    if event_name == "issue_comment" and event["action"] == "created":
        issue, comment = event["issue"], event["comment"]
        if issue.get("pull_request") and comment.get("body", "").startswith(REPOWISE_MARKER):
            return number(issue["number"])
    if event_name == "workflow_run" and event["action"] == "completed":
        run = event["workflow_run"]
        if (
            run.get("run_attempt") == 1
            and run.get("event") == "pull_request"
            and run.get("path", "").partition("@")[0] == ".github/workflows/checks.yaml"
            and run.get("conclusion") == "success"
        ):
            intent = NativeIntent.from_run(run)
            if intent:
                return intent.pull
    return None


def _write_output(key, value):
    """Publish only fixed names and validated identifiers as untrusted-data-free outputs."""
    with Path(environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"{key}={value}\n")


def _emit_native_result(client, event, run, attempt):
    """Publish evidence only for the current admitted attempt."""
    deferred = native_candidate(event, client, run, attempt)
    _write_output("deferred", "true" if deferred else "false")
    if not deferred:
        _write_output("admitted_attempt", attempt)


def _process_wake(client, pull, mode, run):
    """Reserve or launch one confirmed wake, with outputs for the matching job only."""
    if not pull:
        return
    if mode == "claim":
        claim = create_claim(client, pull, run)
        if claim:
            _write_output("candidate_run", claim.run)
            _write_output("candidate_attempt", claim.attempt)
    elif launch_claim(
        client,
        number(int(environ["OEP_CANDIDATE_RUN"])),
        number(int(environ["OEP_CANDIDATE_ATTEMPT"])),
        run,
    ):
        print("GitHub accepted the exact native candidate continuation.")


def main():
    """Run one read-only contender, reference writer or Actions rerunner in its own job."""
    try:
        mode = sys.argv[1]
        event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        event_name = environ["GITHUB_EVENT_NAME"]
        run = number(int(environ["GITHUB_RUN_ID"]))
        attempt = number(int(environ["GITHUB_RUN_ATTEMPT"]))
        client = CandidateGitHub(environ["GITHUB_TOKEN"])
        if mode == "native" and event_name == "pull_request":
            _emit_native_result(client, event, run, attempt)
        elif mode in {"claim", "launch"} and attempt == 1:
            _process_wake(client, _wake_pull(event, event_name), mode, run)
        else:
            raise VerificationError(
                "This workflow attempt does not authorize candidate admission or launch"
            )
    except VerificationError as error:
        print(f"Candidate continuation paused: {error}")
        return 0 if len(sys.argv) > 1 and sys.argv[1] == "claim" else 1
    except (OSError, KeyError, TypeError, ValueError, IndexError):
        print("Candidate continuation evidence is unavailable or invalid.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
