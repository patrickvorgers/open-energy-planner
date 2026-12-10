# Install Open Energy Planner

OEP has two parts. The **integration** runs inside Home Assistant and exchanges
measurements and planning advice. The **app** runs the planner and its interface.
Install both from the same release before configuring your installation.
If the planner already runs on this Home Assistant instance, start with
[updates and existing installations](#updates-and-existing-installations).

## Requirements and availability

- Home Assistant **2026.11.0 or newer**. Install the integration through the built-in
  Home Assistant Marketplace. Marketplace and the app store both check the
  supported minimum. OEP also tests a current stable Home Assistant version in CI.
- Administrator access to Home Assistant.
- For the app-store route below, **Home Assistant OS on AMD64 hardware**.
  ARM systems, including Raspberry Pi and Home Assistant Green, are not supported
  by the current app package. Installing the integration alone does not provide a planner.
- A GitHub account when adding OEP as a custom Marketplace repository.
- A published OEP release with completed checks and installation assets.

Check [GitHub Releases](https://github.com/patrickvorgers/open-energy-planner/releases/latest)
for the latest published stable version and its installation assets. Use that
version for both components. Home Assistant retrieves the app and integration
through their respective channels, so you can leave the release files on GitHub.

The Marketplace works on Home Assistant Container too, but Container has no
Supervisor app store. Its planner container must be managed separately. A beginner
installation guide for that route is not available yet. The developer guide covers
[standalone discovery and pairing](../development/AUTOMATIC-PAIRING.md), not
container deployment. The following steps describe Home Assistant OS.

## 1. Install the integration through Marketplace

1. Open **Settings > Marketplace** as an administrator.
2. Accept the community-content notice if this is your first installation.
3. Select **Add from link** in the upper-right corner.
4. Enter this **GitHub link**:

   ```text
   https://github.com/patrickvorgers/open-energy-planner
   ```

5. If prompted to connect GitHub, select **Continue**. Open the link, enter the
   displayed code on GitHub, approve the connection and return to Home Assistant.
6. Select **Add**. If Marketplace asks for a **Type**, choose **Integration**
   and select **Add** again. The repository appears in the Marketplace list.
7. Open **Open Energy Planner**, select **Install**, check the release version
   and confirm **Install**. Marketplace downloads the release's integration ZIP.
8. Restart Home Assistant to load the installed integration before starting the
   planner. If an advanced standalone setup form opens, close it. The app below
   establishes the Supervisor connection automatically.

If Open Energy Planner is already listed in Marketplace, open its page and
continue with step 7. If Marketplace already shows the intended version as
installed, skip the download. Follow step 8 if you have yet to restart Home
Assistant since installing that version. Keep the GitHub connection active for
Home Assistant to check updates to the custom repository.

## 2. Add the app repository and install the planner

Install the planner from its own repository in the Home Assistant app store.

1. Open **Settings > Apps**, then select **Install app**.
2. In the upper-right three-dot menu, select **Repositories**.
3. Enter this URL, including `#ha-app-store`, then select **Add**:

   ```text
   https://github.com/patrickvorgers/open-energy-planner#ha-app-store
   ```

4. Close the repository dialog. In the **Open Energy Planner** repository
   section, open **Open Energy Planner**. If the section has yet to appear,
   choose **Check for updates** from the app store's menu. If Open Energy Planner
   also appears under **Local apps**, see [how to switch](#switch-from-local-apps).
5. Confirm the offered version matches the Marketplace integration. A `v` prefix
   on the Marketplace version is part of the GitHub tag. Select **Install** and
   wait for the image build to finish.
6. On the installed app's **Info** tab, enable **Start on boot** and optionally
   **Show in sidebar**. Keep **Auto update** off so you can update both components
   together. Select **Start**. The default configuration uses SQLite. See
   [Data storage](data-storage.md) if you need an external database.

The public release workflow publishes the tested app files to `ha-app-store`.
Keep the repository URL unchanged after installation. Supervisor uses the full
URL, including the branch, as part of the app's identity. See Home Assistant's
[app repository guide](https://contributors.home-assistant.io/apps/guides/repository/#add-a-repository-to-home-assistant).

## 3. Connect and open the app

1. Open **Settings > Devices & services**. After the app starts, its authenticated
   Supervisor connection automatically creates the **Open Energy Planner** entry.
   No pairing approval is needed.
2. If the entry has not appeared, confirm the app is running. Allow connection
   to finish, then use [connection troubleshooting](troubleshooting.md).
   Do not enter a made-up address or copy another installation's credentials.
3. Open the app's **Open Web UI** action or its sidebar entry.
4. Compare the app version and build shown in its sidebar with the release's
   `release-manifest.json`. In Home Assistant, open the **Open Energy Planner**
   device under its integration entry and check that its software version
   matches the app version. Use the [Home Assistant connection check](installation.md#check-the-home-assistant-connection)
   to verify connectivity and measurements while you configure your first plan.

Supervisor establishes the authenticated connection. The app interface uses your
existing Home Assistant browser session. There is no general HA access token to
create for this route. The app does not install or overwrite integration files.

## 4. Configure your first plan

Check **Settings > Dashboards > Energy** in Home Assistant first. OEP reuses
those grid, solar, battery and individual-consumer definitions. Then follow
[Set up your first plan](first-plan.md) for the installation wizard, contract,
optional appliances and your first usable plan. You do not need a source checkout,
Python installation, Dev Container or synthetic demonstration.

## Updates and existing installations

If the running planner is listed under **Local apps**, start with
[Switch from Local apps](#switch-from-local-apps).

Marketplace checks for integration updates. Supervisor checks for planner updates
from the app's own repository. Once Home Assistant offers the same release for
both components, update them together.

1. Back up Home Assistant and the planner data, including the active database.
   Back up an external database separately.
2. In **Settings > Apps**, open the installed planner and select **Stop**.
3. Open the [Updates page](https://my.home-assistant.io/redirect/updates/) in
   Home Assistant and install the Open Energy Planner Marketplace integration
   update. Apply the planner update from its installed app page in **Settings > Apps**.
4. Restart Home Assistant to load the new integration, then start the updated
   planner and [verify the connection and loaded versions](#3-connect-and-open-the-app).

An in-place update retains the existing integration entry, virtual devices and
planner data. Keep independent automatic updates off so the two components stay
on the same release.

If the Marketplace version is missing or GitHub sign-in fails, see the Home
Assistant [Marketplace guide](https://www.home-assistant.io/integrations/marketplace/).
For missing app packages, confirm a stable release has finished publication and
that you are using AMD64 Home Assistant OS.

### Switch from Local apps

Adding the official repository makes a second app entry available. The planner
under **Local apps** keeps its own data and continues to receive versions only
from its local files. The official repository provides updates for the app
installed from the **Open Energy Planner** repository section. The Marketplace
integration can already be managed independently.

To preserve your installation, arrange an administrator-assisted transfer before
starting the new planner. Home Assistant creates separate app storage for each
entry. The existing integration expects the saved pairing identity, which lives
with the app's persistent files alongside the database.

1. In **Settings > Apps**, select **Install app** and open the planner from the
   **Open Energy Planner** repository section. Confirm that it is the same
   release as the local app and the integration, then install it. Leave it stopped.
2. Record the old app's options and network settings. On the old app's **Info**
   tab, turn off **Start on boot** and **Watchdog** and select **Stop**. Keep the
   old installation and a recovery copy of its data.
3. With both apps stopped, have the administrator transfer the persistent app
   files to the official app's separate storage, preserving file ownership and
   permissions. Apply app options and any custom port separately through
   Supervisor. For SQLite, transfer the database and any sidecar files along with
   the other persistent files, then check the copied database's integrity. For
   an external database, keep a separate backup and preserve the connection
   settings. Keep the existing Home Assistant integration entry in place.
4. Start the official app, then verify the matching versions, existing virtual
   devices and a new plan received by Home Assistant. Enable **Start on boot** on
   the official app once it is working. If verification fails, stop the official
   app, restore the original app's startup settings and start it again before
   relying on plans or history from the new app. Uninstalling the old app removes
   its private data. Keep it stopped until you are satisfied with the transfer.

## Updates and fresh app installations

Home Assistant keeps one Open Energy Planner integration entry. An ordinary
update retains the same virtual device identities. The integration adds or
removes virtual devices as you change the saved app configuration.

If you want to be able to restore the previous installation, back up Home
Assistant and the OEP app before starting a clean reinstall.

For a deliberate clean reinstall, an app starts with a new installation identity
and a new configuration. Home Assistant reuses the existing integration entry
after it verifies the replacement connection. Its old OEP devices and settings
are replaced by those of the new app. Set up the new installation and check
automations that targeted the previous virtual devices. Use the paired data
transfer above if those device identities need to carry over.
