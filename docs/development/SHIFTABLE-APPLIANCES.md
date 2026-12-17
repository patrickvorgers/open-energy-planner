# Shiftable appliances

Phase 2 builds on Energy-owned individual consumer forecasting. It adds complete
cycle scheduling and mandatory physical feedback. It does not add a dishwasher
driver. The app owns learning, tasks, attempts and optimization. The integration
publishes facts and forwards authenticated actions. User automations own equipment.

## From dashboard intent to physical execution

The app's **Energy → Appliance planning** workspace at `/appliances` shows only
selected appliances with permission to shift complete cycles. Its task controls
exclude non-shiftable devices, charging meters and thermal meters. Without permitted appliances,
the page shows an explanation and links to **Appliances settings** and
**Forecast quality**, instead of deadline fields or empty cycle charts.
**Appliances settings** retains all available consumer configuration. Both
shiftable and non-shiftable selected consumers remain available to forecasting
and daily comparisons in **Forecast quality** when their evidence is available.

**Insights → Appliance cycles** at `/appliance-cycles` owns learned profiles,
recent detected cycles and original recorded measurements. It includes followed
cycle appliances without shifting permission and excludes charging and thermal
meters. Planning cards retain concise energy/duration and link to the same
device through a URL fragment. The existing workspace preserves that fragment
on reload, including ingress. Unknown or removed devices fall back to an available
followed appliance. The shared `appliance-data.js` boundary settles all related
reads, bounds GET requests and verifies specialist membership before selection.
No task or storage contract changes as part of this presentation split.

Recent observations and retained model evidence are separate. The 25-row
Previous/Next list covers the returned recent history, not the complete training
archive. Recorded power and energy charts remain in a disclosure with original
event times, gaps and evidence identity. Refresh retains the selected device,
history page, expanded cycle identities and keyboard focus even when learning
evidence changes. Repeated Enter on Next or Previous keeps that direction until
its boundary, then focuses the usable opposite control. Recorded timestamps,
chart labels and tooltips refresh when the actual HA timezone changes, even
when the old and new zones share their winter offset. Back to an initially
implicit device restores that original device when it remains eligible.
Planning and cancellation retain their
existing authorization and physical-execution safeguards.

The Appliances page enables **Connect** after its form handler is ready. While
the page is initializing, clicking Connect or pressing Enter cannot submit the
token form through browser navigation.

The virtual device exposes native HA controls alongside its sensors:
**Finish date** (`date`), **Finish time** (`time`), **Ready for planning** (`button`) and **Cancel planning** (`button`). Add these to an
HA dashboard using native entity controls. No input helpers are needed. Selecting a
date or time only saves draft intent in the app database. Pressing the button explicitly
states that the loaded appliance is ready. The deadline must be in the next seven
days. No start is inferred from the button press or from a historical usage pattern.

**Cancel planning** withdraws the task at any stage, including requested, running
or unknown execution. It immediately removes future start authorization and the
next plan omits that task's remaining cycle. Original historical plans and the
attempt's physical evidence remain intact. Cancellation never means the machine
has stopped or completed: the user's HA automation decides how to respond.

The integration publishes **Task status = Cancelled** and emits
`open_energy_planner_appliance_cancelled` on an observed transition of the same
task. Event fields are `device_id`, `task_id`, optional `attempt_id` and
`previous_status`. No historical cancellation event is replayed merely by loading
the integration. A user may, for example, trigger an automation to stop equipment,
clear an external queue, or take no physical action. Late correlated feedback may
record what happened, but never reopens cancelled planning. New readiness is a new
explicit user decision, not an automatic retry of uncertain execution.

The separate date/time rows fit narrow HA device cards. Partial or invalid drafts
remain editable but cannot enable Ready for planning. The app resolves local
fields using the HA timezone. At the autumn clock change it selects the first
future occurrence. A nonexistent spring clock time remains invalid. Existing
complete deadline values remain usable. The old combined HA widget is retired.

General permission to shift complete cycles remains an installation choice in the
app. These controls appear only on permitted Energy-owned appliances. Readiness
requires a usable learned or manual cycle profile and a future deadline. While a task is unresolved, both
controls are unavailable: changing a draft must never silently change an accepted
task's deadline or authorize a second cycle. Completed or cancelled work releases
the controls. An expired draft must be updated before another submission.

