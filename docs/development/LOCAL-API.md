# Local API and integration boundary

Developer reference for the authenticated app/integration boundary. For ordinary setup, use the [user configuration guide](../users/configuration.md). These endpoint summaries do not authorize physical device actions.

HA OS exposes administration through authenticated HA ingress and pairs automatically through Supervisor without user tokens/codes. Standalone administration requires the app Bearer token and explicit pairing consent. The standalone app listener uses HTTP, so remote standalone administration requires a TLS-terminating reverse proxy. The separate discovery and peer listener uses a persistent certificate with a SHA-256 pin and a separate persistent HA credential restricted to synchronization routes. See [automatic pairing](AUTOMATIC-PAIRING.md). The explicit `--demo` mode optimizes synthetic inputs through the same installation model and schema-3 device commands as live planning. Empty archives contain no fabricated plan. Deterministic test schedules and injected solver results belong to test fixtures.

## Browser session endpoints

- `GET /setup/session`: unauthenticated setup metadata with `ingress`, `authenticated`, timezone, source-name revision and build identity. A valid trusted browser cookie is renewed on this read. It never returns a token.
- `POST /setup/sign-in`: exchange a same-origin installation Bearer token for a protected browser cookie. This route remains available while the planner is paused. It returns 204 only after the session is established.
- `POST /setup/sign-out`: same-origin POST that clears `oep_session`, revokes its trusted session identity, and redirects to the fixed app root `/`. It works directly and through the maintenance gateway while the planner is paused.

Standalone browser login issues an encrypted, server-revocable `oep_session` cookie. It is session-only unless the user selects **Trust this browser**. The browser sends the Bearer token only to its sign-in exchange. It sends `X-OEP-Trust-Browser: 1` for standard trust and `X-OEP-Trust-Browser: http-confirmed` after opt-in over HTTP. Network HTTP requires the explicit HTTP value as a browser preference. HTTP provides no confidentiality or integrity for the request, including the trust choice. Use HTTPS for transport protection. Both scopes are invalidated by browser sign-out. Cookie-authenticated writes require an `Origin` matching the public host. The MCP endpoint never accepts this cookie in place of its Bearer or OAuth credentials.

If a sign-in presents a cookie already replaced by a scope change, OEP invalidates
that browser's outstanding cookies and returns HTTP 409. Submit the installation
token again to start a fresh session with the selected scope.

