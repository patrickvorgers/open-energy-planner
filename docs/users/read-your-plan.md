# Read your plan

Open **Energy > Planning** to inspect one original calculation. Use **Plan version** to check its generated time and strategy. Then follow the same energy through the three scenarios. The page explains proposed behavior, not proof that physical equipment followed it.

The **Optimizer** chart includes vehicles that were connected when the selected
plan was calculated. A vehicle remains in the same state-of-charge series when
its target is reached and there are no scheduled charging commands. With zero
planned charging, its accepted starting charge is carried forward as a plan
projection. The line does not show subsequent measurements. If the vehicle
cannot be identified, the legend shows its charge point without a charge level.
When a fallback plan leaves charging uncontrolled, the legend still shows the
vehicle and the future charge level is unknown. Select the latest plan to see
changes captured in newer calculations.


## Planning in island mode

The **Island plan until** time above the Optimizer chart shows how far OEP has planned using the island forecast. The dashed marker shows where that plan ends. Any shaded period after the marker has no plan. The instructions sent to Home Assistant can expire earlier than the plotted end.

OEP recalculates as readings and forecasts arrive. Instructions expire at their own deadline unless a valid replacement supersedes them. When OEP confirms that the grid is back, it plans using the ordinary grid limits again. If OEP cannot find a valid island plan starting now, the Planner reports that status and OEP issues no new commands from that calculation.

## Check which plan you are looking at

The latest retained plan is the default. **Plan version** lets you inspect history. A historical selection changes the view, not active commands. While the same plan refreshes, the previous complete view can remain visible with an explicit loading status. Choosing a different historical plan clears its predecessor's data until that selection loads.

When all planning inputs are usable again after a required Home Assistant measurement fails or a report expires, Planning switches back to calculating. The recovery requests one fresh plan as soon as the solver is free. Ordinary measurement updates follow the normal planning schedule.

If a calculation finishes after its opening planning interval ends, OEP retries automatically using a later interval. A single miss appears in **Planning performance**. **Planning interval elapsed** appears in Notifications only after two consecutive misses when there is no active plan.

If two checks for a newer plan fail in a row, Planning shows an update warning and keeps the last loaded plan visible. OEP retries automatically and clears the warning once it can check again.

The selected plan's graph, prices and interval values appear first. Its power scale initially follows the original plan. When the two simulations arrive, their visible flows join one shared scale update. The two simulation graphs and their cost comparisons follow without waiting for the detailed evidence. A simulation read failure leaves the selected plan usable and shows a retry message. Choose **Refresh overview** to retry. A plan opened through a direct link stays selected during this retry.

Routine input updates are used in the next planning round. An already valid
calculation can finish while those updates arrive. OEP waits and retries if the
current installation or strategy, the available device work, or a mismatched
measurement report prevents it from publishing a valid plan. The notice
identifies the condition.

A valid older plan can remain in history after a later calculation fails. Its presence does not mean its commands are still applicable. Read the page's status and any source warning.

Charts redraw when their data, visibility, scale or dimensions change. Loading simulations does not redraw unchanged price and forecast charts.

For duration and solver-progress questions, use [Planning performance](planning-performance.md). A first solver candidate is not yet an independently checked published plan.

## Start with the three scenarios

| Chart | Read it as |
|---|---|
| **Optimizer** | The original plan under its selected goal, forecast, installation and contract |
| **Battery self-consumption** | The same installation storing surplus solar and covering demand without price optimization |
| **Without battery: Baseline** | The same household and solar forecasts without battery storage |

The scenarios share a time range, units and kW scale. The value-axis bounds combine visible data across all three charts, so the same bar height represents the same power. Zooming, toggling a series or resizing updates their shared scale. For new plans, both references use price-independent consumption: vehicles charge as soon as permitted, ready appliance cycles start immediately and heating maintains its requested temperature. The same needs, availability and physical limits apply. Both comparison scenarios use the plan's configured inverter efficiency curves, including when the inverter converts solar production without a battery. Older archived plans retain their original EV and heating schedules and are labelled accordingly. If the reference cannot provide comparable charging or comfort, its benefit is unavailable. Self-consumption aims for zero on the meter within physical limits, rather than guaranteeing it.