```mermaid
flowchart TD
    subgraph HA[Home Assistant]
        User[User dashboard or automation]
        subgraph Integration[OEP custom integration]
            Inputs[Finish date + time / Ready / Cancel]
            Output[Planned start + start request]
            Feedback[Started / completed / confirmed not started]
        end
        Automation[User automation]
        Dishwasher[Physical dishwasher]
    end
    subgraph App[OEP app]
        Task[Validate and persist readiness task]
        Planner[Optimize complete cycle with household plan]
        Attempt[At scheduled time: issue bounded start attempt]
        Record[Persist physical execution evidence]
    end
    User -->|Set deadline, then declare ready| Inputs
    Inputs -->|Authenticated task submission| Task
    Inputs -.->|Cancel planning at any stage| Task
    Task --> Planner
    Planner -->|Validated schedule| Output
    Planner --> Attempt
    Attempt -->|Current start request| Output
    Output --> Automation
    Automation -->|Claim exact attempt once| Attempt
    Automation -->|Only after successful claim| Dishwasher
    Dishwasher -->|Reliable actual status| Feedback
    Feedback --> Record
    Record -->|Remaining accepted work| Planner
    classDef ha fill:#e4f4fc,stroke:#1976a3,color:#102c3b
    classDef integration fill:#d7f4e9,stroke:#19725b,color:#10392f
    classDef app fill:#fff0d6,stroke:#ad7118,color:#49310f
    class User,Automation,Dishwasher ha
    class Inputs,Output,Feedback integration
    class Task,Planner,Attempt,Record app
```

The planned start is information. Only a valid current attempt plus a successful
one-time claim authorizes the automation's physical action. Missing confirmation
becomes **Start not confirmed** and blocks retries. **Not started** is accepted
only after positive assurance that delayed execution cannot still happen.

Automations may alternatively call `open_energy_planner.appliance_ready` with their
own deadline and stable request ID. This bypasses the dashboard draft, not the
app's task/permission/deadline validation. The app's Appliances page is another
client of the same readiness operation. All paths share one authoritative task.

## Setup and first-cycle learning

