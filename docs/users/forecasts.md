# Understand forecasts

OEP needs an expectation of household use, solar production and prices before it can plan. A forecast is an input to a decision. It is not a measurement, and a more detailed model is not automatically a better one.

## Household consumption

Models normally train once per Home Assistant local day when new usable history
exists. OEP uses one shared live weather forecast for household consumption and solar production.
It tries to refresh weather and market-price forecasts before they expire.
If a market-price forecast expires, the planner can use current prices from
another provider. An older accepted market forecast can fill missing intervals
for up to 24 hours after expiry. Notifications shows which providers are involved.
A source that stays unavailable for a day gets its own warning. The active
Home Assistant plan keeps its original execution window. Planning
reuses the household forecast while its inputs and coverage remain valid. Restart
reuses the stored model. Changed source settings require a matching new model.
Missing or failed new training retains the last usable matching model. An
incomplete model can retry when additional history arrives.
If previously accepted training measurements or historical weather runs are
corrected or withdrawn, OEP invalidates the affected old solar model. It keeps
the simpler forecast available while rebuilding from valid evidence.

OEP shares unchanged model parameters instead of storing another full copy with
each forecast. Unused forecast and training details may expire after 30 days.
Evidence required by retained plans, daily forecast quality and current models
remains available. Existing archives receive a fresh grace period during index
initialization. This reduces future storage growth. It does not immediately
reduce the size of an existing SQLite file or change HA Recorder retention.

The household forecast starts from the configured energy boundary. Without sufficient usable history, an annual consumption estimate scales a provisional daily pattern. As suitable history becomes available, OEP can use weekday/hour patterns and evaluate a learned candidate.

The startup estimate includes the household's normal background use. There is no separate baseload value to add again. Selecting individual consumers can explain parts of the household total, but their consumption must not be counted a second time.

If a heat pump or another consumer is weather-sensitive, select that option under **Settings > Appliances** when appropriate. Weather sensitivity affects prediction. It does not authorize temperature control or cycle scheduling.

For each selected device, OEP can compare the weekday profile and Ridge.
Temperature-sensitive devices also use outdoor temperature and can compare
XGBoost. The learned models use completed hourly consumption, local time,
weekday, season and the preceding 24 measured hours. OEP can update a forecast
with recent measurements or a new weather forecast using the same fitted
model. It normally refits once per Home Assistant local day.

On a new installation, OEP can select a model from historical comparisons as
soon as it has enough training history and a complete comparable test day.
Each replay trains on earlier data and predicts the test day using an archived
weather forecast when temperature is required. Later, each complete measured
day can add a comparison with the forecasts originally saved for that day.
Historical testing runs in the background while OEP publishes its normal
forecasts. OEP reuses completed tests after restart and compares up to 24
historical days per device, spread over available seasons, weekdays and
weekends. The comparison shows how many historical days each season contributes.
The model with the lowest average hourly error is selected. The day-total
error breaks a tie. Until there is usable comparison evidence, the weekday
profile remains available. Measurement separation can already use that profile.

Under **Insights > Forecast quality > Devices**, expand **Current model and
learning** to see the component's model, pending day, comparison errors and why
the candidate is waiting or rejected. Training coverage lists omitted periods
and explains missing temperature or incomplete preceding-day measurements.
Missing measurements, missing weather,
temperatures outside the observed training range or unusable model evidence
keep the simpler forecast. Real cold spells and defrost peaks are not removed
as statistical outliers. Weather-sensitive prediction does not introduce
operating-mode, indoor-temperature or setpoint inputs that the existing history
transport does not supply. Home Assistant retains comfort and safety control.

Unreliable history can be excluded from training without changing Home Assistant Recorder. Too little usable history keeps a simpler model available. A notification about substantial excluded history calls for checking overlapping or incorrectly signed Energy sources, not editing recorded values to match a prediction.

## Solar production

Solar forecasts combine the configured arrays, their orientation and tilt, inverter limits and weather inputs. Review these under **Settings > Installation > Solar production**.

Issued solar forecasts, models and weather history survive restarts. OEP
recalculates the active solar forecast after startup. **Solar forecast is updating** means that
forecast inputs are available and calculation is running. It does not mean the
stored data is missing. Missing or expired weather and failed forecast updates
have separate explanations. Planning still requires a valid, current forecast,
and the notification clears only when one is available.

