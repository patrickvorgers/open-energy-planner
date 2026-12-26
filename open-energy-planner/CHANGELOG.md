## 2026.12.5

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

OEP needs two components: the **OEP planner app** and the **OEP integration**. The planner app requires Home Assistant OS on AMD64 hardware. ARM systems are not supported. This app-store route uses the stable app channel and does not install prereleases. See the [full installation guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/) for all requirements and other routes. Install and start the planner app first. Then install the integration and restart Home Assistant. The components connect automatically.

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

# 🎁 New features

## Grid connection and phase limits

<img align="right" width="220" height="521" alt="Your installation summary showing a 3×25 A grid connection and the configured grid import and export limits" src="https://github.com/user-attachments/assets/63271a12-6de4-41b7-9a4e-5da1f75c7dc0" />

- **See your saved connection in the installation summary.** *"Your installation"* now also shows your configured grid connection, such as *"3×25 A"*, alongside the grid import and export limits. The summary also shows panel capacity, usable storage, planning reserve, battery power limits and the optimization goal.
- **Plan within your connection's per-phase import limit.** In *"Settings > Installation"*, choose *"Single-phase"* or *"Three-phase"* and, when you know it, the fuse rating per phase. OEP uses the fuse rating and your country's nominal voltage to suggest a maximum import, for example 17.25 kW for three phases at 25 A and 230 V. You can keep your own permitted import and export values. The planner divides the configured import limit evenly across the phases and checks the phase ceilings in every planning interval. A three-phase connection with a 15 kW limit allows 5 kW per phase.
- **Assign inverters and charge points to a phase.** Inverters can be set to one phase or all three phases, and a battery uses its inverter's phase. Set each charge point's phase in its settings. The vehicle profile then shows the efficiency curve for the effective phase count. Unassigned devices remain subject to the total connection limits, and a fixed-power charger only runs when its draw fits its assigned phase.
- **Existing installations get a connection type and a notice.** For an existing installation, OEP derives the initial connection type from the previous maximum import, single-phase up to 9.2 kW and three-phase above that. Open *"Notifications"*, check the connection in *"Installation"*, then select *"Seen"* to dismiss the notice. Saving settings alone does not dismiss it.

<br clear="both" />

### Example: a one-phase car and a three-phase battery

On a 3 × 25 A connection at 230 V per phase, a one-phase car charging at 3.68 kW draws 16 A on L1. A 10 kW three-phase battery draws 14.5 A per phase. Without a phase limit, L1 would reach 30.5 A and exceed its 25 A fuse. OEP limits the battery to 9 A per phase, or 6.21 kW, before other household load.

