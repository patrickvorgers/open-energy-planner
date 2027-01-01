# EV charging

## Vehicle capability and charge point wiring

The vehicle defines whether single-phase or three-phase charging is supported.
The charge point separately owns its optional installation phase. A three-phase
vehicle uses its single-phase curve at a single-phase charge point or on a
single-phase connection. A single-phase vehicle on a three-phase charger draws
on L1. Only a three-phase vehicle on a three-phase point and connection draws
equally across all three phases. The configured ratings bound the effective
power. The configured vehicle and charge point limits must reflect the power
that can actually be commanded. Fixed-power chargers are admitted only when
that full power fits the installation limits. When the request cannot fit on
its phase, mapped battery AC charging remains blocked until the originally
requested EV energy has been delivered. HiGHS links that release to completed EV
energy using the existing converter direction variable. A meter interval not
split by a new reading uses the connection phase count at its previous meter
checkpoint.
A known single-phase circuit still constrains planning when vehicle capability
is missing. A three-phase point on a three-phase connection needs vehicle
capability to determine the distribution. Unknown wiring retains aggregate
limits. The editor shows no effective phase curve until both the circuit and
vehicle capability determine it. The charge point editor previews effective
phase counts as the wiring draft changes. The vehicle editor owns and displays
the applicable efficiency curve. The charge point editor displays the Energy
and power source entity IDs as read-only values. Source ownership stays with
Home Assistant Energy.


## Ownership and setup

The app owns settings, charging-loss assumptions, departure calculation, durable
intent and joint optimization. The integration reads HA state and exposes virtual
controls. Physical actions belong to user-owned HA automations. Configure an
automation that reads charging permission and requested power and calls immediate
charge and stop actions. Neither app nor integration calls a vehicle vendor.

The existing pinned-TLS HA connection carries EV observations, explicit vehicle
assignments and charging/departure intent. Its peer credential cannot read admin
archives or change vehicle/charge-point configuration. Those settings remain in
the authenticated app UI.

