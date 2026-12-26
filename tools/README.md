# deploy_on_ha.sh

Deploy the Open Energy Planner app and integration to a personal Home Assistant host.
This is an operator helper for a Synology/Docker app container. The app files are
copied into the existing container, so Python dependencies still come from the
container image. It is not part of the release workflow.

Run on the Home Assistant SSH terminal:

    # Dev build (newest tested bundle for the current main tree):
    GITHUB_TOKEN=<token> bash tools/deploy_on_ha.sh

    # Dev build from one explicit Checks run:
    GITHUB_TOKEN=<token> RUN_ID=<run-id> bash tools/deploy_on_ha.sh

    # Release build (latest GitHub release):
    bash tools/deploy_on_ha.sh

    # Force a specific container:
    CONTAINER=app_local_open_energy_planner bash tools/deploy_on_ha.sh

The script keeps all temporary files in a private per-run directory, detects the
running OEP container by name, backs up the installed app and integration before
replacing them, restarts the container, verifies that the installed package
imports and reports the expected build, and only then prints `DEPLOY_DONE`. On a
failed deployment the backups stay in the printed temp directory for manual
restore. It also updates `/config/custom_components/open_energy_planner`.

In dev mode the script searches recent successful `checks.yaml` runs across branches
in the Open Energy Planner repository. Automatic selection excludes fork runs.
For each unexpired `installation-bundle-amd64` artifact, it verifies the successful
Quality job for that exact run attempt and requires its recorded tested source tree
to match the current `main` tree. The bundle must either come from Checks on the
current `main` commit or be identified by the successful `main` push Checks reuse
log. A topic branch cannot supply this confirmation itself. The selected artifact
ID is pinned for download, and its build must match the selected run attempt
before the host is changed. If no verified bundle exists, deployment stops with
the current `main` commit SHA. A manual `RUN_ID` remains an explicit override.

Dev builds keep the build number `run_number.run_attempt` from the selected Checks
run. The app version is always set to the latest published release tag, even when no
new release was published after the selected build.
