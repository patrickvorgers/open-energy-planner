# Installation settings

## Grid connection and phases

Choose Single-phase or Three-phase in Installation. An optional fuse per phase
sets a suggested maximum import. The maximum import remains editable. The
saved summary combines the connection type and configured fuse rating. For an
existing installation, the previous maximum import determines the initial
connection type.
Check the inferred connection in Installation, then select **Seen** in
Notifications to dismiss the explanation across restarts. Saving settings alone
does not dismiss the notice.

The planner divides the configured import limit equally across the connection.
A three-phase connection with a 15 kW import limit allows 5 kW per phase.
The fuse rating only helps choose the total import limit during setup. At 230 V,
three phases at 25 A suggest 17.25 kW. One phase at 35 A suggests 8.05 kW.
The suggestion uses the nominal voltage for the installation country. Enter the
permitted import and export values from the connection documentation.
Household and heating loads are modelled on L1 for a single-phase connection and
split evenly across all three phases for a three-phase connection. With a
17.25 kW import limit, a car drawing 3.68 kW on L1 leaves 2.07 kW on that phase
before other loads. A battery charging evenly across three phases can then draw
at most 6.21 kW, or 5.01 kW with 1.2 kW of evenly divided household demand.

Set each inverter's phase where known. A battery uses its inverter's phase.
Charge point phases are configured in Appliance settings. Unassigned devices
remain subject to the total connection limits. Phase budgets use the planned
household loads and do not assume that PV will offset load on a particular
phase. The phase limits are planning estimates. Local equipment remains
responsible for fuse and current protection. Grid import and battery discharge
use positive values in the installation diagram.
**Can follow zero grid target** lets the local controller charge from measured solar surplus or discharge for measured net demand in the same quarter. Enable this only for an electrical installation designed for that control. Home Assistant or the controller must respect live battery, converter and per-phase limits and handle unavailable readings safely.

The Savings reference checks the same phase budgets. If its schedule cannot
deliver equivalent service within those limits, the estimated benefit is
unavailable.

### Example: a one-phase car and a three-phase battery

Suppose the connection has three phases with a 25 A fuse on each phase. A car
charges through a one-phase or three-phase charge point. The car is one-phase,
so it draws its power on L1. At 3.68 kW, that is `3680 ÷ 230 = 16 A` on L1.

OEP also plans to charge a battery at 10 kW. Charging evenly across the three
phases uses `10000 ÷ (3 × 230) = 14.5 A` per phase. On L1 the car and the
battery would draw `16 + 14.5 = 30.5 A`, above the 25 A fuse. The charge point
may then reduce its current or stop charging to keep the connection within its
limit. OEP avoids this overload in its plan.

With the phase limits configured, OEP sees that L1 has `25 − 16 = 9 A` left
for the battery. The battery can then charge at most `3 × 230 × 9 = 6.21 kW`
across the three phases, instead of 10 kW. Household load on L1 uses part of
that same 9 A. Each 1 A of household load on L1 lowers the battery budget by
`3 × 230 × 1 = 0.69 kW`. When the car stops charging, the full 10 kW becomes
available again if the other loads on L1 allow it.

Use **Settings > Installation** to describe the physical system OEP may plan. Home Assistant Energy supplies source identities. OEP adds the physical limits, connections and planning choices that Energy does not define.

## Complete the first installation

The first-run wizard has five stages: Home Assistant, connection and household, solar production, batteries, and review. Complete the detected installation, inspect the review, then choose **Save installation**. Merely advancing a stage does not save the whole installation.

If Continue or Save installation is blocked, read the message next to the wizard actions. It identifies the affected setting or source when available and tells you what to check. The wizard opens the relevant area and selects the affected source when it can identify one. Your draft stays available for correction. The Unsaved changes indicator is expected until you save the installation.

If Energy is incomplete, correct it in Home Assistant and refresh discovery. Do not add replacement entity IDs in an unrelated OEP field. A configured meter may be discoverable before it has usable readings or history.

