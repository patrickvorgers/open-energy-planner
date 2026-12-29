## 2026.12.6

### Thank you for using Open Energy Planner. A ⭐ on GitHub is much appreciated!
---
# Open Energy Planner Installation

<details>
<summary>Update an existing installation</summary>
<br>

1. In Home Assistant, open *"Settings > Marketplace > Open Energy Planner"* and check the integration update. If the matching version is missing, open the repository menu and choose *"Refresh information"* as an administrator.
2. In *"Settings > Apps > Open Energy Planner"*, check the planner app update. Install both components from their respective channels at the same release version and build.
3. Restart Home Assistant to load the updated integration, then verify the app and integration are connected.

For administrator-managed installations, use the original update channel and a matched app and integration bundle.

[Installation update guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#updates-and-existing-installations)

</details>

<details>
<summary>New installation on Home Assistant OS</summary>
<br>

OEP needs two components: the **OEP planner app** and the **OEP integration**. The planner app supports Home Assistant OS on AMD64 and ARM64 from the same release. This app-store route uses the stable app channel and does not install prereleases. See the [full installation guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/) for all requirements and other routes. Install and start the planner app first. Then install the integration and restart Home Assistant. The components connect automatically.

1. Open *"Settings > Apps"* and select *"Install app"*. Open the three-dot menu and select *"Repositories"*. Add this app repository:

   ```text
   https://github.com/patrickvorgers/open-energy-planner#ha-app-store
   ```

2. Open the *"Open Energy Planner"* repository section and select *"Open Energy Planner App"*. Select *"Install"* and wait for the image build to finish.
3. Open the installed app's *"Info"* tab. Turn on *"Start on boot"* and *"Show in sidebar"*. Keep *"Auto update"* off. Select *"Start"*.

   **Check:** the app shows it is running and *"Open Web UI"* is visible.

4. Open *"Settings > Marketplace > Add from link"*. Add this Marketplace repository:

   ```text
   https://github.com/patrickvorgers/open-energy-planner
   ```

5. Open *"Open Energy Planner Integration"*, select *"Install"* and confirm. Use the same release version as the app.

   **Check:** Marketplace shows the integration as installed.

6. Open *"Settings > System"* and select *"Restart Home Assistant"*. Leave the planner app running. Do not select *"Add integration"* for Open Energy Planner.

   **Check:** *"Settings > Devices & services"* shows one *"Open Energy Planner"* entry without a problem message.

7. Open the app from *"Open Web UI"* or from the *"Open Energy Planner"* sidebar entry.

If a form titled *"Advanced manual connection"* appears, select *"Cancel"*. Do not enter anything in *"App URL"* or *"Local API token"*. Confirm the app is running, check that the app and integration versions match, then restart Home Assistant again. That form is only for Home Assistant Container (Docker) and other standalone installations.

</details>

<details>
<summary>Install on Home Assistant Container (Docker)</summary>
<br>

Home Assistant Container has no Supervisor app store. The integration installs through Marketplace as usual. Run the planner as a Docker container and connect it with the *"Advanced manual connection"* form using *"App URL"* and *"Local API token"*.

The [Home Assistant Container (Docker)](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#home-assistant-container-docker) section gives the exact steps, the token command and the update steps.

</details>

# New features

## Monthly grid peak target

- **Plan within an optional monthly peak target.** In *"Settings > Installation > Connection and household settings"*, set an optional monthly peak target. Leave the target empty to keep ordinary planning. Open Energy Planner calculates the highest complete import quarter of the local month from the existing Home Assistant Energy import meters. If you have a power sensor that resets each month, select it to use that reading instead. The planner keeps device service and physical limits first and tries to stay within the peak target. Use this in regions where your tariff limits the monthly peak, such as Belgium.
- **See the monthly limit in your plan.** The *"Planning > Grid exchange"* comparison shows a stepped monthly limit. Its tooltip shows the measured and planned peaks and the reason when the plan exceeds the target.
- **Get a notice when the forecast exceeds your target.** *"Notifications"* shows a warning with a link to the plan and a *"Seen"* action to dismiss it. A new warning stays until you select *"Seen"*.

## ARM64 support

<img align="right" width="140" height="119" alt="AArch64 logo" src="https://upload.wikimedia.org/wikipedia/commons/4/41/AArch64_logo.svg" />

- **Install the planner app on ARM64.** The planner app now also runs on ARM64 systems with Home Assistant OS. On Raspberry Pi 3, 4 or 5, use 64-bit Home Assistant OS and check that *"Settings > System > Repairs > System information"* shows `aarch64` for the CPU architecture. The integration and the app still install together from the same release.

<br clear="both" />

## Sensor outage notifications

- **See when a Home Assistant sensor stops reporting.** When a configured measurement for the grid, solar, battery or a device stays unavailable, *"Notifications"* shows an outage notice. The notice names the sensor and reports the outage duration and recovery time. A valid zero reading remains usable and does not start a notice.
- **Choose when an outage notice clears.** Each sensor has its own confirmation window. A recovery stays in *"Notifications"* until you select *"Seen"* when its warning was still unread. A warning you already marked as seen disappears at recovery.

## Browser trust over HTTP

- **Trust this browser on Home Assistant Container (Docker) installations.** When you sign in to a Docker installation over an unencrypted HTTP address, you can now select *"Trust this browser"*. The option is off by default. A warning explains that unencrypted network traffic can expose your session or change your trust choice. Use HTTPS when available. The option stays hidden when you sign in through Home Assistant ingress.

# Improvements

## Installation

- **Get a new plan sooner after saving Installation.** When you save a change in *"Installation"*, the new calculation gets priority once all required inputs are available.

## Battery control

- **Follow the meter while solar charging.** A phase-mapped inverter on a single-phase or three-phase grid connection can now follow the whole-site meter during a validated solar-charging quarter. The published command allows surplus charging only, caps charging at the smallest planned charging power in the control group and keeps discharge disabled. Your local controller or automation must enforce live installation and phase limits. Island charging and groups with a direction change or idle intervals keep their fixed commands. Existing discharge, reserve, calibration and per-phase solver limits stay the same.

## Forecast Quality

- **Get a usable hourly total when the battery charges late.** Sometimes Home Assistant records a late battery charge in the next hour. That can make a household hour negative and unusable in Forecast Quality. Forecast Quality now moves part of that charge to the hour before, using the battery charge counter and five-minute power data. Both hours must stay valid. The hourly tooltip marks the value as estimated. Your recorded totals, grid meter choice, model training and costs do not change.

## Planning and models

- **Plan faster with zero solar production.** The planner keeps inverter and battery charge and discharge direction independent in installations with thermal work or a fully balanced three-phase import limit. Physical flow, phase and calibration limits still apply. Other installations keep the existing direction coupling.
- **Reuse earlier plans for EV charging and monthly peak.** The planner reuses a valid solution from the EV or calibration stage in the monthly-peak and financial stages. This shortens planning time without a new planning route or a change to your plan requirements.
- **Find a battery calibration plan earlier.** Before financial optimization, the planner tries to find a complete zero-penalty plan with one allowed hold start per battery. A failed try restores the previous route and result. The financial stage can still move the holds.

# Bug fixes

- **Clearer notice while consumption forecasts refresh.** Adding or changing an ordinary consumer under *"Consumption and cycles"* can temporarily invalidate the combined forecast. *"Notifications"* now shows **Waiting for consumption forecasts** for this case instead of a charge-point warning. **Waiting for the charge-point forecast** appears only when the shared forecast is available but the charger data is incomplete. A confirmed missing Energy meter still shows the energy meter notice.
- **Choose EV recognition sensors from every integration.** EV recognition choices now include compatible sensors from all Home Assistant integrations, including template helpers without a device. The list starts at the state-of-charge source's integration and device when compatible and no binding exists yet. The full list stays available. Refreshing choices no longer closes the first EV or thermal sensor dialog.
