# Settlement and measured battery savings

The app owns measured settlement. Home Assistant transfers bounded Recorder
energy evidence through the existing integration. No solver, physical device
control, separate database or executable contract language is introduced.

## Calculation boundaries

Planning and Savings answer different questions:

| View | Basis |
| --- | --- |
| Planning | Original future forecasts and tariffs, with economic cost including battery wear and terminal inventory valuation. |
| Savings | Recorded AC grid and battery flows, with net electricity cash cost compared against the same measured home and solar without storage. |

Planning's independent self-consumption and without-battery forecasts remain in
`forecast.py`, `reference.py` and `scenarios.py`. `windows.py` provides read-only
costs for timezone-aware subperiods of an original plan. A different chart window
does not optimize again or change original valuation curves, prices or bonus
chronology. Whole-plan evidence remains separate from selected-period amounts.

Measured Savings uses `measured-battery-cash-uncapped`. It runs no continuous battery
simulation and needs no historical SoC, original physical forecast, wear rate or
terminal valuation. It does require frozen, disjoint AC measurement bindings,
published prices and dated contract rules.

### Revaluing original plans

The correction worker scans up to twenty historical plans per round. It
compares the corrected contract revision, valuation method and starting
balances actually used by each original and reference scenario. A new counter
book can resume the scan without creating a new valuation for unrelated
changes. Matching results are reused after restart. Each result records the
counter book and evaluation time used when it was first calculated. The
worker reads a cached result before switching to it. A damaged or missing
cache entry leaves the last successful financial result available.

One activity summarizes the newly committed results, including those saved
before an interruption. Reuse-only batches add no success entry. Individual
failures retain their archived-plan
context and recovery guidance. The correction worker keeps existing valuation
documents and leaves settled daily totals and original plans intact.

## Cash calculation flow

```mermaid
flowchart TD
    E[Recorded AC energy] --> A[Actual electricity bill]
    E --> R[Remove measured battery exchange]
    R --> B[Without-battery electricity bill]
    T[Published prices and contract rules] --> A
    T --> B
    C[Bonus rates and eligibility windows] --> A
    C --> B
    A --> M[Match accepted quarters]
    B --> M
    M --> S[Saving = without-battery cost minus actual cost]
    S --> D[Daily report and cash index]
```

## Measured reconstruction

`accounting.measured_cash_flows` computes household demand from the frozen signed
energy terms. Subtracting measured AC solar yields the no-battery net exchange.
Its difference from recorded net grid exchange removes the measured battery
contribution. A positive difference first reduces recorded gross export and then
adds import. A negative difference first reduces import and then adds export.
Zero difference preserves both recorded gross directions, including quarters
that imported and exported at different times.

No extra inverter, DC or cell efficiency is applied to these already normalized
AC meters. There is no reconstructed battery stock. Missing or contradictory
meter evidence invalidates its interval, not later valid intervals. Raw meter
evidence is never replaced with forecasts or current readings.

This is a quarter-energy reconstruction, not independently measured alternate
reality. Within-quarter sequencing is unknown. Actual solar curtailment, hybrid
conversion/clipping and flexible-load timing are retained rather than simulated
away. The result measures the battery's electricity cash contribution and does
not isolate every effect of energy management.

## Cash and bonus accounting

`bill` splits Savings quarters at published-price, dated-contract and bonus-window
boundaries. Partial splits use uniform energy rates and retain estimated quality.
For each side:

```text
electricity cost = purchase - export income - bonus
saving = without-battery electricity cost - actual electricity cost
```

Only quarters accepted for both sides enter the headline and both displayed
costs. Their separately accepted scenario totals are audit evidence and must not
be subtracted when coverage differs. Zero remains distinct from unavailable.
Negative savings remain negative. Investment costs, wear and inventory-value
changes are excluded. Initial or externally introduced battery energy can affect
cash costs when discharged. Its economic value is not credited or debited here.

Savings estimates each side's bonus as its export multiplied by the applicable
extra rate, subject to the dated rule, price formula, price condition and payment
window. It ignores contractual export volume caps and needs no opening usage,
annual reset or prior export evidence. Each available quarter can be evaluated
independently. The UI discloses that an estimated bonus may exceed a supplier's
payment. Planning and original-plan repricing continue to value contractual caps.

