# AI access

MCP stands for Model Context Protocol. It lets a compatible AI assistant ask Open Energy Planner
for live and historical energy data. For example, ask why the battery is
charging now, when electricity is cheapest today, or how much the battery
saved last week. The connection gives the assistant read access only.

## Connect over HTTPS

1. Open Open Energy Planner from Home Assistant and go to **Settings → AI access**.
   In **Connect**, OEP checks whether the MCP server is reachable at the same HTTPS address.
2. Select **Copy HTTPS URL** and add it as a Streamable HTTP MCP server in a
   client that supports OAuth with dynamic client registration and PKCE.
   **Copy HTTPS setup prompt** gives your assistant the URL and these instructions.
3. Start the client's OAuth sign-in. In the browser, choose **Review access in
   Home Assistant**, sign in if prompted and confirm the client and return
   address. Choose **Allow read-only access**, then **Return to client**.

This connection uses the HTTPS address in your browser when you open Home
Assistant. A reverse proxy must preserve that host and forward HTTPS as the
original protocol through Home Assistant's trusted
proxy configuration. It must route the MCP and OAuth API paths and both discovery
paths to Home Assistant. The client must be able to reach that address. The
connection uses Home Assistant's existing TLS endpoint and certificate.

The MCP server URL ends in **/api/open_energy_planner/mcp**. If **Connect** reports
that HTTPS is unavailable, check the HTTPS address and the reverse proxy's
routing for **/api/open_energy_planner/**,
**/.well-known/oauth-protected-resource/api/open_energy_planner/mcp** and
**/.well-known/oauth-authorization-server/api/open_energy_planner/oauth**. Leave the local MCP port off your
router's forwarding rules.

In **Manage**, **Authorized clients** lists current OAuth connections with their
registered names and the authorization time when available. Choose **Disconnect**
on a row and confirm to revoke that connection's access. Other connections keep
working, including other registrations with the same name. To reconnect, start
the OAuth sign-in again in that assistant.
A previously connected client needs fresh consent to reconnect. Its registration
expires 90 days after its last successful OAuth token exchange.

### Limit HTTPS to your local networks

1. Open **Manage → Network and data sharing**.
2. In **HTTPS network access**, choose **Local networks only**. This shows
   **Allowed local networks**. If you have no saved networks, OEP can prefill the
   subnets detected on Home Assistant's primary network connection.
3. Review any suggested networks and enter the private IPv4 or unique-local IPv6
   subnets to allow, separated by commas. For example, enter
   `192.168.1.0/24, 10.20.0.0/24`.
4. Select **Save network access** and confirm that **Network access saved.** appears.
   If an entry is invalid, correct it and save again. The last saved policy stays active.

The setting applies immediately, including to clients that already have a token.
Existing installations start with **Allow local and remote connections**.
If OEP cannot load the saved network settings, choose the intended scope before selecting
**Replace network access**.

For a reverse proxy, configure Home Assistant to trust the proxy and receive the
original client address. Keep the trusted proxy ranges limited to proxy addresses.
If Home Assistant can only see the address of a trusted proxy, the request is
refused. A cloud-hosted MCP client uses its own network address even when you open
it while at home. For clients on your home network, the same HTTPS URL can work
with a local DNS override if your router changes the apparent source address.

The setting covers HTTPS discovery, OAuth and MCP requests. You can still open
Home Assistant and change AI access settings through its existing sign-in. Manual
HTTP access keeps its separate setting and credential.

## Connect manually with HTTP

Use this option on a trusted local network. Local HTTP sends the dedicated read
token without encryption.

1. In Home Assistant, open **Settings → AI access** in Open Energy Planner and select **Manual**. The
   host starts with the hostname from the current browser address. Edit it if
   your MCP client needs a local hostname or IP address.
2. The read-only port comes from the app's Network settings in Home Assistant.
   When a port is configured, **Manual** shows the full URL. Select **Copy URL**
   or **Copy setup prompt**. The prompt includes the URL and setup instructions.
3. Select **Enable and create token**. Copy the read token while it is displayed
   and enter it privately in your client's credential settings.

