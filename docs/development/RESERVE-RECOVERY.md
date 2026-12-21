# Battery reserve recovery

BAT-05/BAT-06 allow a real measured state below the configured reserve. OEP
retains that measurement and the reserve independently. It does not raise the
measurement, lower the reserve or reject an otherwise usable installation.

Each battery has **Restore minimum reserve immediately** (`recover_reserve`,
default false) in the app-owned wizard. This is a planning permission, not a
physical protection setting. HA automations and local equipment retain physical
control and safety. Device membership still comes exclusively from Energy.

## Physical invariant

Below reserve, the battery can idle or charge, but cannot discharge. Partial
recovery cannot be undone. Once its reserve is reached, every subsequent planned
state must remain at or above the physical reserve. Independent validation and
the pre-publication measurement gate apply this same invariant using energy
conservation, without importing native solver constraints. All capacity,
charge/discharge, converter, AC/DC efficiency, shared-inverter and grid limits
continue to apply.

Mandatory recovery has a fixed **2.0-percentage-point hysteresis**. It triggers
only when the battery's initial energy is below the configured minimum SoC
(reserve). Its target is the minimum plus 2.0 percentage points of usable
capacity, capped by the configured maximum SoC. An initial state between the
minimum and the target, or at the minimum, does not trigger mandatory recovery.
After reaching the target, the normal strategy may use the hysteresis buffer
down to the physical minimum. A 10% reserve on a 2 kWh battery therefore has a
physical reserve of 0.20 kWh and a recovery target of 0.24 kWh. The configured
maximum caps the target when it is lower.

With immediate recovery **off**, the financial strategy chooses when to charge.
With it **on**, the planner first minimizes total missing energy toward those
recovery targets at the end of the first planning interval, fixes that proved
minimum, and repeats for successive intervals until all participating batteries
have reached their targets or the horizon ends. Then it optimizes the existing
financial objective within those constraints. There is no monetary penalty that
a sufficiently favourable price could outweigh. Both `minimize cost` and
`minimize consumption` now run after these mandatory priorities. See
[consumption strategy](CONSUMPTION-STRATEGY.md).

Recovery uses an absolute numerical proof/fixation tolerance of `1e-8 kWh`.
It must not spend the shared budget proving distinctions below that precision.
Every checkpoint has a nonnegative shortfall objective. A native objective
target lets HiGHS stop as soon as it finds a feasible zero. When HiGHS stops at
the target or time limit, a valid primal-feasible solution with a reported
shortfall between `-1e-8 kWh` and zero is treated as zero. The negative range
accounts for floating-point roundoff of a nonnegative objective. Any positive
shortfall still needs the ordinary native proof before it can be fixed. Earlier
checkpoint locks and the existing fixation tolerance still apply. The original
objective target and gap settings are restored before subsequent stages.

When flexible calibration holds are available, the first two reserve
checkpoints can each spend up to three seconds of the shared planning budget
looking for a complete starting solution. The helper also runs without an EV
request. It computes a bound using the full model relaxation and looks for a
solution at that bound in a separate copy with optional holds fixed off. It
checks candidates against all original model rows, earlier reserve locks and
discrete choices. The full model proves each checkpoint and still considers
every EV and calibration choice at its normal priority stage. A missing
candidate falls back to the existing native proof and preceding incumbent.

The EV departure-group proof can also spend up to two seconds of the same
budget to look for a seed in a copy without optional holds. It offers only a
candidate that meets the group's full useful-energy request and satisfies the
original model with all already proved priority locks. The unmodified model
still proves EV service and can schedule a flexible hold in the calibration
stage. A partial EV candidate does not become a warm start.
After a positive checkpoint, the solver can prove the next zero shortfall
without another native search. It reuses the full primal-feasible solution
only when it satisfies the preceding lock, already meets every current target
exactly, and meets all later reserve floors within the existing tolerance.
The usual constraints are still added and the new deficit columns receive
zero in the seed. Otherwise the next checkpoint uses the ordinary proof.
If the auxiliary search supplies no candidate and the preceding solution
still satisfies its lock, HiGHS receives the preceding solution as a
starting point after the new objective is set. Each new deficit column contains
the gap between that battery's target and its stored energy in the preceding
solution. A starting point alone never proves a positive reserve shortfall.
The retained Planning Performance detail and its MCP calculation lookup expose
the latest original checkpoint number, counts of native and reused proofs, its
status and any finite best feasible deficit and dual bound in kWh. Reuse records
the analytical zero bound. A killed worker can report only the last received
checkpoint summary and its separate timeout phase. If the EV fallback ran,
the attempt keeps the primary and fallback summaries separately. Older records,
rounds without reserve checkpoints and the daily list omit this evidence.
Once all recovery targets are restored, explicitly bound subsequent energy
stocks at the physical reserve (within the same numerical tolerance). This is
already implied by the no-discharge invariant, gives native presolve a stronger
formulation, and leaves the hysteresis buffer available to the normal strategy.