DC solar meters cannot establish measured AC production behind a hybrid converter.
These intervals retain actual energy and costs but do not contribute a matched
without-battery comparison. They are never relabelled as measured AC solar or
silently converted using forecast efficiency. The public issue explains this boundary.

## Intake and daily processing

`runtime.py` owns capture requests, immutable receipt and recovery cursors.
`daily.py` owns one completed local day per background round. Blocking reads and
writes run off the HTTP event loop under the existing settlement mutation lock.
The app lock is held only while borrowing immutable configuration snapshots.
Slow billing does not hold plan publication or HA snapshot reads.

Capture begins after the first recorded publication at the next complete UTC
quarter. Requests wait for the existing Recorder delay and contain at most one
day/96 intervals. Actual source/configuration changes split capture at their
recorded activation boundaries. The bridge reads native five-minute or hourly
statistics with kWh normalization and counter-reset handling. It does not query
Recorder SQL. It no longer reads or reconstructs historical SoC for Savings.
Capture also freezes available original currency and market-area metadata. A known
identity mismatch with the contract excludes monetary coverage without discarding
measured energy. Older frames use retained compact metadata for this guard.
New frames retain empty battery endpoint maps for the existing wire/archive
contract. Older frames, including `estimated_soc` evidence, remain readable.

Each valid interval is accepted independently. Sparse replies include aware
`scanned_until`, so an unavailable interval cannot stop later capture. Frame,
forward cursor and recovery cursor writes share one transaction. Conflicting
replacement evidence is rejected. Recovery rotates through provisional gaps and
never rewinds forward progress or resets financial state.

When a retained quarter implies negative household consumption, recovery can
request raw Recorder evidence for that quarter and its immediate predecessor.
It uses the original meter and power sensor bindings. A monotonic charge counter
step must straddle the boundary, match the retained counter, and agree with the
energy integrated from fresh, directional battery power readings. Recovery stores
bounded evidence separately from the original quarter records. It applies the
supported shift only when both full quarters have the same recorded context, both
balances are plausible, and each can be billed using its own tariffs. A quarter
can participate in at most one correction. The without-battery scenario and
matched cash coverage mark both quarters estimated. The recorded energy and the
actual grid bill still use the original frames.

If the initial Recorder reply covers only some batteries and the gap remains,
the recovery cursor can revisit the boundary and request the missing meters.
The app preserves accepted witnesses and merges later evidence for other meters.

Daily windows follow the HA timezone and actual DST elapsed time. The current day
is not evaluated. Three complete local recovery days follow each day. Finalization
occurs at D+4 local midnight, after finalized predecessors. Upgrade recovery and
configuration/timezone pause safeguards remain. Only provisional reports may be
updated. Missing raw evidence remains explicitly missing at closure.

## Durable evidence and historical policies

`oep_savings_days` retains the compact report, original policy, recovery/finalization
metadata, meter totals and original evidence. New reports contain actual and
without-battery cash breakdowns, a `cash` comparison and `matched_components` on
matching quarters, and a calendar checkpoint. There is no bonus-counter or
simulated battery continuation in these reports.

`oep_savings_uncapped_days` is the indexed projection for Savings. It is
created additively when an existing archive is opened. Older finalized
records remain archived outside the displayed comparison. The normal worker
recalculates provisional days from their retained quarter measurements.
The worker logs negative household balances by affected interval and reports
recovery only when that interval is covered on a later pass of the same day.
An unresolved interval can remain in the finalized report as partial coverage.

The overview also returns `cash.breakdown.actual` and
`cash.breakdown.without_battery`, each containing `purchase`, `sale` and `bonus`,
or null when no quarter is comparable. Daily settlement adds each component
only when both scenarios accept the quarter. An indexed SQL aggregate returns
the costs and components for the entire selected range. A grouped aggregate
returns the same fields for each daily or monthly `cash.chart` bin. Both use the
same read snapshot without loading raw quarters or bounded daily payloads.

Finalized legacy reports and their tables are retained without reinterpretation
or destructive migration. `GET /v1/evaluations` and explicit revision reads retain
access to already stored interval evaluations. These readers cannot create new
legacy evaluations. Provisional days replay from retained original quarters.
Expired quarters and missing original facts are never invented. The UI explains when
a selected historical period has no new-policy comparison.

