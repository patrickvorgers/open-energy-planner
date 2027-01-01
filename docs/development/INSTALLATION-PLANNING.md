# Installation configuration and live planning

## Phase import

Installation owns the phase count and optional per-phase fuse. The planner
divides the user-configured aggregate import limit by the phase count. The
optional fuse and nominal country voltage provide a setup suggestion only.
Legacy installations infer single-phase at up to 9,200 W aggregate import
and three-phase above that threshold. Archived settings and plans remain intact.

During a grid-connected plan the common AC bus retains its original total
import, export and exclusivity constraints. With mapped equipment, the phase
constraints split household, cycle and thermal loads evenly across the
connection. Mapped EV and inverter AC import use their assigned phases.
A balanced three-phase device contributes one third to each phase. Mapped
battery charging also stays within aggregate load headroom.
Unmapped equipment remains in the total balance. PV production, discharge
and export remain in the common AC balance and provide no phase headroom
credit. Direct DC solar charging does not draw AC import. The independent
validator recomputes phase budgets from the resulting AC flows.

HiGHS adds no new variables for phase limits. The evenly distributed draw is
common to all phases. A phase with additional nonnegative draw constrains any
phase carrying only that common draw. Identical all-balanced phases need one
bound. When every import device is mapped, the phase bounds also imply the
total charging headroom. For mixed mappings, the aggregate guard uses the
maximum possible AC output from the converters as its relaxation bound. The
independent validator still checks every phase.

Phase estimates use interval forecasts and the configured power limit. Local equipment
and Home Assistant automations retain physical protection. The aggregate
uncontrolled-EV fallback is unavailable where mapped EV work would lose its
phase identity. A configured zero import limit still applies per phase when
grid-connected. Island plans use their independent zero exchange rule.


The installation supplies the physical planning basis. A live app
does not need an injected synthetic/test installation to join its independent
prices, dated contract rules, demand forecast, PV forecast and measured storage
states. Hardware control and physical safety remain in user-owned HA automations.
For the setup sequence and visible controls, use the [user installation guide](../users/installation.md). This reference defines ownership and runtime contracts. It is not a declaration of a stable product release.

A durable physical installation save publishes the new measurement revision
through the existing Home Assistant plan-status watch. The integration reads
its selected entities and sends a fresh capture for that revision. The first
round with usable inputs after the save can start outside the periodic window.
If an older calculation is draining, the recovery worker revalidates the
latest inputs before submitting. One submission consumes this priority.
Startup and ordinary measurement captures keep their existing scheduling rules.

## Initial data preparation and background priority

The planning coordinator owns the foreground work and the first successfully
published plan. A failed or superseded first attempt does not complete this
milestone. A single shared background admission gate allows the domain workers
to coordinate with planning and with each other. The planner never waits for the
optional work gate. Required current measurements, prices and usable forecasts
continue to be admitted when needed for a plan. Optional work starts only while
planning has spare capacity. A running operation completes its current bounded
unit and checks the planning gate again before scheduling another unit.

```mermaid
flowchart TD
  HA[Home Assistant measurements and Recorder] --> INPUT[Live input admission]
  INPUT --> PLAN[Planning coordinator and validated publication]
  PLAN --> GATE[Background work admission]
  GATE --> HIST[Meter history import]
  GATE --> WEATHER[Original weather runs]
  GATE --> MODELS[Model training and historical tests]
  HIST --> ARCHIVE[(Existing domain archives and checkpoints)]
  WEATHER --> ARCHIVE
  MODELS --> ARCHIVE
  HIST --> PROGRESS[Initial preparation status]
  WEATHER --> PROGRESS
  MODELS --> PROGRESS
  PLAN --> PROGRESS
  PROGRESS --> NOTICE[Informational notification]
```

The platform-independent `background_work.py` module defines the shared admission
and progress contract. The planning coordinator owns its instance, while each
domain owns its outstanding work, idempotency, accepted checkpoints and retry
policy. A central scheduler does not duplicate payloads or store a second
queue of measurements. Existing yearly meter requests, individual weather runs
and historical comparison days are natural bounded units. Historical temperature
imports pause between yearly ranges and committed contiguous missing-day requests.
Native model fits
that have already started are allowed to finish, and their immutable inputs and
acceptance checks remain unchanged. Current source and command expiry remain
independent of background priority.

Initial preparation is separate from ongoing daily maintenance. Progress
comes from domain-owned counts of completed and known outstanding work. During
source discovery a denominator may be unknown. Work is complete after acceptance
or an explicitly recorded terminal outcome. Retries and paused work remain
outstanding. Do not average counts across different units or infer elapsed-time
percentages.

Only a newly created unconfigured runtime with no preparation marker or archived
plan uses first-installation copy. Existing archives, including those without a
marker or first plan, use startup checking copy while meaningful work remains.
The durable completion marker stays complete across subsequent restarts.
Each process checks its actual backlog once and clears the notice when complete.
The initial usable forecast milestone uses the same usability predicates as
planning. It disappears after first successful publication and is never part of
restart checking. Ordinary forecast refreshes and actual planning failures have
their own operational paths.

First-installation weather progress counts accepted normalized daily runs. On
restart, the notice shows the cache check without a total while inventory is
unfinished. Once checked, the download count includes only verified missing
originals. Deferred and unusable originals have a separate retry count. A
bounded local scan inventories up to 64 exact query identities and validates their payloads off the event loop, checking
planning priority between reads. Cached runs are delivered before new provider
requests. The existing limit of four remote runs per unit remains. Empty
temperature responses leave initial work pending until usable history is accepted.

The native optimization budget and the parent-process watchdog have separate
purposes. A bounded transport allowance covers cold process startup, native
result delivery and scheduling delays without extending the native solver's
configured budget or relaxing the publication deadline. Changes to this
allowance must also consider EV dispatch lead, fallback, capture/replay bounds
and Supervisor shutdown. Closing a planning coordinator signals both native
child lanes and reaps them before releasing storage. The full primary and
fallback budgets apply during normal rounds, while shutdown stops the children
at their process-poll boundary and does not start a new fallback.

## Hybrid inverter model reduction

Before native presolve, a hybrid inverter can skip the clipping decision when
forecast DC production and the combined configured battery discharge limits
cannot supply the DC power required at the AC export endpoint. The endpoint
comes from the inverter's discharge curve or its fixed-efficiency fallback.
The battery full flag can also be fixed in those intervals when it only
participates in clipping. A calibration charge keeps its full flag because it
also permits a whole-watt request to finish early when the battery reaches
capacity.

An inverter with exactly one battery can share that battery's direction in
intervals with zero forecast DC production. Both conversion directions start
at zero on the fixed or staged curve. The solver leaves the two selectors
independent when the problem includes thermal work or a fully balanced
three-phase import budget. For those cases the additional equality slowed
financial search in the fixed Supervisor regressions. Local DC conservation
and exclusive charge, discharge, import and export constraints still apply.
When forecast production from sources
that cannot be actively curtailed exceeds the combined maximum DC charging
input, the inverter must export to the AC bus. Import would exclude clipping
and leave the fixed PV surplus with no sink. This does not imply export at the
site's grid connection, where the energy can serve other demand. Other
intervals retain the separate direction when PV produces or multiple batteries
share the inverter. Calibration starts, protected holds and release rules
continue to use their existing constraints.