### Home Assistant solar forecasts

In **Home Assistant Settings > Dashboards > Energy**, associate the forecast
integration with the solar production meter that measures those panels.
Supported providers are Home Assistant's **Forecast.Solar**, **Solcast Solar**
and **Open-Meteo Solar Forecast**. Select every entry behind that meter and use
each entry for only one meter. Solcast's single entry covers its included rooftop
sites as one group. An Open-Meteo entry can cover several fixed arrays.

With complete linked metadata, OEP follows the provider's panel Wp, azimuth and
tilt by default. Select **Use manual panel settings** to edit the imported values.
Refresh Home Assistant sources before clearing a saved override to resume
automatic following. You can also enter geometry when the link is absent or
fresh discovery reports unavailable metadata and OEP has no previously accepted
panel settings. If discovery is stale or unavailable, select **Use manual panel
settings** before entering geometry. A temporary discovery failure retains
previously accepted geometry. Enter your physical inverter's AC rating and
confirm the wiring separately.

Solcast needs DC capacity and orientation for each included rooftop. Enter or
correct those values in Solcast, reload the integration if necessary and choose
**Refresh Home Assistant sources** in OEP. Open-Meteo needs fixed arrays with
their declared module Wp and orientation. For its forecast to be usable, it also
needs a shared model inverter limit or a model limit for every array. A usable
Home Assistant forecast also needs fresh data from all selected entries.

If OEP reports an unsupported configuration for a meter, check its forecast link
in Home Assistant Energy. For Forecast.Solar, update Home Assistant Core to a
supported version and reload the integration. For Solcast or Open-Meteo, update
and reload the custom integration. Home Assistant and the integrations apply
their own configuration migrations. If the schema is recognized but settings are
incomplete, check the panel data for every forecast entry behind that meter.
Forecast.Solar planes with sensor-driven angles do not supply fixed panel geometry.

Solar production meters imported from Home Assistant Energy measure only solar production, including groups on hybrid or shared inverters. They can support learning and accuracy comparisons at their declared AC or DC boundary. Available solar DC energy and measured AC production remain different quantities. Conversion losses, actual curtailment and clipping still affect comparability. If groups share an inverter, their combined AC production determines whether the inverter limit was reached. Missing group readings leave the affected comparison unavailable. Other usable hours and the planning forecast remain available. Do not infer forecast failure from values at different measurement boundaries.

Each solar source can use **PVWatts**, **Machine learning** or **Home Assistant**. These
are independent production predictions. PVWatts uses the installation geometry
and weather. The XGBoost ML model learns the metered production directly from
historical weather forecasts, sun position and time. It does not scale a PVWatts prediction. The
Home Assistant provider supplies its own forecast. **Automatic** chooses among
eligible sources using forecast accuracy. ML can establish eligibility from a
historical forecast backtest or from predictions saved before later measurements.
Insufficient or unproven learning keeps PVWatts available.

OEP requests solar and consumption measurements from Home Assistant as needed.
Solar can learn from every eligible year that has matching original weather
forecasts. Household and individual-consumer models also use eligible older
measurements, including those from previous seasons. Older raw hours leave
memory after fitting. OEP keeps recent measurements temporarily for comparison
and replay. Corrections enter new model fits after a complete
refresh. After restart, OEP requests the current windows. Earlier forecasts,
Forecast Quality measurements, cycle evidence and finalized Savings keep
their own records.

Solar learning pairs measurements with archived ECMWF IFS forecasts. Those
forecasts are available from 2024. The live PVWatts and ML service uses the newest
available IFS run. Missing readings or original runs reduce usable coverage.

Training and validation measurements all count equally. When several archived
weather forecasts predict the same production hour, their samples share that
hour's total weight; repeated forecasts do not give it extra influence. No fixed
age discount is applied. The ML candidate can learn a positive or negative change in yield
over time, but uses it only after separate chronological comparisons show
consistent improvement across two complete seasonal validation years. It chooses
between a learned trend and no trend automatically. Insufficient or inconsistent
evidence keeps ordinary XGBoost available. A change in yield can include shading,
soiling or weather bias. It is not a measurement of physical panel degradation.
The trend needs about four years of comparable production and forecast history. Complete calendar-quarter
alignment, the separate final test week and missing data can require more. The
ordinary ML model can become usable much earlier without a trend.
With the current forecast archive, there will often be too little history for
this optional trend even when ordinary ML can train and pass its accuracy test.