![Phase limit example: without a phase limit L1 reaches 30.5 A on a 3 × 25 A connection; with the OEP phase limit the battery is limited to 9 A per phase and L1 stays at 25 A](https://github.com/user-attachments/assets/778cb4c9-00c0-414c-b31a-1dcd6d4d4f7c)

## Island mode

- **Invert your island mode sensor when needed.** In *"Settings > Installation > Connection and household settings"*, turn on *"Invert island mode sensor"* when your inverter or transfer switch reports grid connection as *"On"* instead of island mode. By default, *"On"* means the installation is islanded. The help text shows the selected meaning. The option stays visible but disabled until you select a sensor.
- **Pick any Home Assistant binary sensor for island mode.** The picker now lists all binary sensors, grouped by integration and device. A sensor from MQTT or another integration is available without adding it to your Energy dashboard first.
- **Clearer island start permission.** The *"Allow starts in island mode"* setting in the appliance, EV and heating editors now explains that the device may be scheduled during island mode.

## Contract price rules

- **Name your contract price rules.** In *"Settings > Contract"*, give each dated price rule an optional name of up to 80 characters, such as *"Winter 2027"*. The name appears in the rule selector and saved rule details, and is copied when you duplicate a rule. Clear the name to return to the default *"Price rule"* label. Names are for recognition only and do not affect rates or planning decisions.

# Improvements

## Planning

- **Faster planning for hybrid inverters and calibration holds.** The planner no longer asks the solver to consider combinations that cannot occur for hybrid inverters, inverters with conversion curves and batteries in a protected calibration hold. It keeps only reachable converter and state-of-charge segments and fixes directions that cannot change during those intervals. This reduces the number of variables, constraints and integer choices the solver has to work through. The physical limits stay the same, and demanding plans have a better chance to finish within the time budget.

## Battery control

- **Zero on the meter activates more often.** A battery can now follow the grid to zero when the plan's average grid exchange is within ±50 W, raised from ±20 W. The battery permission in the installation settings still applies.
- **Phase-mapped inverters can help keep the meter at zero.** During eligible discharge intervals, a phase-mapped battery can follow the shared meter up to the planned power and its live battery limit. It discharges only for self-consumption and does not charge while following. On a three-phase connection with a single-phase inverter, your automation or local controller still enforces the inverter's own phase limit.

## Home Assistant and interface

- **Refresh Home Assistant sources without closing a sensor picker.** The shared sensor picker has a new *"Refresh Home Assistant sources"* button. Use it when a sensor is missing or was just added. The picker keeps your current selection when it is still available. This works for island mode, EV, thermal, boiler, buffer and solar feedback sensors.
- **Blocking loading state while sensors load.** While the sensor picker loads choices from Home Assistant, a spinner and *"Loading sensors from Home Assistant…"* cover the list. *"Cancel"* and *"Close"* dismiss the picker without changing the stored selection.
- **More source types in sensor pickers.** EV choices now also include device trackers, and thermal choices include water heater and climate entities alongside sensors.
- **Clearer icons on Home Assistant virtual devices.** Entities for batteries, the grid, solar, appliances, EV charging and thermal devices now use icons that match their role and current state. Entity IDs, states and commands stay the same, and your own icon overrides still apply.
- **Translated appliance sensor names.** Appliance sensor display names now follow your Home Assistant language, including Dutch names for planned completion and cycle duration. Entity IDs stay unchanged.
- **Calmer EV charging cards.** The charging session and vehicle cards now show the status labels, estimated SoC and the last measured SoC with its time, without the technical explanation text around them.
- **Clearer market area terminology.** Contract settings now uses *"Market area"* in English and *"Marktgebied"* in Dutch in its summary, field label, selector, guidance and error messages. Previously it used *"Bidding area"*. Existing stored contract settings and market data are unchanged.
- **Easier navigation through the installation wizard.** Select a visited step at the top of the wizard to return to it, or select a later step to advance one step once the current step is valid. Forward navigation keeps the existing validation and preview. *"Back"* and *"Continue"* remain available at the bottom of the page.
## Docker installations

- **Trust this browser to stay signed in.** When you enter the *"Installation API token"* for a standalone or Docker installation, select *"Trust this browser"* to stay signed in after closing the browser. The sign-in renews while you use it and expires after 400 days without use. Trust is offered only over HTTPS or at `localhost`, `127.0.0.1` and `::1`. Leave it off on shared devices. Without it, the browser keeps the sign-in until you close the browser. Select *"Sign out"* in the sidebar to clear the browser cookie and return to the token form. Replacing the installation API token invalidates all trusted browser cookies.

# Bug fixes

- **Add a vehicle before a charge point.** In EV settings, the *"Charge point"* option in *"Add vehicle or charge point"* is now disabled until at least one vehicle exists. The dialog explains that you need to add a vehicle first.
- **Contract date picker stays open while browsing months.** In *"Settings > Contract"*, navigating months in a price rule's start date picker no longer closes the editor. Price rules are reordered only when the effective date changes to a valid value.
- **Clearer message when Home Assistant has no country.** Contract settings now explains that no market areas are available until the country is set in Home Assistant and links to Home Assistant general settings. Previously it only reported that no supported areas were available.
