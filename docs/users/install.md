# Install Open Energy Planner

OEP needs two matching components: the **OEP planner app** that calculates and
shows your plan, and the **OEP integration** that connects it to Home Assistant.
On Home Assistant OS, install and start the planner app first. Then install the
integration and restart Home Assistant. The components connect automatically.

Do not start with the integration. If you install the integration first and add
it manually, Home Assistant shows the **Advanced manual connection** form with
**App URL** and **Local API token**. On Home Assistant OS you do not need that
form. Select **Cancel** and leave both fields empty. If the planner app is not
installed yet, start with step 1 below. Otherwise, continue with step 3.

Look for **Open Energy Planner App** in Apps and **Open Energy Planner Integration**
in Marketplace. Older versions show both as **Open Energy Planner**. Choose the
same release version for both.

| Step | What you install | What happens next |
| --- | --- | --- |
| **1. Planner app** | **Open Energy Planner App** from the app repository on `#ha-app-store`. | Install and start the app. |
| **2. Integration** | **Open Energy Planner Integration** in **Marketplace**. | Install it in Home Assistant. |
| **3. Restart** | Nothing to install. | Restart Home Assistant and wait for the automatic connection. |
| **4. Open** | Nothing to install. | Open the app and check the connection. |

| OEP integration | Exchange | OEP planner app |
| --- | :---: | --- |
| Sends | Measurements → | Receives |
| Receives | ← Planning advice | Sends |