After replacing panels, changing the meter or another fundamental installation
change, optionally set **Learning data from** for that solar source under
**Settings > Installation > Solar production**. The selected date starts at
midnight in Home Assistant time. Earlier history remains available in Home Assistant but no longer
trains or validates that source. Future dates are not accepted. Leave it empty to
use the otherwise eligible learning window. This is separate from the curtailment
feedback described below.
Saving a different date starts a separate history import for that production
regime. A replacement meter can establish its own statistics identity without
rewriting earlier evidence. Clearing the date restores the default learning window
selection, including any unresolved continuity issue. The first learning hour
must start at or after the boundary.

Under **Current model and learning**, the Recorder availability month, imported
years and received reading count explain import progress. A monthly availability
date does not identify the first complete measured hour. The separate training
period and usable hour/day counts show what the model actually used. Historical
forecast runs are cached in the active database and reused for retraining and
after restart. Each run retains its model, site, initialization, query and actual
download time. A historical run's publication time can be unknown; the download
time is never presented as proof of past publication.

Unavailable archived forecast runs retry in the background, with increasing
intervals up to one day for a persistent gap. Other available runs keep importing,
and a gap does not stop a usable current forecast. Changing unrelated solar
settings reuses already validated meter history rather than reloading every
stored year.

The same disclosure explains whether a time trend was selected within the ML
candidate, its annual change and the seasonal comparison evidence. That internal
choice does not mean ML is the current forecast. Read **Active forecast model**
and the complete forecast comparison separately.

Reliable daylight measurements remain useful when production is zero, unusually
low or higher than PVWatts predicted. Daylight is determined from the sun's
position, independently of the predicted output. Missing or incomplete meter
hours, decreasing cumulative readings and physically invalid values cannot
establish production. Unusual relationships between irradiance and yield are
marked for review without discarding the measurements. A statistical anomaly or
low production alone does not prove that panels were switched off.

### Use solar on/off feedback for forecast training

Under **Settings > Installation > Solar production**, edit the relevant source
and optionally select its **Solar on/off feedback sensor**. Use the shared
sensor chooser to pick the integration, device and sensor, or search across all
levels. The current link stays marked, and **No feedback sensor** clears the
optional link. Choose a sensor that reports whether that group was actually
switched off. Use `on`, `true` or `1`
when the group is switched off and `off`, `false` or `0` when it is allowed to
produce. A binary sensor is usually the clearest choice.

Without a linked sensor, all otherwise usable production is assumed not
curtailed. With a linked sensor, the same assumption applies before its first
valid recorded reading. From that reading onward, observed curtailment and
unknown values exclude the affected hours from training and accuracy checks.
An hour containing even part of an active or unknown period is excluded.
An explicit unrestricted value makes subsequent complete hours usable again.
An observation never changes the interpretation of earlier hours.
Plan comparisons keep scores for earlier checked unrestricted hours when later
hours are curtailed, unknown or not checked yet. A whole-day accuracy score still
requires a complete comparable day.

This assumption allows existing history to train machine learning. It cannot
identify older curtailment that was never recorded. If you know such history is
unreliable, set **Learning data from** to a suitable later date.

The Home Assistant integration imports Recorder state changes in bounded
ranges, then refreshes new feedback every five minutes. Initial history import
can take several updates. Dense history is split into smaller checked ranges
without dropping boundary observations. Reads wait for queued Recorder changes
to commit before confirming coverage. Each database query also limits its row
count. A timed-out read cannot start overlapping retries for that sensor.
Only successfully checked ranges are used. A failed read does not extend
coverage. Temporary archive-read failures retry in the background without a
configuration save or restart. Accepted observations survive restart and
Recorder purging does not move the saved first observation. The configured
sensor must be included in Recorder. Unknown sensor values remain unknown.
An absent or empty feedback archive is reported as awaiting observations, not
recovered evidence. Background capture can continue while it is empty.