Large source lists are transferred in complete, bounded parts. The app keeps the
previous complete list if a refresh fails before the new list is published.
If the final acknowledgement is lost, the complete new list may already be
visible. There is no fixed configured-device maximum.
See [hardware sizing and calculation time](planning-performance.md#size-hardware-for-your-installation)
for the effect of a larger installation.

### Sensor metadata in Home Assistant

Open **Settings > Dashboards > Energy** in Home Assistant and assign each sensor to its measurement role. Check the entity's `device_class`, `unit_of_measurement` and `state_class` under **Developer tools > States**. Standard integration sensors normally provide these attributes. Use the same values when configuring template sensors.

For each configured solar source, OEP needs the cumulative production meter selected in Energy (`stat_energy_from`). A separate live solar power sensor is optional in Home Assistant and is not required by OEP. For each configured battery, OEP needs separate cumulative charge and discharge meters, live power at the battery terminals, and live state of charge.

| Energy role | Recommended `device_class` | `unit_of_measurement` | `state_class` |
| --- | --- | --- | --- |
| Battery state of charge | `battery` | `%` | `measurement` recommended |
| Grid power or battery terminal power | `power` | `W` or `kW` | `measurement` recommended |
| Grid import and export, solar production, and battery charge and discharge energy | `energy` | `Wh`, `kWh` or `MWh` | `total` or `total_increasing` required |

OEP accepts an omitted `device_class` for a sensor explicitly assigned to that role in Energy when its unit and, for cumulative energy, its `state_class` match. A conflicting class still blocks setup. For example, a battery state-of-charge sensor with `%` and `device_class: humidity` must be corrected to `battery` or replaced with the correct sensor. A battery power sensor reporting kWh needs an actual power reading in W or kW. Changing its unit label alone does not convert an energy counter to power.

Each sensor may use any supported unit for its own role. One battery can report power in W while another reports it in kW. Cumulative meters in the same installation can use Wh, kWh or MWh independently. A battery power sensor that already reports W but declares `device_class: battery` needs the `power` class. Keep `battery` for a separate state-of-charge sensor reporting `%`.

For example, the following Home Assistant YAML template sensors pass through existing values and declare their units. Replace the example source entities with your own and keep their units and sign conventions. For signed power, use the direction settings in Energy.

```yaml
template:
  - sensor:
      - name: Example battery state of charge
        state: "{{ states('sensor.example_battery_percent') }}"
        availability: "{{ is_number(states('sensor.example_battery_percent')) }}"
        device_class: battery
        unit_of_measurement: "%"
        state_class: measurement
      - name: Example battery power
        state: "{{ states('sensor.example_battery_watts') }}"
        availability: "{{ is_number(states('sensor.example_battery_watts')) }}"
        device_class: power
        unit_of_measurement: W
        state_class: measurement
      - name: Example solar production total
        state: "{{ states('sensor.example_solar_total_kwh') }}"
        availability: "{{ is_number(states('sensor.example_solar_total_kwh')) }}"
        device_class: energy
        unit_of_measurement: kWh
        state_class: total_increasing
```

Use `total_increasing` when a cumulative meter increases between resets, or `total` when the total can legitimately decrease. Keep cumulative sensors included in Recorder and check their sum statistics under **Developer tools > Statistics**. The app needs usable sum history for historical estimates and learning.

If the wizard flags the class, unit or state class, check what the sensor actually measures. Correct the metadata in the integration or template settings if the reading already has the correct meaning and unit. Reload template entities after editing their YAML.

If an integration sensor publishes the right reading and offers no setting for the incorrect attribute, use Home Assistant entity customization. Add the override under the existing `homeassistant` and `customize` keys in `configuration.yaml`, or create those keys if absent. The example corrects the class of an existing sensor that already reports actual battery terminal power in watts. [Home Assistant entity customization](https://www.home-assistant.io/docs/configuration/customizing-devices/)

```yaml
homeassistant:
  customize:
    sensor.example_battery_watts:
      device_class: power
```

Replace the example entity ID with your own and override only the incorrect attribute. Reload the Home Assistant core configuration and confirm the published attributes in **Developer tools > States** after the sensor updates. An override changes attributes only. If the existing sensor reports cumulative kWh, select a separate live W or kW sensor for battery power. If you replace a sensor, select the replacement in Energy. Return to OEP and choose **Refresh Home Assistant data** before retrying.

## Review the installation overview

Open **Settings > Installation** and choose **Overview** under **Installation area**. Use **Installation diagram** to see how solar, batteries and inverters connect to the home and grid. The **Your installation** summary shows configured capacity, reserve and power limits. Open **Connection and household settings** in the same area to check the grid limits and annual-use estimate. The **Home Assistant** area is where you check the detected meters and recent readings.

## Check the Home Assistant connection

After you save a changed installation, OEP asks Home Assistant for fresh
measurements for those settings. Planning starts automatically once the
measurements and other required inputs are ready. OEP retries automatically
while waiting. If the notification persists, its link opens the Home Assistant
connection check for troubleshooting. If a report identifies an unavailable
required sensor, the notification names that sensor.

Open **Settings > Installation**, then select **Home Assistant** under **Installation area**. The first card shows the configured Energy sources, their entity IDs, the timezone and the evidence behind the annual consumption estimate. The **Home Assistant connection check** underneath reads the latest accepted measurements. Use **Run connection check** to check again. It sends no device commands.

[![Home Assistant configuration and connection check with a rooftop solar source, a measured hour of production, an accepted plan and unverified battery execution.](../assets/installation-connection-check.png)](../assets/installation-connection-check.png)

**Plan received by Home Assistant** confirms that the integration acknowledged the current plan. **Battery follows target** means a recent reading in the active command interval is within 100 W of the fixed signed battery-terminal target. Use a battery-terminal DC power sensor for that comparison. **Battery differs from target** shows a comparable reading outside that tolerance. **Execution unverified** means the available evidence cannot establish a match. A match describes the observed reading at that point in time. It does not establish which automation caused it or whether the battery followed throughout the interval.

When the plan says **Follow grid target**, the check compares the sum of the configured grid power meters with zero. This confirms only the shared net grid result. It cannot verify the individual contribution of any one battery. Solar rows show recorded energy for a completed hour when available.
## Connection and household

Under **Overview**, select **Connection and household settings**. Confirm **Maximum grid import (kW)** and **Maximum grid export (kW)** for the complete modeled connection. These are aggregate planning limits, not per-phase protection. Use the permitted limits for your equipment and connection rather than copying the example.

At a nominal 230 V per phase, three-phase 25 A gives `3 × 230 × 25 ÷ 1000 = 17.25 kW`. Single-phase 35 A gives `230 × 35 ÷ 1000 = 8.05 kW`. These are approximate connection examples at power factor 1, not permission to import or export those amounts. Your permitted export limit can differ from your import limit. Confirm the actual limits with your installer or network operator.

### Island mode

In **Settings > Installation > Overview > Connection and household settings**, open the **Island mode sensor** picker under the grid limits. The picker lists all Home Assistant binary sensors, grouped by integration and device, so a sensor from MQTT or another integration is available without adding it to the Energy dashboard first. Select a Home Assistant binary sensor that represents the inverter or transfer switch's real operating state. By default, **On** means the installation is electrically islanded and **Off** means the grid is connected. Turn on **Invert island mode sensor** when the sensor reports grid connection as **On**. The help text then shows the selected meaning. A zero reading from the grid power meter does not indicate island mode.

On a confirmed change, OEP withdraws its earlier commands and recalculates. In island mode, both planned grid import and export are zero. An unavailable export-bonus counter does not block the island plan. When the grid returns, OEP uses the configured connection limits and current battery state of charge to calculate the next plan. If the sensor becomes unavailable, OEP shows the fault and retains the last confirmed mode. With no confirmed reading yet, OEP waits before publishing commands.

If the forecast cannot support the complete planning horizon without the grid, OEP looks for a shorter plan starting now. It keeps the configured battery reserve, power limits and appliance rules. The island controller still balances the real load and solar generation locally. OEP keeps Home Assistant battery requests in whole watts.

With the sensor configured, open the relevant device under **Settings > Appliances** and enable **Allow starts in island mode** in its editor. The option is off by default. For EV charging, edit the charge point. For heating, edit the boiler or schedulable thermal application. Permission only allows the planner to consider scheduling that appliance when feasible. Existing uncontrolled loads still count as household demand. An unavailable or infeasible plan does not send new start commands. The equipment and your Home Assistant automations retain physical control and protection, including any safe stop behaviour.

If the available PV and battery power cannot cover demand, or fixed PV output cannot be used or curtailed, the plan can be infeasible. OEP keeps the zero grid limits and reports the failure.

### Monthly peak target

Set an optional **Monthly peak target (kW)** under **Connection and household**.
Leave it empty to keep ordinary planning. The target applies to average grid
import within one complete quarter. The planner calculates the measured peak
from the grid import sensors configured in Home Assistant Energy when fine
quarter boundary measurements are available. This automatic import requires a
paired Home Assistant connection. Hourly estimates are excluded.
The import scans each quarter once. If a quarter is missing when scanned,
the app leaves it out for that month. The available maximum can therefore be
lower than the meter's actual monthly peak.

Optionally select a **Monthly peak sensor**, in W or kW, that reports the
highest quarter-hour import of the current month and resets at the next
month. Its reading takes the place of the calculated peak. The highest
saved value is retained for the meter and month through restarts. If a
write fails, the app logs the failure and retries when the next report
arrives. If no current-month readings are available, the configured
target remains in use.

Open **Planning → Grid exchange comparison** and inspect the **Monthly peak
limit** line. Use its tooltip or open **Monthly peak details** within
the graph for the measured and planned values. The line starts at the
configured target or higher measured peak,
steps up when a quarter is planned above it, and starts again from the
configured target in the next month. Planned peaks remain forecasts. Only
measured values raise the starting limit of future plans. An 11 kW on/off
charger still charges at its configured vehicle power when active. The
planner looks for the least excess above the limit after meeting device
needs and physical limits. Peak search uses at most two seconds and at most
one fifth of the remaining solver time. A difficult case can keep the best
peak found and continue planning. Select **Seen** in Notifications to
acknowledge a warning.
A partially elapsed first quarter is estimated over its remaining time.

### Allow grid feed-in

**Allow grid feed-in** is on by default. Turn it off and save to forbid planned export for the whole installation. This stores **Maximum grid export** as **0 kW**. Existing installations already configured with a zero export limit show the option off. The same limit applies to both the cost and consumption optimization goals.

With feed-in off, the battery can discharge only to meet consumption within the installation, including appliances. It cannot be scheduled to sell energy. Surplus solar can charge available storage or serve consumption. If that is insufficient, the planner can propose switching off solar sources only where curtailment permission is configured. That permission still requires your own working Home Assistant automation. Switching is on/off per source, not an assumed proportional export limiter.

**A zero-export plan may be impossible.** For example, a full battery and fixed solar production greater than consumption leave nowhere for the surplus to go. Even if some sources are controllable, the remaining fixed production can still make the plan infeasible. The planner does not relax the export prohibition, invent solar control, or publish an invalid solution. Review the affected sources and arrange suitable physical export control with your installer. Neither this setting nor a forecast-based plan physically guarantees zero export. Your equipment and automations remain responsible for real-world control and safety.

The Planning comparisons also respect the export limit. The unmanaged self-consumption reference does not execute the planner's solar shutdowns. If that counterfactual would exceed the limit, its comparison is unavailable rather than showing invented zero-export results. This can happen even when the optimizer has a feasible plan using permitted solar shutdowns.

To permit feed-in again, choose **Edit installation**, enable the option and confirm a permitted export limit before saving. The previous positive limit is retained only while toggling an unsaved draft. After saving zero, it must be entered again, even without reloading the page. **Cancel** restores the saved configuration.

The saved **Connection and household settings** tab shows the limits, annual-use estimate and selected grid meters. Under **Home Assistant**, you can inspect all discovered sources and the evidence behind the annual consumption estimate.

Household energy is reconstructed from the same measured boundary:

```text
grid imports + solar production + battery discharge
- grid exports - battery charging
= household consumption
```

OEP can estimate annual household use from a common complete history period. A shorter period is explicitly extrapolated and may have seasonal bias. With insufficient usable history, confirm **Annual whole-home consumption (kWh)** as a startup estimate. Empty history does not mean zero demand.

[![Saved connection with feed-in enabled, import and export limits, an annual-use estimate and the selected grid meters.](../assets/installation-connection.png)](../assets/installation-connection.png)

*The limits describe the connection. The annual consumption figure describes household scale. They have different units and purposes. All displayed values are synthetic examples.*

### Installation diagram

**Overview** opens on **Installation diagram** to show the shared AC bus, the configured solar sources and the inverter connections. A PV card shows **AC output** when it feeds the shared AC bus through its own inverter. The branch shows the DC-to-AC forecast efficiency, or **Curve** when the inverter has multiple operating points. A PV group wired to an inverter shown separately in the diagram says **DC output**. This includes hybrid PV with an AC production meter. The Solar production area shows which Home Assistant production meter OEP uses. The diagram shows inverter names on separate inverter nodes and on AC output cards that share an inverter. For a single-source AC inverter, see the name under Solar production. Batteries are grouped under their own inverter. Arrows show the supported direction and configured efficiency. Charge and discharge at the battery show the effective DC efficiency, including the DC connection setting.

Choose a solar source or battery to inspect its settings. In edit mode, the diagram reflects the installation draft. The diagram opens with an example based on the configured connections and power limits. It uses solar to a battery on the same DC bus first, then solar to Home, then grid to battery. The example starts at 1,000 W and is capped at the selected route limit. If none of these routes is usable, the inspector starts empty. Under **Inspect an energy route**, change the source, destination or power in watts at the indicated source boundary. Choose **No route selected** under **Source** to clear the route. Your choice stays in place while you navigate within Installation. The diagram highlights the route and shows the remaining power and efficiency at each conversion. Moving marks follow the full path of the selected route, including the shared bus sections it uses. Higher source power moves the marks faster, up to a speed limit. At 0 W the selected lines stay green and still. For example, 1,000 W on a shared hybrid DC bus with 98.0% battery charge efficiency stores 980 W, before any separate DC link loss. An AC source sending power to a battery uses the receiving inverter's AC-to-DC curve. Solar feeding the shared AC bus directly already represents AC power, so the route to Home has no additional conversion. Solar feeding a hybrid inverter's DC bus uses that inverter's DC-to-AC curve when it delivers power to Home. An empty directional curve uses the inverter's fixed efficiency. The source power field displays its maximum for the selected route and caps entries at that value. The maximum combines the configured source, inverter and destination limits, translated to the source boundary. The planner also applies state-of-charge limits for each interval.

#### Example with multiple solar sources and batteries

[![OEP Installation Overview with two PV groups, two batteries on separate inverters and the highlighted route from solar to the home battery.](../assets/installation-multiple-devices.png)](../assets/installation-multiple-devices.png)

- **South roof** feeds the hybrid inverter on the DC side. **Home battery** is the only battery on that inverter. OEP selects the direct route from South roof to Home battery as its example.
- **Garden roof** feeds the shared AC bus through its own solar inverter.
- **Garage battery** has a dedicated battery inverter connected to the shared AC bus.

The route inspector shows power at each stage. Total route efficiency is the power at the destination divided by the source power.

Each arrow shows the direction of its line. Connections that carry energy both ways have one line for each direction. Green highlights the selected example route. The bus and conversion labels identify the AC and DC boundaries. The inverter percentages describe AC/DC conversion, and the battery percentages describe effective charging and discharging on the DC side. The AC solar routes start at the measured AC output, where the preceding solar inverter losses are already reflected. The percentages are illustrative settings.

#### Configure a shared hybrid inverter

In Home Assistant, add one Energy Dashboard source for each separately measured PV output and one battery entry for each battery or bank with its own charge and discharge meters. OEP reuses these entries and their display names. Then connect the sources to the physical inverter in Installation.

1. For two separately metered PV sources on one 12 kW hybrid inverter, configure the first source with a **12 kW** AC rating and enable **Hybrid inverter with battery connection**. On the second source, select the existing inverter under **Connected inverter**. Both sources then use the same AC rating and conversion curve. If multiple panel groups share one production meter, configure them within that one PV source.
2. On an existing installation, choose **Save installation** to finish the PV changes. Then choose **Batteries** and **Edit installation**. In the first-run wizard, choose **Continue** to move from Solar production to Batteries.
3. Open the battery connected to the hybrid inverter and select that inverter under **Solar connection**. Enter the battery's capacity, SoC, reserve, DC efficiencies and power limits. **Edit conversion stages** opens the inverter's shared AC/DC curve. For a battery with its own inverter, keep its connection separate. If one set of Energy meters and one SoC cover an entire bank, use one battery entry with the usable capacity of that bank.
4. Save, then open the [Installation diagram](#installation-diagram) under **Overview**. Check that the PV sources and batteries connect to the same hybrid inverter and that the inverter has one connection to the shared AC bus. Use **Inspect an energy route** to compare solar to home, solar to battery and battery to home. Direct PV charging on the shared DC bus uses the battery charge efficiency and bypasses AC/DC conversion.

In edit mode, use **Rename inverter** from the Solar or Batteries settings to give the shared inverter a display name. After saving, the name appears on both settings views and on the inverter in the Installation diagram. The inverter ID continues to identify the physical connection. The same action lets you name a dedicated battery inverter.

Choose **Use a separate inverter** when a PV source has its own inverter. OEP manages the underlying inverter when you save and removes definitions that no source or battery uses.

## Solar production

Review every detected solar source. Confirm its physical properties and inverter relationship rather than treating a production meter as a complete panel model. OEP needs the correct production boundary and the properties required by the selected forecast route. Complete supported Home Assistant panel settings are filled automatically. If fresh discovery reports incomplete panel settings and no previously accepted Home Assistant geometry exists, enter the capacity (kWp), azimuth and tilt of each panel group manually. Keep the existing forecast selection in the Home Assistant Energy dashboard. Automatic following resumes when complete provider geometry becomes available and then replaces the fallback geometry. Select **Use manual panel settings** to keep and edit the currently displayed geometry, including imported values, through later provider updates. This choice is saved per solar production meter. If discovery is stale or unavailable, select the option before entering manual geometry. To clear a saved override, refresh Home Assistant sources first so the current link and its geometry can be checked.

Sources sharing an inverter also share its capacity. A standalone solar inverter and a hybrid inverter with a battery have different energy paths. Do not assign an independent full inverter capacity to every source on one shared converter.

Permission to curtail production is explicit. A negative export price alone does not establish that your hardware can stop production. If OEP warns that fixed solar can exceed the export limit, review the ratings and real control capability. The planner does not silently assume a local export limiter.

## Batteries

Energy supplies each battery's usable capacity, state-of-charge source and normalized power links. Missing capacity, SoC or power configuration must be corrected there. OEP needs the battery's charging/discharging limits, reserve, charge ceiling, conversion assumptions and connection to a standalone or shared inverter.

**Maximum state of charge (%)** sets the highest charge level that planning may use. It defaults to **100.0%** and accepts values from the configured minimum up to **100.0%**. The planner never charges above it. If the measured state of charge is already above the configured maximum, planning can discharge toward the limit but does not add charge until the battery is at or below it. This is a planning limit, not a battery-management-system protection setting. During periodic battery calibration, planning may charge above the configured maximum to reach **100.0%**, because calibration requires a measured full charge. Normal charging still respects the configured maximum.

[![Battery settings populated with a synthetic battery, its planning reserve and charge/discharge limits.](../assets/installation-battery.png)](../assets/installation-battery.png)

*Usable capacity and SoC define the stored-energy basis. Power limits and reserve constrain what may be planned. Values in this image are examples, not recommended equipment settings.*

Review efficiency and rating defaults against the manufacturer's information and your physical configuration. A planning reserve is not a battery-management-system protection setting. If the battery is below reserve, the measured value remains real. The optional reserve-recovery policy can prioritize restoring it within the modeled limits. When enabled and the battery is below reserve, recovery targets 2.0 percentage points of usable capacity above reserve, capped by the configured maximum state of charge. For example, a 10% reserve recovers to 12% when the maximum allows it. This hysteresis avoids repeated recovery around the threshold. After recovery, normal planning can use the extra buffer down to the reserve.

### Battery efficiency

Open **Installation → Batteries → Edit installation** to set **Charge efficiency**
and **Discharge efficiency** for the selected battery. A new battery starts at
98.0% charge efficiency and 97.0% discharge efficiency. The charge value is the
share of DC terminal energy stored in the battery. The discharge value is the
share of stored energy supplied at the DC terminals. Choose **Save installation**
to apply your edits.

### AC/DC conversion stages

Standalone PV shows only **DC → AC**. A fixed value is one row at the inverter's AC rating. Add rows when the efficiency varies with power. For standalone AC-metered PV, the diagram shows the forecast efficiency or curve on the source card. The measured AC route starts after the inverter, so it has no extra conversion step. Hybrid and standalone battery inverters use both directions.

The saved **Solar** or **Battery** tab shows the source or battery settings. The **Inverter** tab shows its type, AC rating and applicable directional tables. For a solar source, **Allow proposed solar on/off commands** lets the planner propose switching that source. Enable it only when your Home Assistant automation can safely control the source. The optional **Solar on/off feedback sensor** reports whether that source was actually switched off.

[![Inverter tab for a synthetic hybrid inverter, with separate AC-to-DC and DC-to-AC efficiency tables.](../assets/installation-battery-inverter.png)](../assets/installation-battery-inverter.png)

In edit mode, **Shared inverter settings** on the PV card shows the connected inverter, AC rating and hybrid connection. A new PV inverter gets a display name from its first source. If that name is already in use, the next inverter gets a number. The inverter keeps that name when sources are reassigned or renamed in Home Assistant. Use **Rename inverter** to change it explicitly. Use **Edit conversion stages** to open the inverter curve. Under **Batteries**, use **Solar connection** to link to a hybrid inverter and open the same curve with **Edit conversion stages**. Updates from either editor apply to every PV source and battery linked to that inverter. With **Own inverter**, enter its AC rating and choose **Edit conversion stages**. The **AC → DC** tab shows entered AC input and calculated DC output. **DC → AC** shows entered AC output and the required DC input. Enter power in kW with up to two decimal places and efficiency in whole percentages. For example, a 12 kW DC-to-AC point at 96% requires 12.5 kW DC. For a hybrid inverter, the last row in both directions follows the shared AC rating. For a battery with **Own inverter**, the last row follows **Maximum charge power** for **AC → DC** and **Maximum discharge power** for **DC → AC**, each capped by the inverter AC rating. For example, enter 2.2 kW charge and 1.7 kW discharge to get separate endpoints at those powers with a 2.2 kW inverter rating. A battery limit of zero disables battery power in that direction. The editor keeps the conversion settings available for when the direction is enabled again. The editor shows the previously saved curve or one row using the saved fixed efficiency. When you lower the relevant power limit, the editor removes points above it from the draft and interpolates a new endpoint on the old curve. The database is updated when you save the installation. Use **Cancel** to discard those changes. Use **Add power point** to enter a lower operating point in kW. The editor sorts the points and fills the new efficiency from interpolated AC and DC power on the current curve. The suggestion uses a whole percentage. If the suggested point cannot keep both AC and DC power increasing, choose a different power or efficiency. Previously saved points keep their original precision until you edit them. **Restore default** keeps only the rated point at 96% for the selected direction in the draft. If the stored fallback differs from 96%, **Restore saved efficiency** returns the selected direction to that value at its current AC limit. **Done** closes the editor. Use **Save installation** to apply the draft. The planner interpolates AC and DC power between adjacent samples. Direct solar and battery exchange on one DC bus bypasses both curves. For a standalone PV inverter, PVWatts uses DC → AC to forecast AC production. A route starting at an AC production meter already includes that inverter loss.

### Limit battery power by state of charge

The saved **Battery** tab shows the configured SoC ranges and their charge and discharge power limits. A narrow range whose endpoints round to the same value appears as **Near** that percentage. Previously saved boundaries and power limits keep their precision until you edit them. Choose **Edit SoC limits** on the selected battery to open **Power limits by state of charge**. The table covers 0–100% and displays separate charge and discharge columns. Enter new boundaries in whole percentages and power caps in kW with up to two decimal places. A blank power uses the configured terminal maximum for that direction. **Add SoC boundary** splits a band at the entered percentage and gives both new rows the old limits. For example, split at 98% and enter 1 kW in the charge column of the 98–100% band. Edit a boundary to move the end of one band and the start of the next. Removing a boundary retains the stricter cap in each direction across the combined band. Charge limits can tighten towards full and discharge limits can tighten towards empty. **Restore default** restores a single 0–100% band at the configured maxima. After saving and reopening, adjacent ranges with identical limits in both directions appear as one band. When a planning interval crosses a threshold, its whole-watt request respects the stricter band at the interval endpoint. A battery with configured SoC limits can follow the grid when **Can follow zero grid target** is enabled. Enable it when your Home Assistant automation or local controller can apply the [live charge and discharge limits](virtual-device-sensors.md#effective-charge-power-limit-and-effective-discharge-power-limit). Calibration still uses fixed power requests. Before publishing, the planner checks the remaining request against the latest battery reading. A fractional limit is rounded down to whole watts for dispatch. The estimated value of stored energy uses the tightest discharge limit above the reserve, because the closing state of charge can vary. Energy below a zero-watt discharge threshold carries no estimated discharge value. A shared inverter uses a conservative conversion rate for this estimate because another battery may finish with no usable charge.

### Battery power limits by time

Open **Settings > Installation > Batteries**, choose a battery and select
**Edit installation**. Under **Charge and discharge power**, enable **Power
limits by time** to lower the battery's normal charge and discharge limits
during a daily window. Enter times on quarter-hour boundaries in the
installation timezone. A window such as 22:00 to 07:00 spans midnight.
The start is included and the end is excluded.

The settings use kW at the battery's DC terminals, like the normal power
limits above them. Check the power measurement boundary if the quiet mode
on your equipment specifies AC watts. Leave a direction blank to use its
normal limit or enter zero to disable that direction during the window.
The planner still applies the equipment limits, reserve and SoC constraints.
The time limit also applies to calibration, reserve recovery and dynamic
battery commands. If it is disabled, planning uses the normal limits.

Optionally choose a Home Assistant binary sensor, toggle helper or switch in
**Skip time-based limits when active**. While the entity is on, the planner
uses the battery's ordinary power limits. When it turns off or is unavailable,
the daily window applies. A change in the effective override triggers a new
plan. The saved battery page shows the selected entity and whether the
schedule applies. Use a different entity from the island mode sensor. You can
use one override entity for several batteries. The override changes Open
Energy Planner's calculations.
If the inverter has a separate firmware limit, use a Home Assistant
automation or the inverter's own settings to change it as well.

Under **Planning > Battery plan**, dashed lines show the configured charge
and discharge ceilings per quarter in the color of the battery's SoC line.
Charging is below zero and discharging is above zero. SoC, inverter and
grid limits can still restrict the actual planned power further. While an
override is active, the lines show the normal battery limits. With no time
window configured, the lines are hidden by default. Use **Chart series** to
show or hide the limits for each battery.

### Battery wear cost

Set **Cost per kWh (optional)** to your estimated wear cost in the contract currency per internal kWh discharged. Leave it at **0** to exclude wear from the economic comparison. This is an optional valuation, not a measured aging cost or a manufacturer warranty calculation.

For example, a rate of **0.02 EUR/kWh** and **5 kWh** removed from internal battery storage adds **0.10 EUR** wear. Charging is not charged again. A larger battery has the same cost for that same 5 kWh discharge. The reserve percentage does not change the rate.

Internal energy includes cell discharge losses. With 80.0% discharge efficiency, supplying 4 kWh at the battery terminal removes 5 kWh internally. When calculating actual costs from an AC discharge meter, inverter and DC losses are also accounted for before applying the same rate.

The saved summary and the original plan's **Starting conditions** retain the configured rate, including values such as **0.025** or **0.004**. Cost totals still show two decimals.

The optimizer, self-consumption reference, expected period costs and measured comparison use this same basis. The estimated value of remaining energy deducts its future discharge wear. Neither the without-battery baseline nor charging alone incurs battery wear.

In **Installation → Batteries**, select the battery. For a saved installation,
choose **Edit installation**. Enable **Can follow zero grid target** if the
local controller can follow the shared net meter target, then save.
OEP can then select grid following in a suitable plan interval. With the option
off, OEP still plans the battery with fixed power commands. See the
[zero-grid examples](virtual-device-sensors.md#zero-grid-examples) for the
Home Assistant signals with one or two batteries.

### Periodic battery calibration

Select a battery and **Edit installation**, then optionally enable **Periodic battery calibration**. It is off by default. **Calibration interval (days)** is configurable from 1 to 180 whole elapsed days, with 14 as the default. **Calibration hold (hours)** defaults to 3 hours and accepts fractions. Save the installation explicitly. The planner schedules calibration only when this option is enabled. Leaving it off does not impose a periodic full-charge requirement.

The first calibration target is 14 days after enabling with the default interval. Planning starts **24 hours before the target**. At each calculation, the optimizer looks **24 hours ahead** for a feasible combination of charging and the full hold. The search can extend beyond the target and moves forward with each calculation. The target stays the same until a measured hold completes. The next target is the measured completion time plus the configured calibration interval.

Mandatory battery reserve recovery and EV departure targets keep their priority. The optimizer uses the available prices and shared converter and grid limits when choosing charging hours. If a full hold cannot fit, calibration remains pending and the optimizer can prepare the battery within the search window. An ongoing measured hold stays protected.

Completion requires a measured **100.0%**, followed by the configured continuous hold without measured active discharge. Natural absorption drift down to **98.0%** is allowed. A lower SoC, positive discharge power, missing SoC/power inputs or more than five minutes between captures restarts the hold after a new measured 100.0%. Where a source explicitly supplies a device sample timestamp, SoC and power samples must each be no more than five minutes old. A fresh communication report cannot make an old device sample count. Ordinary unchanged Home Assistant states remain usable. A natural full-charge hold can also satisfy the requirement. Before the first completion, a natural full charge starts a protected hold immediately, even before scheduled charging becomes due. After completion, remaining at 100.0% does not start repeated holds. When the battery discharges or drops below the tolerance and later reaches 100.0% again, a natural full-charge hold outside the calibration charging window can reset the date. This observation leaves normal charging and discharging available. The hold must last at least the configured duration, and the next date starts from the measured end of the hold. For example, with a three-hour minimum, a seven-hour hold resets the date after seven hours. If readings are interrupted, only the time up to the last valid measurement counts.

The forecast can schedule discharge after the planned full charge and configured hold. The live command plan expires before any discharge that assumes calibration has completed. After measured completion, a fresh plan resumes normal operation. Your existing Home Assistant automation executes the battery commands. This setting does not configure inverter charging voltage, BMS balancing or manufacturer calibration procedures.

Progress and the last completed time live in the active database and survive restart and database transfer. An unobserved offline period never counts toward completion. A predicted full battery in a plan does not count either. Reload Installation to see retained progress and the current calibration status. If the target has passed, Installation shows when it passed and when the current hold can finish if one is active. Disabling calibration clears its schedule and keeps valid timing choices. Incomplete or invalid timing entries return to saved values or defaults when calibration is turned off. Re-enabling, changing its interval/hold, or replacing its measurement identity or capacity starts a new schedule. Unrelated settings preserve measured progress. Only enable periodic full charging when appropriate for the battery manufacturer's instructions.

## Choose the planning strategy


Select **Planning strategy** under **Installation area**. The saved **Optimization goal** row shows **Minimize cost** or **Minimize consumption**. Expand **Compare optimization goals** to see how OEP prioritizes grid import, cost and battery reserve recovery. To change the goal, choose **Edit installation**, select the new goal, then choose **Save planning strategy**.

Open **Advanced** to view the solver budget and cost tolerances. Use **Edit installation** to change them. The primary solver budget defaults to **120 seconds** and accepts whole seconds from **120 to 240**. The stages share that time and each uses what remains after the earlier stages. The EV fallback has its own 30-second budget. The default values are **0.25** in your plan currency and **0.5%**. The financial search stops once the most it could still save is within the larger of these two amounts. The percentage uses the magnitude of the current best plan's cost, so it also works for plans with net revenue.

For example, with these defaults and a plan in euros:

| Best plan cost so far | Maximum remaining improvement |
| --- | --- |
| €35 | €0.25 |
| €100 | €0.50 |
| €0 | €0.25 |
| −€100 (net revenue) | €0.50 |

The tolerances apply after the planner proves higher-priority goals. Larger values can let the financial search finish sooner. Set both to zero to ask for a provably best financial result within the configured solver budget. Saved changes apply from the next calculation. If the saved advanced settings cannot be read, open **Advanced**, confirm **Replace saved advanced settings with these values**, and save. You can confirm the displayed defaults as they are.

[![Planning strategy with the saved optimization goal, solver budget and cost tolerances in the expanded Advanced section.](../assets/optimization-goal.png)](../assets/optimization-goal.png)

*The saved goal applies to the next replacement plan.*

Saving requests a replacement plan. Installation shows the saved preference while the new plan is being calculated. A failed replacement does not rewrite the old plan or extend its validity. See [how the goals differ](how-oep-works.md#choose-the-optimization-goal).

## Read the installation summary

**Your installation** summarizes configured grid limits, panel capacity and usable battery storage. With batteries configured, it also shows the planning reserve as a percentage and reserved energy in kWh, plus configured charging and discharging power in kW. The wide **Optimization goal** tile shows the selected cost or consumption goal.

Reserve energy is calculated separately for each battery from its usable capacity and precise configured minimum percentage, then summed. Different percentages show **Per battery** rather than a misleading common percentage. Reserved energy is a planning boundary, not the energy currently available to discharge.

Battery power adds the configured limits of all batteries. These totals are not simultaneous AC power guarantees. Shared converters, inverter efficiency, grid limits, actual state of charge and other planning constraints can reduce usable power. Missing or invalid inputs remain **Not configured**, rather than contributing an invented zero or partial total.

The summary follows edits and identifies unsaved configuration values. It does not save them. **Cancel** restores saved settings. Changing the optimization goal retains the existing explicit save action. These figures are configuration values, not live measurements.

## Revisit a saved installation

Select the area or source you want to inspect before choosing **Edit installation**. Area changes are locked while editing or saving. Changing which source is displayed does not itself change the configuration.

The **Home Assistant** area shows the detected sources and **Refresh Home Assistant data**. Open **Planning strategy** or **Price sources** through the **Installation area** selector. Their shortcut buttons are shown only during the first-run wizard.

After saving, check the saved summary and then **Planning**. If the setup cannot proceed, use [troubleshooting](troubleshooting.md). Developer contracts for source ownership, topology and validation remain in [Installation planning](../development/INSTALLATION-PLANNING.md) and [Energy mapping](../development/ENERGY-DASHBOARD.md).

For read-only access from an AI assistant, see [MCP access](access.md).