For a standalone installation, sign in with the **Installation API token** to
see the MCP address and manage the separate read token. Select **Trust this
browser** only on a personal device. Use the **Sign out** exit icon in the
sidebar to clear the browser cookie. For example, configure
Codex Desktop with an environment variable that the app can read:

```toml
[mcp_servers.oep]
url = "http://homeassistant.local:61531/mcp"
bearer_token_env_var = "OEP_MCP_TOKEN"
```

Restart Codex and use **/mcp** to verify the connection. In **Manual**, use
**Replace token** to invalidate the previous manual token or **Revoke and
disable** to turn off manual access.

## How the connections work

```mermaid
flowchart TD
    Client["MCP client"] -->|"HTTPS and OAuth token"| HA["Home Assistant HTTPS"]
    Client -->|"LAN HTTP and read token"| LAN["Supervisor port mapping"]
    Browser["Consent browser"] -->|"Authenticated ingress"| Access["Settings → AI access"]
    HA -->|"Client IP over paired, pinned TLS"| Policy["HTTPS network policy"]
    Policy --> OAuth["OAuth and read-only MCP"]
    Access -->|"Save allowed networks"| Policy
    Access -->|"Grant or revoke consent"| OAuth
    LAN --> HTTP["Separate local MCP listener"]
    OAuth --> Data["Read plans, prices, measurements and reports"]
    HTTP --> Data
```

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
| `get_forecast_quality` | Frozen daily accuracy and coverage, including any estimated household hours. Select a source ID for hourly actuals, measurement basis and forecasts. A solar source also includes retained irradiance. Defaults to yesterday. |
| `get_current_forecasts` | Current household, appliance and solar forecast models. Select a source and a window up to 25 hours for the original intervals. |
| `get_energy_prices` | Cached tariffs and coverage for the requested period, plus source status and preferences. Requests return up to six hours. Defaults to the upcoming six hours. |
| `get_contract` | Saved price and bonus rules for the selected time and the currently measured annual bonus budget. |
| `get_recent_activity` | Current and scheduled work and a page of up to 20 retained activities, including outcomes and explanations. Defaults to today and uses seven-day retention. |
| `get_planning_performance` | Up to 30 recent calculation summaries for a day, plus the total and the slowest run for the whole day. Supply a calculation ID for its phases and recorded solver progress. |
| `get_solver_capture` | With a calculation ID from `get_planning_performance`, reads the recorded outcome, available timings, time limits and EV fallback evidence for a successful or failed calculation. It also checks for an exact local replay capture of that calculation. Omit the ID to check the latest local capture only. See [how to record and replay a solve](../development/INSTALLATION-PLANNING.md#local-replay-of-a-solve). |
| `get_data_storage` | Active database size and capacity, plus retained growth measurements for a week, month or quarter. |

List and time-series tools use their own row or time-window limits. Use the
returned cursor where a tool offers one to read more results.

Calculation details include up to the last 32 recorded progress samples. If
`progress_truncated` is true, the result omits earlier samples. There is no
cursor for those samples.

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

### Export an exact solver capture

Ordinary MCP access includes solver diagnostics. A private capture can contain
exact household forecasts, prices and configured device inputs. Export starts
disabled. A Home Assistant administrator can turn on **Share exact solver
inputs via MCP** under **Manage → Network and data sharing**. An existing
administrator-authorized HTTPS OAuth connection can then download available
captures. On first enablement, eligible connections from earlier versions are
recognized automatically. Switching sharing off immediately blocks further
exports.

1. If there is no capture, ask the administrator to [record the next solve](../development/INSTALLATION-PLANNING.md#local-replay-of-a-solve).
2. Read the capture ID with `get_solver_capture`. Use the same signed-in OAuth
   client to [get the manifest and download the capture](../development/INSTALLATION-PLANNING.md#download-a-private-capture).
3. Replay the verified file locally using the app image for the recorded
   build. Keep the downloaded file private.

**Authorized clients** shows the recorded consent date and time in Home
Assistant's time zone. Older authorizations appear by name when their
original consent time is unavailable.

**Next:** [Contract and prices](contract.md).