Devices with **Allow shifting complete cycles** disabled retain the same forecast
consumption in every scenario, including weather-sensitive heat pumps and air
conditioners. Weather dependence does not grant shifting permission. Only an
explicit ready cycle, EV charging request or controllable thermal store can
receive a different reference timeline. A physically started appliance cycle
keeps its fixed start in every scenario.

**Grid exchange comparison** shows the net grid power for these scenarios in W.
These are net grid flows, not a whole-installation balance.
Its legend uses the same names and order as the three scenario charts above.
All three lines are solid. Positive power is import and negative power is export.

[![A populated synthetic Planning view showing energy flows, battery state and blue Zero on the meter periods.](../assets/planning-example.png)](../assets/planning-example.png)

*Read the colored flows together with battery SoC. The example contains actual calculated flows from synthetic inputs. It is a teaching scenario, not a prediction for your household.*

## Read the energy balance

Above zero, the chart shows supply from solar production, grid import and battery discharge. Below zero, it shows household demand, grid export, battery charge and conversion losses. These signs apply to this chart and can differ from a device's command sign.

The complete balance sums to zero before visual rounding or hiding series. Lines show SoC on the right axis. Bars show mean kW per quarter. Partial quarters identify their covered period in the tooltip.

In the **Optimizer** tooltip, **Battery charge: DC (reserve recovery)** means the planned charge includes a battery restoring its mandatory minimum reserve. **Battery plan** marks the charging sources for each affected battery. These labels describe the selected plan.

In **Optimizer** and **Battery plan**, the magenta part of a battery's SoC line marks its planned calibration hold. The tooltips show calibration and its configured hold duration next to the battery name. The forecast assumes the planned charge and hold succeed. Home Assistant must provide measured completion before a new live plan can apply the post-calibration discharge.

Hover over a date, focus it with the keyboard or tap it to see its energy totals. The **Optimizer** and **Battery self-consumption** day tooltips also show the expected benefit versus **Without battery** for the visible planned hours of that day. A negative amount means the scenario costs more than the baseline. The comparison uses the original plan's contract rates and displays **Unavailable** when comparable costs are missing.

The blue **Zero on the meter** strip above the Optimizer time labels marks when the selected plan schedules that mode. Point to a blue block, focus it with the keyboard or tap it to see the full planned time range. The strip follows the visible chart range. The Optimizer quarter tooltip shows whether zero on the meter is planned for all, part or none of the covered interval. It shows **Not recorded** when the selected plan has insufficient mode evidence. The tooltip adds a note if the selected plan records a restriction or a change in direction within the quarter. Older plans without direction limits show **Direction not recorded**. These are planned permissions. The bars show expected energy flows, while your meter records the actual result.

During calibration, the battery uses fixed power. The Optimizer forecast returns
to the usual battery rules at the first full control interval after the expected
hold end. This can include **Zero on the meter** when the battery reserve and
forecast grid exchange allow it. Actual discharge and local regulation still
require measured completion and a fresh plan.

### Read the ERE note on a charging interval

If a Dutch charge point includes ERE, inspect a charging interval in **Optimizer**.
The tooltip says whether the time changed in the comparison with the tariff-only
plan, stayed the same, or could not be established. The optimizer estimates the
additional bookable energy over the whole provider period. A new period can use
historical rates of charging and import before the first measurement posts.
A manual charging session uses the normal EV request and replanning controls.
OEP keeps the ERE estimate separate from supplier costs and battery **Savings**.

In **Price inputs**, selecting a quarter with planned ERE charging shows
**Import rate incl. ERE** directly below **Import rate**, mirroring the
placement of **Export rate incl. bonus**. It subtracts the portion of the
booking-period estimate allocated to the charging interval per participating
EV kWh. It can include a partial credit or zero credit.
If a quarter contains more than one charging fragment, these rates are
weighted by the planned participating EV energy.

