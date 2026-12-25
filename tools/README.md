# deploy_on_ha.sh

Deploy the Open Energy Planner app and integration to a Home Assistant host.

Run on the Home Assistant SSH terminal:

    # Dev build (latest Checks run with installation-bundle-amd64 artifact):
    GITHUB_TOKEN=<token> bash tools/deploy_on_ha.sh

    # Release build (latest GitHub release):
    bash tools/deploy_on_ha.sh

    # Force a specific container:
    CONTAINER=app_local_open_energy_planner bash tools/deploy_on_ha.sh

The script keeps all temporary files in a private per-run directory, detects the
running OEP container by name, backs up the installed app and integration before
replacing them, restarts the container, verifies that the running build matches
the deployed bundle, and only then prints `DEPLOY_DONE`. It also updates
`/config/custom_components/open_energy_planner`.