Feedback is independent of **Allow proposed solar on/off commands**. It can
report when another automation switches off the group, even when planner
commands are disabled. Hybrid or shared inverter
topology alone does not exclude a solar production meter from learning or scoring.

The forecast model is labelled **Machine learning**. The implementation uses
XGBoost on the CPU. A successful historical forecast assessment can activate it
without waiting for new daily comparisons. Current model status and the original
forecast fixed before a selected day are separate evidence.

## Read Forecast quality

An hourly household balance can be missing when a battery charge counter reports
late. If the battery's five-minute power history supports a late counter step,
the comparison can estimate the split between the two hours while preserving
their combined energy. Both rows are marked as estimated in the measurement
evidence. The Energy dashboard, grid totals and costs still use the recorded
meter data. Hours without enough timing evidence can remain unavailable.

Open **Insights > Forecast quality**. It opens on yesterday in the Home Assistant
timezone when that day is available. Otherwise it opens on the most recent
available past day, or today if that is the only day with history. Use the day
selector above the **Household**, **Solar** and **Devices** tabs to choose another
day. Refresh keeps your selection. The same day applies to all three views. Solar and
Devices each show one selected source at a time. The page compares the original
midnight forecast with received hourly measurements for that same Home Assistant
calendar day. Measured energy uses fill-only bars. The originally selected model
uses a solid line and retained same-issue alternatives use dashed or dotted lines.
The comparison table keeps the original choice separate from later model status.

[![A populated forecast-quality chart comparing a fixed prediction with measured hourly energy.](../assets/forecast-quality.png)](../assets/forecast-quality.png)

*The prediction and measurement can have similar daily totals while differing around an evening peak. The chart makes that timing difference visible. These are synthetic teaching values, not measured forecast performance.*

Read the daily prediction, measured total and difference first. Then inspect the hourly chart. Missing measurements remain gaps. A running or incomplete day must not be interpreted as a scored full day. Clock-change days have their actual 23 or 25 hours.

Forecast lines cover the start and end of each available period. A complete day
therefore reaches both plot edges. Empty space at an edge means that the first
or last forecast interval is unavailable. Gaps inside the day remain empty too.
Hovering still identifies the original hour and its original value. The chart
does not add measurements or change the daily totals to fill the width.

Expand the metrics when you need them:

| Metric | What it helps you notice |
|---|---|
| Daily difference | Whether the predicted total was above or below the measured total |
| MAE | The average size of an hourly error, without positive and negative errors cancelling |
| Bias | Whether hourly predictions tend to be too high or too low |
| WAPE | Total absolute hourly error relative to measured energy, exposing timing errors hidden by daily totals |

A zero measured total has no meaningful relative percentage. Controlled appliance timing and some solar measurement boundaries can make an accuracy comparison ineligible even when values remain visible. Read the exclusion reason before comparing models.

## Compare irradiance separately

The Solar chart shows **Forecast irradiance** and **Actual irradiance (satellite)**
by default when irradiance evidence is available. Both lines use the right-hand
W/m² axis. Predicted and measured production use the left-hand kWh axis.
Each line can be hidden in the legend.

Compare the predicted production with the irradiance forecast retained at
midnight. Then compare measured production with the satellite estimate of the
sunlight that actually reached the area. If the irradiance lines differ at the
same hours as production, the original weather forecast may explain part of the
production error. A satellite estimate represents the area around the site. A
rooftop sensor would measure irradiance at the panels themselves.

The named DWD / EUMETSAT MTG source has approximately
20 minutes of provider delay and historical coverage from February 2026.
Actual availability depends on the response. Older or missing data stays unavailable.

**Satellite data complete through** identifies the last uninterrupted hour from
the selected day's start. A gap stops that marker even if later hours exist.
**Last fetched** only indicates when the app retrieved the observations.
Missing satellite hours do not affect the separate evaluation against measured
solar production. **Refresh evidence** retrieves newer observations without
replacing the original forecast. A failed satellite refresh retains available
observations with an explicit warning.

## Separate historical accuracy from the current model

The active model and a short reason for its current selection appear above the
daily totals. **Current model and learning** keeps training and assessment details
collapsed until requested. The chart retains the model that produced the selected
day's midnight prediction. Refreshing evidence updates measurements and current
readiness, not that original forecast.

