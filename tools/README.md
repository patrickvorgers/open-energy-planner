# deploy_on_ha.sh

Deploy the Open Energy Planner app and integration to a Home Assistant host.

Run on the Home Assistant SSH terminal:

    # Dev build (latest Checks run with artifact):
    GITHUB_TOKEN=<token> bash tools/deploy_on_ha.sh

    # Release build (latest GitHub release):
    bash tools/deploy_on_ha.sh

The script detects the OEP container, cleans the app path, copies the new files,
restarts the container, and updates /config/custom_components/open_energy_planner.
