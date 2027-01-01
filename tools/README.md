# deploy_on_ha.sh

Deploy the Open Energy Planner app and integration to a personal Home Assistant host.
This operator helper supports running Docker containers and recovery of stopped
AMD64 Supervisor apps. It is not part of the release workflow.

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
OEP container by name, including Supervisor names such as
`app_35c3ba25_open_energy_planner`. If multiple containers match, including
stopped ones, set `CONTAINER` to the app paired with the integration. The
helper copies app files into a running container and uses that image's Python
dependencies. For a stopped Supervisor app, it requires the Home Assistant CLI,
a matching image version, and a persistent `/data` mount. It builds a new image
from the selected bundle, retains the previous image under a recovery tag, and
starts the new image through Supervisor.

The helper also installs the matching integration in
`/config/custom_components/open_energy_planner`. It verifies the app's loaded
build before printing `DEPLOY_DONE`. Restart Home Assistant Core to load the
updated integration. Failed deployments retain the printed staging directory.

Supervisor can recreate or rebuild an app. A recreation from the original image
discards file overlays made to a running container. The store and Marketplace
remain the supported channels for permanent release updates.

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