**Model comparison for this day** compares the original forecasts for the selected
day. Hover or tap a chart hour to see measured energy, each visible forecast,
its difference and any exclusion reason. The same popup contains the original
forecast version, issue time, receipt and comparison context. On a keyboard,
focus the chart and use Left/Right or Home/End to select an hour. Escape closes
the popup. The general explanations remain in Wiki help.

For Solar, **Current forecast weather** names the current service and newest-run
selection. Actual download time is distinct from run initialization and provider
publication; unavailable publication metadata remains unknown.

The disclosure separates these comparisons:

For a solar source, **Forecast used on** identifies the model in the original
midnight record for the selected date. **Active forecast model now** explains
the current choice. Under **Complete forecast comparison**, expand **Why days
were excluded** to see the dates and reasons for unavailable, incomplete or
ineligible evidence. A day can have a visible graph and still be excluded from
the automatic comparison.

| Comparison | What it tells you |
|---|---|
| **Complete forecast comparison** | How well independently saved PVWatts, XGBoost and Home Assistant predictions matched the same later production hours. PVWatts and XGBoost share captured ECMWF IFS forecasts. The Home Assistant provider uses its own weather. This assesses the complete forecast, including its weather source, and determines Automatic selection. |
| **Model comparison** | How PVWatts and XGBoost performed with the same archived weather forecasts and held-out measured production. The historical backtest simulates 48-hour plans at two origins per weather run. It does not claim that the app or provider actually published a forecast at those simulated origins. |
| **Historical forecast backtest** | Whether four predetermined weather runs met both 48-hour planning-origin accuracy requirements. Counts, per-origin errors and expandable simulated windows explain the evidence that can admit ML without waiting for new days. |

Automatic compares hourly accuracy over three complete matched days. It uses
seven matched days for a separate check of daily production totals. If machine
learning would win on hourly accuracy but underestimates by at least 15% on five
or more days and by at least 15% across the seven days together, Automatic
uses PVWatts when PVWatts has the smaller sum of absolute daily errors. A
manual forecast choice follows its existing eligibility rules.

The model comparison reports training and validation hours and days separately.
Missing validation coverage is different from insufficient training history.
Excluded hours have their reasons. Hours marked for review remain included.
A complete, successful historical forecast backtest can make ML eligible without
waiting for new daily comparisons. It uses four predetermined weekly weather runs and
tests a 48-hour plan from each run's initialization and again 24 hours later.
Each origin group must improve accuracy. The two plans overlap: the assessment
has 384 forecast/measurement pairs across 288 different production hours, not
384 independent measured hours. Missing or insufficient evidence keeps the
physical forecast available. Independently captured real forecasts remain
visible as separate evidence and continue to support comparisons with Home Assistant.
The test schedule leaves at least 24 hours after its final measured hour for
Recorder data to arrive. The newest incomplete hours therefore do not force an
otherwise usable historical comparison to wait. A damaged saved comparison
keeps the physical forecast while learning reports the problem.

Older household selection evidence can contain simulated decisions. Current demand model selection uses matching local-day forecast accuracy. Simulated
decision costs are not measured savings. For actual metering and retrospective
evaluation, use [Savings](savings.md).

If planning reports **Household demand forecast expired**, the prediction of
household consumption expired before the plan could be published. Planning
retries automatically. Check the household forecast in **Forecast quality** and
the latest **Update consumption forecast** entry in **Activity** if it recurs.

If a source or day is unavailable, check its specific reason in the page and [troubleshooting](troubleshooting.md). Developer details remain in [demand forecasting](../development/DEMAND-FORECASTING.md), [solar forecasting](../development/SOLAR-FORECASTING.md), [model selection](../development/MODEL-SELECTION.md) and [forecast quality contracts](../development/FORECAST-QUALITY.md).

**Next:** [Read your plan](read-your-plan.md).

## Select a forecast quality day

Open the date control to choose one whole day, or use its previous/next arrows.
Only archived forecast days are selectable. **Load older days** makes earlier
archived days available. This changes the day control only. Graphs, evidence and
quality scores continue to describe the selected day, not a multi-day aggregate.