**Import rate incl. ERE** appears by default as a dashed line during scheduled
charging when the plan has an ERE rate. You can hide it under **Chart series**.
Supplier import rates, price rankings and energy costs continue to use the
original electricity rates.

### Read the battery plan

Open **Battery plan** under **Optimizer** to compare the batteries in the selected plan. Bars below zero show charging and bars above zero show discharging at the battery terminals. The lines show each battery's planned state of charge on the 0 to 100% scale. Batteries charging and discharging at the same time remain visible on opposite sides of zero. Tap the chart on a touchscreen to inspect a time interval. Tap outside the chart or scroll to dismiss the tooltip.

The chart starts collapsed and follows the Planning time selection. Matching flow colors stack together when multiple batteries charge or discharge. Use the legend to hide or show an individual battery. The tooltip shows each battery's power and its recorded state of charge at the start of the interval when available. Plans without batteries omit the chart.

The colors below zero show the source of planned charging. Local **PV DC** comes first, followed by **PV AC** left after serving the installation's total demand, then **Grid import**. The colors above zero show the planned destination. **Own use** covers the part of total installation demand supplied by the battery after PV. **Grid export** shows the battery's share of grid export. Blue identifies the grid in both directions. **Other** shows battery energy without an assigned source or destination.

You can also read the source and destination breakdowns in kWh under **Understand this plan**. Open **Selected interval details**, select an interval, and read the figures under the relevant inverter. The breakdown applies consistent priorities to the original plan flows on the shared AC side.

### Solar AC, Solar DC and conversion losses

The three scenario charts use the same measurement boundaries. Each solar series
has its own green color and legend switch.

| Series | Measurement point |
|---|---|
| **Solar production: DC** | Planned solar production at the hybrid inverter's DC input, before conversion |
| **Solar production: AC** | Planned solar production at the AC output of separate solar-only inverters |
| **Battery charge / discharge: DC** | Battery terminals, after or before its DC converter |
| **Household demand / grid import / export: AC** | The shared AC bus and grid connection |
| **Conversion losses** | Hybrid or battery-inverter losses and battery DC/DC conversion inside these boundaries |

Both solar series show planned production after any curtailment. This energy can supply the home, charge the battery or be exported. **Solar production: AC** also accounts for the separate solar inverter's DC-to-AC conversion loss.
It is excluded from the loss bar to avoid counting it twice. Hybrid inverter losses
remain included, as do any DC/DC losses on the direct route into the battery.
Actual losses follow the declared efficiencies. Internal battery storage losses
affect SoC rather than being deducted twice from terminal charge/discharge.

The complete displayed energy balance is:

**Solar DC + Solar AC + grid import + battery discharge = household base or remainder +
appliance demand + grid export + battery charge + conversion losses.**

#### Worked balance: One hour

This example assumes 90.0% hybrid DC-to-AC efficiency, lossless direct battery DC
conversion and no other appliance demand. Powers are constant, so 1 kW for this
hour equals 1 kWh.

| Route | Mean power | Where it appears |
|---|---:|---|
| Hybrid PV input | 2.0 kW | Solar DC supply |
| Direct DC charging from that input | 1.0 kW | Battery charge |
| Remaining hybrid PV converted to AC | 0.9 kW | Supplies the AC bus, not another solar bar |
| Hybrid conversion loss | 0.1 kW | Conversion losses |
| Separate solar inverter AC output | 1.8 kW | Solar AC supply |
| Household demand from the AC bus | 2.0 kW | Household demand |
| Remaining AC exported to the grid | 0.7 kW | Grid export |

The AC bus receives **0.9 + 1.8 = 2.7 kW**, supplying **2.0 + 0.7 = 2.7 kW**.
The chart receives **2.0 + 1.8 = 3.8 kW**, supplying
**1.0 + 2.0 + 0.7 + 0.1 = 3.8 kW**. The separate solar inverter's earlier
conversion loss sits outside this balance.

AC-fed battery charging can use the shared bus. The graph cannot uniquely assign
that energy to solar or the grid. The selected-interval converter details retain
their local DC solar and AC input/output boundaries. Available solar forecasts
remain DC inputs. Solver decisions, costs and original archived plans are unchanged.