The solver regression suite replays frozen synthetic 48-hour inputs with
negative prices, a hybrid battery, a second solar inverter and optional
hot-water service. The cases compare ordinary and balanced three-phase
connections and include two separately connected three-phase batteries.
Each case must observe a first candidate within 20 seconds and
return an independently validated plan within a 30-second native budget.
The tests report the candidate time and combined model-build and solver time
with `pytest -s tests/app/solver_regression/test_model_performance.py`.
These limits include headroom for shared CI runners.

The performance cases also apply fixed cost ceilings from the ordinary
one-battery reference plans on `v2026.12.5`. To reproduce the reference,
restore each fixture with `synthetic_supervisor_problem`, solve it on that
release with a 120-second limit and the test's financial tolerance, then
recompute the costs of the resulting plan with the independent installation
validator. Imports use the scheduled AC energy and purchase tariff, so negative
prices can make the import total negative. Conversion losses affect scheduled
grid energy and usable ending battery energy. The thermal fixture retains its
required hot-water service when validating feasibility and costs.

| Fixture | Import cost | Export income | Export bonus | Ending battery value | Objective | Test ceiling |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Without heat | -1.8224 | 5.5263 | 0.1560 | 0.5415 | -8.0462 | -7.93 |
| With heat | -2.5671 | 5.6646 | 0.1779 | 0.5535 | -8.9631 | -8.80 |

Subtract export income, bonus and ending battery value from import cost to
reproduce the reference objectives. Both fixtures have zero wear cost and ERE
income. The ceilings allow about 0.12 and 0.16 above the respective references,
within the solver's 0.25 absolute financial tolerance. The related phase and
battery variants must clear the same ceiling and pass their own physical
validation. This leaves room for different valid dispatch while catching a
material loss in plan value.

The mixed-phase performance fixture adds a second hybrid battery and puts a
staged converter on L2 alongside a balanced three-phase inverter. Its 30-second
search covers normal dispatch and one or two planned full-charge holds. The
second battery starts at 2 kWh and can reach 4 kWh at 1.5 kW well inside the
24-hour window. The fixture's phase capacity and separate converters allow
both holds. The tests require a first candidate within 20 seconds and validate
the returned plan and hold count. The build and solver together may take up to
32 seconds, including headroom for native finalization after the search limit.
A valid plan at the financial time limit is
acceptable for these cases. The earlier reference cases still check financial
quality against the ceilings above. A worker replay also checks that the
mixed-phase case delivers all 3 kWh requested by its one-phase EV and that the
returned plan retains its hold.

### Bounded calibration feasibility probe

The planner first reuses a zero-penalty EV incumbent when one already satisfies
the full calibration model. Otherwise it can try the latest permitted hold
start for each scheduled battery in a short feasibility solve when at least one
battery has a choice of start. The probe uses at
most ten seconds and one third of the remaining shared budget. Its model
includes the phase limits and all previously established service priorities.
The provisional starts are released before checking the complete vector
against the native model. A feasible zero penalty proves calibration priority,
so only that penalty bound stays in the financial model. The probe supplies a
complete start plan and the financial search may move the holds to less
expensive quarters. If the short probe cannot prove zero, the planner removes
the temporary lock, restores the previous incumbent and proves the ordinary
calibration objective in the remaining time. For example, two batteries sharing
one converter may have enough time for only one hold.

### Reachable converter and SoC segments

For a staged AC-to-DC curve, the combined battery terminal charge ratings,
adjusted for DC coupling losses, bound the inverter's DC output. For DC-to-AC
conversion, local forecast PV and the combined adjusted battery discharge
ratings bound its DC input. The model retains the segment containing that
bound, with a numerical margin at its endpoint. The clipping test still uses
the original converter endpoint.

Directional SoC limits use the stored energy at each billing segment end.
The model bounds that energy from the measured initial state, the elapsed
duration, terminal ratings and cell efficiencies. It respects the physical
floor even when the initial state is below the configured reserve. The upper
estimate allows a calibration charge to exceed the routine charge ceiling.
Bands outside the reachable interval need no selection variable. At a shared
boundary, both adjacent bands remain eligible. The same calculation includes
shortened intervals and billing splits.

### Mandatory site import

At the common AC bus, each interval compares fixed load with the sum of all
inverters' maximum AC output for that duration. Appliance, EV and thermal
electrical consumption can only increase demand. The grid direction is fixed
to import when fixed load exceeds that upper bound by more than the numerical
margin. At equality or below, the model keeps both grid directions available.
An inverter's local decision to export to the AC bus alone gives no basis
for fixing the site's grid direction.

### Fixed battery ceiling and PV choices

A battery outside active calibration whose routine charge ceiling equals its
physical capacity needs only a capacity bound at each segment end. The
validated initial state and each preceding segment already enforce that bound
at the segment start. Batteries with a lower routine ceiling keep the overflow
choice that permits discharge from an initially higher measured state. Active
calibration keeps its existing constraints and priority search.

A PV source without curtailment permission uses a constant enabled state.
Its used DC energy still obeys forecast availability and the same physical
clipping constraints. The model retains the on/off choice for sources that
accept a curtailment command. An inverter with no attached battery has no
local DC sink for AC imports, so its direction is fixed to export. The AC
export limit and physical saturation rules still apply. The plan extractor
and historical scenario constraints read the same fixed enabled state.

### Direction during protected calibration

When the calibration model already prohibits discharge at the start of an
interval, model construction fixes that battery's direction to the
charge-capable side and bounds discharge at zero. Zero power remains feasible.
The existing control group release rules still apply. The model retains
the direction choices for released intervals, other batteries and scheduled
holds whose timing the solver has yet to select.

## EV solver start

For a single EV with on/off charging, HiGHS can spend up to 10 seconds of the shared planning deadline looking for an early full-charge candidate. The auxiliary model proposes whole quarters and an exact final charging pulse, taking forecast load headroom and the import price into account. It first solves a continuous relaxation, then offers the already integral choices to HiGHS to complete the remaining discrete decisions. The original model keeps all of its choices. An early candidate must reach the requested useful energy and satisfy the original model and its current priority locks.

The helper stops when it has a valid candidate and the ordinary EV proof and price search can use the time left. If the proposed schedule cannot be validated, the existing solver still proves the best achievable service. Multiple EVs and variable-power charging use the existing search path. Debug logs report whether the on/off helper found a candidate and how long it took.

## Periodic battery calibration