1. Configure the appliance's cumulative energy meter and optional power sensor in Home Assistant Energy.
2. Select the appliance in **Settings > Appliances** and save. Both sensor bindings remain Energy-owned.
3. Explicitly allow shifting complete cycles and save. Forecast quality remains read-only analysis.
4. Run the appliance normally. OEP detects complete cycles from fine power/energy history. One complete cycle admits a provisional profile. Hourly history supplies an initial estimate and available fine history refines it. Until then, optionally enter only duration and kWh as a manual fallback. No start/end entry or detection thresholds are required.
5. In Home Assistant, trigger the appliance automation on
   `open_energy_planner_appliance_request` and filter the event by the virtual
   appliance's `device_id`. Call `open_energy_planner.appliance_claim` with that
   `device_id` and the `task_id` and `attempt_id` from `trigger.event.data`. Set
   `response_variable: execution` on the claim action. Immediately before starting,
   require `execution.result.authorized` to be boolean true, both response IDs to
   match the event, and `execution.result.expires_at` to be strictly after the
   current time. If any check fails, skip the physical start. Follow the
   [execution authority and recovery contract](#execution-authority-and-recovery)
   for reporting actual start and completion.
6. From a user automation, call **Appliance ready** with the device, a stable request
   ID and an absolute finish-before deadline including timezone. Ready time defaults
   to now. The app also offers the same explicit readiness action in Appliances.

Readiness is not inferred from historical usage. Repeating an identical readiness
request returns the same task. Reusing its ID with different data is rejected.
Only one open planning task is permitted per appliance. Explicit user cancellation
can close it at any stage. This never cancels a physical action.

The Recorder adapter uses supported raw-history and native five-minute-statistics
interfaces, never SQL. Fine cumulative observations must cover the entire completed
cycle, with no reset, unavailable reading or gap over one quarter. Hourly totals
cannot reconstruct a phase profile. Watt-hour units are normalized inside HA.
One average profile records declared phase mean AC watts, measured fine duration,
total kWh, sample count and measured/synthetic provenance. Different durations are
zero-padded when averaging, preserving mean cycle energy. Fine source profiles retain five-minute detail. Both charts use a five-minute display grid, distributing coarse means uniformly and labelling them as estimates. Incomplete cycles do not update the completed model. Hourly cycles supply labelled estimates. Fine observations refine overlapping coarse runs without counting them twice. Automatic detection supplies learning evidence independently of execution feedback.
The automation reports physical outcomes and does not submit a second learning copy.
The legacy completed-cycle API remains for existing clients only.

## Forecast boundary and optimization

Task readiness additionally requires usable individual and residual consumption
history. A manual cycle profile supplies duration and energy, but cannot invent
an absent meter history or establish a safe separation from total household use.
Ready measured components are separated even while their ML candidates await
[local-day accuracy evidence](MODEL-SELECTION.md).

Without a concrete task, expected appliance consumption remains in planning as
probable energy demand. It is not a hard battery reserve or a start command.
An acknowledged task replaces up to its remaining cycle energy from the expected
energy inside its ready/deadline window. The deduction is distributed in
proportion to the original expectation. Additional expected energy and all
expectation outside that window remain. This is an explicit bounded replacement
estimate, not a learned conditional probability or a claim that a particular
forecast cycle was identified. Running work uses its fixed start and remaining
profile. Completed work is not submitted again automatically.

An admitted EV session replaces charger expectation only inside its
ready/departure window. Later probable charging remains. An admitted thermal
model owns the modeled horizon under its existing physical and comfort contract.

Each new plan freezes `load_components` with source identity, original forecast
steps and remaining expectation. Before publication the independent guard checks
unique ownership, complete coverage, nonnegative replacement and the exact sum
against every physical load interval. Cycle, EV and thermal consumers must be
separated and cannot share a meter. The existing solver validator separately
checks scheduled energy and AC/DC conservation. A rejected candidate is never
published. Existing plan-validity and safe-fallback rules still apply.

HiGHS receives immutable `ApplianceWork` records as part of `InstallationProblem`.
Each candidate is one absolute UTC quarter-aligned start and the full consecutive
profile. Energy is integrated across exact planning/billing overlaps. Only task
windows are refined to their measured phase boundaries, including exact boundaries for
already running work. This preserves heater peaks and checks the shared grid and
converter constraints at those boundaries. A full horizon has 192 control quarters
and can contain additional billing and device segments.

Within the existing common solver deadline, reserve recovery retains its priority,
then a proved admission stage maximizes the number of feasible complete tasks.
Cost or corrected-consumption optimization follows, preserving that admission count.
An unproved admission solve cannot publish a candidate. A task that cannot fit gets
**Deadline not achievable** and no start command, while unrelated planning continues.
The independent validator checks task identities, contiguous profile energy, start
alignment, deadlines, fixed actual starts, AC conservation and all physical/cost limits.

Once started, actual start is fixed. Later rounds include only remaining cycle
consumption. Price changes never interrupt it or create another start. The average
duration has an initial five-minute finish allowance. Start confirmation lasts at
most two minutes and never beyond the latest allowed start or plan expiry. These
named defaults require practical equipment validation. They are not universal
physical guarantees.

## Execution authority and recovery

| State / observation | App behavior |
| --- | --- |
| Scheduled | Retain the start time, task profile and accepted plan identity. |
| Due and valid | Persist a distinct bounded start attempt. |
| Automation receives request | Claim that exact attempt through the app immediately before physical execution. A repeated claim fails. |
| Started | Record actual start and preserve remaining work through replanning/restart. |
| Completed | Close the task. Automatic cycle learning remains independent. |
| Not started | Require explicit assurance that all queued/delayed execution of that attempt is prevented. Close only the attempt. Replan the same task when feasible. |
| Confirmation expires | Withdraw the request, persist **Start not confirmed**, notify in HA and block retries. Execution remains unknown. |
| Late true start | Reconcile the exact unresolved attempt without reactivating its expired command. |
| Duplicate event | Identical task/attempt/event/time evidence has no second effect. |
| Stale or contradictory event | Reject it. Never apply it to another task or attempt. |

The request event may be repeated while unclaimed, including after reconnect. The
durable one-time claim prevents duplicate starts even when HTTP responses are lost.
The claim response carries `result.authorized`, the exact `task_id` and
`attempt_id`, and `expires_at`, the earlier of plan validity and attempt expiry.
Persistence and transport delays never extend this lease. The integration checks
strict authorization, matching identities and remaining validity after syncing.
The execution automation must check the returned deadline again immediately before
the physical action. Custom automations must preserve this final admission check
and use immediate, non-queued start actions without intervening waits.
An expired response does not prove nonexecution or authorize a retry.
An uncertain claimed attempt is not automatically replayed after HA/app restart.
Explicit cancellation closes its planning task while retaining execution evidence.
Completing or cancelling a request never means physically stopping a running cycle.
Missing completion feedback cannot authorize another run. Pause and plan expiry
remove authorization while retaining execution evidence.

The claim and the physical start sit on opposite sides of the Home Assistant
boundary. A timeout leaves the attempt unresolved until there is evidence of
what happened.

```mermaid
sequenceDiagram
    participant App as OEP app
    participant HA as HA integration
    participant BP as Automation
    participant Device as Appliance
    App->>App: Persist a bounded start attempt
    HA->>App: Read current start requests
    App-->>HA: Return the attempt and deadline
    HA->>BP: Fire the start request
    BP->>HA: Claim this task and attempt
    HA->>App: Request a one-time claim
    App-->>HA: Return authorization or rejection
    HA-->>BP: Return the checked claim
    alt Claim is valid at the physical action
        BP->>Device: Start the appliance
        Device-->>BP: Physical start or completion is observed
        BP->>HA: Report feedback for this attempt
        HA->>App: Record the exact outcome
    else Claim is missing, repeated or expired
        Note over BP,Device: Do not send a start
    end
    opt Execution is not confirmed before expiry
        App->>App: Withdraw and retain the attempt
        Note over App,BP: Require evidence before another start
    end
```

The optional automation failure path sends a cancellation action only for the exact
unknown attempt, then requires a positive cancellation trigger before **Not started**.
Without that trigger it remains unknown. User-selected actions may contain queues
outside HA. OEP cannot revoke them by clearing an entity. Home Assistant's
default `single` mode can drop feedback triggers while a start action is running.
Set `mode: parallel` if one automation handles both execution and feedback, or
use separate automations so feedback can run independently of the physical start
action. If completion is observed before OEP accepts `started` for the same
task and attempt, retain the completion observation until start is accepted.
Send `started` and `completed` through `open_energy_planner.appliance_feedback`
with the matching `task_id`, `attempt_id`, and virtual `device_id`. Set `at` on
both reports to the original physical observation time as an ISO 8601 timestamp
with timezone. Home Assistant otherwise defaults to submission time. If the
attempt changes while waiting, keep the observation separate from the new attempt.
The app remains the single transition authority.

## User-visible evidence

The existing virtual consumer gains **Task status**, **Planned start**, **Planned completion**,
**Expected cycle duration**, **Start request** and **Average cycle energy** when shifting is enabled.
Duration and planned completion use the accepted task's frozen cycle profile while a task exists.
Completion is unknown until a start is scheduled. Actual completion remains separate feedback. Source and task/attempt IDs
are inspection attributes. Users do not copy them into helpers. Labels are English,
with separate enum translations rather than changing internal values.

Appliances shows readiness, learned profile, deadline, schedule and timestamped
execution evidence. Its read-only poll reconciles the displayed task and control
availability in place, preserving the deadline draft. Cancellation confirmation
remains bound to the task it opened for. Explicitly resubmitting an unchanged
readiness draft after an unclear response reuses the same request ID and ready
instant for the existing idempotent API. The planning balance adds a separately colored scheduled-load
series. Interval inspection includes the corresponding cycle timing and energy.
Expected reference comparisons start an acknowledged unstarted cycle immediately,
using the same profile. Already running work retains its actual start. An unserved
task is not presented as a financial saving. Historical measured self-consumption
accounting retains its existing measured-load reference and does not separately
claim realized appliance-shifting benefit.

## Acceptance and test laboratories

Independent solver scenarios use the explicitly specified powers
`1800, 80, 80, 0, 80, 1200, 80, 0 W` over two hours: **0.83 kWh**. This is synthetic
data, not a default dishwasher profile. Pauses do not close a run. Test profile
arithmetic, unique cheapest start, infeasible peak limits, mixed intervals, remaining
work, task replacement and lifecycle/restart uncertainty separately.

The existing lab fixture adds **Test dishwasher** to Energy and seeds native fine
history with completed synthetic daily cycles. Historical grid balance includes it
once. Test-only start, cancel, options and advance actions exercise queues, failure,
missing status and low-power pauses. Cancellation and progress are durable. Explicit
accelerated fixture progress avoids waiting two wall-clock hours in acceptance.
Short accelerated runs are not valid training samples for a normal two-hour cycle.
Normal product code has no clock override or simulator action.

Full acceptance exercises the normal app and solver, the real HA integration, and
the simulator automation and device actions in the persistent Docker development
environment. Record scenario outcomes,
timings, task/attempt identity, meter difference and restart observations. Run shared
storage contracts on SQLite, PostgreSQL, MariaDB and MySQL, plus desktop/mobile UI.


Late physical feedback for a cancelled task remains recordable after a new task
is submitted: exact task/attempt/source correlation updates only the historical
task archive and immutable feedback snapshot, never the replacement planning task.


## Rollback boundary

Do not run a pre-cancellation implementation against the updated database. Older
feedback handling can reopen a cancelled task and is not a supported reader of
these cancellation records. For recovery, stop the app and appliance-start
automations first. Restore a consistent, matching app/integration/database backup
or keep the current cancellation-aware build. Reconcile physical execution and
withdraw queued starts before explicitly authorizing new planning. Restoring data
does not authorize an old start request. No in-place downgrade or converter for
unreleased development state is provided.


## Automatic learning and explicit estimates

The [automatic learning contract](APPLIANCE-LEARNING.md) supersedes any initial
setup instruction requiring cycle start/end entry. Select a device from Energy.
OEP reuses its power/energy bindings, detects complete cycles from fine history
and uses a provisional learned average after one complete sample. Until then, enter only duration
and kWh in Appliances settings. Missing power is reported there. The estimate
stays saved after automatic learning takes over. The execution automation
retains physical feedback but no longer submits a second copy for learning.
The legacy completed-cycle API remains available for existing clients.
