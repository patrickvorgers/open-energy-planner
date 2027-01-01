# Automatic appliance cycle learning

Home Assistant Energy owns device membership and sensor bindings. OEP reuses
`device_consumption[].stat_consumption` as the cumulative energy meter and its
optional `stat_rate` as the power sensor. There is no second OEP sensor picker,
manual start/end entry, detection threshold or learning wizard. Settings remain
under Settings > Appliances. Readiness and finish-before requests stay under
Energy > Appliance planning. Cycle models and history live under Insights > Appliance cycles.
Historical use never grants readiness or start permission.

## Learning and manual fallback

The HA adapter independently refreshes recent hourly and five-minute Recorder
statistics through public APIs. It normalizes energy to kWh and power to W.
Each row contains interval start, mean power and cumulative energy at its end.
Missing, negative-power and nonfinite readings remain unknown. Gaps, resets and
invalid numeric measurements break a candidate without blocking later valid runs.
Malformed types, chronology or source identities reject the upload.

Learning has its own cancellable background worker. It processes the selected
non-specialist Energy sensor pairs in order and reports a single result in
Activity with an outcome per device. The initial paired read uses up to seven
days. Subsequent reads use the durable per-resolution query end, overlap by 26
hours and run once a day after a successful read. This allows complete cycles
and late statistics to appear on both sides of the boundary. An older gap is
still admitted through the app-owned resumable hourly and fine scan checkpoints.
One run advances at most one bounded hourly range and two bounded five-minute
ranges per device. The second five-minute range lets older backfill advance
after a forward catch-up. A transport retry resends the same Activity result
until its stored record is acknowledged, without rerunning successful reads.
Fine failures preserve hourly progress and a device failure leaves other
devices eligible. A source that fails may retry after six hours while the
integration stays connected. Its completed recent reads retain their own daily
boundaries, so a failed backfill can resume without rereading them. A round
without usable paired measurements leaves earlier learning failures open.

The integration separately subscribes to state changes on current energy and
power pairs. It coalesces them into a bounded original-time frame at most once
per three-second batch. A five-minute idle heartbeat carries authentic report
timestamps, including unchanged readings. Startup, source replacement and
recovery after a long connection gap can seed the frame with a single bounded
Recorder read per source. Recovery and live uploads run separately. Buffered
live reports retain observed motion and completed evidence without replacing the
learned profile. Daily fitting admits the archived runs with the existing
overlap and energy validation before updating the profile. A freshness gap
still ends continuous observation coverage.

The authenticated peer gateway permits profile and membership reads, validated history uploads and a bounded learning-round result. Complete appliance projections use the existing bounded 4-MiB snapshot budget in both the HTTP reader and native receiver, allowing long five-minute profiles across many devices. Oversized declared or streamed responses are still rejected. Ordinary small API routes retain their 256-KiB limit. It continues to reject configuration and permission
writes. The app owns cycle segmentation and planning. HA only transports evidence.

The application recognizes activity above the larger of 10 W and the observed
low-decile power plus 5 W. Thirty quiet minutes bracket a complete cycle. At
least fifteen active minutes and a duration between fifteen minutes and twelve
hours are required. Shorter quiet pauses remain inside the cycle. Missing rows,
null readings, counter resets and unfinished cycles break the candidate. Recorder sums may
have negative arbitrary origins. Only their increments determine cycle energy.
A candidate with unusable energy resolution is skipped without blocking later
valid cycles. Power
finds boundaries. Cumulative energy supplies the total kWh. Five-minute mean
power supplies the provisional shape, normalized to that counter total. A coarse
counter step therefore cannot create a fictitious five-minute heater peak.
This normalized statistical estimate is distinct from original measured power.
A recording's first complete quiet interval can count toward the leading quiet
period when both measurements are known. The cumulative end reading supplies the
counter baseline. Coverage still excludes its unknown energy delta.
The trailing quiet confirmation is not part of the profile.