**Settings > Appliances > EV charging** separates vehicles from charge points.
This shares the Appliances category navigation with consumption/cycle devices
and electric boilers. Dirty settings block category changes. Existing versioned
configuration APIs, save safeguards, identities and stored values are retained.
Removing the only allowed vehicle of a charge point is blocked without changing
the draft. The message identifies dependent charge points. Edit their allowed
vehicles or remove those points first. Other vehicle removals delete the removed
vehicle's ID from each charge point's allowed-vehicle list. Charge-point IDs and
all other settings remain unchanged. Server-side validation remains authoritative.
**Energy > EV charging** separates physical sessions, complete charging requests
and retained request history. `POST /v1/ev/requests` creates or atomically edits
a request. `POST /v1/ev/cancel` cancels its current identity and recurrence.
The page prefills saved vehicle defaults but never changes them. Failed writes
retain the complete draft. Evidence refresh preserves it. An unchanged local
departure retains its original offset and seconds, including the second autumn
clock-fold occurrence. Only a changed value is converted through HA's timezone.
The bounded first implementation supports sixteen vehicle records and four points. Multiple cars
may use one point. Stable opaque IDs identify records. The HA device name names
a vehicle. Without a device name, the integration title supplies the name, with
the source name retained when no config entry exists. Charge points retain their
Energy source names. Vehicle selection starts with the integration type, then an
optional account/config-entry choice when several instances exist, then the
eligible device and percentage SoC source. A new vehicle always requires an
explicit integration type, even when only one is available. Below that level,
exactly one suitable account, device or SoC source is automatic. Ambiguity remains
explicit at every level. Service devices and devices
without a compatible SoC source are excluded. Sources without a registered device
use an explicit no-device group. Automatic choices are drafts until Save. Parent
changes clear incompatible draft sources, while matching choices, metadata refresh
and Cancel retain their existing boundaries. Charge points use the shared
Energy-device chooser before the typed configuration draft is created. The
Energy display name identifies the choice visually. Its `entity_id` and explicit
`power_entity` link supply the measurement pair, including meters without a
device registry entry. There are no device or integration prerequisites.
The selected Energy device's meter and power link are read-only in the editor.
Missing power links require correction in Home Assistant Energy before Save.
Refresh adopts that authoritative power binding while retaining other drafts.
The configuration boundary rejects missing links and manual power overrides.
Changing or removing the Energy power link withdraws scheduling eligibility until
the measurement pair is confirmed again. Physical connection is never inferred.
Vehicle recognition follows the [identity rules](#identity-and-departures).
Refresh also rereads current Energy consumer options without
replacing the configuration draft or saved version. Missing Energy meters remain
visible as unavailable and server-side membership validation rejects them.

The chooser excludes already assigned consumption devices, charge points and
boilers by meter identity. The shared source-ownership admission checks all
configuration writes under the settings lock before mutation. Edits retain an
existing assignment only when both the appliance ID and meter match. Cycles
cannot claim a specialized meter, and generic selection writes must retain the
forecast membership required by configured charge points and boilers.
Resolved vehicle filters remain pinned across refresh. Missing parents stay visible
as unavailable choices, preserving the original sensor until an explicit replacement.
Explicit source requests are served from the authenticated snapshot before observation
uploads or optional history reads. A failure in those unrelated transfers does not
prevent vehicle or connection sources from becoming selectable. Known plan
invalidations revoke commands before the source transfer starts.
The HA connection checks snapshots against its configured installation identity.
An obsolete entry at a reused app address withdraws commands and cannot publish
source pages or other mutations to the replacement installation. This prevents
two entries from mixing pages for one chooser request. The connection remains
bound until the current app is verified through the
[trusted pairing flow](AUTOMATIC-PAIRING.md#installation-replacement).
A fresh snapshot from the original installation can recover the connection.
Replies started before a detected mismatch cannot clear that failure or confirm
an operation. Recovery requires a snapshot requested after the latest mismatch.

The thin HA catalogue adapter projects `integration_domain` and the loaded
manifest's `integration_display_name` separately from `integration_id` and its
configured `integration_name`. A registry-only platform can supply its explicit
type when no manifest is loaded. `device_entry_type: service` carries HA's actual
service classification. These optional, bounded string fields are validated at
catalogue admission and transferred through the existing complete chooser path.
Provider options, credentials and current measurements are not forwarded. The
catalogue is temporary memory. This adds no storage format or migration layer.
Device, type and account filters remain editor state, never saved source identities.
Each vehicle links its own percentage SoC sensor, usable capacity
in kWh and maximum AC power in W. Capacity is usable energy, not gross pack size.
It also has default target SoC and departure clock, used for manual requests and
automatic requests on recognized arrivals. Optional per-car plugged-in, charging
and location sources improve recognition. Location contributes only Home/Away
and original sample time. Coordinates and zone names are never sent to the app.

Each point links its Energy Dashboard consumption meter, measured AC power and
vehicle-connected binary sensor. Its minimum/maximum active power and capability
are explicit: **Measurement only**, **On/off at fixed power** or **Variable power**.
The lower of vehicle/point maxima applies. For on/off control, this is the fixed
active rate for that assigned car. For variable power, a vehicle is excluded from
planning when its maximum is below the point's minimum. An 11-kW on/off point
therefore admits both a 3.68-kW one-phase car
and an 11-kW three-phase car with independently configured vehicle limits.
This is aggregate AC power modeling, not phase balancing or hardware protection.
Off remains available. The meter cannot
also be a shiftable cycle appliance or overlap another selected Energy consumer.
The app selects each charger's individual forecast automatically. Missing
component forecasts block replacement of its household contribution. They never
cause double counting or silently remove expected load.
Removing a point's consumer from Energy withdraws its EV scheduling eligibility
and marks the missing dashboard source. Restore or correct that source in Home
Assistant. Saved intent and historical evidence remain available.

## Identity and departures

A connected sensor proves presence. The app resolves identity from configured
allowed cars, fresh per-car plug/charging/Home signals, physically compatible
power limits, the same connection's retained identity and a unique planned
request. One allowed car needs no optional sources. Low power never identifies
the smaller car. Power above a car's maximum plus the larger of 200 W or 10%
excludes it. Signals older than five minutes are unknown. Fresh unplugged or
Away signals exclude a candidate. A unique positive plug/charging signal takes
precedence over retained or planned expectation. Missing signals do not erase
the same session's identity. Multiple fresh positive candidates remain unknown,
even when one was previously assigned. Competing unresolved candidates remain unknown
without asking the user. Concurrent points cannot own the same car.

Every identity is bound to a physical connection nonce. Disconnect, unknown
connection or an integration restart creates a new nonce. Old assignments do
not transfer to it. A unique planned request may infer the expected car on the
new nonce and is labelled as an expectation. Manual native assignment remains
available as an override, but is not required for autonomous recognition.
Measurement-only points never create automatic charging requests.

The request card projects each saved version against EV evidence from the active
calculation and current published plan. An EV-free fallback or a plan that used
an earlier version does not confirm inclusion. Planning activity and availability
events refresh the card status independently of request edits and history.

Native vehicle buttons are **Plan charging request** and **Cancel charging request**.
The former creates a one-off request from defaults. Target, departure date and
time controls edit an existing request and are unavailable without one.
A connected, recognized car without an active request gets one automatic
one-off request from its saved target and next HA-local departure. The stable
request identity derives from the session nonce and car. Its session checkpoint
prevents polling, temporary recognition loss, unrelated configuration edits or
app restart from recreating a cancelled or completed request on that nonce.
Guards are kept per car so another car can still receive its own request.
Reports captured before departure retain eligible completion evidence even
when received just after departure. That request is linked to the captured
connection before completion or expiration, preventing a second automatic
request on the same nonce. Current recognition still evaluates the five-minute
signal limit at receipt time. Capture-time recognition is used only for historical
completion and never replaces the current identity or permission decision.
Genuinely overdue requests expire before a new arrival chooses a request. A current
request is reused, including an explicitly submitted replacement. Each plan recalculates useful energy from the
best available labelled SoC:

`max(0, request.target_soc - actual_soc) / 100 * usable_capacity_kwh`

### Request lifecycle and automation actions

The app owns one active request per vehicle. A stable caller-supplied UUID
`request_id` makes creation retries idempotent, even after cancellation or restart.
Editing uses `expected_version` from the projected `charging_request.version`,
even when all submitted values equal the saved values.
Cancelling requires that version and `vehicle_id`. Reusing a cancelled creation
ID never revives it. An exact UUID and creation-fingerprint retry also remains
unchanged after vehicle removal. New requests and edits still require a configured
vehicle. All outcomes remain in history. Removing a vehicle cancels
its active request and retains history. Defaults and historical demand alone
never create work. Automatic arrival requests require fresh recognized physical
connection evidence and the installation timezone.

### Last-known SoC and measured charging energy

The app retains the last genuine SoC anchor in the active database even when it
is years old or the source is temporarily unavailable. An original provider
sample attribute takes precedence over HA republication time. Explicit configured
attributes take precedence over autodetection of `Last updated`, `sampled_at`,
`sample_time` and `last_updated`. Trackers also recognize `position_updated_at`.
An unchanged value with only a new HA report time does not reset the anchor.
A changed value or newer original device sample replaces it.

Only cumulative AC meter deltas attributable to the same car, source and session
increase the estimate. The existing AC charging-loss curve converts the delta
at its average measured power to battery energy. This is an approximation when
charging power varies inside a reporting gap. Planned energy is never credited.
Unchanged and missing counter captures preserve the meter's original baseline
time, independently of repeated app captures. The HA packet carries the meter's
observation time separately from capture time.
An explicit unchanged meter observation at or after both the attribution boundary
and genuine SoC sample can replace an older unusable baseline. Capture time alone
cannot prove this. Already attributable sparse-counter baselines stay unchanged.
Counter
resets, impossible jumps, source changes and reconnects start a new baseline
without inventing energy. A later genuine SoC sample resets preceding credit.
A delayed sample still permits an entire following meter interval whose
baseline is at or after the sample time. An interval straddling that time is
not prorated. Unknown identity preserves proved credit but cannot authorize
new attribution. Recovery starts a new attribution boundary. A meter interval
whose baseline predates the recognized connection, recovery or source replacement
is excluded in full. The next interval wholly after that boundary may add energy.
A positively
identified reassignment withdraws that session's earlier credit from the
previous car. Values are capped at 100%.

The UI shows the label Estimated SoC together with the original value and its
measurement time. The HA SoC entity exposes the original value/time and
estimation basis. Driving since the anchor is unknown and cannot be subtracted without a real
measurement. This can overstate available charge or mark a target reached too
early. A fresh real sample corrects the estimate. No SoC is invented when the
car has never supplied one. Restart retains anchors and meter checkpoints but
cannot revive an expired physical connection report. HA command admission keeps
the local connection nonce, valid request window, plan and revision checks. A
genuinely newer local SoC may supersede the app anchor before the next sync.

`repeat_weekdays` is optional and defaults to `[]`, meaning one-off.
Values are distinct integers, Monday `0` through Sunday `6`. Each completed or
expired repeating occurrence creates at most one next occurrence on an explicitly
selected day. The next occurrence cannot start before the previous deadline and
cannot complete from the earlier occurrence's reading. Missed occurrences are
not replayed. Editing an occurrence retains its existing readiness lower bound.
A new departure cannot precede that readiness. Cancelling the current request
stops this chain.

HA's installation timezone is authoritative. There is no OEP timezone setting.
Manual departures must be aware timestamps in the next thirty days. The browser
rejects nonexistent wall times. Default and recurring clocks skip nonexistent
spring-forward occurrences and use the first autumn occurrence once. Stored
unchanged timestamps preserve their exact offset and seconds.

The integration exposes `open_energy_planner.ev_schedule` and `ev_cancel` actions.
Both target exactly one virtual OEP vehicle using `device_id`. Schedule accepts
`request_id`, optional `target_soc`, aware `departure`, `repeat_weekdays` and
`expected_version`. Cancel requires `request_id` and `expected_version`. These
forward the same app lifecycle, never physical charging actions. For automation
retries retain the same UUID. For edits/cancel use the current request version.

```yaml
action: open_energy_planner.ev_schedule
data:
  device_id: YOUR_VIRTUAL_OEP_VEHICLE_DEVICE
  request_id: "01234567-89ab-4cde-8fab-0123456789ab"
  target_soc: 80
  departure: "2026-12-01T07:00:00+01:00"
  repeat_weekdays: [0, 1, 2, 3, 4]
```

The admin `GET /v1/ev/requests` returns at most 25 history records and `next_cursor`.
Continue with `?cursor=<next_cursor>`. History is not exposed through peer reads.
Peer writes permit schedule/cancel, never vehicle or charge-point configuration.
Any request edit or cancellation invalidates old plan commands through the EV
revision. Native command admission also checks the current request window and
published revision, independently of local SoC/session safety.

Before forwarding native or automation EV intent, the integration withdraws
only EV permission. It remains withheld while any EV write is pending, including
when concurrent synchronization reports a still-planned request. Both write
boundaries advance the intent generation and revoke the cached revision. A lost
reply or delayed snapshot cannot retain or reinstall older permission. Only a
fresh authoritative reconciliation after the write settles can restore it.
Other devices retain their ordinary validity and scheduled boundary changes.
The shared command-event projection also withdraws invalid EV targets with
`power_w: null`, including later boundary refreshes. Null means unavailable.
Zero remains a real active idle target. This projection does not modify the
immutable original plan. Automation actions return the accepted write's request,
rather than stale pre-refresh state. Unconfirmed native actions report uncertainty
and require checking current vehicle status before retrying.

The browser distinguishes durable write acceptance from subsequent state/history
reads. Cancellation is confirmed as cancellation. If a follow-up read fails,
the accepted result remains visible and the page asks for an evidence refresh.
A rejected or unconfirmed write retains its editable draft and retry identity.
History replies must match the current state generation. Load more admits each
cursor once and cannot append duplicate pages after repeated activation.
A confirmed write marks the prior displayed history as refreshing. If its
follow-up state/history read fails, the history panel is explicitly unavailable
until refreshed. It cannot retain an old Planned row beside confirmed cancellation.
Stored historical records remain intact.

Each EV read has a thirty-second deadline covering response-body consumption.
Manual refresh shares the active state/history load until it settles. A replacing
load or confirmed intent cancels superseded reads and waits for the preceding
load to settle before starting its new evidence cohort. A timeout releases the
controls for an independent manual retry and never discards a request draft.
Writes have no automatic read deadline or automatic retry. A lost write reply
does not prove failure. Refresh and inspect the saved request before explicitly
retrying. A create retry keeps its original UUID. An edit still requires the
current saved version. Only fixed owned advice and exact canonical validation
messages enter diagnostics, never arbitrary response or exception text.

## Joint model and execution

EV AC intake joins the existing bus exactly once, jointly with PV, stationary
storage and cycle appliances. V2G is excluded. Negative prices do not authorize
charging beyond the requested target. Existing reserve recovery and admitted
cycle service retain priority. Next, earliest-departure cohorts maximize useful
EV charge. Equal-departure cars maximize combined useful kWh without a separate
fairness preference. The configured consumption/cost strategy follows. All stages
share the existing solver budget. An unproved primary stage publishes no new plan.

For a cost solve without a later calibration or monthly-peak priority, the
worker retains only the final feasible EV incumbent after every departure-group
lock has been added. When the financial objective starts, the native process
checks the complete vector against the current column count, finite values,
column bounds, integrality and every current native row, including the final EV
locks. A valid vector is offered again only as a financial starting point. A
missing or rejected vector leaves the ordinary search route in place. The EV
lock and the shared budget still govern feasibility. After seed handling, only
the remaining shared deadline is applied, with the existing deadline fallback
when none remains. The solver continues optimizing the configured financial
objective, and independent physical and financial validation and the worker
checkpoint chain remain unchanged.

For cost planning, when a monthly-peak priority follows EV service, the solver
first uses an already valid native start. If HiGHS lost that start when
restoring the financial objective, the latest proved service candidate is
offered to monthly peak before peak variables or rows are added. That candidate
is the final EV incumbent, or the later calibration candidate when scheduled
calibration already proved one. The shared native check verifies column count,
finite values, bounds, integrality and every current row, including final EV,
calibration and earlier priority locks. Monthly peak derives its extra column
from the flows and optimizes its objective within the existing peak budget.
Only a valid peak candidate is then used for the financial stage, and the older
EV vector is not offered to the expanded financial model. A valid calibration
candidate remains leading. Consumption planning and unrelated priority routes
remain unchanged. A cost plan without EV work keeps the existing route, except
that its proved scheduled-calibration candidate may also seed monthly peak
through this shared validation. The direct EV financial hint stays limited to
cost solves without a later calibration or monthly-peak priority.

The solver regressions in `tests/app/solver_regression/test_ev_financial_seed.py`
cover conversion curves, two departure deadlines, balanced installations,
EV-to-monthly-peak transitions with and without conversion curves, unusable
start vectors, non-EV and consumption routes, a normal peak-to-finance worker
plan and a real process watchdog that retains only an independently validated
financial checkpoint. The calibration regressions verify that a later
calibration candidate stays leading and that an older EV vector is not passed
to the expanded financial model. The regressions assert the first candidate,
total bounded runtime, useful EV delivery, monthly-peak target compliance and
validated financial result.

EV starts use UTC quarters throughout the horizon. Billing subdivisions within
quarters preserve their stationary-device control groups. Arrival/departure clip edge windows. Full variable-power
windows use continuous AC-watt setpoints. The existing whole-watt stationary
battery contract is unchanged. HA displays watts without decimals, while the
automation receives calculation precision. Physical charger rounding remains in
the user's action and measured SoC corrects the next plan. Each full on/off
window uses one binary choice. The selected AC power and useful battery power
are their respective fixed rates multiplied by that choice. One final partial
window may stop early at a lower- or upper-limit power from a finite stop
catalogue. Other device commands keep their original groups when billing segments
split. Every segment checks actual active power. A short high-power pulse is
never averaged into a below-minimum setpoint or hidden grid peak. Optimality and
shortfall refer to these modeled controls, not arbitrary continuous-time switching.

Live work reserves the configured primary solver budget plus 30 seconds for process overhead and another five seconds for Home Assistant handover. This gives a 155-second lead by default and a 275-second lead at the maximum budget.
When departure is sooner, readiness is clamped to one microsecond before departure.
A late result cannot publish after its first usable segment. New ordinary valid
SoC readings are used in the next eligible round. Settings, session, identity,
departure and measurement availability changes block publication. New SoC also
blocks a candidate exceeding physical capacity. The first prepared snapshot
with usable charging work for a new physical connection requests a round when
additional energy is needed and its charging window overlaps the horizon. The
request waits for the next eligible five-minute boundary and uses a fresh
snapshot. The first ready installation plan and explicit configuration
requests can start immediately when idle. When a solve is in progress, usable
charging work is grouped with other pending requests for a later boundary.

Independent validation checks identity, timing, no discharge, physical power,
AC energy, conversion, target bounds and bus conservation. Original plans retain
their own inputs and per-interval useful/AC energy. New readings do not rewrite
them. The app and native sensors show predicted departure SoC and shortfall
separately from measured SoC. These are expectations, not proof of physical charging.

Native extraction rounds each binary off-control selection to zero power and
energy. This removes numerical leakage from integer tolerances, which can
otherwise appear as a few microwatts of forbidden below-minimum charging.
Selected controls retain their actual values. Independent bus, power and energy
validation still rejects inconsistent candidates before publication.

**Charging requested** and **Requested charging power** are virtual permissions.
Local unknown identity, unplugging, reached measured target, pause or expiry
withdraw them even during an app outage. Unplugging alone does not bypass
the normal replanning cadence for redistributing the freed capacity. Configure the
automation to run when either virtual entity changes, when Home Assistant
starts, and periodically. Set `mode: restart` so a withdrawal can supersede an
in-progress automation run. Re-read both live entities on every run and put
the charge-or-stop decision inside the action sequence so a withdrawal always
has a stop path. Use the integration's current guarded permission and power
from the same virtual charging point. Charge only when both values are available and current,
permission is `on`, and the requested watts are finite and positive. Run the
stop action for all other cases, including `off`, unknown, unavailable, stale
or unverifiable inputs, and zero power. The integration checks the accepted
plan and vehicle observations on the Home Assistant side and withdraws the
request at expiry or loss of local evidence. Avoid cached or restored values
while the integration initializes. Use immediate, idempotent actions without
queued starts. Restarting a Home Assistant run does not cancel commands already
sent to the wallbox. Use a control path that cancels, supersedes, or waits for
opposing commands to settle before applying the latest request. This applies to
pending starts on withdrawal and pending stop retries when permission returns.
After they settle, re-read both live inputs before sending a new command. Use
wallbox feedback to verify the result and reevaluate the request if the device
has not reached the authorized state. Keep the wallbox's own safety limits active.
Relevant capacities and limits have separate native sensors. A five-percentage-point
vehicle SoC deviation from the published trajectory requests a round at the next
five-minute clock boundary. Newly usable charging work for a physical connection
follows the same cadence.

The balance chart includes EV AC consumption and predicted vehicle SoC. Charging
losses are already in AC intake, not added as stationary converter losses. For new versioned Planning
references, connected vehicles charge as soon as permitted at the available
rating, within the original target, deadline and shared connection limits. They
do not inherit optimizer timing. A final pulse stops at the target. Missing
comparable service makes the financial comparison unavailable. Old archived
comparisons retain their original timing. These are expected total planning
benefits, not separately measured EV savings. Forecast-only consumers retain
their original timelines regardless of weather sensitivity.

## Plan-only demand and execution feedback

Every configured charge-point meter is excluded from the future household
component forecast over the full horizon, independent of connection, identity,
SoC availability, target completion and control capability. Only eligible live
`EVWork` contributes scheduled charging. There is no historical EV fallback or
inferred future arrival. Original component forecasts and actual meter histories
remain immutable evidence. The existing separation proof is still required.

A new charging start leaves time for calculation, worker overhead and Home
Assistant handover. After Home Assistant first publishes positive requested power,
the physical start has a separate 60-second allowance. The integration records the
original request time for the same car, charge point and physical session. Zero
or different measured power during that allowance does not constitute a sustained
deviation. The separate grid-deviation check only discounts the unconfirmed
charging demand that can explain lower net draw. Excess draw and other device
changes are evaluated as usual. A replacement can continue the same request during the remaining
allowance. Adjacent plan versions and nonzero setpoint changes do not reset it.

The planner can provisionally use the start of the still-valid published command
when a planning boundary falls before that request reaches the next Home
Assistant capture. A further replacement reads the deadline from the prior
plan's immutable startup input while the same opening run continues. A later
ordinary run after a real stop starts its own allowance. The integration admits
early startup continuation only while
its own already-published request still qualifies. The optimizer reserves the
full requested AC capacity and discounts unconfirmed useful energy during the
remaining startup time. The independent validator checks both the credited
energy and the target limit using the maximum possible actual energy.
Departure priorities use that same maximum possible delivery so uncertainty
cannot push an otherwise preferable opening charge to a later interval. The
Savings reference applies the same physical capacity and credits.

A continuing on/off point requires measured power within 500 W of its fixed
rating. A variable point requires measured power within its configured range
and at least 500 W. The original power report must belong to the current
connection. An unchanged value from an available meter can still be valid.
If the vehicle has a charging-status entity, it must also confirm charging
after startup. A missing measurement or a configured status that cannot confirm
charging cannot support the early grant. A withdrawn early grant cannot rearm
before the ordinary start boundary of that plan.

The optional `ev_context.work[].continuation_until` records the ordinary
new-start boundary. Home Assistant rechecks the point, car, session and local
evidence before that boundary. Remaining startup and the ordinary start
boundary can both cause a local command refresh. Neither clock alone requests
a new solve. Normal sustained-deviation detection resumes after startup. The
departure, SoC target, phase, grid and equipment limits still apply. A
replacement can request zero immediately when stopping is necessary.

This rule governs the first interval of a replacement plan. Plan expiry
governs how long an accepted plan can execute. Optional switching costs concern
the optimizer's preference among schedules and do not establish that a
physical session is still charging.


Once the charging forecasts are separated, OEP prepares the conservative
base problem before dispatching the controlled solve. The base worker starts
when EV remains the last reported phase for five seconds, or when an eligible
EV stop arrives first. Short EV phases and slow non-EV phases do not start a
second worker. The controlled solve keeps its full configured budget. The base
worker gets 30 solver seconds and 30 seconds for startup and transport. A usable
controlled result takes precedence and an unfinished base is signalled and reaped.
If the base child is already reaped, its unused asynchronous validation is cancelled.
During app shutdown both process lanes are signalled and any pending fallback is
prevented from launching; ordinary primary and fallback budgets remain independent. If
HiGHS returns `ev_service_unproven` or `ev_service_time_limit`, or if the parent
times out with EV as the last reported phase, OEP can publish the independently
checked base without EV commands. The fallback restores
each original charge-point forecast exactly once within its original
intervals. It keeps heating, appliance work and contract rules. The grid
limits use the largest required headroom over the horizon in each direction
to allow charging between zero and the configured maximum of every point.
If any contributing charge point has a phase assignment, the aggregate
fallback is unavailable, including when that point has no admitted EV work.
Battery commands use fixed power in this mode. If an input is missing,
the headroom cannot fit, or the alternative fails normal validation or
publication checks, OEP keeps the failed status and retries on a later
planning boundary. A valid replacement supersedes previous EV permissions.

While this alternative is active, the notification says that expected
charging is included, EV control is deferred, and the next planning round
tries automatically. It states the recorded primary stop reason. Planning
Performance distinguishes the elapsed duration, solver budget and stop
reason for both attempts. A failed round without an active alternative has a
separate waiting notification.

`LiveInputs` blocks publication when required charge-point separation cannot
be established. Without a specialist boundary to replace, an unavailable cycle
forecast can leave the plan on the original household forecast with cycle work
excluded. If the discovered Home Assistant
Energy catalogue confirms that a configured charge-point meter is missing,
`ev_energy_meter_missing` points to EV settings and asks the user to restore the
meter link. Only the authenticated settings view names the missing meter.
Otherwise, an unavailable or stale shared composition keeps
`appliance_forecast_boundary_unavailable`. That fixed notice names selected
consumption devices and the remaining household forecast. EV charging and its
settings show the same explanation and recovery advice. Once the shared
composition is available, an absent charger forecast or incomplete evidence
needed only to separate the charger retains
`ev_forecast_boundary_unavailable`, which explains that OEP will retry and
points to consumption forecasts if the problem persists. All log messages use
fixed text. Thermal fallback may retain a boiler forecast while preserving the
independent shared and EV admission checks.

`EVService.execution_deviated` compares fresh point power with the active
published command, including zero when no EV command exists. A difference of at
least 500 W must span at least 60 seconds of advancing, chronologically accepted
EV report capture timestamps. Re-reading one retained report as wall time passes
does not confirm a deviation, acknowledge it or display execution advice. The
confirmation uses power report capture time, never the SoC sensor's last change.
Missing readings reset the episode
rather than proving a stopped charge. Session or requested-power changes and a
material measured-power change restart confirmation. The existing five-minute
early-round throttle remains authoritative. Submission acknowledges mature
episodes so an unchanged refusal does not repeatedly request early rounds.
Normal quarter-hour planning is unchanged. The advisory session explanation does
not claim to distinguish vehicle refusal from EVSE or automation blocking.
This episode state is process-local and is not restored as live evidence.

Execution advice is shown only for a still-usable published plan with the current
EV revision. Missing, expired or invalidated plans cannot retain stale advice.
Replacing configuration clears obsolete forecast-boundary diagnostics.

## Dutch ERE booking estimate

The optional charge point configuration `ere` contains a booking `period`
(`quarter` or `year`) and a net rate in EUR per eligible kWh. Opt-in is available
only when the installation's Home Assistant catalogue declares country `NL`.
The optimizer also requires an EUR contract. All opted-in points share the same
period and rate on the installation connection. The `/v1/ev` read model publishes
the period, common measurement end and measured totals when available.

OEP reuses the accepted Home Assistant Recorder statistics for the selected
charge point meters and the Energy catalogue's gross import meters. The period is
bounded at local midnight in the Home Assistant timezone. OEP subtracts the
cumulative readings at the start from the readings at a common completed endpoint.
The eligible actual volume is the smaller of total participating charger energy
and gross import. Cumulative meter sums include manually charged energy. Missing
opening readings, unavailable sources or a mismatched measurement end can leave
totals pending. Local period boundaries and forecast evidence are handled
independently when a solve spans a new quarter or year.
[NEa examples and data requirements](https://www.emissieautoriteit.nl/regelgeving/hernieuwbare-energie-voor-vervoer-eres/inboeken-hernieuwbare-energie-vervoer/inboekdienstverleners/vraag-en-antwoord/elektriciteit-inboeken/elektriciteit-inboeken).

For planning, OEP projects time outside the solve from the latest 28 days of
paired history. The latest common endpoint must be no more than two days old. It conservatively subtracts historical charging from total grid
import when estimating background import. Within the solve it credits at most
the eligible EV AC energy exceeding the available solar surplus and the planned
grid import left after stationary converter charging. This conservative
attribution is a planning assumption. It keeps PV curtailment or extra battery
charging from creating a renewable charging incentive. The period reward is the
increment above the baseline minimum of both projected period totals. The normal
EV service proof and hard limits still run first. A period opening can start at
zero and use the trailing projection. Incomplete history leaves EV service and
ordinary tariff optimization available. Estimated ERE affects the final
objective while supplier cash, export bonuses and measured Savings stay
separate.

When the optimized plan has a material ERE reward, OEP can use up to two seconds
of remaining solver time to solve the same physical and service model with
ERE removed. A timing change is shown only when matched service and costs
establish an ERE trade-off. The browser uses the archived interval charging and
comparison evidence in the Optimizer tooltip. A skipped or inconclusive
comparison keeps the selected plan and reports that the timing effect could not
be established.

## Default charging losses

Each car can declare the number of AC phases used at its charge point and save
one to eight editable power/efficiency stages. The percentages are the share of
total AC input delivered to the battery.

| Phases | Default AC power and battery efficiency |
| --- | --- |
| Single-phase | 2.30 kW at 82%, 3.68 kW at 85% |
| Three-phase | 4.10 kW at 87%, 6.90 kW at 87%, 11.00 kW at 90% |

The [Bern University of Applied Sciences Kia e-Niro measurements](https://www.mdpi.com/2624-8921/3/4/43#table_body_display_vehicles-03-00043-t008) found 79.58% and 80.32% for single-phase charging at 10 A and 16 A, and 86.98% and 87.21% for three-phase charging at those currents. [ADAC's measurements across five cars](https://www.adac.de/rund-ums-fahrzeug/elektromobilitaet/laden/ladeverluste-elektroauto-studie/) found 8.0-12.8% loss at approximately 4.1 kW in the PV test and 5.1-7.0% at the 11 kW wallbox. [TNO's Green NCAP analysis](https://publications.tno.nl/publication/34642359/7dNFAH/TNO-2024-R10627.pdf#page=40) (table 6.3) reports 20.8% loss at 2.3 kW for one car and 10.9-19.0% at 3.7 kW across four cars. The single-phase defaults blend the lower efficiencies from Bern with the spread in TNO and ADAC. The three-phase defaults round down at 4.1 kW and 6.9 kW and sit near the middle of the measured efficiencies at 11 kW. Temperature, battery conditioning and individual vehicles can change losses.

Between stages, OEP interpolates battery-side watts. It uses the nearest
stage's efficiency outside the configured range. The vehicle, charge-point and
installation limits apply in full. Home Assistant controls the hardware,
including phase switching. An unspecified phase uses the original curve
(80% at 2.3 kW, 85% at 4.1 kW and 90% from 11 kW). The effective curve is frozen
with each plan for validation and savings replay. When OEP estimates SoC from
new meter deltas, it uses the currently saved vehicle curve.

## Storage and laboratories

EV settings/intent use the shared SQLAlchemy `planning` document namespace. State
versions and current pointer commit atomically and join full cross-backend
transfer. Global revisions retain active intent and link changed immutable request
versions through their preceding revision. Terminal history is stored per request
rather than copied into each later global archive. Request versions, current
records and global revision/pointer commit atomically. See the
[EV database dictionary](DATABASE-SCHEMA.md#ev-document-extension) for replay.
No separate database/configuration file is created. Fresh HA telemetry
is mandatory after app restart. Credentials remain outside these documents.

Original plans freeze the recognition decision and the connected, charging and
Home boolean observations for every allowed car, including excluded candidates.
Each signal keeps its configured source entity, original observation/report times
and timestamp provenance. Missing signals remain unknown. Later live reports or
configuration edits cannot change this archived explanation. Coordinates, location
names and provider attributes are not part of this bounded record.

SoC reports retain separate sample/report timestamps and timestamp provenance.
The app accepts up to five seconds of future clock skew between hosts. The
120-second report-capture expiry is independent of the original sample age.
An optional **SoC timestamp attribute** preserves the original device-sample
timestamp as provenance. Without that attribute, the original HA report time is
labelled `ha_report`. Neither timestamp proves that the vehicle is communicating.
A valid current capture is not rejected solely because its sample timestamp is
old. Expired captures withdraw physical-session readiness. Retained SoC remains
available as a labelled estimate, including in native sensors.
A local connection listener
rotates nonces independently of HTTP, including off/on transitions between polls.

The native execution response omits archived physics/financial arrays. Adjacent
identical command segments coalesce, while the original fine physical intervals
remain in the immutable plan archive and browser evidence. This keeps HA packets
bounded without averaging away EV stops or losing validation evidence.

New financial model-selection comparisons pause when the original plan contains
controlled EV or cycle work. The current replay evaluator lacks the matching
realized controlled-load boundary, so using it would fabricate comparable scores.
Existing valid completed evidence and preferred models remain available. The
model overview exposes this reason instead of silently promoting a candidate.

Both laboratories have two simulated cars and two wallboxes. Their new Energy
meters receive clearly synthetic zero-use history before their first connection,
not invented charging sessions. Subsequent AC energy and SoC persist. Fixture
actions affect simulated devices only. The main simulated grid includes new EV
AC consumption once, preserving monotonic import/export counters. Existing
installation, contract, history and pairing configuration remain intact.

Persistent lab startup runs Recorder-dependent initialization after HA has started.
Restored unavailable placeholders for fixture-owned energy meters recover the
fixture's known units and classes. External Energy meters still require their own
original units. Reload retains numeric counters, imported history and Energy
preferences. Independent native tests cover absent and restored placeholders with
both grid-power configuration forms and reject missing external meter units.

### Repairing inconsistent laboratory evidence

The simulated heat pump uses a share of uncontrolled household demand. Its
historical reconstruction subtracts measured dishwasher and EV consumption
before taking that share. Its live quarter profile excludes the seeded historic
dishwasher cycle. If existing grid evidence cannot support that separation, the
fixture retains the entire previous consumer archive until the evidence is repaired.

The laboratory-only admin action `oep_test_fixture.repair_energy_balance` previews
complete hours where measured controlled consumers exceed reconstructed household
energy, and detects discontinuities in the simulated grid sum origins. The Energy
source list must exactly match the channels actively claimed by this fixture's
setup. Newly added or foreign Energy sources stop repair before reading or writing
statistics. Existing-energy mode explicitly claims the inherited test-VM entities
that it simulates. Their original entity registry platforms remain unchanged.
The derived
heat-pump archive is rebuilt after repairing its raw inputs. It is not treated as
independent evidence for grid repair. The action requires
complete five-minute evidence for each affected hour. A missing non-grid meter
point or span can establish zero energy only when its two bounding cumulative readings
are equal within counter precision. The preview identifies these proven constant
spans. The missing source row remains missing. Other gaps stop the repair.
Each step uses the known
simulated baseload plus measured controlled consumption, PV and battery flows.
Import/export is then derived from that step's signed balance. Hourly totals are
the sum of the twelve resulting five-minute flows. Unrelated deltas remain intact.
Recorder normalizes source units to kWh. Replacement imports convert back to each
original unit and preserve counter states, entity
identities, Energy preferences and app configuration. Controlled-device resets and missing
fine evidence stop the repair instead of inventing source measurements. The fine
grid sum origin is aligned with the last common completed hour. Home Assistant
copies the last five-minute sum when compiling an hour. Keeping those origins
aligned prevents a new discontinuity during the next compilation.

The earlier simulator upgrade could also leave a PV or stationary-battery sum
origin drop within a retained five-minute hour. These test sources have a known
canonical profile. At an adjacent negative transition the repair reconstructs
the source's complete affected hour from this simulator profile, shifts subsequent
sums and aligns the fine origin with the hourly origin. Reconstructing the complete
hour removes both sides of a false positive-then-negative spike. Correcting only
the negative side would invent production. The preview identifies each source,
affected hour and expected energy. Recorded counter states are retained.
This reconstruction is only for the lab's synthetic PV and battery channels.
It must never be applied to production measurements or controlled EV/appliance
meters, whose recorded consumption remains the independent evidence.
The owning fixture supplies its original quarter-kWh sampler. Default mode keeps
the roof and garage profiles distinct. Existing-energy mode uses the same share
allocation as its original seed. Recorder reads and reconstruction are normalized
to kWh. Only replacement serialization converts back to the original Wh/kWh/MWh
unit. The sampler must not apply that unit conversion a second time.

Read the preview before applying it. Supply `apply: true` and its exact
`expected_revision`. A durable journal is written before queued corrections.
Original affected rows are retained in that journal. Apply avoids the twenty
seconds around a Recorder compilation boundary. Ambiguous interrupted operations
require inspection and are never replayed automatically. Successful readback must
match every queued replacement and find no remaining impossible hours or negative
fine grid deltas.
Repeating a completed repair does not apply the adjustment again. No physical
household measurements or production integrations should use this synthetic
baseline reconstruction. Original plan and forecast archives remain unchanged.

All payload conversions are checked before marking the journal as applying. To
resolve an interrupted operation, call the same admin action with
`resolve_ambiguous_revision` set to the journal's exact proposal revision. Do not
combine this with `apply`. Recovery only closes the journal when every affected
row still equals its journalled original, or every row equals its intended
replacement. Mixed, expired or unverifiable outcomes remain blocked. This action
never requeues replacements or edits Home Assistant storage files manually.