- `GET /v1/readiness`: app-owned health probe with source mode, planning status and whether a committed plan exists. Compose treats a reachable HA-mode app awaiting configuration as healthy. Synthetic mode waits for a first validated plan. The probe leaves planning and history work to their runtime owners.
- `GET /v1/ha/plan-status`: small status containing the installation ID, configuration revision, committed enable intent, planning status, active plan ID, and acknowledged plan ID. A pending pause with a retained plan returns `command_suspended: true` and no active plan ID. Home Assistant withdraws commands during the write and saves the pause only after it commits. If the write fails, the same plan can recover within its validity. The status performs no plan projection, historical read, or planning refresh.
- `GET /v1/ha/plan-status/watch?cursor=...`: authenticated advisory wake signal for plan reconciliation. See [plan status subscription](#plan-status-subscription).
- `POST /v1/ha/lifecycle`: authenticated advisory Home Assistant lifecycle hint. The JSON `state` is `restarting` when Core confirms the restart exit code, `stopping` for another normal shutdown, or `started` once Core is running. The app holds the hint in memory for up to five minutes. Startup clears it earlier. The hint changes notification wording and does not change plan authority or measurement validation.
- `GET /v1/ha/plan?plan_id=...`: current command envelope and the device capabilities needed to validate it. A superseded, expired or disabled plan returns HTTP 409. The integration requests this document only when it has no matching accepted plan. It validates the complete commands, acknowledges the plan if a receipt is missing and confirms current plan status before installing the commands.

The optional `plan.battery_soc` forecast contains ordered interval endpoints
in `ends` and an equally long `percent` list per battery device ID. The app
derives the series from the validated original flows and capacities, using the
last subinterval in each control group. Home Assistant derives NoM labels from
the same accepted grid schedule. Missing or invalid forecast evidence leaves
the forecast sensor unavailable while the existing command validation still
applies. The app drops the optional series when it would exceed the plan
response limit. This display data lives in the execution response and adds no
archived plan fields.

The optional `plan.grid_power` projection contains ordered physical interval
endpoints in `ends` and signed whole AC watts in `watts`. Import is positive
and export is negative. The app divides the net validated energy by each
original interval's duration, even when consecutive equipment commands are
compacted. The integration updates the forecast on its own boundaries without
emitting a new command event or shortening an equipment command deadline.
The separate `zero_grid` mode always shows 0 W.
Missing or over-budget data leaves the inactive-mode forecast unknown and does
not affect command validation or plan acceptance.

- `GET /v1/ha/measurement-config?revision=...`: active sensor bindings for the advertised revision. A changed revision returns HTTP 409. The integration updates bindings independently of Recorder and setup work.
- `GET /v1/ha/requests`: pending Recorder/history requests, setup/catalogue work and virtual-entity projections. Demand and solar contribute their pending requests and actionable issues. Consumer virtual sensors receive their own active forecast and validity. The route omits household and solar dashboard forecasts, alternate consumer scenarios, measurement bindings and the command plan. An outstanding historical transfer leaves command status and acceptance independent. The `forecast_quality_history_pending` and `settlement_history_pending` flags distinguish confirmed idle work (`false`) from an outstanding request, a retry, or an archive read that has not confirmed completion (`true`).
- `GET /v1/ha/tariff-scripts/test/watch?cursor=...`: the paired Home Assistant peer waits for a manual contract script test using an opaque cursor. The response carries only the pending manual test. The existing service exchange can still deliver it when the watch is unavailable. Both paths use the same script worker and request identity.
- `GET /v1/snapshot`: app administration view containing the full accepted plan, release/configuration, enable intent, receipt acknowledgement and current calculation status/source ID. The app-owned view retains its validity check. The Home Assistant peer uses the focused routes above. `Server-Timing` reports milliseconds inside the app. `snapshot_capture_wait` and `snapshot_state_wait` measure the two state-lock acquisitions. `snapshot_settlement`, `snapshot_appliance_tick`, `snapshot_live_refresh`, `snapshot_bonus_history`, `snapshot_forecast_history`, `snapshot_demand` and `snapshot_projection_capture` identify request and projection-input capture. `snapshot_document` and `snapshot_json` measure worker projection and encoding outside the lock. The app rechecks plan validity and enable intent after the worker finishes. Pending durable plan revocation adds `revocation_wait` and `revocation_save` when applicable. The header records fixed operation names and durations.
- `GET /v1/appliances` and `GET /v1/consumers?view=settings` read the latest complete published settings inputs, including source ownership and save versions. Readers can finish during a pending settings transaction. A failed persistence leaves the previous settings in effect. Active appliance start requests must still pass current plan, authorization and expiry checks before being returned.
- `PUT /v1/enabled`: boolean plus stable control request ID. Returns only `{"accepted": true, "enabled": false, "request_id": "example-pause"}` after successful persistence, with the confirmed boolean and request ID. This development API returns a control receipt rather than a snapshot. It does not read historical financial data. Pause is immediate in HA. Resume requests a fresh optimizer round. Repeated delivery of one control request does not create repeated plans. The integration validates the exact receipt shape, boolean intent and request ID, in addition to the paired release/build headers. A delayed receipt cannot clear a newer local intent. Command reconciliation reads current plan status when the watch signals a change or reconnects. A failed watch falls back to lightweight status checks. Catalogue, current observations and history each run outside the command reconciliation lock. Resume commands require a newly valid plan generated after the resume boundary.
- `POST /v1/replan`: explicit synthetic source update (`initial_kwh`, optional first-slot `first_load_kwh`). Invalid input is rejected. In HA mode it requests a fresh calculation from accepted real measurements and the independent future-input provider. Synthetic initial-state fields are not used.
- `PUT /v1/sources`: HA-mode app-owned source configuration with expected-revision checks.
- `POST /v1/ha/catalogue`: accept a complete Home Assistant catalogue and report `configuration_issue` with the `config_revision` evaluated by the app. If the integration adopts new source bindings during the upload, a late issue applies to those bindings only when the app evaluated their revision. A newer plan using the same bindings remains subject to the issue.
- `PUT /v1/setup`: validate the installation, solar and demand proposals together against current Energy membership and each expected version. Commit only changed settings in one transaction and return canonical settings, devices and warnings. Revoke obsolete plans before confirming the save. Forecast calculation, the planning snapshot and settlement history are outside this response.
  See the [installation save sequence](INSTALLATION-PLANNING.md#saving-installation-settings) for commit, acknowledgement and recovery.
- `POST /v1/observations`: HA-mode normalized readings and issues with per-source timestamps and configuration revision. The peer receipt identifies the accepted revision. A changed revision returns HTTP 409 and withdraws the old observation authority.
- `POST /v1/history`: normalized hourly export evidence for the current app-requested missing bonus baseline, or an explicit read failure. Stale request versions cannot overwrite confirmed counters.
- `POST /v1/demand/history` and `POST /v1/solar/history`: source-bound Recorder evidence for the current request. The peer receipt carries the accepted domain diagnostics so Home Assistant can display recovery advice immediately.
- `POST /v1/ack`: idempotently records receipt of the current authorized plan ID. Physical execution has separate measurement and feedback paths.
- `GET /v1/savings?start=...&end=...`: read-only stored daily Savings once daily backfill has begun. `daily: true` identifies the three-scenario `totals`, independent `coverage`, bounded `days` and SQL `chart` contract. Days are complete local calendar periods within aware UTC query bounds. Current-day quarters are not published as a completed day. Internal continuation is omitted. Benefits sum only pairwise matching coverage and unavailable amounts remain null. Legacy `revision` reads retain their interval contract while temporary evidence remains. An explicit revision selects the interval results. The embedded `versions` page starts at the same archive head used for that request. See [daily settlement](SAVINGS.md).
- `GET /v1/evaluations?before=...`: read up to 20 retained evaluation descriptors, newest first. Omit `before` to start at the archive head or use `next_evaluation` to resume at the next descriptor. Unknown archived revisions return HTTP 404.

### Plan status subscription

`GET /v1/ha/plan-status/watch?cursor=...` uses the paired credential, pinned TLS
where applicable and the release/build checks of the other synchronization
routes. A missing or unknown cursor returns immediately. A matching cursor
waits for a change or returns the same cursor after at most 20 seconds.
The non-cacheable JSON response contains one `cursor` field with no plan
contents. The cursor belongs to the current app process.

The integration acquires the cursor before reading authoritative status.
A pause transaction wakes the watch immediately. If the transaction rolls back,
the next wake allows a still-valid plan to resume without downloading it again.
Changes during that read still reach the next watch. A publication or
revocation wakes the integration, which reads current status and fetches
and acknowledges only the plan it needs. When no plan is valid, changes to
the readiness explanation can also signal that status should be refreshed.
An unchanged cursor skips status reconciliation when no local control intent
is pending. An unconfirmed local enable or pause retries when the wait returns.
Watch failure falls back to lightweight status checks while the integration
tries to reconnect. An
app restart releases pending waits so the integration can reconnect promptly.

A watch signals revocation while an archive write is pending. Home Assistant
continues to enforce local command expiry independently. Sensor reports and
requested Recorder data use their own exchanges.

EV endpoints share the same authenticated boundary:

- `GET /v1/ev`: current vehicle/point configuration, fresh evidence and each vehicle's `charging_request`, separate from saved defaults.
- `POST /v1/ev/requests`: create with stable UUID `request_id` and `vehicle_id`, plus optional `target_soc`, aware `departure` and `repeat_weekdays`. Edit the same identity with its `expected_version`. Missing repeat days means one-off. Edits never change configuration defaults.
- `POST /v1/ev/cancel`: cancel the exact `request_id`, `vehicle_id` and `expected_version`. History remains. Explicit recurrence stops.
- `GET /v1/ev/requests?cursor=...`: admin-only history, at most 25 records and a `next_cursor`. Peer credentials cannot read it.
- `POST /v1/ev/intent`: native scalar edits of an existing request only. It never implicitly creates a request or changes saved defaults.

Native EV intent withholds EV permission before transport and throughout an
uncertain write. The HA `open_energy_planner_command` event projects that EV
`power_w` as null, including boundary refreshes. Null is unavailable, while zero
is an active idle command. Other device commands retain their own validity.
An exact creation UUID/fingerprint retry remains idempotent after vehicle removal.
New requests and edits still require configured vehicles.

See [EV charging](EV-CHARGING.md#request-lifecycle-and-automation-actions) for request lifecycle, HA actions and timezone contracts. Peer credentials allow request writes but cannot replace technical EV configuration.

The optimizer keeps the 48-hour plan. The native peer receives nearby command blocks with one minute of margin during handoff. After the acknowledgement and authority read-back, it requires contiguous coverage from acceptance through the next 30 minutes and clips the first and last blocks at those times. Sub-quarter command boundaries still apply. The Home Assistant integration requires this bounded offer and the matching app release. The offer deadline, including forecast freshness, is separate from the local execution deadline. An expired offer can report `retain_local_commands` while the committed authority remains intact. That flag carries no new commands. Calibration-dependent commands retain their independent cutoff.

Battery positive W means discharge, negative W means charge. A dynamic battery command carries null for the fixed setpoint. Its standalone **Power target** sensor shows 0 W with `applicable: false`. A fixed command of 0 W with `applicable: true` is a real idle command. Pause or expiry means `unavailable`.

The `open_energy_planner_command` event notifies listeners after an effective command change and after the integration writes its entities. It includes the plan ID, per-device projection and `grid_control_mode` (`zero_grid`, `inactive` or null). Filter it by `entry_id`. An accepted plan can extend the authority window without changing the effective command or emitting another event.

For battery execution, use the current battery sensors and require the values needed for the selected mode. The event fires after the sensor updates and can trigger a read of those values. Also observe sensor availability so the automation releases the setpoint when the current command expires or is withdrawn. See [battery command scenarios](../users/virtual-device-sensors.md#battery-command-scenarios).

Plan generation may finish after the first covered interval began. The complete input snapshot/hash, version references, independent costs, checked flows and command side/resolution stay with the original plan. A failed round does not overwrite or prolong the last accepted plan. Plans, configuration, rules, source/model archives and evaluations use the shared active SQLAlchemy database. SQLite, PostgreSQL, MariaDB and MySQL share backend contracts and complete transfer tests. See the [database dictionary](DATABASE-SCHEMA.md). Full deployment backup and restore remain separate acceptance gates.
