# MCP access

MCP stands for Model Context Protocol. It lets a compatible AI assistant ask Open Energy Planner
for live and historical energy data. For example, ask why the battery is
charging now, when electricity is cheapest today, or how much the battery
saved last week. The connection gives the assistant read access only.

An MCP client on your local network sends a dedicated read token with every call.
Open Energy Planner reads its active plan,
cached prices, retained reports and accepted Home Assistant measurements.
Home Assistant's plan acknowledgement confirms receipt of the plan.

## How the connection works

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

## Connect a client

1. Connect your MCP client to the same trusted local network as Open Energy Planner. In Home
   Assistant OS, the Open Energy Planner app uses LAN port `61531` by default. If that port is
   occupied, change the MCP host port under **Open Energy Planner app → Network** and restart
   the app. Do not forward the port from your router. Standalone Open Energy Planner uses its
   existing local address and port.
2. In Open Energy Planner, open **Settings → Access**. When you open the app
   from Home Assistant, its session opens the **MCP access** panel automatically.
   On a standalone installation, enter your **Installation API token** and
   select **Connect** to show the panel.
3. Copy the server URL. If the panel has no URL, enter the local Home Assistant
   hostname or IP address and the app's MCP port. Open Energy Planner builds
   the URL for you.
   Choose **Enable and create token** and copy the new read token while
   it is displayed. **Copy setup prompt** includes the URL and instructions
   for the AI assistant. Enter the token privately in the client or its
   credential store.
4. Set the read token in an environment variable that Codex Desktop can read, such as
   `OEP_MCP_TOKEN`. Add the connection to the Codex host configuration using the
   URL shown in Open Energy Planner. Restart Codex and use `/mcp` to verify the connection.

   ```toml
   [mcp_servers.oep]
   url = "http://homeassistant.local:61531/mcp"
   bearer_token_env_var = "OEP_MCP_TOKEN"
   ```

   Local HTTP sends the read token without encryption. Anyone who can monitor
   traffic on that network can read it. Use a trusted local network and keep
   the port off your router's forwarding rules. If the token may have been
   exposed, use **Replace token** on the Access page.

## Available tools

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
a user automation is unknown to Open Energy Planner. An EV observation from a different charging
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