For example, a lossless 2 kWh battery at 0 kWh with a 1 kWh minimum reserve and
a 1 kW charging limit has a 1.04 kWh recovery target and recovers to 0.25, 0.50,
0.75, 1.00 and 1.04 kWh over five quarters. A cheaper later quarter cannot
postpone that trajectory when recovery is enabled. After reaching 1.04 kWh, the
normal strategy can use energy down to the 1.00 kWh physical reserve. Household
load consumes grid headroom first through the ordinary hard balance constraints.
Unavailable headroom can make recovery partial or impossible. A remaining
shortfall alone is not physical infeasibility: an idle battery below reserve is
valid. An impossible household balance remains infeasible.

The priority is aggregate missing internal kWh across enabled, initially
below-reserve batteries. Shared power limits can produce multiple equally early
allocations. Financial optimization breaks those ties. This is not a per-battery
fairness guarantee. Recovery means earliest feasible **interval-end** stocks at
the configured planning resolution, not a fast local regulator or a new deadline
setting. Equal-power control groups retain a quarter's command across its billing segments.

## Solver ownership and bounded work

`optimization/adapters/highs/recovery.py` adds the priority stages to the same
isolated native model. The original financial objective is restored on every
exit. All stages and the final financial solve share the configured solve-time
budget. A reserve stage must prove its optimum before financial optimization.
An interrupted/unproved priority returns no publishable candidate. An existing
accepted plan survives only within its normal validity rules. Financial result
status and bound describe the financial problem subject to the proved recovery
profile, not an unconstrained cost optimum. The separate worker timeout remains
the final process bound.

The shared native budget defaults to 120 seconds and can be set from 120 to 240 seconds. It starts before model construction and is shared by every priority stage and the financial solve. The parent-worker deadline adds 30 seconds for startup and result transport. EV work reserves another five seconds for HA handover, giving a dispatch lead from 155 to 275 seconds. An eligible conservative EV
base is prepared before controlled dispatch and can run alongside it after
sustained EV search. It has its own 30 solver seconds and 30 worker-overhead seconds
and carries no EV
dispatch. A stop in reserve, calibration or any other non-EV phase cannot
authorize the base as an EV fallback.

The HA OS test installation intermittently exhausted the previous 30-second
budget. The larger ceiling gives difficult inputs and slower machines more time.
It does not delay a solve that finishes earlier. The exact cause of those
timeouts has not been established. No Raspberry Pi runtime guarantee follows
from this policy, and a larger budget does not guarantee a feasible candidate
or an optimality proof. HiGHS still uses one thread. These defaults have one
owner in the domain/worker policy. Explicit tighter caller budgets, including
historical replay and shadow comparisons, remain unchanged. Input freshness,
publication validity and the quarter/five-minute planning cadence are unchanged.
The HTTP API and HA synchronization remain asynchronous. Tune further only
using measured construction/solve times, termination reasons and candidate
validation on representative hardware.

The Home Assistant planner uses the absolute and relative cost tolerances in
**Installation → Planning strategy → Advanced**. The HiGHS financial stage can
stop when the incumbent objective minus the native dual bound is within
`max(absolute, relative_percent / 100 × abs(incumbent))`. The defaults are
0.25 in the plan currency and 0.5%. Direct solves without a preference retain
the original 0 absolute and 0.5% relative gap. The worker applies the same
saved tolerances to the controlled solve and its EV-free fallback.

Recovery, appliance service, EV service, calibration and minimum-consumption
priorities keep their existing precision. The no-ERE timing comparison uses
both gaps at zero. An optimal result certifies the configured tolerance on the
modeled cost, which includes wear and terminal battery value. The 120-second
ceiling still applies. A financial timeout can retain an independently
validated feasible candidate without certifying the tolerance. Without a candidate, or with an unproved
priority, no new plan is published. Existing plan validity is not extended.

