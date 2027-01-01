# Local solar forecasting

The [external input refresh decision](EXTERNAL-INPUT-REFRESH.md) describes how
live weather and Home Assistant source receipts recover without extending
their validity.

This reference defines the solar forecasting contracts for FORE-11–14 and FORE-16
in the app/integration chain. For setup and interpretation, start with the
[user forecast guide](../users/forecasts.md). Installation compilation and UI
ownership are described in [installation planning](INSTALLATION-PLANNING.md).

## Setup and source identity

`DailySolarTraining` persists one successful daily attempt per source/inverter/site
and model-policy binding. Ordinary forecast/weather updates reuse that fit,
including after restart. An unchanged completed historical cohort also reuses
the fit on a later HA local date. Incomplete attempts retry on changed inputs.
Transient failure or insufficient new evidence preserves the previous usable
same-binding model. Configuration and native-library/policy changes bind a new
attempt. Reports preserve original creation time, checked shared weights and
challenger metadata. Unreferenced forecast/report families can expire after
30 elapsed days under the [reference-safe archive policy](DATABASE-SCHEMA.md#oep_document_metadata).
Daily quality and retained original plans protect their evidence dependencies.
Maintenance checks one bounded page of companion families and their extant
owners. An earlier expired owner can release a later family in the same page.
Maintenance then removes the admitted documents and unused shared blocks in the
same archive transaction.

Withdrawal or correction of accepted training evidence advances a durable
source revision and invalidates the old model and its fallback. Original weather
run replacement is distinguished from additive forecast refreshes. Captured jobs
keep their original revision, preventing a stale worker from assigning an old
fit to newer evidence. Ordinary appended current feedback retains daily reuse.
Live weather and historical import batches are partial admissions. Runs not yet
loaded after restart remain accepted. Explicit authoritative cohort replacement
can withdraw runs. Partial batches still invalidate genuinely replaced run data.
The independent weather service delivers a single accepted IFS run for the site.
Shared weather replacements advance a site generation for all source bindings,
including temporarily removed sources. Entity and site generations are returned
with their committed admission snapshot, avoiding post-commit reload gaps.

Open the app's `/setup` wizard, directly or through the integration/device configuration link, and use the **Solar production** step.
HA Energy defines the solar source catalogue. Missing/incomplete Energy configuration
must be corrected in Home Assistant. Sources cannot be independently added or
removed in the OEP wizard.
Only sensor statistics with Wh/kWh/MWh energy sums are supported by the current
Recorder bridge. External statistic IDs are not silently treated as sensors.

Select disjoint meters: never select a total together with its component meters.
The app rejects repeated IDs/meters, but HA Energy does not establish arbitrary
meter-containment relationships. OEP retains those dashboard-defined identities.

For each source, OEP follows panel settings from supported forecast entries explicitly
linked to that production meter in HA Energy. Core Forecast.Solar reads plane subentries.
Every adapter returns DC Wp, azimuth clockwise from north and tilt in degrees.
Multiple selected entries and planes remain one measured production source.
Unsupported, incomplete or multiply assigned forecast entries cannot supply complete panel geometry.
Assignments are counted before normalizing individual provider groups. An
unsupported or malformed sibling cannot hide a forecast assigned to two meters.
Missing metadata never removes part of a proposed array.

| HA provider | Configuration evidence | Forecast-model AC limit |
|---|---|---|
| [Core Forecast.Solar](https://github.com/home-assistant/core/tree/2026.11.0/homeassistant/components/forecast_solar) | Schema 3.1 on Home Assistant Core 2026.11.0 and in the current test image. Every `plane` subentry needs declared Wp and fixed compass azimuth and declination. A sensor-driven angle is not fixed geometry. | The entry's `inverter_size` in W. |
| [Solcast Solar 4.7.0](https://github.com/BJReplay/ha-solcast-solar/tree/v4.7.0) | Schema 20.1. The loaded coordinator's rooftop cache supplies each included site's `capacity_dc` in kWp, tilt and north-based, west-positive azimuth. Sites excluded from the combined forecast are excluded from the panel suggestion. OEP uses an opaque panel ID derived from the site identity. | Site AC capacity and per-key hard limits do not describe one aggregate limit. |
| [Open-Meteo Solar Forecast 0.1.33](https://github.com/rany2/ha-open-meteo-solar-forecast/tree/0.1.33) | Schema 1.1. Config entry options supply ordered fixed arrays with individually declared module Wp, compass azimuth and declination. A tracking array or an incomplete array leaves the group unreadable. | A single shared model limit, or one array's dedicated limit for a single array. Per-array limits supersede the shared setting. Independent limits for a multi-array entry are not projected as a single number. |

Schema numbers are the Home Assistant config entry's `version` and
`minor_version`. Release numbers identify the upstream code checked for each
contract. OEP accepts only the schema and documented shapes above. HA or the
provider owns migration. OEP does not reinterpret older or unknown versions.
An unsupported schema and incomplete metadata produce distinct per-meter
results. The rest of the Energy catalogue remains publishable. If any selected
entry is unreadable, OEP does not import a partial set of panels behind that
meter.

The custom adapters use numbered panel headings. They do not forward private
site names, raw rooftop IDs, coordinates, keys, URLs or horizon file paths.
PVWatts continues to use the OEP installation location. The native HA forecasts
already reflect the locations configured in their respective providers.

Linked panel groups are read-only in OEP by default. An explicit per-source manual override copies the displayed geometry into an editable draft and stores manual ownership without accepted provider imports. The forecast selection in Energy is unchanged. Clearing the override resumes following the current complete provider geometry. Fresh complete HA discovery updates saved
geometry automatically and refreshes forecast inputs. For a single plane, the imported
name is the Forecast.Solar entry title when present. Entries with multiple planes
use each plane's title. Empty titles use numbered group headings.
Each saved group keeps its name, capacity, azimuth and tilt together. Names do not
determine geometry. Temporary outages, stale discovery and missing or incomplete
provider metadata retain accepted geometry and HA ownership, including after restart.
OEP warns that previously accepted settings cannot be refreshed. When fresh discovery reports an unreadable, unsupported or ambiguous provider and no accepted provider geometry exists, OEP allows manual entry without removing the Home Assistant forecast association. A first unreadable link has no assumed
capacity, azimuth or tilt. Unknown ownership also remains read-only before any
provider snapshot has been accepted, except for an explicit provider failure. For previously accepted provider geometry, only fresh complete discovery explicitly confirming that
the forecast link is absent enables manual editing. OEP preserves the last geometry
and shows an informational notice. Relinking automatically adopts HA geometry,
locks panel fields and explains replacement of previous manual values.
These informational change confirmations show a clock badge labelled **5 min**.
Hover, focus or tap the badge to read that the notification disappears automatically
after five minutes. This is the notification lifetime, not a countdown. Panel-setting
availability warnings have no clock badge and remain until OEP confirms recovery.
Before the first save, complete HA metadata fills previously blank linked geometry
and follows further provider updates without replacing physical inverter drafts.
Removing that still-unsaved link retains visible planes and physical drafts and
clears only the unaccepted provider association so manual setup can be saved.
Metadata refresh preserves unsaved drafts and their original version guard. If HA
changes saved geometry while editing, reload before saving. Cancel reloads accepted
settings. Immutable configuration versions retain original provider provenance.
New Energy solar sources remain an unsaved installation draft even when every
field is prefilled. Review the proposed physical ratings and save explicitly.
A failed solar or installation write retains that state and allows retrying
without editing a field. Confirmation follows successful installation persistence.
Adapters normalize to one shared contract in `solar_adapters.py`. A future provider
adds its reader to that registry rather than adding provider branches to setup,
catalogue validation or solar calculation. No credentials leave the adapter.

For manual geometry, enter a name, panel kWp, tilt and azimuth for each
panel group in the same editor. Azimuth is clockwise from north, from 0 to 360
degrees. Enter exact degrees or choose one of eight compass shortcuts. A shortcut
sets the numeric angle. An arbitrary imported or typed angle remains exact and
uses Custom angle in the selector. The saved summary and input explanation pair
degrees with the nearest sixteen-point compass label, such as 205°: South-southwest.
Legacy manual wind directions expand into equivalent planes for editing.
East-west retains its equal split at 90° and 270°. Opening or saving unrelated
settings does not replace unchanged legacy geometry. Editing those groups saves
explicit planes, allowing different ratings and angles for each group.
Exact imported planes replace the
approximate orientation in PVWatts. A suggested inverter identity represents a separate converter.
Sources may share an identity and must agree on its rating/properties. The app collects the AC rating, hybrid flag and curtailment permission. Existing
advanced measurement-side settings are retained when editing.
Confirm the AC converter rating separately from panel kWp. The wizard does not
claim to discover physical nameplate ratings. Provider inverter limits describe
the forecast model only. They never prefill or overwrite the physical inverter's
identity, AC rating, efficiency or hybrid settings.
HA Energy is never modified. All OEP settings persist in the app. No solar sources in HA Energy means no solar installations in OEP. Historical archives remain.

## Model and responsibility boundaries

| Layer | Responsibility |
|---|---|
| Thin HA integration | Forward Energy sources, normalized Recorder history and HA location. App owns settings |
| Solar weather adapter | Fetch Open-Meteo GHI/DNI/DHI, air temperature and wind, validate units, normalize interval labels |
| Physical model adapter | pvlib-python 0.16.1 solar geometry, irradiance transposition, Faiman temperature and PVWatts DC output |
| Solar learning | Independent per-source CPU XGBoost production model, independent of PVWatts output and HTTP/HA objects |
| App runtime/storage | Coalesced model jobs, current weather/history, stale-result protection and immutable evidence |
| Planning-basis adapter | Replace PV energy while retaining upstream physical installation/load/price settings |
| Existing planner | Optimize and independently validate energy flows and costs. Never operate physical equipment |

Startup assumptions are tilt 30 degrees, isotropic sky, albedo 0.2, temperature
coefficient -0.004/C and Faiman defaults u0=25/u1=6.84. Wind at 10 m is used as an
approximation for module-level wind. No claim of a measured module temperature is
made. East-west initially splits panel capacity equally. No panel catalogue,
precise roof geometry or mandatory DC measurement sensor is required.

`pdc0` is entered panel Wp, divided equally for the two east-west orientations.
It has no fabricated capacity default. Transposed POA is used as effective
irradiance with IAM=1 and no spectral correction. Transposition includes geometric
incidence, but additional AOI reflection losses are intentionally not estimated
in this provisional model. The input/default convention is `pvwatts-v2` and must
be versioned if changed.

The physical model produces available DC energy. Each standalone inverter's AC
estimate applies its declared constant efficiency (default 0.96) and shared AC
rating once. This uses the existing installation efficiency convention, rather
than claiming a measured part-load efficiency curve. Multiple arrays sharing an
inverter share its cap. Different inverters retain independent caps. Night is zero
from solar geometry. Missing radiation is not zero sunlight.

The [configured installation path](INSTALLATION-PLANNING.md) uses canonical
per-source DC, local converter/battery links and per-device schema-3 commands.
It applies conversion losses and shared ratings at each declared local bus,
including hybrid PV/battery connections. No physical driver is implied.
Original source IDs, DC/AC forecasts and configuration remain archived evidence.

The installation compiler indexes source rows once, excludes elapsed cached
intervals and clips the current interval at now. It shortens only the future
tail to the common available solar/demand coverage. Missing coverage inside that
horizon remains an explicit fault. No future PV is extrapolated and historical
forecast evidence remains unchanged. Injected test bases are no longer wrapped
in a separate aggregate AC projection. Live forecasting uses the installation
compiler directly.

## Horizon, weather and lifecycle

Each source gets 48 elapsed UTC hours in 192 quarter-hour intervals.
Four calendar days of hourly forecast weather provide sufficient coverage even
late in a day. Actual coverage is checked, not inferred from the requested range.
PVWatts v2 evaluates solar geometry at each quarter's midpoint while retaining
the original hourly mean weather. Each source's DC and shared inverter AC cap are
computed per quarter, then integrated by overlap onto the mixed planning grid.
Hourly calibration output is the sum of those same quarters. This is physical
within-hour geometry, not native quarter weather or predicted cloud changes. API radiation labels represent the preceding
hour. Normalization subtracts one hour. End-sampled temperature/wind approximate
conditions over that radiation interval. DST does not add/remove elapsed hours.
The Open-Meteo adapter floors finite negative GHI, DNI and DHI values at zero
before constructing solar weather hours. Temperature and wind are unchanged.
Missing radiation remains absent. Nonfinite, nonnumeric and excessive quantities
remain invalid. This provider normalization does not alter measured energy or
previously archived forecasts.

Live weather explicitly selects Open-Meteo `ecmwf_ifs`, the same concrete
ECMWF IFS domain as the Single Runs archive. Earlier implicit `best_match`
selection is no longer used. The current service still uses the latest actually
available forecast; it does not deliberately select an older run to imitate the
historical backtest. Weather is fetched once per site, hourly, independently of
model/solver polling. Failures retry after 30 minutes. Historical runs are cached.
Its outage cannot discard a usable current forecast. Site changes clear old-site
weather. Requests are bounded to 15 seconds, 4 MiB and 9000 hours, with no redirects.
HTTP failures retain only forecasts within normal validity. There is no forecast
API key setting. External API access/distribution terms still apply separately
from pvlib's BSD-3-Clause licence and require production distribution assessment.

Background model jobs are coalesced by configuration, site, weather/history
versions and quarter. A five-second poll does not imply a five-second model fit.
Failed unchanged work backs off five minutes. Model work and archive writes run
off the event loop. Cancellation drains outstanding immutable writes. Delayed
results cannot replace newer inputs. Planning requires a matching-site prediction
less than 30 minutes old. Weather older than two hours cannot create a new one.
These are implementation defaults to validate in practice, not field reliability
guarantees. Existing planner cadence remains separate.

Additional immutable original forecast runs do not invalidate a usable running
model job. Removing or replacing a previously accepted run is a hard cohort
change: it revokes the old ML state to the physical baseline and rejects workers
started against the earlier cohort. Subsequent work uses the changed run set;
an older completion cannot restore the revoked candidate.

Saving geometry, control declarations or forecast preferences reuses already
validated production history only for the exact same source, meter and learning
start. This avoids rereading every annual chunk in the event-loop install
callback. Existing source issues, retry deadlines and quarantines remain intact.
Startup and new, changed or cleared learning cohorts retain the complete restore
and integrity checks. An unrelated settings save is not an additional reread of
all previously accepted immutable chunks.

The solar module owns its forecast availability notification. It names the solar
forecast explicitly and explains automatic weather retries and forecast refresh.
The warning clears only when a forecast matches the current configuration and HA
location and satisfies the same issuance/expiry boundaries as planning admission.
Receiving new weather alone does not confirm recovery. Unknown source state keeps
the last warning explicitly stale. An installation without configured PV has no
solar forecast warning. Planning may separately show calculation recovery until
a new plan is successfully published. Notification views display the explanation
without technical-detail disclosures. Authenticated API diagnostics remain available.

## Learning from existing production history

### Historical measurement and weather coverage

The integration discovers the earliest Recorder month as availability metadata.
For training, OEP uses the full available overlap of production measurements
and original weather forecasts under the selected learning start. There is no
fixed calendar-year cap. Irradiance, sun angle, weather and season are direct
features of the XGBoost model. Multiple years help capture different weather
within the same season. Training still rejects inadmissible or missing hours
and holds out later outcomes for validation. The separate yield-trend check
still requires eight complete validation quarters and earlier training evidence.
If a full refresh is pending, the forecast can reuse a previously admitted
model under the same evidence binding. After fitting, OEP releases older raw
hours and keeps up to 63 days for recent comparison and replay outcomes.
Each transfer remains limited to 367 days and 9,000 endpoints, including the
cumulative predecessor needed for the first delta. Missing hours remain gaps.

The app persists the Recorder identity and the issued forecasts, weather,
trained models and validation results. Live forecast publication also keeps
the measurement digest for provenance. Raw Recorder learning hours are
requested again for the next UTC input cycle or after restart.
The hourly production target is the difference between successive
Recorder `statistics.sum` values. Physical `statistics.state` can reset or be
unavailable without invalidating a usable sum.

Solar imports align timestamps within 64 seconds of the nearest UTC hour. A
one-hour Recorder read margin retains slightly early samples at request and year
boundaries. Only endpoints inside the original request enter the learning view.
Larger deviations or unusable sums leave gaps. Matching duplicate sums count
once. Different sums for the same normalized hour within the same import
exclude that endpoint regardless of input order or physical state.

A complete refreshed cohort from the same meter can replace corrected or
removed earlier readings. A correction invalidates affected learned results
and the revised cohort can train again. Recorder identities remain a
source-level boundary. The app does not mix different meters and continues to
use the physical baseline while it cannot admit learned evidence.

Only consecutive hourly sum endpoints establish hourly production. For example,
suppose the last endpoint is labelled 09:00, the 10:00 and 11:00 records are
missing, and the 12:00 record adds 12 kWh. That increase spans 10:00–13:00 and
cannot train the 12:00–13:00 hour. The 12:00 record remains the reference. If
the 13:00 record adds another 3 kWh, 13:00–14:00 is the first usable hour.
Neither interpolation nor uniform spreading creates measured training samples.
Decreasing sums remain excluded meter corrections.

Recovered rounding and partial gaps require no user action and raise no attention
notification. Transient history reads retry automatically. Unsupported sensors,
missing Recorder, changed source identity and unreadable saved evidence retain
actionable attention handling. A failed source cannot hide other sources. The
physical model remains available without learning history. Partial history does
not relax the separate chronological model-validation or forecast-admission gates.

Historical training and forecast admission use archived original ECMWF IFS
weather forecasts from the Open-Meteo Single Runs API, paired with actual
production. Reanalysis is optional diagnostic evidence only. It does not train
the production model or establish historical forecast accuracy. The current
ECMWF IFS archive starts in 2024; older production remains archived without
inventing forecast inputs for those years.

The actual training set is the intersection of admitted production, usable
forecast weather and geometric daylight. Missing readings, unavailable runs and
provider coverage gaps reduce that intersection. They remain unknown and are
not filled from predictions or reanalysis. Existing paired history can meet
training and forecast-admission requirements without waiting for new days.

Original forecast runs use a durable cache in the weather namespace of the active
database. The cache binds provider endpoint, model/domain, site, run
initialization, full query, normalization and units. Retraining and restart reuse
accepted runs without refetching them. Changed model, site, initialization or
query cannot silently reuse another request. Failed, malformed or incomplete
responses do not become complete run evidence. The actual receipt time remains
unchanged. Run initialization, simulated planning origin, provider lead and
planning lead are separate values. Historical `available_at` remains unknown
unless separately established; initialization is not a publication timestamp.
An archive outage cannot discard an independently usable current forecast.
Already normalized original runs retain their cached identity when solar checks an
updated archive cohort. Only a run with a different simulation origin needs a new
normalized copy. The original-run policy is `ecmwf-ifs-frozen-original-runs-v1`; simulated-origin
delays belong to the separate backtest policy rather than the physical weather
cache identity.

Each missing or unusable original initialization has an independent retry delay.
It starts at 15 minutes and doubles to a maximum of 24 hours, with a bounded
attempt counter. Actual acceptance clears that run's retry state. Each site has its own durable retry schedule.
Other initializations continue importing, and cached/current forecasts remain
independent. Open-Meteo's HTTP 400 response naming the exact missing ECMWF run
uses the same per-run retry as HTTP 404. Transport failures and other provider
errors retain the separate 15-minute global history backoff. A delayed old-site failure cannot install retry
state for the new site. Restart restores the matching site's retry counters. Valid
retained originals clear superseded retry entries. A bounded local inventory and
validation lane restores up to 64 cached originals per background unit, yielding
between reads for planning. It checks exact query identities and detects holes.
Only missing or due retry dates reach the existing four-run network lane. The app
reuses an unchanged successfully admitted solar cohort for the same configuration
and location. A changed context or unsuccessful admission receives the cohort again.
If the
earliest admitted measurement moves forward, pending older runs wait while
newly eligible runs continue importing. Loading older measurements again
makes those pending runs eligible to resume.

### Direct production model and learned time trend

The production candidate is an independent CPU XGBoost model per independently
metered source. Home Assistant Energy solar meters represent pure PV production,
including hybrid and shared-inverter groups. Topology alone does not block training
or model selection. Its target is the measured hourly kWh at the declared AC or DC
boundary. Its features are UTC calendar cycles, GHI/DNI/DHI, temperature, wind
and solar position. Neither PVWatts output
nor a measured-to-PVWatts ratio enters the learned features or target. The fixed
CPU model uses 96 trees of depth three and one native thread. The shared CPU
runtime does not share model policies with other learning domains.

Portable native model JSON is structurally validated before a native loader
receives it, and its version header must match the archive `library_version`.
The supported envelope and native pairs are 3.4.1 with `[3,4,1]` and 3.5.0 with
`[3,5,0]`. This keeps immutable 3.4.1 archives readable with identical
predictions under 3.5.0 while new fits record and bind the installed library
version. Hash-addressed weights and training reports remain stored, and a failed
or insufficient new attempt may reuse only a previous usable model with the same
binding. Rolling back to a binary that predates 3.5.0 after 3.5.0 models are
stored requires restoring a matching backup.

Training geometry reuses a separate cache of at most eight immutable history,
site and interval-duration combinations. Results are read-only mappings of
tuples. Short future prediction queries do not occupy this history cache.
This changes repeated astronomical work, not admitted measurements, training
weights, model features or numerical output.

All admitted training and validation measurements have equal weight. Older years
do not receive an arbitrary age discount. Multiple archived forecast/target
pairs can represent a physical hour, but the samples share that hour's total
weight of one. The public `training_hours` counts
unique physical hours; `training_samples` counts forecast/measurement pairs.
With N admitted forecast samples for one physical hour, native fitting receives
weight 1/N for each sample. Those weights are not rescaled to have mean one.
Learned tree thresholds and leaf values are model parameters. Tree count, depth,
learning rate and minimum child weight are fitting controls, not observation age
weights.

The candidate can additionally learn a log-linear time trend from measured yield
after its own XGBoost model has explained weather and season. The rate estimate
uses monthly totals of measured production divided by this learner's prediction,
then robust same-calendar-month log-ratio differences across years. Each usable
physical hour is counted once in those monthly aggregates: forecasts sharing
that measurement are collapsed before aggregation. Each usable
month needs at least 14 measured days and 28 hours. All 12 calendar-month groups
must have matched observations across years, with at least two years of preceding
training span. Monthly totals that are not positive cannot identify a
multiplicative trend, but their original zero measurements remain in production
training and validation. PVWatts output never enters the trend estimate.

Trend and no-trend candidates use equal observation weights. A trend fit translates
measured targets to a common reference yield before fitting, then applies its
learned log-rate at prediction time. This is an internal choice within the
independent ML candidate, not a correction applied to PVWatts. A positive or
negative yield change may reflect shading, soiling or weather bias. It is not
proof of physical panel degradation.

The automatic trend decision uses the eight complete calendar quarters preceding
the latest admitted training sample. Each fold fits both learners and estimates
its trend using only observations before its validation quarter. It requires at
least 28 measured validation days and 100 hours. Missing quarters do not become
zeros or shorten the required two complete seasonal validation years. In each
consecutive group of four quarters, the trend must improve equally weighted
hourly MAE by at least 5% and 0.001 kWh, win at least three quarters and never
increase a quarter's MAE by more than 0.001 kWh. These are separate chronological
comparisons, not a random split or training fit.
This requires about four years of comparable production and forecast weather at minimum. The earliest
validation quarter needs two preceding training years, followed by eight complete
validation quarters. Quarter alignment, the separate final seven-day holdout and
coverage gaps can increase the required calendar span. Less history can still
train the ordinary no-trend model.
Because the current IFS archive starts in 2024, this optional trend will often
remain unavailable until enough comparable forecast seasons exist. Production
years predating the forecast archive cannot establish those seasons.

The fitted annual direction must agree across all folds and the final estimate.
Every rate must lie within 0.5 percentage points of the median fold rate. Annual
changes outside plus or minus 5% are rejected as an extrapolation safety bound,
not clipped into an assumed correction. These conservative thresholds are chosen
policies, not a claim of universally optimal settings. The final held-out week
never participates in trend selection. An incomplete, inconsistent or
unhelpful trend leaves ordinary equal-weight XGBoost available.

The public `time_trend` assessment retains its status, selected annual change,
attempted annual change, reference time, chronological fold periods/errors and
owned reason. `active` here means that the trend was selected inside the ML
candidate. `source_selection.active` still decides which complete forecast is
used. A selected trend does not bypass historical or forward forecast admission.
The model's training and trend policies participate in evidence identity, so
another policy cannot inherit earlier promotion evidence.

### Learning after a fundamental installation change

An optional per-source `learning_start` excludes earlier observations from both
training and validation/accuracy cohorts. The **Learning data from** editor uses
midnight in the Home Assistant installation timezone and stores an aware UTC
instant. Future dates are rejected. An absent cutoff uses all otherwise eligible
history and does not change the default configuration hash. Changing it versions
the configuration and comparison family, retaining original plans, measurements,
model archives and earlier comparison records.

This cutoff is appropriate after replacing panels, changing metering or another
fundamental installation change. It does not delete earlier history or infer
that it is faulty. It is independent of the explicitly confirmed unrestricted
production interval for a curtailable source.
An explicit UTC cutoff owns a separate meter/history pointer family. It performs
new source-identity discovery and bounded annual imports, retaining one cumulative
endpoint before the first complete UTC learning hour. This explicitly selected
regime can accept a replacement meter identity without silently rebinding the
original cohort. Clearing the cutoff requests the original cohort again and
checks its retained source identity. Older archive documents remain readable.
Recorder availability still describes the original coarse monthly observation,
not an exact first usable hour within the new regime.

### Measurement admission and diagnostics

Daylight is determined from solar position, independently of either model's
predicted yield. Reliable daylight zeros, low production and production greater
than PVWatts remain admitted. Gaps, decreasing cumulative sums, incomplete hours,
missing or not-yet-received weather and values beyond the declared physical
boundary are excluded with owned reasons. Nighttime output is zero. Original
cumulative readings and weather remain unchanged.

The irradiance/yield diagnostic compares measured kWh per GHI within the same UTC
hour and 45-day seasonal group. At least eight training samples are required,
and very low irradiance is not divided into a ratio. Its median/IQR fence marks
unusual training hours without removing them. A separate diagnostic can mark
zero production under high irradiance on a curtailable source. Neither a ratio,
a statistical anomaly nor a price signal proves executed curtailment. Reliable
held-out production is never removed merely because either model predicts it
poorly. Training and validation share measurement-quality rules, not a minimum
PVWatts production threshold or a maximum correction factor.

### Chronological validation and forecast admission

Training needs at least 100 admitted daylight hours on 28 dates before a separate
final seven-day validation week. Validation needs at least 28 admitted daylight
hours spanning all seven dates. A dark day with valid zero readings contributes
normally. The public status distinguishes insufficient training history from
insufficient validation history and retains the actual hours, days and UTC
validation bounds. The chronological split precedes fitting. Held-out outcomes
never enter the learned model or diagnostic thresholds. An independent candidate
must improve historical hourly MAE over PVWatts by at least 0.005 kWh and 5%.
A tie retains PVWatts. These errors use the same archived forecast weather for
both models. Holding weather constant compares model quality; it does not
isolate the provider's own weather error.

The report retains the actual first admitted training hour, exclusive training
end, admitted day/hour counts and separate UTC validation bounds. A wide calendar
span is not proof of complete observations. A separate historical forecast
assessment uses four predetermined weekly ECMWF IFS run initializations at
12:00 UTC. The schedule leaves a 24-hour settlement allowance after the final
test horizon before selecting those runs, accommodating Recorder lag. Selection
does not inspect available outcomes to choose more favorable windows. Each
run provides two simulated 48-hour planning origins: initialization and
initialization plus 24 hours. Both planning-origin groups must meet the gain
requirements. Every comparison uses the same archived weather and measured
production for PVWatts and XGBoost, with training kept chronologically before
the held-out outcomes.

Four complete runs provide 192 matched forecast/measurement pairs in each
origin group and 384 pairs in aggregate. The two origins overlap by 24 hours
per run: only 288 physical production hours are unique. Overlapping predictions
can expose different leads but do not create independent measurements. Missing
required hours cannot be replaced with zeros or a shorter horizon.

These are simulations using historical weather forecasts, not claims that the
app or provider actually published a forecast at a simulated origin. Provider
lead is measured from run initialization; planning lead is measured from the
simulated origin. Run initialization does not prove availability at that instant.
Historical `available_at` may be unknown. Original receipt and model creation
timestamps remain actual present-day observations and are never backdated.

The raw XGBoost candidate and the actually served ML forecast, including its
physical fallback, have separate scores. Both must improve on PVWatts in each
origin-delay group by at least the shared absolute and relative gain thresholds.
An incomplete assessment is `insufficient_history`; a complete unsuccessful
assessment is `not_improved`; only a complete successful assessment is `eligible`.
Invalid retained evidence is a learning failure that keeps the physical forecast,
not another published assessment status.

The model predicts production directly within its measurement boundary and
physical power limits. Standalone AC production may be represented as equivalent
DC using declared conversion efficiency for planning. This does not reconstruct
unobserved clipped panel DC. Pure PV meters on hybrid inverters use the same
declared boundary as other PV meters.
Changing algorithm, feature policy, geometry or site starts an independent
comparison family. Earlier scalar or correction-factor evidence cannot promote
the new direct-production model. The scalar fitting utility does not provide a
runtime candidate or a fourth selectable solar source.

### Immutable model and source evidence

Weights use bounded, validated native JSON, never pickle. Training data and native
prediction objects have bounded in-memory caches. Immutable weights are stored
once, separately from training reports. Model metadata binds the measurement
boundary and maximum power as well as source, configuration, location, library,
training and weight identities. Public status exposes readiness, training and
validation counts, exclusion reasons and included diagnostic counts without native
model blobs.

Each chronological historical fit archives its actual model metadata, separate
native-weight reference, summary, cutoff and original weather-run references.
Assessments retain those fit references, exact windows and actual creation time.
Their reusable input identity binds source family and model policy, predetermined
origins, relevant prior production history and original weather runs. Restore
checks the immutable assessment checksum and derives counts, scores and eligibility
again. It does not trust a persisted eligibility flag. Later outcomes beyond the
final test horizon cannot change that assessment's input identity.

The weather provenance captured with a model job travels with its baseline,
candidate, selected forecast and forecast-quality context. A later live weather
refresh cannot relabel those saved forecasts as having used another run. HTTP
and fitting remain outside archive write transactions. The shared solar-store
write lock is acquired before its SQL transaction, serializing cache, import and
model workers without holding that lock during provider requests or fitting.

Curtailable sources can declare an explicit unrestricted historical period with
`unrestricted_history_start` and `unrestricted_history_end`. Both aware UTC
endpoints are required together, ordered and not in the future. The end is
exclusive. The range is a user's statement that production was not limited,
not automatic detection or an inferred fact about all history. Training and
completed forward comparisons use only the confirmed unrestricted periods.
Unknown later periods remain excluded with `control_history_unconfirmed`.
Configuration versioning, database persistence and existing settings concurrency
checks bind this declaration to the source. Extending a confirmed past period
does not rewrite original forward captures or change their physical comparison
family. Current confirmed coverage determines which actual hours may score those
original predictions. No hardware operation is issued.

Disabling proposed solar commands makes the historical declaration editor
inactive and excludes its hidden fields from form validation. Its local draft
remains available if commands are enabled again before saving. Saving while the
editor is inactive retains only the previously accepted declaration, or no
declaration when none was saved; it does not serialize a hidden partial draft.
Cancel reloads the accepted configuration and declaration. No retained history
or original declaration archive is deleted by hiding this editor.

A complete successful historical forecast assessment can admit ML without
waiting for three new matched days. Historical training fit or the later held-out
week alone is insufficient; both 48-hour planning-origin groups must pass their
material accuracy gain requirements. Real forecasts captured before their
outcomes remain a separate evidence route. Manual **ML model** selection cannot
bypass the required accuracy evidence. Automatic excludes
models that fail the gain gate and ranks the remaining eligible forecasts,
including Home Assistant. Missing or rejected ML falls back to PVWatts without
silently applying a scalar correction. Learning failures retain the physical
forecast and log safe, deduplicated recovery advice.

Forecast quality separates two comparisons:

- **Model comparison** controls weather input. Independent PVWatts and XGBoost
  use the same archived forecast weather and identical held-out measurements.
  Historical fitting, simulated 48-hour backtests and real forward captures
  remain distinguishable evidence.
- **Complete forecast comparison** controls the evaluated production hours.
  It compares previously saved PVWatts, XGBoost and HA forecasts with the same
  later measurements. PVWatts and XGBoost share captured ECMWF IFS forecasts.
  The HA provider retains its own weather and algorithm. This evaluates the
  complete forecast and determines Automatic selection. The provider's weather
  error cannot be isolated from its product forecast without separate evidence.

Archived original IFS runs supply historical forecast weather. The current
forecast endpoint supplies the newest actually available IFS forecast. Neither
is a roof-mounted irradiance measurement. The independent DWD/EUMETSAT satellite
view and any retained reanalysis remain diagnostic evidence and do not replace
training forecasts. Receipt times are retained. Reanalysis never becomes an
old issued forecast.

Automatic solar selection uses forecast accuracy rather than simulated decision
costs. Household economic selection in [model selection](MODEL-SELECTION.md)
remains separate. A smaller solar error does not guarantee a cheaper energy plan.
Baseline, independent candidate and selected forecasts remain archived separately.

## HA forecast adapters and source selection

Each source offers **Automatic**, **PVWatts**, **Home Assistant** and **ML model**.
ML remains unavailable until sufficient usable production history exists. Manual
Home Assistant selection never bypasses measurement-boundary or freshness
validation. ML choices require their own historical forecast or real forward
accuracy evidence. Unavailable choices explicitly fall back to
PVWatts. Forecast quality shows the requested and actual source, comparison coverage and MAE in kWh per hour.

For Forecast.Solar, the integration reads the Core
coordinator's cached native library estimate within this provider adapter. The library returns
period Wh at the interval end. Core's service description says start, but forwards
the raw values without that transformation. The official library's
[immutable fixture](https://github.com/home-assistant-libs/forecast_solar/blob/4ffa970d1da516d84da0065a3414d17b14a55a3a/tests/fixtures/forecast.json)
establishes the meaning independently: cumulative 465 minus 89 is the 376 Wh
ending at 08:00. The adapter assigns it to the interval beginning at 07:00.
It preserves native quarter intervals and partial sunrise/sunset periods rather
than using Core's shifted hourly bucket. Reading the original cache also avoids
silently changing semantics if Core fixes its service in a later version. Wh
converts to kWh once. No provider request or manual HA refresh is triggered. The registry in
`solar_forecasts.py` is the provider-specific boundary.

Solcast reads the loaded coordinator's capped, dampened combined estimates for
the configured confidence level. Its Energy projection treats the start-labelled
kW values as half-hour averages. OEP integrates the combined estimate over the
half-hour only where all included rooftops provide that start.
The raw cache carries explicit night zeros and can include past rows. OEP bounds
the retained history and future horizon before transfer.

The bridge checks each meter's complete intervals against the observation time
published in the shared payload. A meter with an interval ending beyond the
accepted horizon is omitted from that transfer. Independent meters stay eligible.

Open-Meteo reads the native `wh_period_15m` cache from
[library 0.1.32](https://github.com/rany2/open-meteo-solar-forecast/tree/48908d7d16a700ad145a290b1dec7b691a58fc48).
The library has already converted preceding-quarter irradiance to start-labelled
quarter-hour Wh and combined and clipped the arrays. OEP forwards this series
when the provider models one shared AC limit or models a limit for every array.
An hourly estimate or a missing AC model boundary cannot substitute for this
series. Fixed panel metadata is still available without a model limit.

Missing rows remain missing. Forecast.Solar night is padded only outside explicit
zero-power sunrise/sunset endpoints from a complete provider day. Local dates and
DST use the provider timezone for that normalization. OEP never extends the last
provider day or one provider's horizon using another provider's values. All selected
entries behind a meter must cover an interval before their energy is summed.
Projection onto OEP's grid integrates overlap with the original provider interval,
assuming constant estimated energy density within that interval. It does not
claim finer cloud forecasts or measured quarter production. The archived native
start, duration and energy remain unchanged.

Provider issuance is unknown for these adapters and stays null. Initial observation
of HA's cache is retained separately. Only an observed successful HA coordinator
refresh establishes freshness for planning. Solcast's sensor ticks and Open-Meteo's
retained-cache notifications can also fire without a fetch. OEP credits only an
advancing forecast update timestamp observed from these custom coordinators.
Refreshes of unchanged values do not
rewrite the first observation. A reload or OEP restart waits for a newly observed
refresh rather than pretending the cache was just issued. Two-hour provider
freshness and the existing thirty-minute OEP forecast expiry are both enforced
at planning admission. HA unload rejects queued synchronization, waits for the
active exchange and then removes provider listeners. Deferred catalogue or cache
reads cannot start a new forecast upload after closure begins.

HA forecasts describe pure PV metered AC production, including hybrid and
independently metered groups sharing an inverter. AC divided by the declared
converter efficiency gives standalone-equivalent DC. The planner applies that
conversion exactly once. This does not recover clipped available panel DC.
HA candidates and their captured accuracy values remain independent per source.
The shared AC cap applies only to the final selected model combination, including
the all-HA path without weather. Changing a sibling provider revision cannot
alter another source's captured comparison values. DC meters remain ineligible
for HA AC forecasts and retain explicit PVWatts fallback. Actual curtailment
feedback and clipping still exclude affected accuracy intervals. Explicit all-HA
installations do not require the independent PVWatts weather service to produce
a fresh HA forecast.
As with other installation forecasts, a shorter complete HA horizon clips the
future planning tail to its real end. It does not have to cover all 48 elapsed
hours. Missing intervals inside that horizon remain an error. No omitted tail
is interpreted as zero production.

Automatic captures each available candidate for the next HA local day before that
day begins. Capture waits until all currently usable candidates cover that day.
A short cached HA horizon cannot freeze a PVWatts-only comparison before the next
refresh extends it. Each source/day is frozen once. Later revisions do not replace it.
Selection requires three complete matched daily windows from the last thirty days,
using exactly the same hours and measurements for every currently available
candidate. DST contributes 23 or 25 hours. For fractional-offset timezones only
whole UTC Recorder hours inside the local day are compared. Boundary fractions
are not reconstructed. A missing cumulative endpoint, negative correction or
missing forecast excludes that day from the common cohort. MAE averages absolute
hourly kWh errors over the common hours. Ties retain PVWatts before ML before HA.
Selection records an exclusion reason for each rejected day it examines. It
uses up to seven complete matched days for daily totals while retaining the
latest three for hourly MAE. For Automatic only, seven matched days can veto an
hourly ML win when at least five individual days and the pooled total are
underestimated by at least 15%, and PVWatts has a lower sum of absolute daily
errors. Missing older evidence leaves the hourly ranking intact once its three
days are valid. A manual selection keeps its existing eligibility rules. Both
checks use frozen forecast evidence and do not change the archive family.
No prices, bonuses or simulated savings enter this ranking. Until a complete
cohort exists, Automatic retains PVWatts unless ML has passed the separate
historical forecast assessment. A newly available HA candidate still needs a
common real forward cohort: the historical IFS backtest cannot manufacture old
HA forecasts. Existing meter history alone cannot recreate past forecasts.

Configuration, source binding and location changes separate evidence families.
Changing the requested source alone does not discard comparable evidence. Original
predictions, normalized HA observations, refresh receipts and source-choice evidence
remain in the active database. Recorder history corrections can change a later
derived ranking. They cannot overwrite the original forecasts or earlier choices.
HA entry/subentry revisions also scope the HA candidate cohort. The revision
hash uses the public entry identity and modification timestamp, never provider
credentials. A setting change invalidates the old coordinator's freshness until
Core reloads it and OEP observes a successful refresh. Previously good forecasts
from a different provider configuration cannot promote the new configuration.
Unreadable evidence encountered before three matching days retains the physical
forecast with an explicit comparison issue. Unreadable older evidence stops the
daily-total check and leaves an established hourly ranking available. Damaged
evidence stays unchanged. Manual selection does not depend on old accuracy data.

Accuracy admission checks the combined measured AC output of all sources on the
same inverter against 98% of its declared AC rating. Two 2.5 kWh hourly meters on
one 5 kW inverter therefore cannot provide unrestricted accuracy evidence, even
though neither meter individually reaches the inverter rating. Missing or
decreasing sibling measurements make that AC comparison unknown for the affected
hour. They are never filled with zero. A sibling measured only on the DC side
also cannot establish the missing AC contribution. DC comparisons and independent
inverters remain separate. Captured daily selection, original and alternative Forecast
quality scores and historical activation share this rule. Complete comparable
days remain eligible. PVWatts planning remains available when comparison proof
is incomplete. Direct measured-production training still retains its actual
measurements and existing daylight, control and continuity safeguards.

New comparison and backtest policy identities prevent reuse of an earlier
activation assessment under the previous clipping rules. Earlier captures and
assessment documents remain immutable.

Per-source `calibration_status` distinguishes missing/insufficient history,
missing curtailment feedback and a fitted shadow candidate. It does not silently present all of these cases as a trained model.

Independently selected HA, PVWatts and ML sources retain one common AC rating per
shared inverter and planning interval. Proportional reduction caps their combined
AC production without increasing an already clipped value or changing DC energy.
This also applies to HA-only forecasts when weather is unavailable. Historical
forecast archives remain original. Newly eligible models do not create forecasts
retroactively for days before training.

## API and retained evidence

- `GET /v1/solar`: bounded settings/status and forecast/candidate metadata.
- `GET /v1/solar?series=1`: complete per-source interval DC/AC prediction detail.
- `PUT /v1/solar`: sources/inverters with `expected_version`. Unchanged saves keep
  forecasts/history and never activate a contract adapter.
- `POST /v1/solar/history`: one current versioned history response or explicit
  `recorder_unavailable`, `history_unavailable` or `unsupported_statistics` error.
- `POST /v1/solar/ha-forecasts`: bounded normalized provider groups against current
  exact HA Energy associations. No credentials or physical meter revision enter
  this contract. Repeated unchanged cache reads do not refresh or retrigger it.

The existing installation token protects every endpoint. The normal HA snapshot
contains metadata rather than 16 full forecast series, preserving bounded sync
messages. Full prediction details are available separately to future app UI work.

The `solar` document namespace in the active SQLAlchemy database archives
immutable settings, source history, weather,
physical/candidate forecasts and calibration parameters/references. Unchanged
daily value blocks are content-addressed and reused across overlapping annual
history/weather versions. Compact manifests retain receipt-time runs, so weather
values can be reused without losing knowledge-time evidence. No routine cleanup
is introduced. Lifetime disk usage is deliberately unbounded: quarter-hourly
physical/candidate forecasts and new receipt manifests remain archived, even
when daily values are reused. Issued forecast intervals reuse
[fixed UTC blocks](PLAN-ARCHIVE.md#forecast-block-storage). There is no guaranteed MB/day budget. It depends
on source count, available history and changing weather. Final storage must add
capacity monitoring, deployment sizing and lossless compaction before SD-card
deployment. Automatic retention/pruning would contradict the agreed permanent
historical evidence requirement.
Series publication validates the expected manifest and its daily bodies in one
transaction, with at most 128 block identities per read batch. Repeated and
reopened series retain full block equality checks instead of opening one
transaction per day. Manifest presence alone is never sufficient: conflicting
or missing published blocks fail closed. A missing manifest can be completed
from previously accepted matching partial blocks. New blocks and their manifest
roll back together if publication fails.
SQLite, PostgreSQL, MariaDB and MySQL use the shared database contract and backend
transfer. See the [database dictionary](DATABASE-SCHEMA.md). Production volume
sizing and complete deployment backup/restore verification remain separate gates.

## Sources

- [pvlib PVWatts DC](https://pvlib-python.readthedocs.io/en/stable/reference/generated/pvlib.pvsystem.pvwatts_dc.html)
- [pvlib Faiman temperature](https://pvlib-python.readthedocs.io/en/stable/reference/generated/pvlib.temperature.faiman.html)
- [Open-Meteo weather variables and interval semantics](https://open-meteo.com/en/docs)
- [HA Energy source API implementation](https://github.com/home-assistant/core/blob/2026.10.2/homeassistant/components/energy/data.py)

Original v1 model archives retain their labels and values. New `pvwatts-v2` and
`pvwatts-calibrated-v2` identities separate the changed geometry from prior forward
model-selection evidence. A constant horizontal, diffuse-light forecast may
remain flat. No variation is invented for display.

Diffuse irradiance also needs within-hour timing: sun geometry alone leaves
overcast hours flat. The shared bounded hourly-slope helper reconstructs
GHI/DNI/DHI at quarter midpoints while preserving each hourly irradiance mean.
Temperature and wind retain their hourly means. This estimates a trend between
hour means. It does not predict measured quarter cloud changes. Missing adjacent
weather uses a zero boundary slope. No extra provider request is made.

The physical historical comparison aggregates quarter power arrays directly into hourly energy rows. It does not construct temporary quarter `SolarEnergy` objects for the complete annual archive. Independent XGBoost fitting retains its own measured target and solar-position features. All required historical hours and shared clipping calculations are retained.
