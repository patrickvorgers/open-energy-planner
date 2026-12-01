# Installation settings

Use **Settings > Installation** to describe the physical system OEP may plan. Home Assistant Energy supplies source identities. OEP adds the physical limits, connections and planning choices that Energy does not define.

## Complete the first installation

The first-run wizard has five stages: Home Assistant, connection and household, solar production, batteries, and review. Complete the detected installation, inspect the review, then choose **Save installation**. Merely advancing a stage does not save the whole installation.

If Energy is incomplete, correct it in Home Assistant and refresh discovery. Do not add replacement entity IDs in an unrelated OEP field. A configured meter may be discoverable before it has usable readings or history.

Large source lists are transferred in complete, bounded parts. The app keeps the
previous complete list if a refresh fails before the new list is published.
If the final acknowledgement is lost, the complete new list may already be
visible. There is no fixed configured-device maximum.
See [hardware sizing and calculation time](planning-performance.md#size-hardware-for-your-installation)
for the effect of a larger installation.

## Connection and household

Confirm **Maximum grid import (kW)** and **Maximum grid export (kW)** for the complete modeled connection. These are aggregate planning limits, not per-phase protection. Use the permitted limits for your equipment and connection rather than copying the example.

At a nominal 230 V per phase, three-phase 25 A gives `3 × 230 × 25 ÷ 1000 = 17.25 kW`. Single-phase 35 A gives `230 × 35 ÷ 1000 = 8.05 kW`. These are approximate connection examples at power factor 1, not permission to import or export those amounts. Your permitted export limit can differ from your import limit. Confirm the actual limits with your installer or network operator.

### Allow grid feed-in

**Allow grid feed-in** is on by default. Turn it off and save to forbid planned export for the whole installation. This stores **Maximum grid export** as **0 kW**. Existing installations already configured with a zero export limit show the option off. The same limit applies to both the cost and consumption optimization goals.

With feed-in off, the battery can discharge only to meet consumption within the installation, including appliances. It cannot be scheduled to sell energy. Surplus solar can charge available storage or serve consumption. If that is insufficient, the planner can propose switching off solar sources only where curtailment permission is configured. That permission still requires your own working Home Assistant automation. Switching is on/off per source, not an assumed proportional export limiter.

**A zero-export plan may be impossible.** For example, a full battery and fixed solar production greater than consumption leave nowhere for the surplus to go. Even if some sources are controllable, the remaining fixed production can still make the plan infeasible. The planner does not relax the export prohibition, invent solar control, or publish an invalid solution. Review the affected sources and arrange suitable physical export control with your installer. Neither this setting nor a forecast-based plan physically guarantees zero export. Your equipment and automations remain responsible for real-world control and safety.

The Planning comparisons also respect the export limit. The unmanaged self-consumption reference does not execute the planner's solar shutdowns. If that counterfactual would exceed the limit, its comparison is unavailable rather than showing invented zero-export results. This can happen even when the optimizer has a feasible plan using permitted solar shutdowns.

To permit feed-in again, choose **Edit installation**, enable the option and confirm a permitted export limit before saving. The previous positive limit is retained only while toggling an unsaved draft. After saving zero, it must be entered again, even without reloading the page. **Cancel** restores the saved configuration.

Grid source identities and annual-consumption evidence are available under **Home Assistant**. Connection and household keeps the physical limits and the inputs you need to confirm, without repeating the source diagnostic paragraphs.

Household energy is reconstructed from the same measured boundary:

```text
grid imports + solar production + battery discharge
- grid exports - battery charging
= household consumption
```

OEP can estimate annual household use from a common complete history period. A shorter period is explicitly extrapolated and may have seasonal bias. With insufficient usable history, confirm **Annual whole-home consumption (kWh)** as a startup estimate. Empty history does not mean zero demand.

[![Saved connection with feed-in disabled, a zero export limit and a synthetic annual consumption estimate.](../assets/installation-connection.png)](../assets/installation-connection.png)

*The limits describe the connection. The annual consumption figure describes household scale. They have different units and purposes. All displayed values are synthetic examples.*

## Solar production

Review every detected solar source. Confirm its physical properties and inverter relationship rather than treating a production meter as a complete panel model. OEP needs the correct production boundary and the properties required by the selected forecast route.

Sources sharing an inverter also share its capacity. A standalone solar inverter and a hybrid inverter with a battery have different energy paths. Do not assign an independent full inverter capacity to every source on one shared converter.

Permission to curtail production is explicit. A negative export price alone does not establish that your hardware can stop production. If OEP warns that fixed solar can exceed the export limit, review the ratings and real control capability. The planner does not silently assume a local export limiter.

## Batteries

Energy supplies each battery's usable capacity, state-of-charge source and normalized power links. Missing capacity, SoC or power configuration must be corrected there. OEP needs the battery's charging/discharging limits, reserve, conversion assumptions and connection to a standalone or shared inverter.

[![Battery settings populated with a synthetic battery, its planning reserve and charge/discharge limits.](../assets/installation-battery.png)](../assets/installation-battery.png)

*Usable capacity and SoC define the stored-energy basis. Power limits and reserve constrain what may be planned. Values in this image are examples, not recommended equipment settings.*

Review any suggested efficiency or rating against the manufacturer's information and your physical configuration. A planning reserve is not a battery-management-system protection setting. If the battery is below reserve, the measured value remains real. The optional reserve-recovery policy can prioritize restoring it within the modeled limits.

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

The first deadline is 14 days after enabling with the default interval. Each completed calibration establishes the next deadline. The planner starts charging ahead of the deadline, allowing for configured charging power, shared converter capacity and grid connection, the full hold and a quarter-hour margin. Calibration charging takes priority over price optimization. Electrical limits and local battery protections remain authoritative. Insufficient capacity or energy can leave calibration overdue. A deadline never permits exceeding those limits.

Completion requires a measured **100.0%**, followed by the configured continuous hold without measured active discharge. Natural absorption drift down to **98.0%** is allowed. A lower SoC, positive discharge power, missing SoC/power inputs or more than five minutes between captures restarts the hold after a new measured 100.0%. Where a source explicitly supplies a device sample timestamp, SoC and power samples must each be no more than five minutes old. A fresh communication report cannot make an old device sample count. Ordinary unchanged Home Assistant states remain usable. A natural full-charge hold can also satisfy the requirement. Before the first completion, a natural full charge starts a protected hold immediately, even before scheduled charging becomes due. After completion, remaining at 100.0% does not start repeated holds. Normal planning resumes until the next calibration charging window.

During required charging and the hold, proposed battery commands cannot actively discharge or use zero-grid following. After measured completion, a fresh plan resumes normal operation. Until that confirmation, the displayed future plan conservatively retains the hold. Your existing Home Assistant automation must execute the battery commands. This setting does not configure inverter charging voltage, BMS balancing or manufacturer calibration procedures.

Progress and the last completed time live in the active database and survive restart and database transfer. An unobserved offline period never counts toward completion. A predicted full battery in a plan does not count either. Reload Installation to see retained progress and the next deadline. An overdue calibration that is already holding shows both the missed deadline and when the current hold can finish. Disabling calibration clears its schedule and keeps valid timing choices. Incomplete or invalid timing entries return to saved values or defaults when calibration is turned off. Re-enabling, changing its interval/hold, or replacing its measurement identity or capacity starts a new schedule. Unrelated settings preserve measured progress. Only enable periodic full charging when appropriate for the battery manufacturer's instructions.

## Choose the planning strategy


Select **Planning strategy** in the installation area selector. The saved **Optimization goal** row shows **Minimize cost** or **Minimize consumption**. Open **Compare optimization goals** for the full explanation, then use **Edit installation** to change the choice.

[![Saved optimization goal and its explanation in Installation settings.](../assets/optimization-goal.png)](../assets/optimization-goal.png)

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

## MCP access

Connect a compatible MCP client to read OEP data on your local network. The
client sends a dedicated read token with every call. OEP reads its active plan,
cached prices, retained reports and accepted Home Assistant measurements.
Home Assistant's plan acknowledgement confirms receipt of the plan.

### How the connection works

```mermaid
flowchart TD
    Browser["Browser"] --> HA["Home Assistant"]
    Client["MCP client on your LAN"] -->|"HTTP and read token"| Host["Home Assistant host port 61531"]

    subgraph App["Open Energy Planner app"]
        Web["Web interface · port 8099"]
        MCP["MCP · /mcp on port 8100"]
        Plan["Active and retained plans, devices and contract rates"]
        Reports["Savings, forecasts, operations and storage"]
        Measurements["Grid, household, battery, solar and EV evidence"]
        MCP --> Plan
        MCP --> Reports
        MCP --> Measurements
    end

    HA -->|"Ingress"| Web
    HA -->|"Measurements and Recorder history"| Measurements
    Host -->|"Supervisor port mapping"| MCP
```

### Connect a client

1. Connect your MCP client to the same trusted local network as OEP. In Home
   Assistant OS, the OEP app uses LAN port `61531` by default. If that port is
   occupied, change the MCP host port under **OEP app → Network** and restart
   the app. Do not forward the port from your router. Standalone OEP uses its
   existing local address and port.
2. In OEP, open **Settings → Installation → MCP access**. Copy the server URL
   or use Home Assistant’s local hostname or IP address with the displayed LAN
   port and the path `/mcp`. Choose **Enable and create token** and copy the new
   read token while it is displayed. The installation ID survives restarts and archive transfers.
3. Set the token in an environment variable that Codex Desktop can read, such as
   `OEP_MCP_TOKEN`. Add the connection to the Codex host configuration using the
   URL shown in OEP. Restart Codex and use `/mcp` to verify the connection.

   ```toml
   [mcp_servers.oep]
   url = "http://homeassistant.local:61531/mcp"
   bearer_token_env_var = "OEP_MCP_TOKEN"
   ```

   Local HTTP sends the read token without encryption. Anyone who can monitor
   traffic on that network can read it. Use a trusted local network and keep
   the port off your router's forwarding rules. If the token may have been
   exposed, use **Replace token** in Installation settings.

### Available tools

| Tool | What it returns |
| --- | --- |
| `get_active_plan` | Active plan, planning horizon and economic costs. |
| `get_plan_interval` | Original prices and expected energy flows for one quarter of the active plan. |
| `get_plan_history` | Retained plans and their IDs, with a cursor for older publications. |
| `get_plan_window` | Original optimizer flows and economic costs for the optimizer, battery self-consumption and without-battery scenarios. Use a window of up to 25 hours and optionally select a retained plan. Interval offsets are seconds from `optimizer_origin`. Use `next_optimizer_start` if the original plan has more intervals than fit in the reply. |
| `get_planning_status` | Planner readiness, accepted measurements and Home Assistant acknowledgement. |
| `get_diagnostics` | Current notifications with affected operations and next steps, alongside planner status and Home Assistant build contact. |
| `get_execution_status` | Current battery and EV advice, Home Assistant plan receipt, recent measurements and the next planned EV charge for the matching session. Optionally select a `device_id`. |
| `get_device_status` | Select `ev`, `thermal` or `cycle`. Read departure intent and expected shortfall, boiler temperature and heating, or appliance cycle progress, duration and energy when a profile is available. Select a device for its timeline where available. |
| `get_live_energy` | Latest accepted grid, household, battery and EV readings, plus each solar source's most recent complete measured hour. |
| `get_installation` | Configured grid limits, energy devices, meter bindings, battery reserves and calibration. |
| `get_savings` | Measured costs, without-battery reference, matched coverage and daily gaps and finalization over up to 32 days. Use quarter-aligned endpoints. Read a single day for timestamps of missing ranges. |
| `get_forecast_quality` | Frozen daily accuracy and coverage. Select a source ID for hourly actuals and forecasts. A solar source also includes retained irradiance. Defaults to yesterday. |
| `get_current_forecasts` | Current household, appliance and solar forecast models. Select a source and a window up to 25 hours for the original intervals. |
| `get_energy_prices` | Cached tariffs and coverage for the requested period, plus source status and preferences. Requests return up to six hours. Defaults to the upcoming six hours. |
| `get_contract` | Saved price and bonus rules for the selected time and the currently measured annual bonus budget. |
| `get_recent_activity` | Current and scheduled work and a page of up to 20 retained activities, including outcomes and explanations. Defaults to today and uses seven-day retention. |
| `get_planning_performance` | Retained calculation times and outcome for a day, including the slowest run. Supply a calculation ID for its phases and recorded solver progress. |
| `get_data_storage` | Active database size and capacity, plus retained growth measurements for a week, month or quarter. |

Use an ISO timestamp with a UTC offset for the quarter or period tools. When
asking about a particular calendar day, use the installation's local date.
For example, ask “What blocked my plan and what can I check?”, “Will the EV
reach 80% by departure?”, “How much of my export bonus cap have I used?” or
“How much economic benefit did yesterday’s plan expect versus without a
battery?”. Use Savings to ask about evaluated cash costs for the same day.

For a question such as “Why is the car charging now when the plan shows tonight?”,
compare the current command and its time window with the measurement timestamp.
Home Assistant's receipt identifies the plan it received. The execution result of
a user automation is unknown to OEP. An EV observation from a different charging
session is marked separately. Upcoming advice can change with a new plan.

For solar diagnosis, first ask for Forecast Quality for the day, then use the
source ID to request hourly details. The tool shows forecast and measured
production (kWh) alongside forecast irradiance and the retained satellite
estimate (W/m²). Missing observations stay blank. Open the selected day in
**Forecast Quality** to refresh satellite observations when they are unavailable.

Choose **Replace token** to invalidate the previous token and issue a new one.
Choose **Revoke and disable** to turn access off. The URL and installation ID can
be viewed at any time after signing in to Installation settings. Changes to these
credentials are independent of Home Assistant pairing.

**Next:** [Contract and prices](contract.md).