The [HiGHS MIP timer is local to each run](https://github.com/ERGO-Code/HiGHS/blob/v1.16.1/highs/mip/HighsMipSolver.cpp#L101-L108),
although `getRunTime()` reports cumulative runtime. Each new run receives only
the remaining wall-clock budget. Adding previously spent time would extend the
total. A multi-stage measured regression guards this distinction.

OEP uses HiGHS 1.16 light presolve for active battery calibration because full
presolve in 1.16.1 can classify feasible calibration phases as infeasible.
Installations with batteries sharing an inverter also use light presolve when
there is no scheduled EV work. In the two-battery, mixed-PV regression model,
full presolve had little margin in the 30-second test budget. Other models keep
full presolve for cases such as blocked full-horizon reserve recovery and EV
charging combined with an export bonus.
Export-bonus credit is still checked independently against the annual quota.

After proving the priorities, seed the financial run explicitly with that feasible
column solution. Adding the final priority row otherwise invalidates automatic
incumbent reuse. A short financial search can then retain known feasible recovery
instead of rediscovering a first candidate. Its result still requires independent
validation and is labelled feasible, not optimal, if interrupted.

The battery's existing charge/discharge direction variable prevents discharge
below reserve. Terminal valuation remains zero for energy at or below reserve.
The native valuation formulation also permits a final stock below reserve when
full restoration is impossible. Independent valuation recomputes the accessible
amount from the returned physical stocks.

## Visibility, history and compatibility

The setup view and each HA battery device expose **Reserve status**:

| Raw state | English label | Meaning |
|---|---|---|
| `measurement_unavailable` | Waiting for usable measurements | No current usable planning snapshot. Do not reuse an old SoC |
| `reserve_satisfied` | Reserve satisfied | Current measured energy is at or above the configured reserve |
| `recovery_required` | Recovery required | Below reserve with immediate recovery enabled |
| `below_reserve` | Below reserve | Below reserve. Charging timing follows the financial strategy |

The diagnostic **Mandatory reserve recovery** setting is a separate yes/no
entity. These are app-derived diagnostics, readable without an active command.
They do not assert that physical equipment is charging. The status becomes
unknown-to-the-app when required inputs are unavailable. Every catalogue read
rechecks snapshot validity: expired or future-dated cached measurements cannot
continue to report a usable reserve status. HA uses explicit enum
translations while automation-facing raw states remain stable. Below-reserve
intervals publish fixed-power commands, retaining the calculated charge/idle
target instead of replacing it with a zero-grid follower. After restoration,
the existing permission-gated zero-grid selection can be used again.

The setup wizard labels its status as **at last refresh**: reopening/reloading
settings updates that snapshot without replacing edits in progress. The HA
diagnostic updates during the normal integration synchronization.

Settings and immutable input snapshots retain each battery's policy, actual
initial energy and configured reserve. False is omitted from canonical
installation settings so old default configurations retain their version hashes.
Original plans and their financial evidence are never recomputed or rewritten.
The single active SQLAlchemy database stores the setting on SQLite, PostgreSQL,
MariaDB and MySQL. Existing whole-database transfer includes it.

The continuous self-consumption **reference** retains its existing behaviour:
maximal PV production, no active grid charging, discharge only above reserve.
Mandatory EMS recovery does not turn this reference into an optimized charger.
Both scenarios retain independent real battery inventories.

## Regression proof

`tests/app/installation/test_reserve_recovery.py` contains independent numeric oracles for enabled
versus optional recovery, the 2.0-point hysteresis target and its maximum-SoC cap,
an initial state inside the hysteresis band, usable buffer after recovery,
expensive-first charging, power/grid headroom, several batteries sharing a
converter, direct-DC losses, post-recovery arbitrage, unreachable recovery, zero
accessible terminal value, and the complete 192-quarter horizon. It also checks
deadline/status failure, original-objective restoration, fixed commands and
unchanged reference dispatch. Legacy scalar/shared-AC model paths use the same
policy. Solver regressions cover hysteresis in competing-load, multi-battery,
validation, EV/calibration-priority and planning-pipeline scenarios.

`tests/app/installation/test_installation_app.py` proves real HTTP bootstrap from measured SoC
below reserve through validated commands and consistent setup/snapshot/status
responses. `tests/app/planning/test_publication.py` proves charging/idle admission and rejects
further discharge using updated measurements. Real HA entity/translation tests
cover readable settings/status independent of command expiry. Desktop/mobile
Playwright covers policy editing and retention. Typed installation-store tests
run on all four actual database backends. These are simulation/software proofs,
not physical battery or automation acceptance.