The series together should balance around zero before hidden series and the
0.1-kW appliance display rounding.

Interval pop-ups show positive **Total production** and negative **Total consumption** values, independently summed from every original flow, including hidden or filtered legend items. Totals include grid, solar, battery, device and conversion flows rather than household demand alone. Missing flow evidence makes its total unavailable. Interval totals use kW and daily totals use kWh.

Bars show mean kW for their covered quarter. Battery lines use the separate SoC percentage axis. Tap or hover for the displayed quarter. When the tooltip cannot fit to the right of the pointer, it opens to the left if there is space there. A partial quarter has its actual covered duration rather than a fabricated full-quarter energy amount.

Use **Next 6 hours**, **Next 24 hours** or **Full period** above the charts. The buttons sit to the right of **Plan version** when there is room and below it on narrow screens. Day labels sit above **Optimizer** and **Price inputs**, with the shared time axis below **Price inputs**. The day boundaries line up across both charts in the installation timezone. Hover or tap either chart to highlight the same quarter in both. The Optimizer tooltip shows production, consumption, their totals and the recorded battery state of charge at the start of the covered quarter. Open the interval inspector for device commands and stored energy.

**Price inputs** sums grid energy and cash across the quarter's original tariff segments. Each segment uses its bonus-inclusive export rate when available. The estimate appears as **Revenue incl. bonus** when a bonus rate applies, before the volume cap. When rates differ, the calculation shows the effective rate per imported or exported kWh. The spot and contract rates listed below are time-weighted for the covered quarter. Moving the pointer to a different quarter dismisses a pinned readout for the previous quarter. With a chart focused, use the arrow keys to move by quarter and Escape to dismiss the selection.

