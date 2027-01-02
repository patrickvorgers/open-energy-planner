# deploy_on_ha.sh

Deploy the Open Energy Planner app and integration to a personal Home Assistant host.
This operator helper deploys a new image for running or stopped AMD64 and ARM64 apps managed
by Supervisor, Docker Compose, or an explicit Docker launch recipe. It is not part of the release workflow.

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
stopped ones, set `CONTAINER` to the app paired with the integration. Both download modes build and check a new image while the old app can keep running.
The image is built for the existing app's architecture. The replacement requires a writable persistent `/data` bind mount or volume and
a taggable image. The old image is retained under the printed recovery tag.

If Docker Buildx is available, the script builds with Buildx and loads the image
into the local Docker engine. If Docker does not recognize `buildx`, the script
uses the legacy builder. A build failure stops deployment before switching the
app. In Advanced SSH & Web Terminal, add `docker-cli-buildx` to the app's
`packages` list and restart that terminal app to enable Buildx.

- Supervisor apps use the Home Assistant CLI to stop the old app if needed and
  start the replacement under the installed Supervisor image tag.
- Compose uses the project's original files, environment and service. Run the
  helper where those files and variables are available. It checks that Compose
  resolves to the same configuration and exactly one target, then recreates only
  that service with the local image.
- For a container launched directly with Docker, set `OEP_RECREATE` to an
  executable that accepts the existing container name and replacement image tag.
  Use the original launch recipe to stop and recreate that named container with
  the supplied local tag and its existing mounts, ports, network and options.
  The recipe must support an already stopped container. The script checks the
  resulting image, running state and original writable `/data` mount.

The helper also installs the matching integration in
`/config/custom_components/open_energy_planner`. It verifies the app's loaded
build before printing `DEPLOY_DONE`. Restart Home Assistant Core to load the
updated integration. Failed deployments retain the printed staging directory.

The ordinary restart or recreation of the container can reuse the replacement
image. A Supervisor rebuild, app-store update or Compose rebuild can replace
the local tag again. The store and Marketplace remain the supported channels
for permanent release updates. If switching fails, investigate before using
the recovery image, since a newer build may have already migrated the data.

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