See the [data dictionary](DATABASE-SCHEMA.md) for columns, signs and payloads.
All tables use the app-owned active engine and shared SQLAlchemy schema.

## Read-only interface and calendar control

Savings shows one cash amount, its two matching costs, a signed daily chart and
a collapsed Savings breakdown and calculation help. The breakdown uses only
backend-verified comparable components. Amount labels above bars and date labels
at actual bin centers reduce density to fit the available width, while full
values and dates remain available through tooltips and keyboard inspection.
Each bar's tooltip compares backend-provided purchase, sale, bonus and matched
net costs for that bar only. Hover, tap and keyboard inspection use the same
table. Escape, loss of chart focus, selection changes and failed reads dismiss
the tooltip. The browser formats monetary values without calculating them.
Missing data, loading and failed reads never show a
zero or a stale previous period's amount. Chart values remain keyboard accessible.
Large historical tables and the continuous-simulation controls are removed.

`period-selector.js` owns the shared Energy-style trigger, previous/next buttons,
presets and custom-calendar dialog. `display.js` formats calendar labels using HA
locale preferences. Its owners provide authoritative bounds and retain their
own fetching, ordering and validation. Forecast quality, Activity and Planning
performance use single-day mode. Their evidence and chart semantics do not
change. Planning performance uses backend `retention.min_day/max_day`, never a
second browser-clock retention calculation. An unavailable preset, arrow target
or calendar day is disabled. Custom selections undergo the same bounds check.

Data storage accepts inclusive ISO `start` and `end` dates, while existing named
period queries retain their contract. Its backend supplies the first retained
date and current installation-local date. Invalid, reversed or future ranges
receive owned validation guidance. Planning's existing relative future-horizon
controls remain separate from historical calendar filtering.

The native modal preserves focus, Escape dismissal and background inertness.
Closing an unconfirmed selection leaves the page filter unchanged. Refreshes
bound stale selections to newly confirmed availability and reread that range.
Authentication, ingress prefixes, immutable plans and device commands are
unchanged. No third-party UI package or runtime font request is required.

Capture batches stop at changes to either the measured bindings or the historical market and currency. Older frames without identity use retained plan metadata. The day calculation reads bounded activation chronology once and reuses each original market context, rather than querying the plan for every quarter. If that metadata is unavailable, identity stays unresolved. Published prices alone cannot prove the historical installation market. Missing or mismatched identity or a missing published price excludes the quarter from cash while retaining its measured energy.

The overview cash response explicitly identifies `aggregation` as `day` or `month`. The calendar returns `has_completed_days: false` with null bounds until the first eligible day completes.

## Battery energy and measured inventory

The paired integration reads normalized hourly cumulative charge and discharge
statistics from Home Assistant's Recorder. The original plan bindings identify
the meter pair for each home battery. For each completed local day, subtract
the opening sum from the closing sum for every meter, then sum charge and
discharge separately. The main kWh series is charge minus discharge. Missing
or decreasing cumulative evidence leaves a gap. Fractional-hour timezones
require both sides of each hourly bracket, and the tooltip identifies the
interpolated result. The request keeps 23- and 25-hour calendar days intact.

Measured inventory is independent. A recorded percentage observation is
valid only when the same continuously recorded run covers the observation
and the boundary. An unclean closure, an intervening restart or an unavailable
state leaves a gap in measured inventory. The app uses the archived SoC entity
and battery capacity for each day, independent of the archived energy meters.
The tooltip can show the measured change when every battery boundary is known.

Settlement offers this work separately from cash meter capture. After the
Savings calendar is established, the app reads the latest completed day, then
works through prior and newly completed dates. The new battery-energy cursor
allows existing installations to fill older meter days. Incomplete meter results
can be retried after 30 minutes and again six hours later. Newly completed days
always have priority and retries alternate with older backfill. The cursor holds
at most 24 retry dates, giving priority to recent days. New finalized days
keep compact battery bindings in their hash-verified report before temporary
contexts expire. Older sealed days can use a surviving original plan for
the same recorded configuration. Unrecoverable bindings leave a gap.
Previously archived
SoC results survive a repeat read after raw Recorder history expires. A Home
Assistant timezone change pauses capture and retains the original date keys.
Both chart series share timeline bins. The optional month still joins the
existing chart SELECT in the three-query overview. Monthly totals require
complete daily results within the selected bin.