The example uses Dutch day-ahead spot prices for 4–5 November 2026, sampled at their original quarter-hour resolution. **Import rate** applies the supplier fee, VAT and the 2026 energy tax to each market price. The export rate uses the separate fee refund under the [November 2026 Zonneplan terms](https://www.zonneplan.nl/energie/zonnebonus), with the additional 10% during eligible daylight. The synthetic installation includes rooftop solar and an EV with a 90.0% departure target. The booking rate in the ERE example belongs to the charge point. The second market day stands in for a price forecast to illustrate the dotted series.

Market data: [Bundesnetzagentur | SMARD.de](https://www.smard.de/app/chart_data/256/DE-LU/256_DE-LU_quarterhour_1793574000000.json), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The example selects two days, converts EUR/MWh to EUR/kWh and applies the tariff and booking formulas.

[![Price inputs shows the spot rate, ordinary import and export rates, ERE-adjusted import and bonus-inclusive export for the same quarter.](../assets/price-inputs-bonus-ere.png)](../assets/price-inputs-bonus-ere.png)

Open a **Price inputs** day label by hovering, tapping or focusing it with the keyboard. The table shows planned grid import and export in kWh, their volume-weighted average rates, and the resulting expenses and income from the selected plan's original inputs. Export bonus is a separate income line. The final row subtracts income from expenses. If the range shows part of a day, the tooltip gives the covered times. Any forecast prices in the covered period mark the total as an estimate. Without a plan, **Current tariff preview** shows dates and rates.

### Simulate a battery period

Open **Battery plan**, select a quarter in the chart and choose **Simulate period**. Pick a battery or **All batteries**, the start and end, and an action. The end marks the first quarter outside the selected period. **Do nothing** sets both charge and discharge to zero. **Skip charging** and **Skip discharging** block one direction while preserving the other. To require an exact amount, choose one battery and one quarter and enter the power in watts at its DC terminals. A 10 kW command over a full quarter corresponds to 2.50 kWh at those terminals. The solver rejects combinations that cannot meet the original limits.

The simulation starts from the original forecasts, tariffs and device settings. It fixes the plan before the chosen period, applies the requested limit and optimizes the remaining horizon with the original strategy. The dialog reuses **Optimizer** and **Price inputs**. In Optimizer, blue shading shows the selected period and orange shading marks later quarters whose energy flows change. Price inputs shares the time axis and inspection cursor. Switch between **Original** and **Simulated** to compare flows, SoC, original prices and full-plan economic costs including battery wear and remaining stored-energy value. The cost comparison covers the full plan. Day tooltips show archived costs on the original view. The simulated view reports that day costs are unavailable. Simulated plans are temporary and do not send commands to Home Assistant. If you close the dialog during a solve, a new simulation may have to wait for the previous worker to finish. A feasible result may be shown if the solver reaches its time limit before proving optimality. Archived inputs that cannot be replayed and plans with scheduled battery calibration, thermal buffers or deferred vehicle control may be unavailable.


When the plan includes ERE, **Estimated ERE** appears separately from supplier costs. The tooltip assigns the increase in projected booking credit to the covered period using the original plan's charging and grid-import evidence. The final **Net cost incl. ERE** also subtracts that estimate. A negative net cost means the plan expects income to exceed expenses. A booking estimate may differ from the eventual payout. The state-of-charge lines have clearance at both edges so 0% and 100% remain visible.

The legend names each visible series as it appears in the chart, including conversion losses, battery state of charge and separate expected and scheduled device bars. Open **Chart series** on any Planning graph to change which series are visible. Hidden or missing data does not represent a measured zero.

Hover over a date above any of the three scenario charts to see **Expected energy totals**.
**Total expected production** and **Total expected energy use** sum the scenario flows for the shown period.
You can also focus the date with the keyboard or tap it on a phone. Press Escape
or tap the date again to close the summary. Each visible energy flow is integrated
over its actual duration and shown in kWh. Supply remains positive and use
negative, matching the chart. Battery percentages are not added together.
Hidden series are omitted from the individual rows but remain in the production
and consumption totals. Missing or inconsistent interval evidence produces
an unavailable total rather than a fabricated zero.

The summary follows the selected chart range. A partial day explicitly states
that its totals cover only the shown planned period and gives the exact start
and end. Calendar days use the installation timezone, including 23-hour and
25-hour days when the clocks change. Today's summary adds up only the planned
intervals shown for today. Earlier measured energy is excluded.

[Open the mobile chart example](../assets/planning-mobile.png) to see the stacked cost cards, linked charts and Chart series controls for the same synthetic two-day plan. Open any guide figure at full size when its labels are too small on your screen.

## See individual appliances

The Optimizer, Self-consumption and Without battery charts show each separated
appliance in the consumption bars and legend. **Expected** is probable remaining
use. **Scheduled** is a concrete acknowledged cycle or charging session. Both
are estimates until measured. Each device has one control in **Chart series**. Its expected
use has striped bars and its scheduled use has solid bars in the same color.
Tap or hover over the balance to see both contributions separately. The device switch in **Chart series** hides or shows both contributions together. Devices with the same name
remain separate devices.

An appliance is omitted from both bars and legend when its combined expected
and scheduled consumption is below **0.1 kW in every displayed quarter-hour bar**.
One bar at exactly 0.1 kW or above keeps the appliance visible. This is visual
rounding only. Original forecasts, calculations and costs retain all consumption.
The visible bars can therefore have a small imbalance from omitted device use.
Missing values remain unavailable, rather than being rounded to zero.
Changing the period updates the entries and preserves your checkbox choices.
Turning off an eligible appliance keeps its switch available so you can show it again.

Each **Chart series** menu has a **Deselect all** button. After any series is
unchecked it becomes **Select all**. It controls only that chart's available
legend entries, including both contributions of each device and the battery
percentage line. It cannot reveal devices excluded by the rounding rule.

A scheduled cycle replaces its expected share rather than being added twice.
Other probable use remains. Reference charts execute acknowledged cycles at their
immediate reference starts, so their bars can differ from the optimizer's chosen
starts. EV and boiler service keep their existing comparison assumptions.

**Household base: AC** excludes separated appliances. **Household remainder: AC**
also contains selected devices that still lack enough usable history to separate.
An unavailable device is not shown as a measured zero. These expectations do not
authorize starting a device. Readiness and execution permission remain necessary.

## Read cost before benefit

Optimizer and self-consumption start with the latest successful contract valuation for the **Full original plan**, when available. Its own period and calculation time identify that amount. Original-contract amounts for a shorter or remaining selected period appear separately. Without battery retains its original contract basis. Benefits compare original selected-period costs against the matching without-battery baseline. A negative benefit means the scenario costs more than that baseline. A comparison between corrected full-plan costs and the original baseline stays unavailable.

Open **Cost breakdown** to see **Import cost**, **Export income** and **Bonus income** separately for each scenario. Net electricity cost is import cost minus export income minus bonus income. A negative income increases net costs. Missing amounts remain unavailable rather than becoming zero. The same breakdown shows battery wear and stored-energy value change. Economic cost includes wear and subtracts the value change. Stored-energy value is not cash received.

Selected-period amounts and their labelled component group follow the selected chart period. A successful full-plan valuation keeps its separate original horizon. The latest plan's chart starts at the current quarter. Historical plans start at their original beginning. **Full period** covers the available part of the selected plan. Its duration can be shorter than the configured horizon when time has elapsed or coverage is shorter. The caption identifies the exact start and end times without a decimal-hour total. Empty or unavailable periods do not show a zero cost.
If input expires before OEP can publish a new plan, the notification identifies
the limiting input and shows when it expired. A required Home Assistant reading
includes the sensor entity ID. An expired report points to the connection with
the integration. A forecast or market-price timeout identifies its source.
If the first transfer interval already ended, Planning performance shows the
duration of that attempt. OEP retries automatically.

A selected historical plan stays open while new plans arrive or the list is refreshed. Choose the latest version to follow new publications again.

For original-cost periods, battery value change uses the stored energy at both ends and the original plan's fixed valuation basis. A successful full-plan contract correction instead supplies its own separately calculated inventory value. It retains the original physical flows. Changing the view does not fetch new prices or optimize another plan. Earlier export still consumes bonus room even when it is outside the selected period. These are alternative scenario expectations, not values to add together. The [Savings guide](savings.md) gives a worked comparison and explains the separate retrospective reference.

## Understand the forecast and price charts

Household demand and available solar describe original forecast inputs before the planner's decisions. Available DC solar and household AC demand use different measurement boundaries. Compare them with conversion and clipping in mind.

The **Price inputs** chart follows the selected latest or historical plan and shows its frozen prices. Newly received prices and changed contract rules appear when a new plan uses them. Without a plan, the same graph is explicitly labelled **Current tariff preview** and uses cached market prices with saved rules. Solid lines identify published prices and dotted lines identify forecast prices. A forecast price is not a later published settlement price. Conditional export bonus revenue can depend on eligibility and remaining allowance, so a preview rate is not a promise that every exported kWh earns it.

The green lower edge marks each day's cheapest spot-price quarters. The orange
upper edge marks its most expensive quarters. Each group starts with twelve
quarters and includes every quarter tied at the cutoff spot price, before
display rounding. If every quarter has the same price, both edges mark the
whole day. The **Cheapest spot-price quarters** and **Most expensive spot-price quarters** legend
labels identify the two marks across the chart.

Both the plan and the current tariff preview use the same complete calendar day
in the installation timezone, including elapsed quarters. The first complete set
of published prices is retained through restarts and later price corrections.
Changing the plan or chart range changes which marks are visible. A complete
day containing forecast prices shows provisional marks, which can move as new
prices arrive.
Incomplete days and older days without retained evidence show no marks. The
tooltip names the spot-price selection and its status. Plan prices and tariff
provenance continue to come from the selected plan.

The price scale always includes zero. With nonnegative visible prices, its lower
bound is exactly zero. Negative prices receive clearance below the lowest
visible price equal to ten percent of the total axis height. If all visible
prices are negative, zero is the upper bound. Changing the time range or hiding
a series recalculates the scale without changing any prices.

See [contract and prices](contract.md) for formulas, dates and bonus interpretation, and [forecasts](forecasts.md) for how predictions are checked against measurements.

## Inspect an individual decision

Open **Understand this plan** to load whole-plan inputs, assumptions and source evidence. These details are fetched only when the panel is open. Expand **Selected interval details** and move the time selector to inspect the relevant interval. Clicking a plan chart point also opens the evidence panels. If the evidence read fails, close and reopen **Understand this plan** to retry. The graphs and original interval values remain available.

Check the measured starting stock, forecast inputs, physical limits, proposed command and expected result together. A reached limit is an observation. It is not proof that OEP evaluated every hypothetical alternative or that this limit caused the choice.

Within **Selected interval details**, **Detailed interval values** shows grid exchange, household demand and available solar for the selected interval. **Electricity rates** puts the original import and export rates beside the market price evidence and its native resolution. Scheduled appliance energy appears with the appliance.

Every inverter in the original plan has its own group, including inverters that only handle solar. The group shows the archived connection, solar and battery details that apply. **AC/DC flows and losses** shows signed power in kW directly in that group. The card hides zero and negligible values, and an idle inverter with complete evidence has no flow card. When the physical balance cannot be verified for the selected interval, the inverter group marks that evidence as **Not recorded**. Available battery charging sources or discharge destinations appear there in kWh. This view follows the saved installation. Shared AC flows can estimate source and destination shares, while the actual path of individual energy across the common bus is unmeasured.

Missing evidence is marked **Not recorded**. Archived solar commands can appear even when their planned physical outcomes are missing. Battery commands appear with recorded battery flows. The time selector works with the keyboard and updates inverter details as you change the selected time. These records show what the plan proposed. They never send a command, and actual device behavior belongs in Home Assistant measurements.


The three scenario cards retain their **Cost breakdown**. Optimizer and self-consumption show the latest successful contract valuation by default when available, even when the chart shows only a shorter or remaining period. The valuation has its own **Full original plan** period and **Contract updated** calculation time. Original economic costs and components remain inside **Cost breakdown**. Repricing does not optimize the plan again. Without battery retains its original contract basis, so a benefit comparing that baseline with corrected costs is unavailable.

Shorter or remaining periods retain the original contract rates and battery-value basis. Their separately labelled amounts and captions identify that basis alongside the whole-plan valuation. **Cost breakdown** keeps selected-period, corrected whole-plan and original whole-plan components separate. The successful whole-plan valuation remains visible while selected-period costs load or are unavailable. **Open full original plan** returns the charts to the complete horizon, but is not required to see that valuation. No corrected amounts are inferred for part of a plan. A later repricing failure retains the previous successful valuation and shows the failure separately. The original archive remains unchanged.

Forecast evidence shows the model and quality that were used. Technical forecast version identifiers are omitted from this user view.

## Keep units and commands straight

Power in kW is a rate. Energy in kWh is the amount across an interval. A steady 2 kW for one quarter is 0.50 kWh. OEP retains calculation precision even when a screen rounds the displayed value.

For a fixed stationary-battery target, positive W means discharge and negative W means charge at the battery DC terminal. Zero is a real idle target. A numeric value can be unknown because its mode has no fixed target, or unavailable because no usable command exists. Do not turn either state into zero in an automation.

**Next:** [Understand Savings](savings.md), [inspect forecast quality](forecasts.md#read-forecast-quality) or [resolve a warning](troubleshooting.md).


### A device appears in Forecast quality but not in the plan

Forecast quality preserves the original prediction recorded at midnight for
each selected day. The displayed model is that original choice. It does not
identify the model used by the current plan or prove that weather features
were used.

The planning overview displays the components of its selected saved plan.
Separate appliance predictions require enough usable household and device
history to reconstruct the remaining household consumption. Until that is
available, planning can retain the whole-house forecast while Forecast quality
still shows the original individual prediction. A saved plan does not change
when history is refreshed. Check the latest plan after the update completes.

Training uses all available Recorder years. Missing hours and the accumulated
counter jump across each gap are excluded. The next contiguous measured hour
remains usable. Invalid balances are excluded individually. Their absolute
count does not prevent training when enough usable coverage remains.
