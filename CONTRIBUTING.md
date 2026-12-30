# Contributing

Every added or changed feature requires a documentation-site impact assessment.
Check the beginner route, visible labels, installation/configuration steps,
defaults, supported platforms, everyday behavior, limitations and troubleshooting.
Update affected canonical guides in the same PR, or explain why no site update
is needed. Reviewers must verify that decision. Keep one maintained source.
See [documentation-site maintenance](docs/development/DOCUMENTATION-SITE.md#maintain-one-source).

Read the [security policy](SECURITY.md) before reporting a vulnerability or
attaching logs, screenshots or example configurations. Use synthetic inputs
instead of personal measurements or credentials.

## Screenshots for interface changes

Every PR that changes the UI must show screenshots directly in its description.
Capture the actual changed interface with synthetic data at desktop and mobile
sizes. Include relevant states, such as the latest and historical selections
when those behave differently. Inspect every image for private information.

For charts, choose a representative period with enough data points and variation
to assess the changed behavior, scales, legends, date boundaries and gaps. Daily
price and energy patterns should show a representative full day or the relevant
planning horizon. Explain the selected period when it matters to the change.
A sparse test fixture with only a few points may prove a focused regression, but
it does not provide sufficient visual evidence for the PR. Keep focused tests
small and use representative synthetic data for visual review.

For tariff screenshots, follow the [representative Planning price examples](docs/development/DOCUMENTATION-SITE.md#use-representative-prices-in-planning-screenshots).

Upload native GitHub attachments instead of committing temporary PR screenshots
to the repository or creating screenshot branches. GitHub CLI supports this
through `--attach`. Check that `gh pr edit --help` lists that option. Preserve
the existing PR description in the body file, then attach the reviewed images:

```sh
gh pr edit PR_NUMBER --repo OWNER/REPOSITORY \
  --body-file /absolute/path/pr-description.md \
  --attach "/absolute/path/desktop.png#Changed interface on desktop" \
  --attach "/absolute/path/mobile.png#Changed interface on mobile"
```

Repeated `--attach` options upload multiple images. Matching local Markdown image
references in the body file are rewritten to GitHub attachment URLs. Other
attachments are appended as inline images. Use descriptive alt text and verify
the uploaded images load from the final PR description. A download link or CI
artifact link is not a substitute for screenshots visible in that description.
Use existing authorized credentials without logging or persisting them.

The ChatGPT Chrome extension file chooser is an alternative when its existing
file-URL permission allows uploads. Do not expand permissions or take over the
native desktop merely to upload screenshots. If neither upload route works,
report the missing inline evidence explicitly and retain synthetic captures in
CI artifacts and link those captures from the PR until inline uploads can be resolved.

See [GitHub's attachment procedure](https://docs.github.com/en/github-cli/github-cli/attaching-files-with-github-cli).

## Browser JavaScript execution coverage

After setting up Playwright Chromium, run browser tests with the optional coverage flag:

```sh
python -m pytest tests/frontend/browser --oep-js-coverage /path/to/empty-coverage-directory
```

To measure specific flows, pass their test files or node IDs in place of the directory.
Use a fresh output directory for each run. Each JSON file identifies its test case
and lists the first-party JavaScript assets observed by Chromium, their V8 execution
ranges and their execution counts. V8 reports character offsets in the served script.
Map the offsets against the corresponding served asset to determine source lines.
The flag writes local reports and has no effect on ordinary test runs.

## Dependency updates

Dependabot checks Python dependencies in the repository root and in
`docs/site` each week alongside Docker images and GitHub Actions.
The root `requirements.txt` is the hash-pinned runtime lockfile generated
from `pyproject.toml`. Check that direct dependency updates agree in both
files and that the Linux AMD64 and ARM64 wheels install with hash checking.
Refresh the bundled notices when a runtime dependency's wheel notices change.

`requirements-ci*.txt` files pin the Python tools used by the CI images and
coverage workflow. Keep shared tool versions aligned across these files and
the project's development extra. When Playwright changes,
the browser image installs Chromium for the updated Python package.

## Development and review

Inspect formal GitHub change requests before Ready and again before merge.
Resolved threads and a later clean bot publication do not clear a formal
`CHANGES_REQUESTED` review. Use the read-only **Formal review state (trusted main)**
workflow for the frozen head/base. Candidate admission checks formal objections
independently. Individual obsolete bot reviews require an explicit operator action
with complete finding dispositions, genuine current coverage, a concrete reason
and live readback. Follow [individual review recovery](docs/development/CI-STAGES.md#formal-change-requests-and-individual-recovery).
Human requests and current objections remain blocking. A premature Ready transition
requires returning to Draft and completing recovery before requesting one new candidate.

AI-assisted development also follows the repository [AI development agreements](AGENTS.md), including evidence-based handling of all CodeRabbit, Greptile, Kody-ai and Codex review findings.

One automated reviewer from the documented provider chain must complete a substantive review of the latest PR head before Ready for review or merge. Every new commit, including documentation-only changes, requires a completed review of that head from an authenticated provider. Evaluate and address every finding from all reviewers, including outside-diff comments, and resolve the evaluated threads. Passing CI, no comments, pending or skipped reviews, an unavailable provider and older-head reviews do not prove completion. Recheck the head SHA immediately before merging.

The explicit `/oep-reviewer review` route prefers CodeRabbit, followed by Greptile, Kody-ai and the authorized account-linked GitHub Codex review. One substantive review is sufficient. Recognized quota or terminal technical evidence permits fallback. Findings and uncertain outcomes never do. Do not add a separate local Codex reviewer, reviewer subagent or extra Codex gate. No paid API route, credit purchase or billing change is authorized. Builders still inspect their own changes, run affected tests and evaluate every existing finding from any reviewer. Keep automatic Codex reviews disabled.

Temporary exception: PRs authored by `dependabot[bot]` do not require automated review, and manual CodeRabbit reviews must not be requested for them. Passing CI, verified commits, dependency compatibility and regression-coverage assessment remain required. Any existing findings must still be evaluated and addressed.

All documentation, directory/file names, code, comments, UI text and tests use English. Original revisions remain accessible through Git. Maintained specifications are in `design/`. Product and site documentation describe current behavior and help future maintenance. Keep delivery history, PR/review references and temporary test receipts in PRs or CI artifacts. Update existing guides instead of creating a report for each change. See the [maintained-guide policy](docs/development/CODE-DOCUMENTATION.md#maintained-guides).

Code must follow the [code documentation standard](docs/development/CODE-DOCUMENTATION.md), based on PEP 257 and Home Assistant's Google-style docstrings. Document every authored production module, class, function and method. Expand non-obvious contracts and explain decisions near the code. Keep documentation accurate in the same PR as the behaviour change. Reviewers assess usefulness and completeness, not a blanket coverage percentage.

Ruff rejects missing/empty public docstrings in production code, scripts, tests and browser tests. Every test function needs a short description of its situation and expected behaviour. Planner scenarios also explain the independent reason for their expected outcome. Document assumptions in shared fixtures/helpers and keep numerical expectations independent of solver output. Existing code is brought into compliance when introducing a control. Do not introduce a baseline or legacy exemptions to defer violations. Internal helper documentation and semantic accuracy remain review requirements.

Read the [product requirements](design/REQUIREMENTS.md) and [development guide](docs/development/README.md). Open a short-lived branch and submit a pull request. Keep changes focused and identify the requirement they implement. Do not change independent scenario expectations merely to match a new solver result.

Use the [real Supervisor developer environment](docs/development/DEVELOPER-ENVIRONMENT.md)
for local app installation and integration work. Run `python -m script.supervisor.dev start`
from a checkout. Personal HA OS machines are not required development or merge gates.

During development, run `python script/ci/check_native.py --quick` and affected
regression tests before each push. Group related review corrections into one
tested push. Build and review in Draft. Keep each PR within 150 changed files,
including binary, removed and renamed files. Split a larger PR before review.
First wait for current-head Quick, verified commits and CodeQL to pass and
evaluate their findings. Inspect your own changes, batch corrections and retest.
The selected automated provider supplies the independent review after those builder checks.

### Request review from a fork

Open a Draft PR from your fork to `main` in
`patrickvorgers/open-energy-planner`. GitHub requires workflow approval for
first-time contributors with a new GitHub account. If checks show **Awaiting
approval**, a maintainer can approve the workflow runs on the PR.

Run the affected regression tests locally while the PR is in Draft. Opening or
updating the Draft also requests the applicable GitHub preflight checks.

Once Quick Checks, verified commits and CodeQL are green and existing findings are
addressed, post a new PR comment containing only `/oep-reviewer review`.
PR authors can do this for their own PR without upstream write access. Request
review on the current head and base as soon as the Draft meets its prerequisites.
The trusted workflow checks CodeRabbit availability and follows the documented
fallback order through Greptile, Kody and Codex. See the [provider selection
rules](docs/development/CI-STAGES.md#choose-the-reviewer-before-requesting-a-review).

Keep the PR in Draft while working through review feedback. Once the review is
complete and the findings are addressed, choose **Ready for review**. GitHub
requests candidate CI. If the run waits for a new RepoWise scan, a maintainer
can start candidate CI after the latest scan has been evaluated. The maintainer
checks the reviewed revision and CI results before approving the merge. If
`main` advances, synchronize the Draft, retest the affected behavior and request
review of the updated head and base.

### Complete review and run candidate CI

For deliberate direct CodeRabbit recovery, run the
**Manual CodeRabbit review preflight** workflow from `main` with the exact PR
head and base and confirmation that existing findings were addressed.
Follow its job summary to request one manual CodeRabbit review. Automatic,
incremental, label and description-keyword review triggers are disabled regardless
of star count or paid plan. Retain the Dependabot exception above. Respect actual
provider limits and never retry automatically. The read-only preflight neither spends nor reserves review quota.
Always verify actual completed current-head analysis, not merely a green provider
status. See [review and CI stages](docs/development/CI-STAGES.md) for the procedure
and its limits. Every provider retains the same current-revision and finding-disposition requirements. The CodeRabbit-specific preflight remains a deliberate recovery route.
After latest-head review and disposition of every finding, resolve the evaluated
threads before choosing **Ready for review**.
A PR returns to Draft when opened, reopened, given a new commit or retargeted.
Title and description edits do not reset readiness. A new commit cancels the old candidate and
needs a fresh Ready transition after review. Missing or skipped required selected checks
cannot authorize a merge. See [review and CI stages](docs/development/CI-STAGES.md).

Use local Quick checks and affected regression tests for development feedback.
Include targeted browser, HA, database or Supervisor checks when the change needs
them. Run the complete required suite set once through the GitHub candidate workflow. Do not require
a duplicate full local run before requesting that candidate. Use
full local `python script/ci/ci.py` runs only for a concrete diagnostic reason or
an explicit request for that full run. Record the reason and actual result in
the PR. Focused `--profile` and `--documentation-only` runs remain valid local checks.
An informal local result does not replace the candidate merge gate. Candidate CI retains Ruff
and formatting and executes the suites selected by the immutable base policy.
Those suites include native/planner, database, app smoke, Home Assistant handoff
and desktop/mobile browser checks when required by the matrix. The selected automated provider supplements executable checks and requires its GitHub App to have repository access.

All candidate jobs use GitHub-hosted Ubuntu runners. No developer-owned runner,
runner preference label or availability credential is needed. See
[GitHub-hosted execution](docs/development/CI-STAGES.md#github-hosted-execution).

Contributors need no CI labels for the normal GitHub-hosted route. Ready attests
that all findings, including outside-diff comments, were evaluated and addressed.
The admission gate verifies current-head Quick, signatures, CodeQL, a substantive
automated review from the documented chain, inclusion of the intended base and no unresolved discussions. Use `ci: run` only for a deliberate retry on a frozen,
reviewed candidate. It cannot bypass those gates. No periodic checks or automatic
retries of failed tests are scheduled.

Candidate CI follows the [change-based matrix](docs/development/CI-STAGES.md#change-based-candidate-matrix). The immutable base policy selects suites from the whole PR combined with its intended main base. Unknown impact selects full validation. Review, signing and merge requirements apply to every route. Manual and release runs remain full. Main may reuse an identical successful full or independently verified focused product candidate through the [checked reuse gate](docs/development/CI-STAGES.md#reuse-an-identical-tested-merge-on-main). Strict owned Python test-only candidates additionally permit [profile-bound report reuse](docs/development/CI-STAGES.md#strict-test-only-candidates-and-main-merges), without an installation bundle or deployment identity. Mixed known changes retain their complete required suite union. Unknown impact, differing trees and missing proof retain full main validation. Focused product reuse requires both original bundle and report artifacts and never proves full validation or authorizes deployment. Local `--profile` flags do not establish PR eligibility.

Query volume checks have a separate, additive `performance-queries` group. The original matrix, including `full`, excludes it. The independent query-impact decision adds it when needed and publishes a magenta `ci-scope: performance-queries` label alongside the ordinary scope labels. SQL/storage, schema, database dependencies and performance-fixture changes retain it before merge. Small correctness cases stay in `databases`. See [query performance ownership](docs/development/CI-STAGES.md#query-performance-ownership) for collection, execution evidence and exact-tree main reuse. There is no nightly run.

Sign every commit with a signing key registered to your GitHub account. Verify the resulting commit shows **Verified** on GitHub. Do not disable signing to bypass failures. Use the host signing setup or a forwarded signing agent. Never put a private signing key into an image or repository. Windows host-specific signing paths may not work inside Linux. In that case commit on the host until agent forwarding has been configured and verified.

Dependency updates require compatibility review and an assessment of meaningful regression coverage. Versions ship only as a jointly tested release. AMD64 is primary. No ARM artifact is released until the required native checks pass. Historic snapshots and test reports are evidence, not additional supported production implementations.

Contributions are offered under AGPL-3.0-only, the project licence. Contributors retain their copyright. Third-party components retain their own terms and notices. Do not submit credentials, production HA data or copies of third-party implementation code without checking its licence.
