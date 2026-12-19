# Consumption-priority planning

The app supports two persistent manual strategies: **Minimize cost** (default)
and **Minimize consumption**. Configure the choice in Installation settings.
There is no HA strategy selector or automatic strategy switching.

## Objectives and the rolling horizon

A rolling 48-hour horizon moves the final interval but does not remove its
boundary. Treating starting battery energy as free can manufacture lower import
by leaving an empty battery just outside the calculation.

Consumption planning uses these lexicographic priorities:

1. Restore mandatory reserves to their 2.0-point hysteresis targets at the
   earliest feasible interval ends, using the existing reserve-recovery policy
   and all physical limits.
2. Minimize **corrected grid import**, in grid-side kWh:

   ```text
   gross grid import within the horizon
   + sum over batteries(
       max(0, initial internal stock - final internal stock)
       / grid-to-internal charging efficiency
     )
   ```

3. Prove the best feasible corrected import is within 1 Wh of the global
   minimum over the horizon. Cap corrected import at that feasible value, then
   minimize the complete monetary objective, including effective tariffs,
   bonuses, wear and terminal inventory value.

There is no arbitrary conversion weight between money and kWh. Export cannot
offset import. Each battery's deficit is evaluated separately. A surplus on a
second battery does not cancel it. Surplus stock receives no primary credit,
so negative prices or high financial terminal value cannot buy extra imports.

For a configured installation, charging efficiency is cell charge efficiency ×
battery DC connection efficiency × inverter efficiency. Single-network models
use cell × grid-converter efficiency. Shared-AC models use cell × that battery's
AC charger efficiency. No discharge loss is applied again: validated end stock
already reflects discharge losses. Direct PV/DC charging retains its physical
efficiency advantage in the energy balance, but hypothetical replacement is
always measured from the grid boundary.

Example: ending with 0.8 internal kWh less than the start, with 80% total charging
efficiency, adds 1 kWh to the primary objective. This is **not** an instruction to
charge that kWh before the plan ends. No hard final-SoC target is added. A
lossless battery may still end lower when corrected primary results tie and
the financial objective prefers it. That depletion is not reported as free
primary-objective improvement.

This is deliberately conservative. It assumes grid replacement rather than
predicting free sunshine after the horizon, so it can preserve more starting
stock than hindsight needs. Every new plan uses its own measured initial stock.
The correction is local planning evidence, never summed as realized import or
retrospective savings. Actual gross import and financial savings retain their
existing independent accounting. The monetary terminal valuation is unchanged.

## Solver and independent checks

The same HiGHS model/adapter handles both strategies. Reserve recovery, primary
kWh optimization and financial tie-breaking share the existing native time
budget. The parent process retains its existing bounded timeout.

HiGHS uses a 1 Wh (0.001 kWh) absolute gap for the consumption proof, with
zero relative gap. The cost solve caps corrected import at the feasible value
found during the proof, with a separate 1e-8 kWh numerical allowance on the
constraint. A primary stage that times out without proving the 1 Wh gap
returns no publishable candidate.
An interrupted financial stage may publish a validated feasible result with
explicit `feasible` status. This does not claim the cheapest tie-breaker.

Independent physical/financial validation remains mandatory. A separate pure
evaluator recalculates real import and replacement from detached end stocks.
Publication checks the reported primary bound using the constraint allowance
plus 1e-7 kWh for independent numerical validation. The final plan may improve
on the reported bound by up to the 1 Wh proof gap. It checks arithmetic
consistency, not a second mathematical proof of global optimality. Independent
small scenario oracles validate the chosen decisions.

Each consumption plan freezes `consumption_objective`: gross grid import,
hypothetical terminal replacement, corrected import, the accepted primary bound,
constraint tolerance and method. Overview shows the breakdown with the selected original
plan. Repricing an archived plan does not rewrite it or its strategy.

## Persistence and activation

The requested choice lives in the `planning` document namespace of the shared
active SQLAlchemy database. SQLite, PostgreSQL, MariaDB and MySQL use the same
store. Complete backend transfer includes it. No secrets or connection settings
are stored there. Unreadable strategy settings explicitly block new planning
until a valid manual choice is saved.

Authenticated `GET /v1/strategy` exposes the saved `requested` preference and its
configuration `issue`. It does not read published or acknowledged plan archives.
`PUT /v1/strategy` accepts `strategy` and `expected_strategy` for compare-and-set.
Strategy saves do not alter the physical configuration revision, discard fresh
measurements, reset reference simulation, or rewrite history/counters. They
request a complete replacement round. When idle, the planner can start it
immediately. With a calculation in progress, the replacement waits for the
next eligible boundary. A candidate for the previous strategy cannot publish.

An existing published plan retains only its normal validity until replacement.
Failed calculation does not extend it. Home Assistant acknowledgement and command
validity remain part of plan execution, independent of Installation settings.
Acceptance never proves physical execution. No integration protocol change or
additional HA command entity is necessary.

Installation loads its saved preference independently of the physical settings.
A slow or unavailable preference request does not delay rendering the connection,
solar or battery settings. The preference refresh preserves unsaved selections
and their compare-and-set baseline. Background preference reads yield to explicit
saves, reloads and discards. Discovery and price polling share any pending preference
read, so slow successful responses can finish. Explicit saves and reloads start a
new read without waiting for an older background request. Configuration read failures remain visible
beside the preference and retry automatically. If an explicit preference reload
fails, its old saved value and compare-and-set baseline become unknown. Physical
settings remain usable. The next successful background read restores the current
saved preference before editing is available again. Ordinary background failures
retain existing manual drafts and their confirmed baseline. Installation does not compare
requested, published and accepted strategies or reconstruct archived plans.

## Regression evidence

`tests/app/planning/test_consumption_strategy.py` covers negative prices, equal-import price
arbitrage, stock depletion, in-horizon solar replacement, converter losses on
all three model types, multiple batteries, capped bonuses, financial terminal
value, mandatory reserve precedence, unproved primary results and inconsistent
reported objective evidence. The real worker test retains the 192-quarter horizon.
`tests/app/planning/test_live_app.py` checks delayed manual activation, unchanged old commands
and archived plans, stale-write rejection, and separate HA acknowledgement.
Database persistence runs on all four real backends. Browser tests save/reload
the choice at desktop and mobile sizes.