Each `InstalledBattery` has opt-in `calibration_enabled` (default false), `calibration_interval_days` (default 14 whole days, configurable range 1–180), and `calibration_hold_hours` (default 3 hours, range 0.25–24). Only an enabled policy adds calibration requirements to planning. The 14-day default is not a fixed interval or the configuration maximum. Disabled defaults are omitted from immutable configuration records to preserve existing hashes. Configuration remains separate from mutable measured progress. The beginner workflow is documented under [periodic battery calibration](../users/installation.md#periodic-battery-calibration).

`installation/calibration.py` owns the active-database ledger. Settings saves reconcile it in the same transaction as the immutable installation and active pointer. Progress is keyed by battery identity and bound to SoC/power sensors, sign interpretation, usable capacity and calibration settings. Unrelated edits preserve it and commit any observations pending between minute checkpoints before marking them durable. Removal, disabling or a changed binding/policy starts a new schedule. Missing, corrupt or mismatched retained progress, including timestamps whose deadlines overflow, blocks calibration rather than inventing successful history. Live measurement admission continues so unavailable-calibration guidance and other measured state remain accessible. Healthy-ledger write failures still fail the observation request. Explicitly disabling clears damaged progress before it can be enabled again.

The first target follows enabling. Subsequent targets follow measured completion in elapsed UTC days. Planning begins 24 hours before the target. Each calculation freezes a 24-hour calibration search starting at its own planning instant. The general installation forecast keeps its existing horizon. An eligible planned hold must finish within that calculation's search. Every feasible hold inside the search has equal timing priority, so the financial stage can choose the charging and hold times. The model omits start choices that fall below full charge even if the battery charges continuously at its own maximum rate from the initial stored energy. This optimistic bound uses charge efficiency and the actual segment durations. Grid and converter constraints still decide which remaining starts are feasible. If no eligible hold fits, the calibration stage can prepare stored energy at the last interval boundary within the search. A moving boundary alone does not invalidate an active calculation.

The app composition passes validated, ordered HA reports through the existing cancellation-draining write worker under the app lock. The installation owner evaluates actual SoC and normalized discharge-positive power before forecast availability is checked. A real 100.0% begins observation of a continuous hold. Captures must remain at least 98.0%, without positive discharge power or a gap exceeding 300 seconds. Missing inputs clear the hold. For explicit `device_sample` provenance, both SoC and power must have `observed_at` between zero and 300 seconds before the capture. A stale sample clears or prevents a hold even when the authenticated capture itself is fresh. Fresh evidence can start a new hold, without erasing a previous completed timestamp. Ordinary `ha_state` and `ha_report` timestamps remain provenance only, so an unchanged current HA value is still usable. This stricter measured-evidence rule belongs to calibration and does not alter generic snapshot capture admission. The wire parser already restricts `device_sample` to a source with `timestamp_attribute`. The installation source generator currently supplies ordinary HA provenance and does not expose a new timestamp editor. Before its first completion, a measured natural full charge immediately starts the same protected hold, even before the required charging window. After measured completion, continuing full captures cannot start a second passive hold. Outside the charging window, observed discharge or SoC below tolerance rearms passive observation. A subsequent measured 100.0% starts it without restricting charging or discharging. The last valid in-hold capture must establish the minimum duration. A measured exit ends the hold at its capture time, while invalid data or a gap ends proven evidence at the last valid capture. Only a qualifying hold updates measured completion. A passive hold remains observable without activating protected controls if the charging window opens during it. An unqualified hold that ends leaves the original deadline in force. The existing protected hold still completes as soon as its minimum is measured. Observation and planning use the same target-relative opening. A passive hold already in progress suppresses the rolling charge search until the passive evidence ends. An interrupted unfinished hold needs a fresh 100% capture. Transitions persist immediately and capture checkpoints persist at most once per minute. Restarted captures must bridge the same freshness limit. Unobserved downtime cannot extend a hold.

`BatteryState.calibration_charge` requests full charging through the existing ordered recovery priority before financial optimization. The same wall-clock solver budget and physical constraints remain in effect. `calibration_hold_until` records the expected hold deadline, but release requires a new measured completion. The solver protects a measured or scheduled hold from discharge. The plan validator checks the solver-selected hold against the battery flow evidence. The forecast returns to ordinary whole-watt dispatch and grid-following eligibility at the first full control interval after the expected hold end. An interval crossing that end retains its fixed calibration command. Scheduled calibration follows reserve recovery and EV service. An unconfirmed scheduled hold remains subject to physical limits and independent plan validation. Existing recovery anchors remain readable for rollback. The current planner derives its search from the planning instant and measures completion through the same ledger. A hold is not released solely because a predicted deadline expires. Completion invalidates the old candidate/commands and permits a fresh normal plan. Future source versions retain these restrictions in the frozen input snapshot.

For cost planning, including contracts with ERE credits, scheduled calibration can reuse the complete feasible incumbent from the final EV service proof. The solver checks that every hold is already selected. It sets only the unused calibration preparation slack to zero and checks all current native bounds, integrality, and rows, including earlier priority locks. A valid exact zero proves the lower bound without a new calibration solve. The original calibration tolerance and cost objective still apply, and the financial result goes through normal independent validation and publication. If the incumbent is absent, invalid or has a missed hold, the ordinary calibration proof uses the remaining shared budget. Consumption planning uses the existing proof route. The bounded comparison without ERE credits can still use any remaining financial search time.

The solver derives a stored-energy floor at each interval boundary for every possible scheduled hold. It uses maximum battery terminal charge and discharge power, battery efficiencies and the complete protected control groups. Before the hold, the floor follows from the energy that can still be added before the battery must be full. During the hold the stored energy stays at capacity. After the hold, the floor follows from the energy the battery could have discharged since the release boundary. Only one start can be selected, so their additional energy requirements above the battery's existing storage floor combine into a single constraint per battery and interval boundary. They tighten the continuous relaxation without removing any physically feasible integer schedule. Shared device and installation limits are still enforced by the existing model.

Near full charge, the battery may saturate before the end of a whole-watt charging interval. Only an actively calibrating battery at its capacity may accept a fractional interval-mean power from the solver. Its proposed charging command rounds upward to the next whole watt, within the configured terminal limit. The physical battery stops accepting charge at full capacity. Billing segments within one control interval share the whole-watt request, while accepted charging stops when capacity is reached. Independent validation recomputes real stored energy, capacity-limited acceptance in each segment and the rounded command bound. It never rounds stored energy above capacity or applies this exception to ordinary dispatch. A forecasted full battery still cannot complete the measured ledger.

The affected central app change is composition only: persist validated observation progress off-loop, invalidate superseded controls after a hold/completion transition, then refresh through the existing live-input owner. Policy and persistence stay under `installation/`. Validation therefore retains app, peer HA, real backend, provisioning and platform acceptance groups. New HA configuration fields are independently bounded at the peer boundary. Existing hardware automation and BMS protections remain authoritative.

## Setup and ownership

Install the HA integration once and connect it to the app. Its Configure flow
and virtual-device configuration link open the app's `/setup` interface. The
integration has no installation, source-selection, battery or PV wizard.

Public onboarding targets Home Assistant 2026.11 or newer. Install the integration
through the built-in Marketplace and the planner through the custom app repository.
The [user installation guide](../users/install.md) covers both channels and their
tested-release prerequisite. Administrator-managed candidates retain the matched
app/integration [installation acceptance route](HAOS-ACCEPTANCE.md).
On HA OS,
Supervisor performs authenticated discovery and connection, while HA ingress
provides browser authentication. No copied address, token or pairing approval is
needed. Standalone containers use local discovery with explicit consent and a
manual networking fallback. The app never installs integration files or needs
writable HA configuration access. All HA data travels through the integration.
The app does not require a HA user token. Internal credentials remain separate
from browser authentication.

The English responsive app wizard collects connection/household settings, solar
properties for the solar sources and batteries detected in Energy, then previews the complete definition before saving.
Confirm aggregate import/export limits in kW. Annual whole-home consumption is estimated from recent complete Energy history, reused from saved settings, or requested in kWh/year only if history is insufficient. These are not inferred from fuse currents or phase allocation. Zero PV
sources and zero batteries are valid. Each battery keeps its own SoC/power
sensors, capacity, limits and standalone/hybrid connection. Existing definitions
open in the same wizard for later editing, preserving stable device identities.
If a save cannot be confirmed, including a lost connection or an HTTP 503,
reload and compare the saved settings before retrying. The app may have stored
the changes before it encountered the error.

The app serves static HTML/CSS/JavaScript without another frontend service. The
shell contains no installation data. Direct standalone access authenticates data
and discovery APIs. The same-origin `POST /setup/sign-in` exchanges the
installation token for a protected browser cookie before page data loads. Only
the exchange sends the Bearer token. Subsequent browser API requests use the
cookie, including when another tab cannot receive a sign-out notification.
Home Assistant ingress and external Bearer clients keep their own credentials.

Both temporary and trusted cookies carry an encrypted browser identity,
credential identity, scope and expiry. OEP uses Fernet with a dedicated key
derived from the installation token. The cookies are HttpOnly and SameSite
Strict, have Path=/, and are Secure for HTTPS or trusted HTTPS forwarding. A
temporary cookie has no browser Max-Age or Expires. **Trust this browser** is
available after opt-in and sets a 400-day Max-Age with renewal on authenticated
use. The browser shows an unencrypted-connection warning when opting in over HTTP. All cookies expire on the server and changing the
installation token invalidates them. Upgrading from a build with the previous
session cookie requires one new sign-in.

The protected API keeps the same-origin check for cookie-authenticated writes.
`POST /setup/sign-out` clears the cookie, invalidates the browser identity and
redirects to the fixed app root. Both cookie scopes share the browser identity.
Changing scope revokes the old credential while preserving the browser
identity. A sign-out carrying the earlier credential therefore also revokes a
replacement cookie already in transit. An anonymous sign-out does not cancel
other browsers' sign-in requests. Same-origin views use storage events or the
broadcast channel to clear sign-in state and prompt for reauthentication while
preserving drafts. The server enforces revocation regardless of whether the
notification arrives.

The private revocation ledger persists across restarts. An unreadable ledger
blocks new browser sessions until app storage is repaired. A point-in-time
restore can roll the ledger or token back. Follow the
[standalone restore procedure](../users/install.md#restoring-standalone-app-data)
to preserve the current token and revocations.
The canonical
[standalone Docker reverse proxy configuration](../users/install.md#home-assistant-container-docker)
requires the TLS-terminating proxy to preserve the public `Host`, forward
`X-Forwarded-Proto: https`, and overwrite client-supplied forwarding headers.
MCP and other Bearer API clients never accept `oep_session` as a Bearer replacement.
HA OS ingress uses the existing HA session instead. Companion/HTTPS reachability and final public distribution retain their
separate acceptance gates. The app never installs the HA integration itself.

The workspace iframe has its initial content URL in the HTML. The browser starts
that document without waiting for workspace navigation scripts. The initial page
uses the registered canonical route for aliases such as `/setup/` and `/consumers`,
preserving its fragment and trusted ingress prefix. Navigation stays
inert until its draft-preserving handlers are attached. Notifications load as an
optional module and cannot hold the initial document or Planning module graph.
A failed notification module shows reload advice while ordinary navigation stays
usable. Optimizer charts render before supplemental comparisons finish.
The shell replays a display-only notification snapshot if it binds after the
content read. A pending content module preserves the last confirmed notices.
Early standalone Connect submissions stay in page memory until the optional
module binds. Credentials never enter the shared display snapshot.
Module binding also starts an authenticated notification read after failed
initial session discovery when Connect has already supplied a token. Unknown
session state without a token preserves pending notices until authentication is
confirmed, rather than reporting recovery during navigation.

Public scripts, styles and fonts use a content-addressed asset namespace and a
one-year immutable browser cache. Relative module imports and font URLs share
that namespace. Each running app freezes the public bytes with their address.
Changed public content receives a new namespace after restart. HTML, session
discovery, unversioned public files and authenticated data retain their existing
cache and authorization boundaries. The versioned route admits only registered
public bytes and never resolves a request path against the filesystem.

The integration pushes bounded sensor identity/name/unit/device metadata and
validated Energy suggestions to `/v1/ha/catalogue` at initialization and after
relevant events. Explicit refresh is handled on the next normal synchronization.
The wizard can reload saved settings/suggestions. No current state values, arbitrary attributes, credentials or full Recorder history are copied into this catalogue. A bounded history summary contains exactly two shared UTC cumulative-sum endpoints for every Energy balance meter, converted by HA to kWh. The endpoints bound the widest common period within the last 365 complete UTC days. It is memory-only setup assistance, not planning evidence. Missing/stale discovery blocks the setup wizard until the integration reconnects. Missing or incomplete Energy preferences show an actionable HA setup message. There is no manual entity-ID or parallel household-balance editor. A transient metadata refresh failure retains the last confirmed Energy membership and does not revoke an otherwise valid plan. Production startup waits for its first Energy discovery. A confirmed membership/balance change blocks incompatible plans immediately.
The authenticated catalogue route retains a dedicated 1 MiB request limit. Complete active discoveries use ordered bounded pages with typed validation and aggregate transfer budgets. There are no entity-count or configured-device cutoffs. See [event-driven discovery and complete transfers](ENERGY-DASHBOARD.md#event-driven-source-discovery) for active watches, temporary editor candidates and freshness confirmation.

For compatibility during upgrades, the app verifies the original transfer
digest from older integrations that still send battery observations, then
discards those observations when publishing the catalogue.

The HA time zone is reused automatically. Every requested field has explanatory help. Sensor dropdowns use only the connected instance, filtered by device class, supported units and cumulative energy state class. Unambiguous detected links are summarized with a change action, not requested again.

For a new standalone battery, the editor initially suggests its largest terminal
power rating as the AC converter rating and uses 96% converter efficiency.
The battery's charge efficiency starts at 98% and its discharge efficiency at 97%.
Confirm the AC rating and converter efficiency, then enter the battery efficiencies
for the DC terminal paths before saving. Setup API requests that omit the
coefficients use those defaults for new batteries
and preserve saved coefficients for existing batteries. Prior stored documents
with omitted coefficients retain their original 95% interpretation.

The integration suggests Energy dashboard meters and only unambiguous matching
power/SoC sensors from the same registered HA device. It does not change Energy
preferences or create measurement helpers. The complete Energy balance supplies household history automatically: import + PV + battery discharge - export - battery charge. Use each channel's end sum minus its start sum over the same common UTC period within the last 365 days. Two genuine endpoints per meter are sufficient. References use Recorder's completed-hour end times. A record's start timestamp is not the time of its cumulative sum. Intermediate rows are not transmitted, and corrections inside the period are included in the net difference. A complete year supplies measured annual consumption, avoiding a recent winter or summer sample when annual history exists. With a shorter period, divide its total by the actual elapsed days and multiply by 365. Label that extrapolation and its possible seasonal bias explicitly. Missing or mismatched references, negative period deltas and non-finite results remain unavailable instead of becoming zero use. A one-UTC-day reference grace keeps a fresh cached year estimate stable across midnight until the next catalogue push. The consumption period itself still cannot exceed 365 days, and normal catalogue freshness checks remain in force. Fewer than seven usable days require a saved annual estimate or a user estimate. Empty history is never zero consumption. The integration first probes only the two year boundaries. If either boundary is unavailable, it searches bounded Recorder history for the widest shared reference period and still forwards only two endpoints per meter. Both measured and extrapolated totals supply the startup scale, not learned-model evidence. Normal detailed demand training remains the separate existing post-save history workflow.

Validate boundary probes and bounded Recorder fallback against representative meter counts and retained history. Drain Recorder before measuring completed read cost. Keep synthetic history generation separate from lookup timing. A timeout waiting for a result does not cancel executing SQL.

The app owns persisted settings and derives the corresponding measurement roles.
Battery roles are `battery.<device_id>.soc` and `.power`. Every configured battery
requires both. An installation without batteries has no mandatory battery source.
Source quantities use W, kWh and percent. Grid import and battery discharge are
positive. Optional inversion applies only to measured power. Commands use whole
discharge-positive watts at the battery DC terminal.

Installation changes use a compare-and-set version, an immutable archived
definition and an atomic active-settings reference. A matching measurement
generation is installed after persistence. Restart re-derives that generation
from authoritative installation settings. The wizard saves installation, demand
and PV proposals through `PUT /v1/setup`. The app validates all three revisions
and the shared links against one current catalogue. Changed definitions retain
their own versions and commit together. Unchanged definitions keep their active
forecasts. The response acknowledges storage and command revocation. Forecast
workers and live planning prepare the next plan separately. If restoring a
committed forecast definition fails, its worker retries from the durable
settings before that domain can supply a forecast again.
The legacy source editor is blocked once installation settings own the roles.

### Saving installation settings

When saved settings change, the acknowledgement confirms the commit and command revocation. Forecast
restoration and the next planning round can finish separately.

```mermaid
sequenceDiagram
    participant Browser
    participant API as Setup API
    participant DB as Database
    participant Planning as Live planning
    participant Forecast as Forecast workers
    Browser->>API: PUT /v1/setup with versions
    API->>API: Validate revisions and shared links
    alt Revisions and links are valid
        API->>DB: Commit changed definitions together
        alt Database write fails
            DB-->>API: Roll back the changed definitions
            API-->>Browser: Report the failed save
        else Commit succeeds
            DB-->>API: Confirm the commit
            API->>Planning: Revoke obsolete commands
            API->>Forecast: Restore changed definitions
            API-->>Browser: Return settings, devices and warnings
            par Forecast restore needs a retry
                Forecast->>DB: Retry from the committed settings
            and Browser lost the acknowledgement
                Browser->>API: Reload and compare before retrying
            end
        end
    else Validation fails
        API-->>Browser: Report the validation error
    end
```

## Confirmed island mode transitions

The island balance has zero grid import and export. Battery forecasts use continuous terminal power outside the existing calibration command model. The independent physical check accepts fractional forecast power and the dispatch projection rounds to whole watts toward zero. The local island controller balances actual generation and demand and retains equipment protection.

If the full horizon is proved infeasible, the planner gets a fresh solver budget to check shorter prefixes at complete control boundaries. The expanded search keeps the longest independently validated, command-mappable prefix it finds. A timed-out solve provides no proof of infeasibility. Plan publication and Home Assistant expiry still follow the ordinary measurement, grid-mode and command validity checks.

The integration watches the optional binary sensor through the existing observation subscription. When `island_mode_inverted` is enabled, the integration reverses the confirmed binary state before it records a transition. Its last confirmed transition timestamp fences the command plan. A read of an unavailable sensor does not replace the last confirmed state. The app preserves original configured limits and uses zero limits for both transfer directions in the frozen island snapshot. Tariff preparation skips export-bonus windows and counters while islanded because no planned energy can be exported. The cycle appliance, EV charge point or thermal configuration owns its start permission. The app freezes enabled permissions by Energy consumer identity when islanded and revokes older island commands when they change. Existing cycle observations and baseline demand remain part of the balance.

With an island sensor configured, the Home Assistant appliance claim service
requires a locally usable plan and includes that plan's identity in the request.
The app compares it with its current plan before consuming the attempt. The
service rechecks the same local authority after the response. If authority was
lost during the request, a matching lease that never reached the automation is
reported as cancelled and not started using the existing feedback contract.
An uncertain claim keeps the normal confirmation and expiry rules. Thermal
work also checks the exact boiler or application permission when a meter is shared.

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant Integration as OEP integration
    participant App as OEP app
    participant Solver as Planner
    HA->>Integration: Confirmed island mode change
    Integration->>Integration: Revoke prior command authority
    Integration->>App: Capture state and transition timestamp
    App->>App: Invalidate prior publication
    App->>Solver: Solve with effective grid limits and current SoC
    Solver-->>App: Candidate or infeasible result
    App-->>Integration: Validated plan with grid transition timestamp
    Integration->>Integration: Accept only for the current confirmed transition
```

## Modules and responsibilities

| Module | Responsibility |
|---|---|
| `installation/model.py` | Immutable physical settings, linked battery states, per-source DC inputs and plain flow records |
| `installation/storage/` | Strict serialization, immutable definitions and active settings pointer |
| `installation/basis.py` | Compose existing cached forecasts and measurements into a physical planning problem |
| `installation/api/` | Authenticated settings/preview API and configured capability catalogue |
| `optimization/adapters/highs/installation_components.py` | Separate grid, PV, battery and inverter native model components |
| `optimization/adapters/highs/installation.py` | Compose those components and existing exact aggregate-export bonuses. Detach results |
| `installation/validation.py` | Independent physical and financial arithmetic, without native solver imports |
| `installation/commands.py` | Convert validated per-device outcomes to complete wire plans |
| `installation/api/setup.py`, `home_assistant/setup_catalogue.py`, `frontend/` and `web/` | App-owned setup, complete preview and responsive wizard |
| `installation/calculation/annual_estimate.py` | Validate compact common-day history and estimate provisional annual household scale |
| HA `setup_history.py` | Read shared UTC start/end sums through Recorder statistics helpers |
| HA `catalogue.py` | Read-only bounded HA sensor metadata and Energy suggestions |
| HA `device_sensors.py` | Reconcile configured virtual entities and expose only current proposed targets |

These extend the existing direct HiGHS adapter and solver lifecycle, not a second
solver backend. Components are stateless. Variables and endpoint bindings belong
to one model context. Cross-scenario binding reuse is rejected. Forecasting,
transport, persistence, physical constraints and settlement do not share native
solver/provider/HA objects.

## Archived battery simulations

Planning submits the original plan ID, a half-open range of complete control quarters and a battery action. The API reads the private archive, starts one bounded worker and returns validated scenario evidence. The worker restores the typed inputs, locks the saved prefix flows and past appliance starts, and constrains battery terminal energy over the selected billing fragments. A fixed whole-watt request is converted per fragment using duration. The remaining solve uses the standard installation model, priorities and original strategy. The response is a transient chart projection, never a new archive entry or a publication request. The original and alternative use the same opening inventory basis for economic comparison. The same Optimizer and Price inputs canvases move into the dialog for comparison and return to Planning when it closes.

```mermaid
sequenceDiagram
    accTitle: Planning battery simulation
    accDescr: Planning reads the original plan, starts a detached worker and compares validated results without writing or publishing a plan.
    participant UI as Planning dialog
    participant App as Authenticated simulation route
    participant Archive as Plan archive
    participant Worker as HiGHS worker
    UI->>App: Original plan ID, quarter range and action
    App->>Archive: Read immutable original evidence
    Archive-->>App: Frozen inputs and original flows
    App->>Worker: Fix prefix and apply scenario constraints
    Worker->>Worker: Solve remaining horizon and validate independently
    Worker-->>App: Status and optional chart projection
    App-->>UI: Transient result for the original plan ID
```

The replay keeps the grid connection and device phase assignments from the
original plan. An archive without phase fields retains its aggregate limits.

## AC/DC model

Each converter has a local DC bus behind the shared household AC bus. PV retains
canonical available DC per source. Each battery retains its own internal energy,
reserve, terminal ratings, cell efficiencies and optional wear rate per internal
kWh discharged. The rate defaults to zero and does not scale with capacity.
An optional battery `dc_efficiency` describes DC-bus-to-terminal conversion in
both directions, default one. It is separate from cell and AC-inverter losses.

For one inverter and interval, all quantities below are kWh:

`PV_used + sum(battery_discharge * dc_efficiency) + AC_import * inverter_efficiency`

`= sum(battery_charge / dc_efficiency) + AC_export / inverter_efficiency`

When a direction has an inverter efficiency curve, the solver uses ordered
segment increments to interpolate AC and DC energy from the same progress
through the curve. A segment can contribute only after all preceding segments
are full. A fixed efficiency or a collinear curve uses a direct linear
conversion. Directional battery power limits use ordered thresholds to select
one state-of-charge band at the interval endpoint. At a shared boundary the
solver can use either adjacent band's cap, consistent with independent plan
validation. These formulations keep the configured curves and power limits in
the model during reserve recovery and later planning stages.

Direct PV-to-battery flow remains on that local DC bus. It consumes no AC
throughput and incurs no artificial AC round trip. Standalone PV and storage
cross their own converters. Multiple hybrids retain their own local connections.
The grid balance joins all converter AC ports and household demand, enforcing
the aggregate connection ratings. Opposite grid flows and opposite flows on
one converter are mutually exclusive. Different converters may exchange energy
through the common AC bus.

Curtailment permission exposes an on/off proposal per PV source. Without that
permission a source remains enabled, including at negative export prices.
Physical clipping is separate: reduced enabled-source production requires a
saturated converter AC output and, for each connected battery, full storage or
its maximum charging rate. The planner therefore cannot invent a free PV shutdown
by calling it clipping. Tests distinguish full, partially full and empty storage.

A configured export cap does not imply that fixed PV can be proportionally
limited by equipment. If that cap is below the combined fixed-PV inverter AC
ratings, the API reports `fixed_pv_export_limit` and HA issues an actionable
warning. Sunny intervals may then be infeasible when load/storage cannot absorb
the excess. This conservative warning does not claim every interval is
infeasible. Confirm equipment ratings and on/off permissions. Automatic local
export limitation is not silently assumed, including with a zero export cap.

The Installation **Allow grid feed-in** control is a presentation of the existing
`export_limit_w` invariant, not a second policy flag. New installations start with
the control enabled. Disabling it saves zero through the existing authenticated
setup route. A saved zero reloads as disabled. Re-enabling after reload requires
confirmation of the allowed limit. Unsaved toggles preserve the draft positive
value, while Cancel restores persisted settings. Versioned configuration, the
compiled `grid_export_limit_w`, plan validation, references and historical Savings
continue to use the same numeric limit. No solver constraint or curtailment
permission is bypassed. At zero export, battery output can serve local consumption
but cannot leave the installation. An infeasible fixed-PV surplus remains
infeasible rather than triggering an export fallback or fabricated clipping.
The unmanaged self-consumption reference retains its existing independent
dispatch. It does not acquire optimizer shutdown behavior. It either respects
the same export cap or reports the counterfactual unavailable.

The installation guide shows 230 V examples for three-phase 25 A (17.25 kW)
and single-phase 35 A (8.05 kW). The setup suggestion assumes power factor 1.
Physical protection and operator limits remain authoritative. HA source identities and the explicit
measured-versus-extrapolated annual-consumption evidence remain in the Home
Assistant area instead of repeated connection-summary paragraphs.

Battery power is an integer variable in the solver, not rounded after solving.
Finer billing segments of one control interval retain equal battery terminal
power and equal PV enable commands. The independent validator checks every bus,
conversion, battery energy transition, rating, reserve, control group, clipping
condition and whole-watt target. It independently settles chronological bonus
quota/counters and all financial totals before publication.

## First live calculation after startup

Live input admission uses the current installation revision and freshly received
required measurements. The planning basis needs usable consumption and price
coverage and solar coverage where applicable. Device preparation must succeed.
OEP rechecks the measurement and basis expiry after that preparation before
submitting the snapshot. The normal scheduling rules apply. OEP validates the
result before publishing it, and Home Assistant separately acknowledges the exact
current plan ID. The Planning status reads the current command authority and
shows a timeout stage when the worker or stop reason supplies one.

While the first submitted calculation is queued or running, the demand and solar
workers defer new refreshes of forecasts that remain usable. A missing or
unusable forecast can still be built. Work already admitted can finish. Refreshes
resume on their normal cadence as soon as the first round exits, including on
failure or cancellation. There is no fixed start delay or dependency on training
completion. This reduces avoidable competition with the solver during startup.
Its effect on runtime depends on the inputs and host load.

## Solver worker timeout evidence

Live replanning can offer a sparse HiGHS start from the last published plan while
that plan is still current. It matches complete interval boundaries, price and
energy inputs including production per PV source, the installation and work
revisions, and the battery identity.
Only the charge or discharge direction is suggested. The current model owns all
bounds and independently validates its result. Missing or rejected hints leave
the solver on its ordinary cold path. The EV fallback uses its own cold start.
An armed local failure capture preserves the exact primary hints for replay
and records the separate cold settings for the fallback lane.

The live solver worker reports phase changes before it returns the final result.
If the parent reaches its existing deadline first, calculation details retain
the last report and whether HiGHS reported a feasible candidate during financial
search after service priorities. This distinguishes a worker still proving
service from one already searching for costs, building a result, or returning
it. A report during result assembly and result return also carries a candidate
observation if the native result or completed plan supplied that evidence.

If all planning priorities are proved but the native budget expires before
financial search begins, the solver can return its complete retained solution as
feasible with a time-limit stop. It checks every final model row, column bound and
integer choice, including the proved priority locks. The ordinary publication
path still checks physical and financial validity and input freshness. Financial
optimality and a financial bound are unavailable for this path.

For cost planning without scheduled calibration or a monthly-peak lock, the
solver also reoffers the final proved EV incumbent when the financial search
begins. The check runs inside the native process and verifies the complete vector
against the current column count, finite values, column bounds, integrality and
every current native row, including the EV priority locks. A valid vector is
only a starting point. A missing or rejected vector leaves the ordinary
financial search untouched. The direct EV financial hint does not apply to
consumption planning, non-EV plans, scheduled calibration or a monthly-peak
priority. The configured objective, optimality tolerance, shared deadline and
independent plan validation remain authoritative. After seed handling, the
worker reapplies only the remaining shared deadline and takes the existing
deadline fallback when it has expired. The search continues optimizing after the
first candidate.

For cost planning, when a monthly-peak priority follows EV service, the solver
prefers an already valid native start and otherwise offers the latest proved
service candidate before adding peak variables or rows. That check covers
current native shape, finite values, bounds, integrality and all final EV,
calibration and earlier priority locks. Monthly peak derives its extra column
from the flows and optimizes within the existing peak budget. Only its valid
peak candidate is then used by financial search. The older EV vector is never
offered directly to the expanded financial model, and a valid calibration
candidate remains leading. Consumption planning and unrelated priority routes
stay unchanged. A cost plan without EV work keeps its existing route, except
that a proved scheduled-calibration candidate can seed monthly peak through the
same shared validation.

The parent waits under one absolute deadline and treats these reports as
diagnostics. Only a final plan that passes the independent checks can publish.

### Local replay of a solve

An administrator with a shell inside the app container can create the empty
file `capture-next-solve` in the configured data directory for the next native
solve, including a success. Use `capture-next-solver-failure` in the same
directory to skip successful controlled solves.
If both markers exist, the general marker takes the next solve and the
failure-only marker stays armed for a subsequent failure.
OEP consumes the matching marker and atomically replaces the existing
`solver-failure.json` with one owner-readable case, capped at 4 MiB.
The record contains the exact
compiled primary solver problem, build, strategy, budgets and stop reason. For
an eligible EV stop it also contains the actual conservative base problem and
its stop reason. The marker is one-shot. The captured file remains until
deleted or replaced by another explicitly requested capture.

To repeat the primary solve, run the replay command from the configured data
directory inside the same app container. The default directory is `/data`.
Add `--base` to repeat the conservative lane when present.

```console
cd /data
python -m open_energy_planner.runtime.diagnostics.solver_replay solver-failure.json
```

Replay checks the build identity, bounds the input and worker runtime, and uses
the original strategy and solver budget. It validates any returned plan and
logs the result status. It never writes an active plan or sends commands. The
capture contains private forecast and device inputs. Keep it on the local
Home Assistant host and remove it when finished. The read-only MCP tool
`get_solver_capture` reads recorded solver status, timings, budgets and
fallback evidence by an ID from `get_planning_performance`. Historical
evidence follows Planning Performance's 14-day retention. The replay file
matches only when that calculation and the file share the same opaque
capture ID. Without a calculation ID the tool reports the newest local
capture, including older files created before that link existed. That
status includes the file modification time, build compatibility, budgets
and known stop reasons. For a matching build, the tool gives the local
command for each captured lane. Run it from the configured data directory
inside the OEP app container. For another build, use the app build that
produced the capture. The command
checks the typed inputs before running the solver.

The raw capture stays on the Home Assistant host unless an administrator
enables exact input sharing. It is not part of the normal archive. Solver
timings and timeout outcomes can vary with CPU load even when the input is
identical.

During the financial search, HiGHS reports its first feasible incumbent and
subsequent objective improvements. The worker detaches those plans and passes
the latest complete candidate to the parent process. Bound-only updates remain
ordinary telemetry. The candidate slot is in memory and scoped to one solve.

If the worker times out, the parent can return the latest complete candidate as
a feasible, time-limited result. It still needs normal independent validation
and a current publication interval. An earlier service phase, a cancellation,
or a timeout before the first complete checkpoint cannot use this recovery.

#### Download a private capture

A Home Assistant administrator turns on **Share exact solver inputs via MCP**
in **Access**, below the HTTPS connection details. The shipped Supervisor
panel required administrator consent for the older OAuth connections too.
The first enablement records separate historical evidence on compatible
existing grants with a valid refresh lifetime. Refresh retains that evidence
only for the same grant. It records no guessed consent time. A later grant
with missing or invalid evidence keeps ordinary read access, but cannot export.
New grants require administrator evidence and a recorded consent time.
OEP checks the current grant and switch around each raw read and checks for
expiry, refresh, revocation or a policy change again before preparing the
response. Disconnect OAuth clients in **Access** to revoke their existing access.

From the downloading HTTPS OAuth client, get the exact `capture_id` using
`get_solver_capture`. Call `get_solver_capture_export` with it to obtain the
exact build, byte size, SHA-256 and number of chunks. Call
`read_solver_capture_chunk` with that capture ID, manifest `sha256`, and each
zero-based `index` as a decimal string. Decode the returned
`base64` fields in order. A chunk carries up to 12 KiB of raw input to leave
room for the MCP JSON envelope on constrained clients. The local capture
limit remains 4 MiB.

If your OAuth client can make its current bearer available to local automation,
run the provided downloader with that token set privately in
`OEP_MCP_ACCESS_TOKEN`. A client with a managed OAuth session can call the
two tools directly and produce the verified file from their responses.

```console
python script/app/download_solver_capture.py https://ha.example/api/open_energy_planner/mcp CAPTURE_ID solver-failure.json
```

Use the exact original OEP app image identified by the manifest. Run it
without network access and provide the verified file through a read-only mount.
Supply `--base` after the replay path to replay the recorded fallback lane.

```console
docker run --rm --network none --mount type=bind,source=/local/solver-failure.json,target=/capture/solver-failure.json,readonly --entrypoint python OEP_IMAGE -m open_energy_planner.runtime.diagnostics.solver_replay /capture/solver-failure.json
```

Turning sharing off or disconnecting OAuth clients prevents additional reads.
Keep previously downloaded bytes in
private storage and delete them when the investigation is finished.

## Forecasts, provenance and commands

The basis compiler uses the existing cached demand and physical PV predictions,
and requires their current configuration, time coverage and location to match.
It clips a partial current interval at now and uses only common future coverage.
Interior gaps remain errors. Price/contract projection scales every per-source
PV quantity when billing boundaries split intervals. Original forecast and
configuration versions remain in archived planning input. Neither active learned
models nor historical plans are silently recomputed by this change.

All executable plans use wire schema 3. Each step includes `grid_control_mode`,
either `zero_grid` or `inactive`, and the same configured device/kind set
throughout the plan. The integration checks the catalogue and requires a battery
with objective `follow_grid_target` exactly when the grid mode is `zero_grid`. The Grid
control target is 0 W for that mode. During `inactive`, the Grid power entity
shows the expected net AC watts in the current physical interval. The Optimizer
strip reads the selected plan's mode directly. Synthetic development planning
uses the same installation model and wire contract.

Each battery gets its own command and virtual power target. The execution
projection includes the objective, charging source, discharge destination and
planned DC limits. Fixed permissions reflect the validated per-battery energy
routes. Dynamic grid following permits only local correction. Charge-only
surplus following keeps the admitted charge ceiling without granting grid
charging or discharge. The integration publishes the executable values together
with the active plan window. Only controllable PV sources get
an enabled-target entity. Configured devices remain visible before a plan exists,
with unavailable command values. Pause, expiry and core input failure revoke
targets. Zero is a valid planned exchange. Withdrawing a capability removes the
entity and an empty virtual device, and produces an actionable notification to
check automations. Stable retained device IDs preserve existing entity identities.
HA automations translate these proposals to actual equipment. No driver or
automation generation is included.

The authenticated local API adds `GET/PUT /v1/installation` and read-only
`POST /v1/installation/preview`. Settings reject unknown fields and contradictory
converter copies/links. Current settings, issues and the capability catalogue
are included in `/v1/snapshot`. Responses carrying whole multi-device plans have
a bounded 4 MiB client limit. Ordinary settings/history endpoints retain their
existing smaller bounds. No API key, MQTT broker or direct HA database access is
added.

## Remaining product boundaries

- Users still configure the existing contract rules and market area. The full
  built-in contract/region/discovery UI remains separate work. Production price
  retrieval uses the existing app composition (`--market-area`). Tests substitute
  only external normalized prices/weather, never the physical installation basis.
- Learned-model promotion requires independent chronological decision evidence.
  [Both strategies](CONSUMPTION-STRATEGY.md) and [measured savings](SAVINGS.md)
  use the configured installation. [Automatic bounded-average terminal valuation](TERMINAL-VALUATION.md)
  remains separate from grid cash and wear and retains method/window/rate/volume evidence.
  These calculations do not establish forecast superiority or complete release admission.
- Measured energy below reserve remains usable without clamping. Optional
  [immediate reserve recovery](RESERVE-RECOVERY.md) precedes financial optimization
  within all physical limits. Further discharge below reserve is forbidden.
- Installation settings and historical plans use the active SQLAlchemy database
  with SQLite, PostgreSQL, MariaDB and MySQL contracts and backend transfer tests.
  Production backup/restore, deployment storage sizing and lossless compaction
  remain separate acceptance work.
- Phase protection and fast zero-grid physical regulation remain outside this
  planner. The app wizard is exercised in desktop/mobile Chromium against
  actual app APIs and stores. Actual HA tests cover discovery, history and device
  projection. No physical-device verification is claimed. ARM and distributable release packaging remain separate gates.

Use the [coverage contracts](../../design/TEST-COVERAGE.md) and maintained installation, HA and browser suites to validate changes. Record each execution result in its CI run or PR.


## Test against your own Home Assistant instance

Use the [real Supervisor developer environment](DEVELOPER-ENVIRONMENT.md) for development and automated acceptance. Product releases retain the optional [Home Assistant installation guide](HAOS-ACCEPTANCE.md). Supervisor establishes the connection and HA ingress opens the app without copied addresses or tokens. The integration reads Energy configuration, suitable entities and history. The app owns the setup wizard. Do not overwrite existing Energy preferences to make a test pass.

For standalone Container installations, use the authenticated discovery flow described in [connection discovery](AUTOMATIC-PAIRING.md). The former manual HTTP/token recipe is superseded. The Docker developer environment runs actual Supervisor with simulated measurements. It is not full HAOS hardware evidence.

Neither setup nor integration calls physical equipment services. Leave physical automations disconnected when inspecting plans. Configure required price/contract inputs before expecting a live plan. Missing product inputs must not be replaced by unlabelled synthetic data.

## Energy configuration and missing evidence

The HA Energy dashboard is authoritative for configured grid, PV and battery channels. Discovery retains these identities even when an entity has no current state or Recorder has no history. A structurally complete dashboard opens the wizard. It does not prove that measurements are usable. Unit/type checks run separately during preview and live observation. No history means a startup estimate is requested, not that the grid/PV disappear. An absent Energy battery creates no battery or SoC requirement.

Grid and battery power use Energy's normalized `stat_rate` first, including HA's generated net-power sensor for inverted or combined measurements. Legacy grid `power` entries and direct `power_config.stat_rate` are supported. Only when Energy contains no power selection does discovery look for an unambiguous sensor on the same physical device. It never chooses an unrelated sensor solely because its unit is W. OEP command sensors are excluded from measurement choices. For an installation with configured tariff counters but no instantaneous power selection, configure the intended power sensor in Energy. Do not infer that counter configuration establishes a power measurement.

The wizard displays the detected source counts separately from history availability and preserves configured sensor IDs in selectors when their live metadata is missing. Such a source is marked missing/incompatible. Preview cannot save a mistyped household balance.

Sources removed from Energy are automatically excluded and archived in a new active settings revision. No manual row removal or restoration is required. Configured sources whose live sensor metadata is temporarily missing remain visible with their Energy identity and a missing/incompatible indication. This is distinct from membership removal. Historical settings and plans remain preserved.


## Authoritative membership and device properties

Add/remove solar sources and storage in Home Assistant Settings > Dashboards > Energy only. The app has no independent add/remove buttons or Energy-meter reassignment selector. Refreshing Energy discovery automatically updates its source rows and live virtual-device catalogue. Existing matched meter identities retain device IDs and physical settings. New meter identities receive stable pending devices (`Setup status: setup_required`). Confirm missing ratings/SoC/power/topology in the app, then save. Ratings are never fabricated from an Energy meter or its history. Source removal automatically archives reconciled solar/storage settings and updates the household balance, without deleting old plans or immutable settings. No confirmation or manual row removal is needed. New sources still require missing ratings/bindings. The planner waits rather than using a partial installation.

New plans and publication require matching Energy solar/storage membership and the complete current household balance. Changes invalidate incompatible commands immediately when discovery arrives. Source/settings API writes cannot bypass the membership check. Integration discovery normally refreshes every five minutes, or on a requested setup refresh. All commands remain unavailable until the reconciled settings and ordinary live inputs are usable. Ordinary sensor-value updates are not membership changes and retain the anti-starvation behavior.

Grid, PV and battery devices expose separate read-only diagnostic sensors for relevant confirmed settings: grid import/export limits. Battery usable capacity, charge/discharge power limits, minimum SoC, efficiencies, wear cost and grid-following permission. PV panel capacity, orientation, tilt and curtailment permission. Inverter AC limit, efficiency and hybrid connection. Selected measurement bindings are separate text sensors. Each property has a stable entity ID and its own meaningful unit (W, kWh, percent, degrees). Stored fractional efficiencies are presented as percent. Permissions are read-only yes/no enum sensors, never switches that could modify the model. The `wear_cost_per_kwh` property is in contract currency per internal kWh discharged, without assuming EUR. Its diagnostic sensor states that basis explicitly. Charging is not charged again, and capacity does not scale the rate.

Settings remain readable without a valid plan and describe last confirmed settings, not measured performance. They have no measurement state class and are not energy counters. New or changed values update existing entities without recreation. A Setup status sensor distinguishes `configured` from `setup_required`. It links the Energy meter and does not bundle property values into attributes. Fixed PV has settings sensors but no Enabled target. Missing required configuration produces an actionable HA notification. Only withdrawing an actual command capability triggers the automation-impact notification.


## Readable state labels

The integration keeps canonical lower-case state codes (`not_ready`, `fixed_power`, `setup_required`) unchanged for API consumers, templates, automations and history. Human-readable labels belong to Home Assistant's native entity translations: enum sensors declare a `translation_key` and options. `strings.json` and `translations/en.json` provide explicit English state labels such as **Not ready**, **Fixed power** and **Setup required**. This applies to EMS status, grid/battery control modes, solar enabled targets, setup status and yes/no configuration permissions. Home Assistant owns **Unknown** and **Unavailable**.

Use explicit UI text rather than a Python `replace`/capitalization helper. Labels can evolve independently of public state codes, preserve meaningful wording/acronyms and use HA's existing translation infrastructure without a second formatter. Source/runtime translations must agree and tests must cover every declared option. Do not format sensor IDs, user names, free-text configuration, raw diagnostic attributes or protocol values. Developer Tools, templates and the REST API intentionally show the raw codes. Supported HA views render the labels. No entity ID or unique ID changes and no data migration are required.

## Active plan time

The EMS device exposes **Active plan generated at**, a read-only diagnostic timestamp sensor with the active plan ID as an attribute. It uses the accepted plan's original `generated_at`, never the last poll, state update or start of a schedule step. Home Assistant displays the timestamp in the user's local time zone. A newly accepted plan updates this sensor even when power/mode commands remain identical. Disconnection preserves the timestamp while the cached plan remains executable. Pause, expiry, missing coverage or revocation makes it unavailable. A retained historical plan is not presented as current execution. This identifies the plan behind virtual commands, not proof that physical automations executed them.

## Permanent native test sources

The test fixture reads both legacy grid-power selection and the Energy dashboard's nested `power_config`. On cold start, a selected power sensor without live metadata is recreated as a simulated W measurement. Existing W/kW metadata is retained. This fallback belongs only to the simulation fixture, not production source discovery or measurement validation.

The existing-source simulation fixture permanently adds a second PV source and one simulated battery if absent, retaining existing grid/PV identities, other Energy preferences and older history. New sensors are registered under labelled simulated devices. SoC/power are discovered by the same-device rule. The fixture seeds at least 32 recent days on all balance channels through Recorder, including nonzero solar/charge/discharge history. Daily battery charging at midday and discharging in the evening is included in the conserved grid/household balance. Restart/reload preserves IDs, anchor and baselines. Fixture schema changes reseed only the explicit synthetic interval. No physical service is called. This overlay is restricted to the dedicated test VM, never the product image.

## Reserve recovery

[Reserve recovery](RESERVE-RECOVERY.md) describes the app-owned per-battery policy,
lexicographic native stages, diagnostic statuses, immutable evidence and regression proof.
