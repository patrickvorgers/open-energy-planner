# Troubleshooting

Start with the exact page status, affected source and requested action. A connection, a forecast, a plan and physical execution have different readiness conditions. Keep the original error and avoid changing unrelated settings.

## Find the right check

| What you see | Start here |
|---|---|
| Token prompt or connection failure | [Browser and integration connection](#cannot-connect-the-browser) |
| The **Advanced manual connection** form appears | [Advanced manual connection appears](#advanced-manual-connection-appears) |
| Wizard cannot continue | [Installation setup](#installation-setup-is-blocked) |
| No plan, or only an older plan | [Planning inputs and calculation](#no-plan-available) |
| A cost or benefit is unavailable | [Contract and comparison](#cost-or-benefit-is-unavailable) |
| Missing historical savings or a forecast score | [Coverage](#savings-or-quality-is-incomplete) |
| Some notification sources are unavailable | [Notification source availability](#some-notification-sources-are-unavailable) |
| A ready appliance did not start | [Execution feedback](#equipment-did-not-follow-the-plan) |
| A storage operation was interrupted | [Storage recovery](#database-migration-was-interrupted) |

## Cannot connect the browser

**Standalone demo:** confirm the running process, its port and the selected data directory. Read `administration-token` in that directory unless `OEP_API_TOKEN` overrides it. Use the token from this instance, not another laboratory. Never put it in a URL, screenshot or issue.

Standalone browser sign-in uses an HttpOnly cookie. Without **Trust this browser**, closing the browser ends the session. On a personal device, **Trust this browser** keeps the cookie for up to 400 days and renews it during use. Over HTTP, someone who can read or change the network traffic could use the session or change the trust choice. Use HTTPS if available. Replacing the installation API token invalidates every existing trusted browser cookie. Select the **Sign out** exit icon in the sidebar to clear the cookie immediately.

**Supervisor ingress:** the Home Assistant session should authenticate the browser. Check that the app and integration are running, their version/build match the intended package and automatic connection completed. Do not paste an unrelated administration token to hide a broken ingress route. Use [pairing diagnostics](../development/AUTOMATIC-PAIRING.md#readiness-diagnostics-and-manual-fallback) for the actual connection state.

**Success looks like:** the intended page loads its authenticated data and the connection status is ready. A loaded static page alone does not establish that its APIs are authenticated or the integration is connected.

## Advanced manual connection appears

On Home Assistant OS, the **Advanced manual connection** form with **App URL** and
**Local API token** is not part of the installation route. Select **Cancel** and
leave both fields empty.

On Home Assistant Container (Docker) and other standalone installations, this
form is expected. Follow [Home Assistant Container (Docker)](install.md#home-assistant-container-docker)
to get the token and enter **App URL** and **Local API token**.

On Home Assistant OS, continue after **Cancel**:

1. If the planner app is not installed yet, install and start it with
   [step 1](install.md#1-add-the-app-repository-and-install-and-start-the-planner-app).
2. Open **Settings > Apps > Open Energy Planner App** and confirm the app shows
   **Running**. Select **Start** if it is stopped.
3. Compare the app version in its sidebar with the **Open Energy Planner
   Integration** version in **Settings > Marketplace**. Both must use the same
   release.
4. Open **Settings > System** and select **Restart Home Assistant**.
5. Wait a few minutes, then open **Settings > Devices & services** and look for
   one **Open Energy Planner** entry. The running app connects automatically.

If the entry still does not appear, confirm the app is running and the versions
match, then restart Home Assistant again. Do not enter a made-up address or copy
credentials from another installation. See
[Install OEP](install.md#3-restart-home-assistant-and-wait-for-the-automatic-connection).

**Success looks like:** the **Open Energy Planner** entry appears without a
connection error, and the app opens from its sidebar entry or **Open Web UI**
button.

## Installation setup is blocked

Read the message next to **Continue** or **Save installation**. Correct the named setting in the indicated section, then retry. When the message names a Home Assistant source, check it in **Home Assistant Settings > Dashboards > Energy**. If the device list changed while you were editing, note the unsaved settings and reload Installation to rebuild the list before re-entering them. If a save could not be confirmed, open Installation in another tab and check the saved settings before retrying. For a recurring request failure, note the time and check **Settings > Apps > Open Energy Planner App > Logbook** in Home Assistant. The log shows the validation reason code and area for setup rejections. For connection or measurement problems, choose **Home Assistant Core** under **Settings > System > Logs** and search for `open_energy_planner`.

Check the named missing item in **Home Assistant Settings > Dashboards > Energy**. Required power, capacity, SoC or cumulative-energy links belong there. Discovery can identify a configured device before its current measurements or history are usable.

For a combined power sensor, inspect both constituents in HA. One missing half does not become zero or leave a valid half-sum. Check W/kW versus Wh/kWh and the normalized direction.

If history is insufficient, enter a confirmed annual whole-home estimate where offered. If linked solar panel metadata cannot be refreshed, repair that link or discovery rather than editing unrelated inverter values. A temporary outage must not silently transfer ownership of linked geometry.

Panel information and command synchronization have separate checks. When a command
snapshot or measurement upload cannot reach the app, unchanged panel information
can remain fresh if the integration can still confirm its healthy Home Assistant
metadata watches. The synchronization failure remains visible. Existing commands
keep their normal expiry and safety checks.

If OEP cannot import complete panel information and has no accepted Home Assistant geometry, enter the panel groups manually. Select **Use manual panel settings** first when discovery is stale or unavailable, or restore fresh discovery. Select it to retain your entered geometry when the provider recovers. Otherwise, automatic following resumes and complete provider geometry replaces the fallback. Refresh Home Assistant sources before clearing a saved override. If previously imported panel information remains unavailable, check the selected solar forecast link
in the Home Assistant Energy dashboard and the app/integration connection. After
repairing the source, use **Refresh Home Assistant sources**. Changed or missing
sources require a complete metadata refresh. Retained panel settings do not prove
that a solar forecast or a physical device is ready.

**Success looks like:** the wizard preview accepts the complete definition and saved settings show the intended sources and ratings. See [Installation settings](installation.md).

## Some notification sources are unavailable

This message means a module cannot currently report its notification status.
Its last known notifications remain visible until that source can be read again.
It does not by itself mean a forecast or plan is missing.

Solar settings being saved or restored can temporarily make the Solar notification
source unreadable. Normal work in other modules does not. Missing Home Assistant
location or unreadable saved Solar settings also prevent a reliable status.
If the message persists, check the app logs and Home Assistant connection rather
than changing unrelated settings. An expired Solar forecast has its own actionable
notification.

**Success looks like:** the source becomes readable and the availability message
clears automatically. Any remaining forecast or planning problems retain their
own notifications.

## Sensor readings unavailable

Notifications reports a configured measurement when Home Assistant has supplied
unusable readings for at least two minutes. These include unknown, unavailable
and non-numeric states. A measured zero is valid. The delay applies only to
the notice. A required missing reading still blocks planning immediately.

After a confirmed Home Assistant restart, the Open Energy Planner notification
bell waits five minutes before confirming new **Sensor readings unavailable**
incidents. An outage that starts and resolves within that window adds no
incident or recovery item to the bell. If readings are still unusable after
five minutes, the next capture can confirm an incident using the usual two
minutes of evidence. Existing incidents are tracked through the restart.
Planning warnings about missing required readings can still appear immediately.

Home Assistant's own **Open Energy Planner requires attention** notification
has a separate one-minute startup delay for sensor errors. It can appear
before the notification bell warns if a required reading is still missing.

Check the named sensor in **Developer tools > States** in Home Assistant and
verify the selection in **Settings > Installation**. For a combined template
sensor, configure availability for every input so a missing reading stays
unavailable. Net and battery planning inputs affect new plans. Missing
cumulative meter readings can leave gaps in history and energy calculations.

The active warning ends when usable readings return. An unseen recovery stays
in the Open Energy Planner notification bell with its start, recovery time and
duration until you select **Seen**. If the warning was already seen, it simply
disappears on recovery. OEP retains active incidents and unseen recoveries
across a restart. To look back through individual sensor states, use Home
Assistant's History panel.

## No plan available

Check the status above the controls on **Energy > Planning**. If it names a
missing input, check that source. If it shows a calculation timeout, open
**View calculation history** for the last known solver phase. A plan waiting for
Home Assistant confirmation has already passed OEP's validation. Older plans
may still be visible in the history while there is no active plan. If a
replacement times out while the current plan remains valid, Planning also shows
whether Home Assistant has confirmed that current plan.

If Home Assistant reports a restart, Notifications shows **Home Assistant is
restarting**. A normal stop without a confirmed restart shows **Home Assistant
is stopping**. The message clears when the integration reports that Home
Assistant has started or after five minutes. If no shutdown signal reaches the
app, it can only report that it is waiting for Home Assistant measurements.

When the integration identifies a required sensor fault, the warning shows one
blocking sensor and its reason. Check the named sensor first. If it recovers and
another required sensor still blocks planning, the warning shows the next sensor.

Read the reason in Notifications before changing settings. A plan can be rejected
even when all sensors are present. For example, battery or vehicle measurements
may no longer support the remaining commands, or a heating start may pass during
the calculation. These notices explain the affected check and automatic retry.
A brief interruption usually clears with current inputs at a later planning round.
If it keeps recurring, follow the notice's battery, charging or timing checks.
Retries do not bypass the normal scheduling gap or safety checks.

An unknown blocker or an internal input mismatch does not prove that a sensor or
setting is missing. Check Activity and the app log if it persists. These cases do
not promise automatic recovery. A notice changes to **Calculating a new energy
plan** while recovery is being checked and clears only after successful publication.

**Synthetic demo:** wait for startup and the first calculation, then use **Refresh overview**. Read the first actual calculation error in the terminal. An unsupported native package is not a missing Home Assistant sensor.

**Home Assistant mode:** check the source named by the warning, saved installation, required measurement freshness, forecast availability, contract dates and price coverage. Missing inputs do not receive an unlabelled synthetic replacement. The [configuration sequence](configuration.md) helps identify the missing owner.

An unsuccessful new round does not overwrite the original accepted plan or prolong its commands. A historical chart is not a promise of an active target. Once inputs recover, confirm that a new accepted plan has the expected generation time and strategy.

**Success looks like:** a coherent new plan is published and, separately, accepted by HA where applicable. Physical behavior still needs its own evidence.

## No vehicle or connection sensor appears

In Settings > Appliances > EV charging, choose the vehicle's **Home Assistant
integration**, then its device and SoC source. Integration names are distinct
from configured accounts. When several instances exist, choose the account first.
For a new vehicle, explicitly choose the integration even when it is the only one.
One suitable device or sensor is selected automatically, while multiple choices
require your selection. Service devices and devices without a compatible SoC
source are not offered as vehicles. For a helper without a device, choose
**Sources without a Home Assistant device** under its integration.
The car's state-of-charge sensor must report `%`.
A sensor with an unrelated device class, such as humidity, is not a vehicle SoC
source.

For a charge point or electric boiler, first choose the device from the shared
Home Assistant Energy list. Its consumption and configured device power sensors
are selected together. A registered device or integration is not required. If
no devices appear, check the search and **Show** filter. Already added devices
are disabled across all appliance categories. If saved device assignments cannot
be read, all choices remain unavailable. Restore the saved database and reload
before adding devices. Edit the existing device rather
than adding it again. If the device is absent from Energy, configure it there
first. A removed selected meter is shown as unavailable. If its power sensor is
not defined in Energy, explicitly choose a compatible W or kW source.
For a charge point, search the connection binary sensors by device name, sensor name or entity ID.
Use a sensor that stays On while plugged in, including when charging is paused.
A charging-active sensor is not equivalent. Check the sensor in Home Assistant
if its purpose is unclear. The power sensor, Energy meter and connection helper
may belong to different integrations. After correcting HA configuration, use **Refresh Home Assistant sources**
to reload available choices without discarding pending edits. Large catalogues are
transferred in bounded parts. Sources are not omitted because their names sort
late or the installation contains many sensors. A new list becomes available
only when its complete transfer has been validated. An interruption before
publication keeps the previous complete list. If only the final acknowledgement
is lost, the new complete list may already be visible. Allow the next routine
integration refresh before checking again. Do not recreate a working HA integration to work around a
temporarily unavailable source list.

Open Energy Planner uses one integration entry per Home Assistant installation.
Before resetting the app, see [updates and fresh app installations](install.md#updates-and-fresh-app-installations)
for backup guidance. Pairing a fresh app clears the integration's old local settings.
After an app reset, wait for the automatic connection on HA OS. A standalone app
requires the usual pairing approval. Once the current app is verified, Home
Assistant rebuilds its OEP devices from that app and removes obsolete OEP entries.
If the connection still reports a different installation, check that the app is
running and that both components use the same build. If Home Assistant reports a
failed unload, restart Core with the app running so pairing can resume.

## Cost or benefit is unavailable

Check whether the relevant scenario comparison exists and covers the same original horizon. Do not substitute the self-consumption comparison for the without-battery baseline. Missing costs are not zero savings.

Review effective tariff dates, formula preview, bonus opening evidence and the distinction between original and repriced flows. A current price preview is not the selected historical plan's original input. Read [Contract and prices](contract.md) and [Savings](savings.md).

**Success looks like:** the comparison is available with explicit period and basis, or remains unavailable with an accurate reason. Changing a label does not establish missing financial evidence.

## Savings or quality is incomplete

Open **Savings** and check the comparable measurement coverage and first recorded gap. Check the relevant meter history in Home Assistant if the gap persists. Recorder needs time to finalize statistics. Temporary gaps are retried during daily recovery, and uncovered intervals do not contribute to either displayed cost. A missing published price can delay settlement. Current readings do not replace missing historical endpoints, and a counter reset requires valid new evidence.

For recurring app request time-outs, match the request ID in the Home Assistant log with a slow HA service request in the app log. The app records time waiting for shared state and executor capacity, document projection and JSON encoding. Home Assistant records whether response headers arrived before the request failed. The app records only requests that reached it and uses bounded, rate-limited log entries. The HA service poll reads the latest available settlement request without waiting for a historical archive read. A refreshed request is picked up on a subsequent poll.

Forecast quality needs an actually captured midnight baseline and complete comparable evidence before it scores a full day. Startup after midnight cannot invent that baseline. Controlled consumption and some PV boundaries may remain unscored for a stated reason.

**Success looks like:** gaps are filled by real retained evidence or remain explicitly visible. Do not reset the reference, rewrite the old forecast or fill unknown hours with zero. See [forecast interpretation](forecasts.md) and [savings coverage](savings.md#inspect-coverage-before-totals).

## Household history excludes hours

OEP can exclude unreliable negative household balances from forecast training while leaving Recorder unchanged. Diagnostics report usable/excluded hours and the excluded percentage. A notification appears when at least 20.0% of complete assessed hours are excluded after at least 24 complete hours have been assessed.

Check the named Energy sources for overlap or wrong direction. You do not need to edit training records manually. OEP retains usable hours and can keep the startup estimate when too little usable history remains. The [training policy](../development/DEMAND-FORECASTING.md#training-only-negative-balance-policy) describes the small-roundoff tolerance and exclusion boundary.

## Equipment did not follow the plan

First distinguish a planned time, a current virtual command, HA receipt and an actual action. The app does not call a device vendor or guarantee that a user automation ran.

Check mode, applicability, expiry, pause state and the automation's actual execution evidence. For cycle appliances, **Start not confirmed** is uncertain execution, not permission to issue a duplicate start. For an EV, connection alone does not identify the vehicle.

**Success looks like:** the supported action and feedback establish what happened, while the next plan uses fresh measurements. Do not infer physical completion from publication or acknowledgement. Use the relevant [appliance contract](appliances.md) and [virtual-device reference](../development/VIRTUAL-DEVICES.md).

## Database migration was interrupted

Reopen **Settings > Data storage** and read the recorded phase and recovery options. Closing the tab or losing HTTP did not cancel the server operation. Before target release, source restoration may be available. After release, repair the target rather than reverting to an old source that can hide newer writes.

Follow [Data storage and preservation](data-storage.md#respect-the-recovery-boundary) and the administrator recovery instructions offered by the app. Never delete private migration journals or select an empty database to bypass recovery.

## Installation or dependency failure

Record the operating system, Python version, command and first error. Use pinned dependencies. If native wheels are unavailable for that platform, use the supported [isolated developer route](../development/README.md#first-start), rather than changing versions without compatibility evidence.

A bundle/check-out mismatch needs the original matching artifact and its actual Verified merge. Do not rebuild the ZIP or overlay loose source onto a numbered installation.

## Ask for help safely

Include app/integration version and build, the page and action, expected versus observed behavior, input mode and relevant sanitized error. State whether the data is synthetic. Do not attach tokens, passwords, exact location, private bootstrap files or a production database.

Use the [issue tracker](https://github.com/patrickvorgers/open-energy-planner/issues) for ordinary problems and the [security policy](../../SECURITY.md) for vulnerabilities. A working demo or a green test is not physical equipment acceptance.