The first complete cycle admits a usable provisional profile. Additional cycles
refine it with the existing 90-day recency half-life. Aligned source phases are
averaged by their energy and shorter runs contribute zero after their end. Five-minute source profiles retain their measured phase duration and final partial phase and longest measured duration,
without rounding a 35-minute run to 45 minutes. By default each appliance has
one profile. A per-device opt-in enables the bounded program recognition below.
Long internal pauses can resemble separate cycles. Continuous loads, anti-crease
runs, coarse sensors and changing standby behavior may remain unsuitable for
automatic learning. This statistical detector is not execution confirmation.
For physical start, cancellation and feedback, configure your own Home Assistant
automation using the [appliance execution contract](SHIFTABLE-APPLIANCES.md#execution-authority-and-recovery).
The development simulator uses a separate automation for simulated equipment only.

Until learning is ready, the user may enter only duration in minutes and total
energy in kWh. Both fields are required together. The manual profile spreads
energy uniformly, conservatively rounds the planning duration up to a quarter,
and preserves the entered kWh in the partial final phase. It does not reproduce
heater peaks. Its original values remain saved after learned evidence takes
over. The UI distinguishes Manual, Learned, Historical estimate and explicitly simulated
evidence. A ready fine model wins over both estimates. An explicit manual fallback
wins over an hourly estimate until the fine model becomes ready. Existing
explicitly confirmed fine cycle profiles also keep precedence over hourly
estimates. They are not silently downgraded when a backlog completes.
Missing power bindings point the user to Home Assistant Energy. Insufficient
history remains a waiting state. No extra detection configuration is requested.

## Optional second program profile

The appliance can learn one additional profile from distinct, complete
five-minute statistical or continuously followed Recorder cycles. Hourly and
energy-only completion samples inform the unsplit aggregate. Once a pair is
learned, only the eligible fine cycles contribute to the selected default and
additional profiles. A split requires at least
three cycles per group across multiple days, a duration separation of at
least 30 minutes and 25 percent, and median energy differing by at least
20 percent. The newest cycle in each group is held out from the first fit and
must be recognized from its first hour of power. The more frequent group
becomes the default. Equal counts prefer the shorter group. Each group keeps
the ordinary recency weights and its original power phases for planning.
Recognition uses five-minute means of those original phases. If the evidence
does not distinguish two groups, the ordinary single profile remains selected.

When a cycle starts without a selected program, the default and any additional
candidate are frozen for that run. The recognizer compares contiguous
five-minute means from the measured start, using at least 15 minutes and at
most one hour. A match needs mean absolute error of at most a quarter of the
reference power and a margin of at least 25 W and a quarter of that reference.
Unclear evidence keeps the default. A confident match updates the fixed
remaining-work forecast at the confirmed start time, or the measured start
when no confirmed start is available. The learned model
and accepted task are not rewritten by recognition. Explicit selections skip
recognition and remain frozen for the task. Neither profile supplies execution
authority or hardware feedback.

## Historical backlog and provisional planning

On the first scan for an Energy energy/power pair, the HA adapter queries public
Recorder daily aggregates from the Unix epoch to the completed-hour boundary.
The first day with both power and energy establishes the examined range. Daily
rows only discover that range. They do not detect cycles or create a model.
Discovery has its own initial 60-second timeout. Fine reads and hourly batches
retain their 20-second deadline. These are bounded failure budgets, not measured
Raspberry Pi performance guarantees. Discovery runtime for eight years on the
owner's hardware has not been measured. A timeout retains the failed/retry state
rather than admitting partial discovery as complete.
No configured history limit truncates the hourly backlog, including eight years
when Recorder actually retains paired statistics that far back.

The app checkpoints an hourly cursor and projects `history_request` with exact
`start`/`end` core bounds and `read_start`/`read_end` query bounds. The adapter
returns these unchanged with hourly rows through `/v1/appliances/hourly_history`.
Discovery, failure and target bounds use `/v1/appliances/history_scan`. Both
operations validate the current source pair and exact fields. The app requests
seven-day core batches in
chronological order. Reads include thirteen preceding hours for the maximum
twelve-hour cycle plus its quiet predecessor and one following hour for quiet
confirmation. Each run belongs to the core containing its completion. The final
core ends one hour before the current UTC hour, reserving a completed closing
hour. Progress and admitted cycle archives commit atomically. Replayed batches
cannot increase coverage or cycle counts. Restart resumes the saved cursor.
Later refreshes extend the target and process only new core hours plus overlap.
Changing the power source withdraws its model and starts new discovery. Discovery
is not repeated to search for subsequently imported older prefixes of the same
source. Such a rescan is outside this increment.

Hourly detection uses the same activity threshold but requires one complete quiet
hour on each side and at least one active hour. Gaps, missing pairs, counter resets
and runs exceeding twelve hours are rejected. Each detected cycle retains the
duration of all occupied hours in its archive. Each measured hourly kWh delta is spread uniformly across
four estimated planning quarters. This preserves kWh, but cannot recover exact
start/end times, short power peaks or multiple runs within a single occupied
period. An `hourly_estimate` is never relabelled as fine measured evidence.

The first usable hourly cycle supplies a provisional planning profile immediately,
even while older history is still loading. As more cycles are accepted, the
selected hourly profile uses the lower median detected duration. Its curve
uses cycles within one hour of that duration, weighted by recency. Retiming
preserves their weighted energy. If retiming would exceed the physical power
bound, only cycles of the chosen duration contribute to the curve. All detected
cycles remain in the archive. Existing hourly estimates rebuild once on startup
when their original evidence is available. Accepted tasks keep their frozen
profiles. A saved manual estimate or explicitly
recorded measured profile takes precedence over coarse evidence. The first fine
cycle refines the timing. Overlapping coarse/fine observations count once in the
selected model. Fine timing supplies the shape and distinct coarse/fine runs
supply recency-weighted energy. If coarse energy would force the finer shape beyond the physical power bound, the fine model remains selected and coarse evidence stays archived. Raw archives and separate resolution summaries
remain available. Hourly estimates cannot establish subhour peaks or program identity.

Fine backfill scans backwards in bounded weekly batches from the recent horizon
to the paired history's discovered start. It continues through empty weeks instead
of treating the configured Recorder retention or one empty week as proof that
older fine data is absent. The source-bound `fine_import` checkpoint and
`fine_history_request` survive restart. Fine evidence older than seven days remains
admissible. Recent fine refreshes continue while the backlog is pending.
When the target grows, a separate forward checkpoint examines the new time range
in seven-day cores before continuing the older backwards backlog. The original
backwards cursor is retained. This also reopens a completed scan after an outage
longer than the recent refresh window. Only committed cores add examined coverage,
including empty cores. Neither recent uploads nor an extended target imply that
the intervening range has been examined. Both checkpoints survive restart and
database transfer, and failed writes advance neither checkpoint.

Unchanged uploads and empty batches reuse the current reconstructed model while
still processing observations and coverage. Reconstruction runs after restart,
source changes or new cycle evidence. Failed commits do not publish a new cache.

## Original Recorder states

The live observer's recovery task reads the selected Energy meter and power
sensor through HA's native row-limited Recorder API. Unavailable recovery is
retried at most every five minutes while live reports continue. It requests at most
2,049 original states per sensor, including one overflow witness, and never
paginates around this limit. The recent window is at most fourteen hours. It is
not a raw-history backfill. Five-minute and hourly statistics remain available
when raw retention, coverage or sensor precision is insufficient.

Original state strings, per-event units and original timestamps are retained.
Attribute-only changes, including unit changes, remain visible. Power uses HA's
zero-order state-hold semantics until the next recorded event. This does not
claim that a sensor measured at a constant frequency. Unknown/unavailable states
and invalid quantities break coverage. A carry-in state keeps its original time
and is never turned into a fresh sample. Extending a held state to the capture
boundary additionally requires a matching current HA state with a genuine report
no more than ten minutes old. A limited tail can establish a cycle only when its
complete quiet predecessor, run and closing quiet are inside the available tail.

The query awaiter has a twenty-second timeout. The actual Recorder executor
future remains owned and shielded after timeout or cancellation. Another raw
read is not queued until that physical query has ended. Closing the integration
cannot publish its late result. The app rechecks current source ownership on
upload, so an old pair cannot publish after relinking.
Recorder SQL failures make only the raw capture unavailable. Statistical scanning
and other appliances continue, and the existing refresh cadence retries the read.
The raw upload route accepts at most 512 KiB, independently of the ordinary
256 KiB app request limit. Oversized wire bodies are rejected before decoding.

Power and the energy counter can report at different times. OEP integrates the
actual held power phases across original bracketing counter anchors, including
their measured quiet flanks, and independently checks the counter delta. It does
not interpolate counter endpoints, create extra counter points or scale a
measured peak to force agreement. The existing numerical energy tolerance is
used. Missing coverage, resets and disagreement retain the original visible
curve but do not create a new training or planning profile. Coarsely quantized
real sensors can therefore show useful raw detail while the previously usable
statistical profile remains selected.

A conserved complete raw cycle retains its actual irregular phase durations and
peaks only when OEP continuously followed its power reports. Each raw capture
carries a live integration observer session and the matching HA `last_reported`
timestamp. Identical values remain fresh when the integration reports them
again. A changed-value timestamp is not used as a heartbeat.

For original Recorder states, thirty quiet minutes normally close the cycle at
its last active measurement. The app can defer closure when the measured power
before the quiet spell matches at least two earlier completed fine cycles from
the same sensor pair. Their reference curves must agree on an internal quiet
spell near the same point. Ambiguous prefixes keep the ordinary boundary. The
app waits at most ten minutes past the latest matching expected resumption. It
keeps one cycle if the next five minutes stay active, match that resumption and are
distinguishable from a new cycle's opening power. This recognition is limited
to cycle profile learning. Current activity, task timing and start authorization
keep the ordinary measured cycle boundaries. For a live tail of a verified
continuation, the planner uses the ordinary demand forecast because the learned
full-cycle shape cannot establish which phases remain. A later capture retains
this decision while the measured start is the same. Only references completed before
the candidate started can influence learning. If the pause expires or the
power indicates another start, the earlier cycle ends at its last active
measurement. The app checks each bracketed part at its original boundaries
if a combined cycle crosses a power gap, fails counter conservation, lacks
continuous live reporting or exceeds the learning budget. If a join grows
beyond twelve hours, the app checks its closed parts while the last part is
still open, before earlier evidence can leave the capture window. Each learned
part requires independent counter conservation and live coverage. A combined
cycle that fits the learning budget is learned as one cycle. Hourly estimates do not supply
pause evidence.

The app durably records bounded observation periods for the current sensor pair.
Capture gaps and report gaps may be at most ten minutes, including exactly ten
minutes. Missing, invalid, stale or future reports interrupt the period. A new
integration session or the first new capture after an app restart starts a new
period. Replays cannot bridge that restart. The entire cycle and its thirty-minute
quiet flanks must fit within one period. Ordinary Recorder history cannot prove
that unchanged reports were received and is never retrospectively labelled as
continuously followed. Unfollowed curves remain inspectable with `not_observed`
status and do not refine a model. Previously accepted profiles remain usable.

An admitted followed profile takes precedence over provisional statistical
shapes and energies. Later historical statistics cannot distort its measured
power. Authority is selected before reconciling overlapping views, so a denser
legacy raw view cannot displace followed evidence or join two distinct followed
runs. Distinct explicitly completed cycles retain their existing independent
contributions. Legacy accepted raw profiles are retained without retrospectively
claiming that their report coverage was followed. A new observed view supersedes
overlapping statistical views without counting a second
cycle. Original frames and all accepted/rejected raw views remain in the active
database and survive restart and cross-backend transfer. A running partial cycle
is not a training sample. When its counter-covered portion is consistent and
fresh, the existing observed-run owner can refine its measured start and remaining
forecast. Authenticated execution feedback and frozen accepted tasks remain
separate.
Freshness is measured from the actual counter-covered observation to the current
app time, including upload delay and monotonic elapsed executor, archive and
refinement time. The route captures its UTC entry time inside the acquired lock
and starts elapsed timing before executor dispatch. Direct learning calls start
elapsed timing at entry. Capture admission remains anchored to that UTC entry
time, so expiring running evidence does not discard its curve or usable training
history. Only newly accepted running evidence can
intercept readiness. Dropped or replayed evidence cannot change a task, including
after a newer quiet observation has closed its run.

Irregular profiles have at most 2,048 phases. Their averaging boundary union is
admitted before averaging. Source phase indices advance along that union once,
preserving weighted power and energy at actual boundaries. A shorter source
contributes zero after its end. Work grows with the source phases and admitted
union, without repeatedly integrating whole traces. Over-budget views keep their
curve and original
archive while retaining the last usable profile. Planning also admits each
task before expanding phase boundaries, with a fixed 8,192-interval
budget and 65,536 boundary-check budget. A task that exceeds those bounds remains
unavailable for scheduling with its original frozen profile intact. Its ordinary
consumption forecast and unrelated appliance planning remain usable.
Admission and expansion use the same feasible task starts. Phase translations
outside the ready/deadline window do not consume the planning budget.
Uniform, partial-ending and fixed-start profiles share one deduplicated admitted
boundary set. The existing shared five-minute grid reserve is charged once, and
additional actual boundaries are admitted within the remaining edge and work
budgets. Construction stops at those bounds. Excess detail excludes only its
appliance from scheduling, retaining its frozen profile and ordinary forecast.

Active irregular effective, learned, observed and frozen task profiles share an
8,192-phase projection budget. Training admission also reserves 512 KiB within
the existing 4 MiB appliance response limit. Ordinary appliance reads include
raw-history summaries without curves. `GET /v1/appliances?raw_entity=<energy entity>`
returns only that selected appliance and its original curves. Unselected energy
entities are rejected. The UI loads this detail on selection and reuses it until
the source or `curve_revision` changes. Late responses must still match the
selected energy entity, power source, model revision and curve revision.

Statistical cycle charts display five-minute intervals. Hourly estimates are
spread uniformly across their twelve display intervals. Average power stays flat
within an hour and each energy bar contains one twelfth of that hour's kWh. Legacy
quarter-hour profiles are similarly spread uniformly for display. These are
explicitly labelled estimates. Irregular learned profiles instead use their
actual phase boundaries. Separate recorded-power and counter charts plot original
event timestamps, gaps and state holds. They do not pretend a learned average is
the current measured curve. Planning start choices remain UTC quarters, while
task windows preserve actual phase peaks.
An empty recorded source is explicitly unavailable and has no empty chart. The
other source remains visible when it contains real states, and the learned profile
is retained. A summary awaiting selected detail is shown as loading instead.
Unknown values inside a nonempty source remain visible gaps, never invented zeroes.
The joint status cannot claim agreement or completion when either source is
empty, even if accompanying status metadata says the cycle was complete.

Insights > Appliance cycles shows source-bound progress, usable coverage, detected cycles,
provisional profiles and measured activity. Settings retains the short planning
summary and manual fallback. Both pages refresh read-only evidence every ten
seconds without discarding drafts or replacing unchanged charts. A newly learned
model can reject a stale configuration save and preserves its draft for review.

History activity distinguishes examined coverage from usable measurements. An
empty or faulty core still advances its durable checkpoint, but reports a skipped
learning result with no usable paired measurements. Replaying a committed core
reports that it was already processed. Neither case clears an earlier failure
episode. Only actual usable paired intervals under the existing history quality
rules report successful recovery. A baseline alone, missing or invalid quantities,
gaps, counter resets and measurements outside the requested core do not qualify.
The same quality rule applies to recent fine and hourly uploads. Previously
accepted profiles remain available.

## Manually started cycles

A recent measured start with at least fifteen active minutes can identify an
ongoing run after its quiet predecessor. Its learned profile is frozen separately
from task feedback. The planner fixes it to the measured start and includes only
remaining phases. The existing component composition removes at most the matching
expected energy inside the remaining execution window. Other expected use stays
in the forecast. No second household or appliance contribution is added.

A newer observation of the same run updates its measured energy and coverage
without changing the planning revision. A valid in-flight result can still
publish. A different start, run state, profile or task can invalidate work
when it changes the planning revision. The appliance API retains its separate
revision for observation state and concurrent edits.

Missing or stale measurements retain ordinary forecasts and block duplicate
starts. Exhausting the expected profile does not confirm physical completion.
A complete quiet-bracketed run closes measured evidence. Fresh quiet measurements
can establish idle after uncertain data without inventing a completed cycle or
execution feedback. A pending task intercepted by a manual start becomes
`execution_observed` and requires explicit cancellation before new readiness. This interception remains latched even if an old attempt expires or later authenticated feedback reports nonexecution, start or completion. Actual attempt outcomes and event times remain recorded independently. A normally confirmed running task without earlier interception retains its ordinary lifecycle.
Already issued attempts retain their frozen profile and authenticated feedback.
Measured activity never issues a start, grants readiness, reports task completion
or makes an unknown attempt safe to retry. Physical actions remain in user-owned
HA automations.

## Evidence and persistence

The app validates the uploaded power identity against the current Energy binding.
Detected cycles receive an identity based on source pair and UTC boundaries.
Original five-minute and hourly energy points, detected times, resolution quality
and synthetic provenance are archived in the shared planning document store. Duplicate uploads do not add
samples. Resolution-qualified identities deduplicate exact repeats. Overlapping fine views are reconciled and fine evidence supersedes overlapping hourly ranges without deleting either archive.
The last twelve cycle summaries are shown. Full archives remain retained.
Writes use the existing SQL transaction and application lock. Fine coverage and
both backfill checkpoints use one mutable `appliance-progress.json` document in the planning namespace, joined
with the current model/task state at startup. Progress-only refreshes do not
create complete immutable state copies. Model and task transitions still retain
their immutable versions. Progress, accepted cycles and changed model/task
pointers commit atomically. Backend transfer retains all of them. Browser permission
and manual-profile writes carry the saved appliance revision, so one write
cannot silently mask a concurrent change before the next. The sixteen-device
limit and live projection count currently selected devices, excluding retained
records for removed appliances. Accepted tasks keep
their own frozen profiles. New learning cannot rewrite an already accepted run.

Changing/removing the power binding withdraws that learned profile, retains its
archives, and restores a saved manual fallback. Learning needs new evidence for
the changed source. Ordinary restarts retain profiles and deduplication evidence.
Reconstruction binds retained automatic fine and hourly aggregates to their actual
power source, including reconstruction through the completed-cycle API. A later
power change removes that source's automatic contributions immediately and
reconstructs any retained energy-only explicit completions without inventing a
power source for them. A pure explicit profile survives power relinking. Archive
caches are invalidated only after successful withdrawal, so a failed write retains
the previous state and cache and can be retried.
The legacy completed-cycle API remains for existing clients. Its energy-only records retain their original source identity and points. Distinct explicit completions contribute once using the existing arithmetic-mean contract alongside the recency-weighted automatic aggregate. Empty history uploads, restart and later learning reconstruct the same contributions. Power-source relinking excludes old automatic pair evidence without inventing power provenance for energy-only records. Changing the energy source excludes its explicit records. Use the user-configured
execution automation to report physical outcomes. Let Recorder supply automatic
cycle learning so the same cycle is counted once.

## Development examples and proof

The fixture links the dishwasher, washing machine and dryer power sensors in
Home Assistant Energy. Its existing energy history and identities remain intact.
Provisioning generates labelled synthetic five-minute input histories and sends
them through `/v1/appliances/history`, the same application detector used by the
real HA adapter. It does not insert a learned profile or predetermined cycle
boundaries. These bootstrap histories are explicitly simulated inputs, not claims
about Recorder history before installation. The live fixture's subsequent sensor
statistics use the normal Recorder transport.

Dishwasher and washing machine have two cycles. Their detected active spans are
105 and 135 minutes, with 0.83 and 0.92 kWh. The simulator's final zero-power
quarter is outside that detected span. Internal zero-power pauses remain.
The dryer has one cycle and a saved manual 180-minute, 1.40-kWh fallback. Its first detected cycle now supplies a usable provisional learned profile. The selected heat-pump source demonstrates an absent Energy
power binding. Provisioning receipts preserve user changes and removed examples
on warm starts. A one-time upgrade recognizes only the exact former synthetic
bootstrap defaults without tasks or manual edits. Other existing profiles stay
unchanged.

Tests cover weighted numerical profiles, hourly energy conservation, bounded
backlog progress, checkpoint rollback/retry, real Recorder conversion,
cancellation and missing/gapped/reset history,
unfinished cycles, duplicate uploads, restart persistence, manual-to-learned
transition, source changes, stale writes, retained accepted tasks and simulated
provisioning. Browser checks cover the shared editor, messages, save failures and
desktop/mobile layout. Simulation is not proof of recognition quality for every
physical appliance or automatic program classification.
