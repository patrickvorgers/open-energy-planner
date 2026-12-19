# Planner scenarios: Open Energy Planner

Platform evidence: [container validation](https://github.com/patrickvorgers/open-energy-planner/blob/3a564d4c9679b917f81ebb5ac269c9838ae56fe5/solver-experiment/CONTAINER-VALIDATION.md). Historical selected suite: 165 checks on Windows AMD64, Linux AMD64 and emulated ARM64. That experiment did not establish native ARM or Home Assistant app release evidence.

These scenarios elaborate the [requirements](REQUIREMENTS.md) and [technical design](TECHNICAL-DESIGN.md). They are written independently for this project. External projects inform coverage categories only. Their fixtures, test code, numerical inputs and expected results are not reproduced. See [research and coverage](TEST-COVERAGE.md).

The four original economic cases have complete inputs and independent proofs.
The implemented suites now cover a wider range of solver and planner behavior.
The matrix below links the executable evidence and identifies which layer each
test exercises. See the [coverage catalogue](TEST-COVERAGE.md) for additional
scenarios that still need an executable fixture or an independent oracle.

## Executable coverage

| Behavior | Checks through the solver or planning service | Evidence |
| --- | --- | --- |
| Battery economics and physical topology | Exact arbitrage, negative prices, losses, wear, terminal value and the per-battery maximum state of charge ceiling. Multiple batteries, shared import/export limits, independent states, AC/DC routes and invalid flows. | [Economic cases](../tests/app/solver_regression/test_planner_scenarios.py), [shared AC bus](../tests/app/solver_regression/test_shared_ac_bus.py), [mixed hybrid](../tests/app/solver_regression/test_mixed_hybrid.py) |
| PV, contracts and export compensation | Curtailment requires control permission and forecast production. Effective prices change dispatch. Bonus quota is chronological and stored energy cannot masquerade as direct PV. | [Economic cases](../tests/app/solver_regression/test_planner_scenarios.py), [contract tariffs](../tests/app/contract/test_contract_prices.py), [export bonus](../tests/app/contract/test_export_bonuses.py) |
| Horizon, timing and strategy | Mixed-resolution horizons, 192 control quarters, both Amsterdam clock changes, independent cash and minimum imported energy. The clock-change tests use the real worker and parse the resulting HA command document. | [Horizon cases](../tests/app/solver_regression/test_horizon_scenarios.py), [time grid](../tests/app/planning/test_planning_policy.py), [worker publication](../tests/app/planning/test_planning_pipeline.py), [consumption strategy](../tests/app/planning/test_consumption_strategy.py) |
| Reserve, EV and calibration | Resource-constrained reserve recovery, competing EVs, hard EV targets, early departure, calibration hold, and a real-worker calibration witness. | [Reserve](../tests/app/installation/test_reserve_recovery.py), [EV](../tests/app/ev/test_ev_solver.py), [calibration](../tests/app/installation/test_battery_calibration.py), [worker witness](../tests/app/planning/test_calibration_ev_witness.py) |
| Appliance, heat, EV and battery on one connection | Joint thermal/EV/appliance/PV/battery grid limit. Live preparation preserves load ownership. The competing-load tests prove reserve, EV service and a fixed-duration appliance on the same limited connection. | [Thermal solver](../tests/app/thermal/test_thermal_solver.py), [live load preparation](../tests/app/appliance/test_planning_phase_budget.py), [competing loads](../tests/app/solver_regression/test_competing_loads.py) |
| Replanning, failure and HA handoff | No stale or unvalidated plan is published. Timeout fallback is independently checked and cannot issue EV commands. Previous plans provide optional hints. HA tests check command suitability and receipt. | [Planning service](../tests/app/planning/test_planning_pipeline.py), [live lifecycle](../tests/app/planning/test_live_app.py), [EV fallback](../tests/app/planning/test_ev_fallback.py), [warm start](../tests/app/planning/test_live_warm_start.py), [HA controls](../tests/custom_component/integration/controls/test_controls.py) |

The `planner_scenario` marker identifies independently specified outcomes in several
app suites. Other tests cover input admission, integration and failure behavior
without that marker. The CI selector chooses app suites from the diff. A full
candidate runs the native and HA integration suites in
[Checks](../.github/workflows/checks.yaml). See the
[CI scope rules](../docs/development/CI-STAGES.md) for focused candidates.

## Combined regression scenarios

### X01: Price arbitrage across a clock change

Use the real process worker with a frozen 48-hour input, a lossless 1 kWh
battery initially empty, a 4 kW grid and battery limit, and zero household load,
PV, wear and terminal value. One quarter offers import at EUR 0.12/kWh. A later
quarter offers export at EUR 0.40/kWh. Other quarters import at EUR 1.00/kWh and
export at zero.

| Clock change | Charge instant UTC | Export instant UTC | Amsterdam command labels |
| --- | --- | --- | --- |
| Spring | 2026-03-29 00:45 | 2026-03-29 01:00 | 01:45 and 03:00 |
| Autumn | 2026-10-25 00:00 | 2026-10-25 01:00 | Both 02:00, with different offsets |

Cost optimization buys and sells exactly 1 kWh, earning EUR 0.28. No alternative
quarter adds positive margin, and the battery and connection bound the shift
to 1 kWh. Consumption optimization keeps initial and final stock at zero with
no import or export. Check the independent costs, the command powers and all
192 contiguous quarters through the HA plan parser for both strategies.

### X02: Reserve, EV and a dishwasher share limited grid capacity

Four quarters at EUR 0.05, 0.60, 0.20 and 0.01/kWh share a 2 kW grid cap. The
battery starts empty with a 0.50 kWh reserve on a 1 kWh capacity. Mandatory
recovery therefore targets 0.50 + 2% of 1 = 0.52 kWh. The EV asks for 0.50 kWh
at unit efficiency. The dishwasher consumes 0.50 kWh in one quarter and must
finish within 45 minutes once the five-minute execution allowance is reserved.
The fourth quarter is outside the dishwasher window.

| Variant | Battery energy restored | EV energy served | Dishwasher start | Cash cost |
| --- | ---: | ---: | --- | ---: |
| Mandatory reserve, EV leaves after quarter 2 | 0.50 kWh in quarter 1, 0.52 kWh from quarter 2 | 0.48 kWh in quarter 2 | Quarter 3 | EUR 0.425 |
| Optional reserve, EV leaves after quarter 2 | 0 kWh | 0.50 kWh in quarter 1 | Quarter 3 | EUR 0.125 |
| Mandatory reserve, EV leaves after quarter 1 | 0.50 kWh in quarter 1, 0.52 kWh from quarter 2 | 0 kWh | Quarter 3 | EUR 0.137 |

Each EV or dishwasher task uses a full grid quarter when served. In the first
variant quarter 1 fills 0.50 kWh, quarter 2 adds the 0.02 kWh hysteresis top-up
and serves 0.48 kWh EV, and quarter 3 serves the dishwasher. The EV misses
0.02 kWh because mandatory recovery has priority. Its cost is
`0.50 * (0.05 + 0.60 + 0.20) = EUR 0.425`. In the second the two cheapest
eligible quarters cost EUR 0.025 and EUR 0.100. In the third the physical
reserve consumes quarter 1 (`0.50 * 0.05`) before the EV departure deadline,
which prevents service. The quarter-2 hysteresis top-up after departure and the
quarter-3 dishwasher cost `0.02 * 0.60 + 0.50 * 0.20`; the total is EUR 0.137.
Both strategies must satisfy the same service priorities and connection limit. The tests check grid
imports, each battery state, EV delivery, appliance start and independent cost.

### X03: Local contract-year reset during a 48-hour plan

A capped export payment resets at Amsterdam midnight on October 21. The reset
is October 20 at 22:00 UTC. Fixed PV exports 1 kWh in the quarter immediately
before the reset and 1 kWh immediately after it. The base export rate is
EUR 0.10/kWh and the extra payment is EUR 0.04/kWh for the first 100 kWh in
each contract year.

| Measured old counter | Old period credit | New period credit | Total bonus |
| --- | ---: | ---: | ---: |
| 99.60 kWh | 0.40 kWh | 1.00 kWh | EUR 0.056 |
| 100.00 kWh | 0 kWh | 1.00 kWh | EUR 0.040 |

The real contract compiler, solver and command mapper must produce these
amounts, EUR 0.20 of base export income and 192 command quarters. Replan twice
from the same measured inputs and verify both calculations use the same stored
counter. See the [contract regressions](../tests/app/contract/test_contract_bonuses.py).

### X04: Two batteries, two EVs and hot water on a 2 kW connection

Use 192 quarters, two separately measured stationary batteries at 0.10 and
0.25 kWh, and mandatory reserves at 0.60 and 0.75 kWh respectively. On 1 kWh
capacities the hysteresis targets are 0.62 and 0.77 kWh, so combined recovery
needs 1.39 - 0.35 = 1.04 kWh. The first two quarters together import at most
1 kWh toward that target. The two EVs each need 0.50 kWh at unit efficiency.
The first leaves after quarter 3 and the second after quarter 4. Quarter 3 must
reserve 0.04 kWh for the remaining hysteresis recovery, so the first EV receives
only 0.46 kWh. The second receives its full 0.50 kWh in quarter 4. A lossless
tank starts at 35 °C, must finish at 40 °C and stores 0.10 kWh per degree,
requiring one more 0.50 kWh heating quarter. The only cheap heating quarter is
index 100 on day two.

The five imports cost `0.50 * (0.50 + 0.60 + 0.70 + 0.80 + 0.02) = 1.31 EUR`.
Under either strategy, verify the combined battery state stays within both
targets after quarter 2, both end at 0.62 and 0.77 kWh after quarter 3, the EV
delivery matches the shared recovery quarter, and the final tank reaches 40 °C.
Do not select an arbitrary battery split within reserve recovery where more than
one split is optimal.
[Combined solver tests](../tests/app/solver_regression/test_competing_loads.py)

### X05: A warm EV calculation times out after the EV session changes

First produce a validated plan containing a real discharge hint. Hold the next
warm solver call open, queue a replacement EV session and then inject an EV
time-out at the worker boundary. The primary attempt has 120 seconds. The
independently verified base attempt uses 30 seconds and has no battery hints or
EV controls. It originated from the superseded input, so it cannot replace the
published plan. The coordinator must replan on the updated session, omit
incompatible hints, and produce exactly one new plan carrying only the
replacement session at the HA receiver. The time-out is injected. Real HiGHS
runs the other lanes. [EV fallback tests](../tests/app/planning/test_ev_fallback.py)

### X06: Corrected PV forecast changes curtailment and grid following

A battery starts empty and needs 0.50 kWh of reserve. In the first quarter,
0.75 kWh of PV charges the battery at 2 kW and exports the remaining 0.25 kWh
at an export cost of EUR 0.20/kWh. That costs EUR 0.05, less than switching off
PV and buying 0.50 kWh for EUR 0.15. The first command must stay at -2000 W even
though the battery can follow the grid later.

The original second quarter has 1 kWh PV and no demand. Permitted curtailment
avoids a EUR 0.20 export charge and allows zero-grid following. Without
permission the PV stays uncontrolled and grid following is inactive.
A corrected forecast replaces that PV with a 0.25 kWh load. The plan costs
EUR 0.125 overall, leaves PV enabled where controllable and suspends zero-grid
following during import. It resumes following in the idle third quarter.
Both command documents must parse at the HA boundary.
[PV correction tests](../tests/app/solver_regression/test_planner_scenarios.py)

### X07: Replay a portable solver export with no installation files

Compile effective purchase and sale rates of EUR 0.31 and EUR 0.10/kWh.
Freeze a measured export counter of 99.60 kWh against a 100 kWh bonus cap.
Capture a round that timed out and move the JSON into an empty working
directory. The replay uses the compiled inputs from the file and must not
require installation records. The same 1 kWh fixed export earns EUR 0.10 base
income and `0.40 * 0.04 = 0.016 EUR` bonus. Independently validate the
EUR -0.116 cash cost. This proves that the file supplies the numerical solver
inputs in this case. It does not test a different solver build or guarantee
that the same time-out would recur.
[Portable replay test](../tests/app/runtime/test_solver_replay.py)

### X08: Generated whole-watt dispatch against an independent oracle

Use a fixed seed to generate 24 two-quarter installations. Sweep a limiting
capacity, import limit and export limit with profitable and unprofitable sales,
while varying efficiencies, wear and the purchase price. Enumerate every feasible
export watt and calculate the minimum whole-watt purchase needed to support it.
Exact fractions determine the best executable cash cost. The continuous
relaxation is a separate bound. In cases where the optimum lands between whole
watts, verify the executable schedule against the discrete oracle and the
native bound against the continuous and discrete limits.
[Generated dispatch tests](../tests/app/solver_regression/test_generated_dispatch.py)

### X09: Portable incident replay corpus

Replay three independently reconstructed failures from local capture files.
An unreachable 2 kWh household load behind a 1 kWh grid quarter remains
infeasible. A dark quarter stays enabled despite a negative export price
while the subsequent producing quarter curtails. An EV limited to a
0.50 kWh target imports exactly that amount at EUR -0.30/kWh even when a
second negative-price quarter is available. The file remains unchanged.
These are synthetic reconstructions, so the results check the underlying
failure modes rather than claim timing reproduction for a specific home.
[Incident replay tests](../tests/app/runtime/test_solver_replay.py)

### X10: Repeated live planning across an outage and restart

Advance a composed app across a simulated day boundary with real HTTP captures,
a controlled clock, SQLite persistence and the process solver. The provider
becomes unavailable after the first plan expires. Recovered forecasts and a
new measurement must publish a new plan at the next boundary. Restart while
that plan is still valid. The app snapshot and HA command-status endpoint
must remain inactive until a fresh report enables a new plan. Verify all
three plans use the measured SoC of their own round and the historical plans
reopen with unchanged contents. X03 separately reopens the
durable export counter between replans and verifies that the forecast does
not spend measured quota.
[Multi-day live test](../tests/app/planning/test_live_app.py)

### X11: A second-day bonus boundary inside one PV control quarter

PV can export 1 kWh in the quarter starting at 06:00 UTC on the second day.
The base export costs EUR 0.10/kWh and bonus eligibility starts at 06:07.
A EUR 0.20/kWh bonus makes keeping the whole quarter on profitable by
`8/15 * 0.20 - 0.10 = 1/150 EUR` with uniform power. A EUR 0.16/kWh bonus
makes the whole quarter cost money, so it switches off. Assert the same state
on both billing segments and exactly one physical command at that quarter
in the 192-quarter document accepted by the HA parser.
[Second-day contract test](../tests/app/contract/test_contract_bonuses.py)

### X12: Combined PV and battery export earns bonus after converter losses

Fixed 0.75 kWh DC solar contributes 0.60 kWh at the AC meter. At 4 kW
connection capacity only another 0.40 kWh can reach the meter, requiring
0.50 kWh at the battery terminal. At 8 kW connection capacity the battery
can use all 0.80 kWh of initial stock, delivering 0.576 kWh after cell and
converter losses. Check gross metered export of 1.00 and 1.176 kWh
respectively. Both plans can collect only 0.75 kWh of bonus for EUR 0.03.
[Export topology tests](../tests/app/solver_regression/test_planner_scenarios.py)

### X13: Incomplete tariffs shorten a live worker plan

Start at 12:07:30 UTC with a 48-hour demand forecast and only one or two
priced quarters. Each complete quarter has 0.40 kWh of fixed demand.
The first priced quarter has only 7.5 minutes left, so its import is
0.20 kWh at EUR 0.30/kWh. A second priced quarter adds 0.40 kWh at
EUR 0.50/kWh. Expected cost is EUR 0.06 or EUR 0.26. The real worker and
HA parser must retain only these priced intervals and limit execution to
the provider expiry at 12:12 UTC even if the command document includes a
later priced quarter.
[Short-horizon worker tests](../tests/app/contract/test_contract_prices.py)

### X14: Battery maximum state of charge caps charging

A lossless 1 kWh battery with 4 kW limits has an 80% charge ceiling, leaving
0.8 kWh usable for charging. In three quarter-hour intervals with purchase
prices of EUR 0.10, 0.20 and 0.50/kWh, the last interval has 1 kWh of demand
and there is no solar, reserve, wear or terminal value. Without a ceiling the
battery buys 1 kWh at EUR 0.10 and costs EUR 0.10. With the ceiling it buys
0.8 kWh in the first quarter and 0.2 kWh in the last, costing
`0.8*0.10 + 0.2*0.50 = 0.18 EUR`. The battery ends the quarters at 0.8, 0.8
and 0 kWh with commands -3200, 0 and +3200 W.

In a second case the same 80% battery starts at a measured 0.9 kWh. Quarter
prices are EUR 1.00, 0.10 and 0.50/kWh with demand of 0.2, 0 and 0.8 kWh.
The battery may discharge 0.2 kWh to 0.7 in the first quarter, charge only
0.1 kWh to 0.8 in the second and discharge 0.8 kWh in the third. The independent
cash cost is `0.1*0.10 = 0.01 EUR`, with commands +800, -400 and +3200 W.
Starting above the ceiling never permits charging above it. The independent
validator rejects a submitted flow that charges above the ceiling.

During active periodic calibration the 80% ceiling yields to the full-charge
requirement. Starting at 0.7 kWh, calibration charges 0.3 kWh to reach 1 kWh
and validate the negative-price cash cost `-0.3*1 = -0.30 EUR`. After calibration
releases, normal charging returns to the configured ceiling.
[Charge ceiling tests](../tests/app/solver_regression/test_planner_scenarios.py)

### Repeat the coverage review

Start with the [requirements catalogue](TEST-COVERAGE.md) and verify which
behaviors already have independent assertions. Then check interactions
between timing, inputs, dispatch, settlement and the HA command. Add a
combined regression when the component checks would all pass if that
interaction broke. Prefer stable incident reproductions and bounded variants
that strengthen a numerical or physical claim. X11 through X13 cover the
second-day tariff and command, post-conversion bonus and truncated-horizon
publication cases found by this pass. Repeat the check when requirements,
physical topologies, provider contracts or publication rules change.

The combined scenarios exercise specific mixed installations and failure
sequences. Keep adding independently checkable cases when requirements,
physical topologies, provider contracts or publication rules change. Native
hardware behavior still needs platform evidence.

## 1. Common contract

Unless overridden explicitly:

- Optimization strategy is `minimize cost`. The separate `minimize consumption` strategy first minimizes gross imported kWh and then minimizes economic costs among equally minimal-import plans. Do not expect the arbitrage and negative-price imports below under that objective. See P37–P39 in the coverage catalogue for the strategy checks.

- Time starts at `2026-02-03T00:00:00Z`. Each interval is 15 minutes, duration `0.25 h`. All values in a table are constant over their interval. Small horizons isolate the calculation and do not replace the product's 48-hour horizon.
- Use EUR, kWh and W. Prices are effective import/export prices in EUR/kWh, already including any applicable contract formula. No additional tax, fixed fee or bonus is implicit.
- Positive grid power means import. Positive battery power means discharge. Energy volumes for each direction are non-negative. A negative export price means paying to export.
- Battery energy is internal stored energy. `E_next = E + eta_charge * charge_AC - discharge_AC / eta_discharge`. Every conversion is counted once. Power limits refer to the AC battery connection unless a case explicitly uses DC routes.
- One-way limits of 4000 W permit at most 1 kWh per interval. Battery minimum energy is 0 kWh. No simultaneous charging/discharging of the same battery. No simultaneous import/export at the same modeled grid connection. This does not prohibit historical meter readings containing both directions within an interval, or all possible transfers between different batteries.
- No unmodeled energy sink, artificial load, invented production or unbounded circulation is permitted. PV may be curtailed only where explicitly authorized. All demand must be met by allowed routes.
- Battery wear defaults to zero. When enabled: `wear_cost = wear_cost_per_kwh * internal_discharged_energy`. Charging is not charged again. Capacity and minimum SoC do not scale this rate.
- Cash cost `C = import_cost - export_income - bonus + wear_cost`. A negative cost is net income. Planning objective `J = C - V(E_end)`. The initial stock value is a constant for a planning run and does not change its optimum.
- Financial evaluation is different: `C_eval = C + V_start - V_end`, with the separately recorded hardware-stock adjustments where applicable. `J` is not a realized savings figure. Net cash and stock value are always reported separately.
- Terminal functions supplied by these fixtures isolate planner behavior. They are not a hidden decision about how production derives terminal prices beyond available forecasts. That method remains to be validated separately.
- Each case expects a valid optimum unless its status is explicitly different. Check optimality status and an independently recomputed cost. A successful return or a finite objective alone is insufficient.

### Numerical acceptance

Use exact decimal/rational arithmetic for the reference calculations below. Proposed initial assertion tolerances: `1e-6 kWh` for energy and `1e-6 EUR` for these small-case costs. These are test-proposal tolerances, not permission to violate physical limits or production defaults. Record the actual solver feasibility/optimality settings and justify any change.

The published whole-W command must also remain executable. A non-integer-W optimum may differ after command conversion. Test the converted plan against an independently feasible bound instead of pretending rounding has no effect. The four base cases have whole-W schedules. Do not weaken an assertion automatically when a dependency update fails it.

## 2. S01: Buy low, sell high

Requirements: BAT-03, BAT-12, SOLVER-02/04, DEV-10/12.

### Inputs

- One battery: capacity 1 kWh, initial energy 0 kWh, charge/discharge limits 4000 W, both efficiencies 1.
- Grid: import/export limits 4000 W. No PV, household load, wear or bonus. Terminal value `V(E) = 0`.

| Interval | Buy price | Sell price | Household energy | PV energy |
|---|---:|---:|---:|---:|
| t0 | 0.12 | 0.04 | 0 | 0 |
| t1 | 0.50 | 0.40 | 0 | 0 |

### Expected optimum

| Interval | Grid import | Grid export | Battery charge AC | Battery discharge AC | End energy | Battery command |
|---|---:|---:|---:|---:|---:|---:|
| t0 | 1 | 0 | 1 | 0 | 1 | -4000 W |
| t1 | 0 | 1 | 0 | 1 | 0 | +4000 W |

`C = 1 * 0.12 - 1 * 0.40 = -0.28 EUR`. `J = -0.28 EUR`.

Proof: each purchased kWh carried from t0 to t1 earns 0.28 EUR. At most 1 kWh can traverse the route because of capacity and both interval limits. Maximum transfer therefore attains the lower bound `C >= -0.28`. Other allowed purchases/sales cannot improve it. The economic energy schedule is unique. Internal solver variables need not be.

The self-consumption reference has no household demand or PV, never grid-charges for arbitrage, and remains empty. Its cost is 0 EUR. For this isolated case, optimized savings are 0.28 EUR with equal start/end stock value.

### Companion cases

| ID | Change | Independently expected result |
|---|---|---|
| S01-L | Charge efficiency 0.80. Discharge efficiency 0.90 | Import 1 at t0. Store 0.80. Export 0.72 at t1. Cost `0.12 - 0.72*0.40 = -0.168 EUR`. Discharge command +2880 W. |
| S01-W | Original efficiencies. Wear rate 0.35 EUR per internal kWh discharged | Discharging the stored 1 kWh would cost `-0.28 + 0.35 = +0.07 EUR`. Optimal throughput and cost are zero. |
| S01-E | Original efficiencies. Wear rate exactly 0.28 EUR per internal kWh discharged | Every feasible discharge quantity from 0 to 1 kWh has cost zero. Assert the optimum and invariants, not a unique schedule. No unagreed tie-break preference. |
| S01-P | Original inputs. Battery charge limit 2000 W | Charge/export 0.50 kWh. Cost -0.14 EUR. Capacity alone must not determine throughput. |
| S01-G | Original inputs. Grid import limit 1000 W | Charge/export 0.25 kWh. Cost -0.07 EUR. |
| S01-R | Initial energy 0.40. Hard minimum 0.40. Capacity 1.40 kWh | Use the additional 1 kWh as in S01. Finish at 0.40. Cost -0.28 EUR. Never discharge the reserve. |

## 3. S02: Negative import prices without fictitious consumption

Requirements: MODEL-01, PV-04, BAT-12, SOLVER-04.

### Inputs

One interval. Battery capacity 1 kWh, initially empty, 4000 W limits and unit efficiencies. Grid limits 4000 W. Buy price -0.16 EUR/kWh. Sell price -0.24 EUR/kWh. No PV, household demand, wear or bonus. Terminal value zero for this isolated case.

### Expected optimum

Import and charge exactly 1 kWh. Finish with 1 kWh. Battery command -4000 W. Export and discharge are zero.

`C = -0.16 EUR`. `V_end = 0`. `J = -0.16 EUR`.

Proof: import earns 0.16 EUR/kWh, but only the 1 kWh of free battery capacity is an allowed sink. No route can consume additional energy. Filling the battery attains the bound `C >= -0.16`. Simultaneously cycling energy, labeling a disabled load as consumption, or importing more than the connection allows must fail validation.

This fixture deliberately assigns zero terminal value. It proves physical boundedness at a negative price, not the production valuation policy.

### Companion cases

| ID | Inputs differing from S02 | Independently expected result |
|---|---|---|
| S02-F | Battery initially full | No import, no throughput, cost zero. A full battery is not an unlimited negative-price sink. |
| S02-N | Remove the battery. No other loads | No import/export and zero cost. No SoC input required. |
| S02-PV | No battery. PV available 1 kWh. Load 0.40 kWh. PV supports only full on/off. Buy +0.20, sell -0.08 | Keep PV on. Consume 0.40, export 0.60. Cost +0.048 EUR. Switching off would cost +0.080 EUR. Negative export price alone does not justify shutdown. |
| S02-OFF | S02-PV but buy price +0.10 | Switch PV off and import 0.40. Cost +0.040 EUR, below +0.048 EUR with PV on. |
| S02-NC | S02-OFF but PV cannot be controlled | PV stays on. Export 0.60. Cost +0.048 EUR. Authorization is a hard boundary. |

Partial PV output is forbidden in these on/off companions. A separate controllable-power fixture may allow partial curtailment. Do not quietly substitute one capability for the other.

Confirmed reference policy: PV is not curtailed in response to prices. With no battery in these companions, the reference consumes 0.40 kWh and exports 0.60 kWh. Its cost is 0.048 EUR. Thus S02-PV has zero savings, S02-OFF saves `0.048 - 0.040 = 0.008 EUR`, and S02-NC has zero savings. These are synthetic deterministic comparisons. Real available-PV estimates must retain their quality label.

## 4. S03: A partially used, chronological bonus cap

Requirements: PRICE-06/08/09/10/11, UI-14/15, SOLVER-04.

### Synthetic rule and inputs

This is an invented test contract, not a claim about Zonneplan or NextEnergy terms.

- Two intervals. No battery or household load. PV energy available is 1 kWh each interval. Continuous PV curtailment from 0 to 4000 W is explicitly permitted. Grid export limit 4000 W. Import cannot create an allowed load.
- Base export prices: t0 = -0.03 EUR/kWh. T1 = -0.07 EUR/kWh.
- Bonus: +0.13 EUR per eligible direct-PV-export kWh, on the first 2 kWh in this period. Previously used qualifying volume is 1.60 kWh. 0.40 remains.
- For this rule the stored counter is capped credited volume: `b_t = min(eligible_export_t, max(0, 2 - q_t))`. `q_next = q_t + b_t`. A different rule may count gross volume, but must say so explicitly.
- Eligibility and counter advancement are chronological. A candidate plan reads the initial counter. Planning does not update the actual realized counter.

### Expected optimum

| Interval | Direct PV export | PV curtailment | Credited bonus volume | End credited counter |
|---|---:|---:|---:|---:|
| t0 | 0.40 | 0.60 | 0.40 | 2.00 |
| t1 | 0 | 1.00 | 0 | 2.00 |

PV command: 1600 W at t0 and 0 W at t1. Base export cost = `0.40 * 0.03 = 0.012 EUR`. Bonus = `0.40 * 0.13 = 0.052 EUR`. Total `C = J = -0.040 EUR`.

Proof: the remaining 0.40 kWh earns a net 0.10 EUR/kWh at t0 and only 0.06 at t1. Beyond the cap all export incurs a charge. Maximum net benefit is therefore `0.40*0.10 = 0.040 EUR`, achieved by the stated schedule. Do not pay the bonus on curtailed energy or reset the cap between intervals.

### Companion cases

| ID | Change | Independently expected result |
|---|---|---|
| S03-F | Initial credited counter 2.00 | No bonus remains. Curtail all PV. Cost zero. |
| S03-Z | Initial credited counter zero | Export both kWh, consume full cap. Base cost 0.10, bonus 0.26. Cost -0.16 EUR. |
| S03-ORDER | No curtailment permitted. Initial counter 1.60. Sell prices t0=-0.03, t1=+0.05 | Export 1 kWh both intervals. Credit only first 0.40 at t0. Cost `0.03 - 0.05 - 0.052 = -0.072 EUR`. The solver cannot assign the first-volume bonus to a later interval instead. |
| S03-ROUTE | No PV. Initially stored battery energy, export price -0.03, direct-PV-only bonus | Battery export earns no bonus. Retain energy. An energy label must not make stored energy newly generated PV. |
| S03-REPEAT | Evaluate the original case twice from the same input snapshot | Same optimum. Actual stored counter remains 1.60 until qualifying realization is ingested. |

The explicit counter semantics above are fixture inputs, not permission to assume every real supplier uses this definition. Contract-year reset, gross-volume counting and other eligibility definitions need their own cases in the catalogue.

The confirmed reference performs no price-driven curtailment. It therefore exports 1 kWh in each interval, credits 0.40 kWh of bonus in t0 and finishes with a credited counter of 2.00. Reference cost is `0.03 + 0.07 - 0.40*0.13 = 0.048 EUR`. Optimized savings are `0.048 - (-0.040) = 0.088 EUR`. There is no battery-stock difference in this case. Both scenarios start with the same remaining bonus budget, then advance their own counters.

## 5. S04: Preserve valuable energy beyond the horizon

Requirements: HORIZON-06/07/09, UI-05/12/13, SOLVER-04.

### Inputs

- Two intervals. Battery capacity/initial energy 1 kWh, minimum zero, efficiencies 1, limits 4000 W. No PV, load, wear or bonus.
- Buy price both intervals 0.30 EUR/kWh. Sell prices t0 = 0.10 and t1 = 0.14 EUR/kWh.
- Terminal function supplied to the test: `V(E_end) = 0.28 * E_end`, with sufficient assumed subsequent feasible use for the whole 1 kWh. This supplied function is not an API forecast beyond its coverage.

### Expected optimum

Hold 1 kWh throughout. Both battery commands 0 W. Cash cost zero. Terminal value 0.28 EUR. Planning objective `J = -0.28 EUR`.

Proof: exporting a kWh earns at most 0.14 EUR but forfeits 0.28 EUR of terminal value. Importing costs 0.30 EUR per kWh, so replenishment cannot improve the result. Retention is optimal. With the same start/end stock value, this period's evaluated cost is zero, not a realized gain of 0.28 EUR.

### Companion cases

| ID | Change | Independently expected result |
|---|---|---|
| S04-NOV | Set terminal function to zero, for comparison only | Export 1 at t1. Cash cost/objective -0.14 EUR. Final energy zero. This isolates the unwanted horizon-end depletion. |
| S04-LIM | `V(E)=0.28*min(E,0.25)+0.06*max(E-0.25,0)` | Retain 0.25 and export 0.75 at t1. Cash cost -0.105, terminal value 0.070, objective -0.175 EUR. Command +3000 W at t1. Do not value all stock at the best marginal price. |
| S04-LOSS | Original linear terminal function defined by later AC use at 0.28 EUR/kWh, but discharge efficiency 0.90 | Internal terminal value is 0.252 EUR/kWh. Retain all. Apply the discharge loss once, not twice. |
| S04-SHORT | Published price coverage ends at t1. No additional forecast | Keep the supplied terminal method, flag shortened horizon, invent no missing zero-price intervals. Same optimization result as S04 with that input. |
| S04-COUNT | Present the future use used in terminal value as an explicit later in-horizon slot instead | Remove that same use from residual value. Total economic benefit must not be credited twice. Exact numerical fixture to be expanded before implementation. |

## 6. Independent oracle and release gate

### R01: Reserve recovery precedes both strategies

Two quarter-hour intervals. No PV or household load. One 2-kWh battery initially contains 0.50 kWh. The configured minimum is 1 kWh and mandatory recovery is enabled. Charge limit 2000 W, grid import limit 4000 W, unit efficiency, no wear/bonus, zero terminal value. Buy prices are 0.50 and 0.10 EUR/kWh. Sell price is zero in both intervals.

Expected for either strategy: charge 0.50 kWh in t0 (command -2000 W) to
reach the 1.00 kWh physical reserve, then charge the remaining 0.04 kWh
hysteresis top-up in t1 to reach the 1.04 kWh target and hold it. Imported
energy is 0.54 kWh and cost is `0.50 * 0.50 + 0.10 * 0.04 = EUR 0.254`.
Waiting until t1 cannot restore the reserve at its earliest feasible time and
would violate mandatory recovery. Charging more than 0.54 kWh is neither
required for the target nor beneficial under the fixture's prices/terminal
value. The measured initial state below the reserve must not cause false
infeasibility.

The charge limit makes the first interval's end the earliest feasible physical
reserve recovery time, while the 0.04 kWh hysteresis top-up starts immediately
in t1. No assumption about subinterval switching is needed. This numerical
recovery example supplements the four initial economic cases and P07. Without
mandatory recovery the behavior must instead follow the chosen objective and
its ordinary bounds. Do not apply the recovery override unconditionally.

### Oracle requirements

For each executable planner scenario, retain:

1. Stable case ID, purpose, requirements and all physical/contract/terminal inputs.
2. Frozen UTC intervals and explicit duration. No live weather, price service, wall clock or production HA.
3. A candidate schedule and hand proof, or exhaustive enumeration with a stated finite domain and resolution. Enumeration of a discretized grid alone does not prove a continuous optimum.
4. Expected feasibility, optimum or proven bound, and an explicit uniqueness statement.
5. Recomputed energy, SoC, per-route losses, cash components, bonus counters and terminal value.
6. Adapter status checks and the applicable numerical tolerances.
7. Counterexample mutations that the independent validator must reject: excessive SoC, excess power, missing loss, duplicate bonus, fictitious energy or a rounded command violating a limit.

Do not call the model under test to generate its own expected answer. Do not approve a snapshot merely because a solver/library changed. Multiple optimal schedules are acceptable unless an independently specified tie-break is being tested. A secondary preference may not worsen primary economic cost.

All enabled first-release scenario groups must actually run in required CI. Unavailable solver dependencies, missing expected results or silent skips must block release rather than appear as passed scenario coverage. Keep performance measurements separate from correctness gates. No hardware-independent time threshold is claimed yet.

## 7. Independent validation

The independent [arithmetic audit](scenario-arithmetic-audit.json) retains 30 exact checks and 30,906 candidate evaluations. Finite enumeration supplements the continuous proofs. It is not the solver's own expected answer.

The [maintained regression contracts](SOLVER-REGRESSION-MIGRATION.md) cover horizon energy, shared grid limits, converter losses, stable identities, whole-watt commands and independent costs. Component/scenario isolation and native status/error boundaries have separate tests. Hand-fixed reference traces validate specific scenarios. Automatic reference behavior is covered by the savings suites. See [coverage contracts](TEST-COVERAGE.md) for the wider product acceptance boundary.

## Application publication acceptance: implemented, separate from optimizer oracles

The current [planning/publication tests](../tests/app/planning/test_planning_pipeline.py)
retain independently derived -.28 EUR and -.34 EUR cycles, converter/cell losses
and integer-watt capacity boundaries. Temporal/IO faults check that invalid,
stale or unpersisted candidates do not replace accepted plans. The
[solver regression contracts](SOLVER-REGRESSION-MIGRATION.md) define compatible numerical and physical expectations. These are synthetic acceptance outcomes, not measured household savings.