If the planner already runs on this Home Assistant instance, start with
[updates and existing installations](#updates-and-existing-installations).

## Requirements and availability

- Home Assistant **2026.11.0 or newer**. Install the integration through the built-in
  Home Assistant Marketplace. Marketplace and the app store both check the
  supported minimum. OEP also tests a current stable Home Assistant version in CI.
- Administrator access to Home Assistant.
- For the app-store route below, **Home Assistant OS on AMD64 or ARM64**.
  On a Raspberry Pi 3, 4 or 5, use the **64-bit version of Home Assistant OS**.
  To check your current installation, open **Settings > System > Repairs**.
  In the three-dot menu, select **System information** and check that
  **CPU architecture** shows `aarch64`.
  AMD64 and ARM64 use the same release and app listing. Native ARM64 CI tests
  installation, update and planning. Installing the integration alone does not
  provide a planner.
- A GitHub account when adding OEP as a custom Marketplace repository.
- A published OEP release with completed checks and installation assets.

Check [GitHub Releases](https://github.com/patrickvorgers/open-energy-planner/releases/latest)
for the latest published stable version and its installation assets. Use that
version for both components. Home Assistant retrieves the app and integration
through their respective channels, so you can leave the release files on GitHub.

The Marketplace works on Home Assistant Container too, but Container has no
Supervisor app store. Its planner container must be managed separately. See
[Home Assistant Container (Docker)](#home-assistant-container-docker) for that
route. The following steps describe Home Assistant OS.

## 1. Add the app repository and install and start the planner app

Install and start the planner first. Steps 2 and 3 add the integration and
connect it to the running app.

1. In Home Assistant, open **Settings > Apps**.
2. Select **Install app** in the lower-right corner.
3. Open the upper-right three-dot menu and select **Repositories**.
4. Enter this URL, including `#ha-app-store`, then select **Add**:

   ```text
   https://github.com/patrickvorgers/open-energy-planner#ha-app-store
   ```

5. Close the dialog. In **Settings > Apps > Install app**, open the
   **Open Energy Planner** repository section and select **Open Energy Planner App**.
   If the section is not there yet, select **Check for updates** in the app store
   menu and look again.
6. Confirm the offered version matches the release on GitHub Releases. The `v`
   prefix of the release tag is not part of the app version. Select **Install**
   and wait for the image build to finish.
7. Open the installed app's **Info** tab. Turn on **Start on boot**. Optionally
   turn on **Show in sidebar**. Keep **Auto update** off so you can update both
   components together. Select **Start**. The default configuration uses SQLite.
   See [Data storage](data-storage.md) if you need an external database.

**Check:** **Settings > Apps > Open Energy Planner App** shows the app as running.
The **Open Web UI** button is visible.

The public release workflow publishes the tested app files to `ha-app-store`.
Keep the repository URL unchanged after installation. Supervisor uses the full
URL, including the branch, as part of the app's identity. See Home Assistant's
[app repository guide](https://contributors.home-assistant.io/apps/guides/repository/#add-a-repository-to-home-assistant).

## 2. Install the OEP integration through Marketplace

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
7. Open **Open Energy Planner Integration**, select **Install**, check the release version
   and confirm **Install**. Marketplace downloads the release's integration ZIP.

If Open Energy Planner is already listed in Marketplace, open its page and
continue with step 7. If Marketplace already shows the intended version as
installed, skip the download. Keep the GitHub connection active for Home Assistant
to check updates to the custom repository.

**Check:** Marketplace shows **Open Energy Planner Integration** as installed.
Its version matches the version of **Open Energy Planner App** from step 1.

## 3. Restart Home Assistant and wait for the automatic connection

1. Open **Settings > System** and select **Restart Home Assistant**.
2. Wait until Home Assistant has started again. Leave the planner app running.
   The app retries the connection by itself.
3. Do not select **Add integration** for Open Energy Planner. On Home Assistant OS
   the running app connects to the integration automatically.

If a form titled **Advanced manual connection** appears, select **Cancel**. Do not
enter anything in **App URL** or **Local API token**. That form is only for Home
Assistant Container (Docker) and other standalone installations. Then check the
following:

1. Open **Settings > Apps > Open Energy Planner App** and confirm the app shows
   **Running**. If the app is not installed yet, complete
   [step 1](#1-add-the-app-repository-and-install-and-start-the-planner-app)
   first. Select **Start** if it is stopped.
2. Compare the app version in its sidebar with the **Open Energy Planner
   Integration** version in **Marketplace**. Install the same release for both if
   they differ.
3. Open **Settings > System** and select **Restart Home Assistant** again. Wait a
   few minutes for the connection.

**Check:** **Settings > Devices & services** shows one **Open Energy Planner**
entry without a problem message. No **App URL** or **Local API token** is
needed. If the entry does not appear after a few minutes, confirm the app is
running and the versions match, then restart Home Assistant again. See
[connection troubleshooting](troubleshooting.md#advanced-manual-connection-appears).

## 4. Open the app and check the connection

1. Open the app's **Open Web UI** action under **Settings > Apps > Open Energy
   Planner App**, or select **Open Energy Planner** in the sidebar.
2. Compare the app version and build shown in its sidebar with the release's
   `release-manifest.json`. In Home Assistant, open the **Open Energy Planner**
   device under its integration entry and check that its software version
   matches the app version. Use the [Home Assistant connection check](installation.md#check-the-home-assistant-connection)
   to verify connectivity and measurements while you configure your first plan.

**Check:** the app opens and shows your data without asking for an
**Installation API token**. The app and integration report the same version.

Supervisor establishes the authenticated connection. The app interface uses your
existing Home Assistant browser session. There is no general HA access token to
create for this route. The app does not install or overwrite integration files.

## Home Assistant Container (Docker)

Home Assistant Container has no Supervisor app store. Run the planner as a Docker
container next to Home Assistant. The integration still installs through
Marketplace as in step 2 above. Restart Home Assistant to load it. The planner
and the integration must use the same release version. The project does not
publish a prebuilt Docker image, so this route builds the container from the
matching published release bundle. Use an AMD64 Linux Docker host.

This route uses the **Advanced manual connection** form. On Home Assistant OS,
select **Cancel** if that form appears and return to step 3.

1. Get the repository with the container compose file.

   ```console
   git clone https://github.com/patrickvorgers/open-energy-planner.git
   cd open-energy-planner
   ```

2. Create a `.env` file in the repository root. Set `OEP_RELEASE_TAG` to the
   release tag that matches your installed integration version. For example,
   tag `v0.4.0` belongs to release `0.4.0`. The default market area is `NL`. Set
   your own market area when the planner does not serve your market.

   ```text
   OEP_RELEASE_TAG=v0.4.0
   OEP_MARKET_AREA=NL
   ```

3. Build and start the planner container. The build downloads the release's
   `ha-app-repository.tar.gz`, verifies its SHA256 checksum and copies the
   stamped app source into the image. It stores its data, including the SQLite
   database and credentials, in the `oep-data` volume.

   ```console
   docker compose -f compose.ha-container.yaml up -d --build
   docker compose -f compose.ha-container.yaml ps
   ```

   **Check:** the container shows status `running` and the health column shows
   `healthy`. The first build can take several minutes.

   The tested Docker host is AMD64 Linux. The build uses multi-architecture
   Python images, so an ARM64 Linux host such as a Raspberry Pi may also work.
   The ARM64 CI acceptance uses Home Assistant Supervisor.

4. Read the local API token. You need it for the integration and for the browser.
   Keep the token private and do not paste it in screenshots or issues.

   ```console
   docker compose -f compose.ha-container.yaml exec app cat /data/administration-token
   ```

   **Check:** the command prints one long value. In Git Bash on Windows, add
   `MSYS_NO_PATHCONV=1` before the command so that `/data/administration-token`
   is not rewritten to a Windows path.

5. In Home Assistant, open **Settings > Devices & services**, select **Add
   integration**, search for **Open Energy Planner** and open it. The form is
   titled **Advanced manual connection**. Enter an address that stays on the
   Docker host in **App URL**: `http://127.0.0.1:8099` when Home Assistant uses
   host networking. If Home Assistant runs in another Docker network or on
   another host, use the HTTPS reverse proxy address described in step 7. Do not
   send the token over plain HTTP across a shared Docker network or the host's
   LAN address. Enter the token from step 4 in **Local API token**. Select
   **Submit**.

   **Check:** **Settings > Devices & services** shows one **Open Energy Planner**
   entry without a connection error.

6. On the Docker host, open `http://127.0.0.1:8099` in your browser. From another
   device, open the HTTPS reverse proxy address from step 7. Enter the same token
   in **Installation API token**. Leave **Trust this browser** off on shared
   devices. On a personal device, select it to keep the sign-in in a protected
   cookie that survives browser restarts and renews during use for up to 400
   days. HTTP leaves the session and the trust choice exposed to anyone who can
   read or change the network traffic. Use HTTPS if available. Replacing the
   installation API token invalidates existing trusted browser cookies. Without **Trust this browser**, the browser keeps a
   protected session cookie until you close it. Select **Connect**. Use the
   **Sign out** exit icon in the sidebar to clear the browser cookie and return
   to the token form. If another tab asks whether to reload an unsaved draft,
   stay on that tab and use its token form to sign in again before saving.
   Follow
   [Set up your first plan](first-plan.md). Use the
   [Home Assistant connection check](installation.md#check-the-home-assistant-connection)
   to verify connectivity and measurements while you configure the plan.

   **Check:** the page shows **Connected** and the setup wizard shows your Home
   Assistant Energy sources.

7. The compose file binds port `8099` to `127.0.0.1` only, so the admin token
   never crosses the LAN over plain HTTP. To use the browser interface from
   another device, connect Home Assistant from another Docker network, or connect
   Home Assistant on another host, put an HTTPS reverse proxy with a trusted
   certificate in front of `127.0.0.1:8099` and use its `https://` address.
   Configure the proxy to preserve the public `Host`, forward
   `X-Forwarded-Proto: https`, and overwrite any client-supplied `Host` or
   `X-Forwarded-Proto` headers instead of passing them through. Without that
   protocol forwarding, persistent browser trust is unavailable over HTTPS. Do
   not publish port `8099` directly on a LAN interface or share its plain HTTP
   port across Docker networks. If your Docker setup needs another host address
   or port, change the host side of `"127.0.0.1:8099:8099"` in
   `compose.ha-container.yaml`, for example to the host address that your HTTPS
   reverse proxy uses. Keep the container side at `8099` and keep plain HTTP off
   the LAN. Back up the `oep-data` volume together with Home Assistant. See
   [Data storage](data-storage.md).

To update this route, update the integration in Home Assistant, set
`OEP_RELEASE_TAG` in `.env` to the matching release tag, stop the container with
`docker compose -f compose.ha-container.yaml down` and run
`docker compose -f compose.ha-container.yaml up -d --build` again. Wait until
`docker compose -f compose.ha-container.yaml ps` shows the container as healthy,
then restart Home Assistant Core so the integration reloads and reconnects with
matching release identities. The `oep-data` volume keeps the saved data.

This route uses the manual connection form instead of automatic Supervisor
pairing. The [developer pairing guide](../development/AUTOMATIC-PAIRING.md)
describes the local discovery and pairing flow for standalone containers.

### Restoring standalone app data

Stop OEP before restoring an older app-data backup. Carry forward both the
latest `browser-session-revocations.json` and the current installation token
from the same installation. Keep these files private and restore them before
starting OEP. If you supply the token through `OEP_API_TOKEN`, keep its current
value in the container environment. Restoring an older ledger can undo a
sign-out. Restoring an older token can undo a token rotation.

If the revocation file is damaged, replace it with a known good copy before
starting OEP. If the latest ledger or current token is unavailable, move any
damaged ledger aside and rotate the installation token while OEP is stopped.
A fresh token invalidates all prior browser sessions.

- **Default Compose setup.** Move the restored `administration-token` out of
  the app data directory. Start OEP with
  `docker compose -f compose.ha-container.yaml up -d`. OEP generates a fresh
  token during startup. Retrieve it with the command in step 4.
- **Custom Compose setup with an environment token.** Set a fresh
  `OEP_API_TOKEN` in the configuration that passes it into the app container.
  The supplied Compose file uses the token file by default. With your usual
  Compose files, run `up -d --force-recreate` so the app receives the new value.

After rotating the token, sign in with the new token. If you still have the
previous token, verify separately in a private browser window that OEP rejects
it. In Home Assistant, open **Settings > Devices & services > Add integration**,
choose **Open Energy Planner**, and enter the existing app URL and the new
**Local API token** in the manual connection form to update the existing
connection.

## Configure your first plan

Check **Settings > Dashboards > Energy** in Home Assistant first. OEP reuses
those grid, solar, battery and individual-consumer definitions. Then follow
[Set up your first plan](first-plan.md) for the installation wizard, contract,
optional appliances and your first usable plan. You do not need a source checkout,
Python installation, Dev Container or synthetic demonstration.

## Updates and existing installations

On Home Assistant OS, a running integration that supports coordinated updates can
follow an update of either component when the planner app is paired from the
official app store. Keep independent app auto-updates off. Back up Home
Assistant and the planner data before updating. Back up any external database
separately.

| What you update first | What happens next |
| --- | --- |
| **Open Energy Planner Integration** in Marketplace | After Marketplace installs the integration files, OEP looks for the same app version in Supervisor and requests it when offered. If the app store is behind or offers a different version, OEP refreshes it once for this release. Supervisor can only install its current offer. |
| **Open Energy Planner App** in Settings > Apps | The integration waits for the updated app to respond after startup. If the official Marketplace entry offers the exact newer release, OEP requests that version of the integration. If the offer is absent or different, OEP refreshes its Marketplace information once for this release. If the exact release is still missing, the update notification names it and OEP continues checking for it. |
| An older integration without coordinated updates, a standalone Docker app or an administrator-managed installation | Update both components to the same release and build through their original channels. No automatic follow-up is started. |

Watch the Home Assistant notification for installation status. After the new
integration files are installed, **restart Home Assistant Core** yourself to
load them. If you restart before Marketplace finishes installing the files,
check the installed version and restart again if the old integration is still
loaded. OEP checks the result of earlier update requests before taking further
action. If installation is uncertain, check **Settings > Marketplace** for the
integration or **Settings > Apps** for the app.

A release without a database schema change can resume after normal startup.
An app schema upgrade can continue while Core restarts if the planner app and
its database stay running. The app shows upgrade progress and keeps its normal
planning API unavailable until startup succeeds. Leave the host, app and
database running until the conversion ends. If startup fails, use the app's
database upgrade recovery guidance. OEP only resumes the Home Assistant
exchange after the app is ready and the loaded release and build agree. A
confirmed mismatch withdraws integration commands. A same-version build
mismatch requires the matching pair from the original update channel.

These steps apply to the planner installed from the public app repository. An
administrator-managed app can have a separate Supervisor identity and update
channel. Use its original update channel and keep only one planner connected to
the database. Check [what to back up](data-storage.md#understand-what-is-retained)
before switching channels.

If the intended integration version is missing, open **Settings > Marketplace >
Open Energy Planner Integration**. Open the repository menu and choose
**Refresh information**, then check the offered version again. For help with
GitHub sign-in, see the Home Assistant
[Marketplace guide](https://www.home-assistant.io/integrations/marketplace/).
For missing app packages, confirm a stable release has finished publication and
that you are using AMD64 or ARM64 Home Assistant OS.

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
automations that targeted the previous virtual devices.
