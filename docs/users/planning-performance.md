# Understand calculation time

Open **Insights > Planning performance** when you want to understand how long calculations took and what result they produced. It is a read-only history. Opening a calculation does not activate its plan or change solver settings.

## Available dates

Calculation summaries and their detailed progress curves are kept for the last **14 calendar days, including today**, in the Home Assistant installation timezone. The date picker shows this period and disables earlier dates. A retained day can still be empty if no calculations were recorded.

Startup and background cleanup remove expired summaries and their curves together. There is no retention setting. Original plans, Savings, forecasts and Home Assistant Recorder keep their own retention policies.

## Size hardware for your installation

There is no fixed product maximum for the number of configured vehicles,
charge points, boilers, appliances, solar groups, batteries or energy channels.
More devices and scheduling choices can require more CPU, memory and calculation
time. Twice as many devices does not necessarily mean twice the calculation time.

Choose hardware with enough headroom for Home Assistant, other applications,
input preparation and plan publication as well as solver work. Use the history
below to check whether normal operation produces usable plans within the
calculation budget. More powerful hardware can help with complex installations,
but cannot make contradictory constraints feasible. Transport size limits,
timeouts, physical limits and input validation remain active. There is no
universal device count that guarantees timely plans on every host.

## Inspect a day

1. Choose the **Day** in the Home Assistant timezone, or use **Today**.
2. Read the **Calculation time** chart.
3. Enable **Show additional calculations between quarter hours** when you need to include intermediate rounds.
4. Click a bar to see its details below the graph. The graph outlines the selected bar and repeats its time below the legend.

With a keyboard, focus the chart and use Left or Right to select a bar, Home or End to jump, and Enter or Space to show its details. The selection announces the time, result and duration. On a phone, use **Back to chart** to jump back from the details.

Refresh keeps the inspected calculation when it is still visible. Changing to a day or filter that excludes it closes its details. Use **Refresh** to retry history and **Retry details** to retry a calculation. Reading or retrying never changes your plans or recorded history.

The stacked bars separate the first observed financial candidate from further calculation time when both were recorded. An unknown first-candidate time produces a total-only bar. Missing historical progress cannot be reconstructed from the total duration.

Hover over either section of a bar to see one tooltip for that calculation,
including both recorded stages, the total duration and the publication result.
Times use at most one decimal place in your browser's number format. Missing
first-candidate times remain explicitly unrecorded. Clicking the bar shows the calculation details below. The optional cost plot uses the same time precision.

[![One synthetic day with 96 calculation bars and the selected calculation open below the chart.](../assets/planning-performance.png)](../assets/planning-performance.png)

[View the same calculation on mobile](../assets/planning-performance-mobile.png).

*Blue and amber separate the observed first candidate from further calculation. Purple marks runs without a recorded first time. These are synthetic history records, not a solver benchmark.*

## Distinguish a candidate from a usable plan

The solver can find a candidate before it finishes improving it. That observation is not independent physical validation or publication. Read the outcome as well as the duration. A calculation can reach its time budget and still produce a checked usable plan, or finish without publishing one.

The solver budget applies to solver work. Total elapsed time can also include worker startup, preparation and publication. A total above the solver budget therefore does not by itself prove a timeout defect.

If an EV charging schedule cannot be verified, OEP can retry with a plan that
includes the expected charging load and issues no new charging commands. The
primary calculation has its full solver budget. The fallback has a separate
30-second solver budget. The details list the elapsed duration, solver budget and stop reason for each attempt. If a worker time limit has a recorded phase, the reason names that phase. **Technical details** shows the last reserve check reached and the counts proved by the solver or reused from an earlier solution, when recorded.

For an EV scheduling timeout, review the active request in **Energy > EV charging**. If your request is flexible, choose a later departure or a lower target that still meets your needs. For a recurring battery reserve timeout, compare reported charge with the inverter and verify that the configured reserve, battery charge rate and net import limit match your installation. A timeout by itself does not identify a faulty setting.

## Read plan improvement

Open **Cost optimization** when there are recorded cost changes. A single observation or unchanged costs do not create a chart. When a lower bound is available, **Remaining possible improvement** is a model-quality bound in currency and, where defined, a percentage. It is not percentage completed or an estimate of remaining seconds.

For example, a candidate cost of EUR 10.00 and a valid lower bound of EUR 9.80 leave at most EUR 0.20 improvement under that model. This does not promise the solver will find it. Costs include the stated stored-energy valuation and are not a supplier bill or measured savings.

Compare progress within one calculation. Two calculations can have different inputs, goals and horizons, so their costs are not directly comparable. A slow bar alone cannot identify the cause. Use the detail's strategy, interval count, preparation time, service priorities and outcome before reporting a problem.

**Next:** [Read the resulting plan](read-your-plan.md), or [report a problem with useful context](troubleshooting.md#ask-for-help-safely).

## Choose a calculation day

Use the shared calendar control to select one whole day, or its previous/next
arrows to move by a day. **Today** and **Yesterday** are available in the calendar.
Dates outside the backend's fourteen-day window are disabled in the calendar,
shortcuts and manual date form. A refresh moves an expired selection to the first
retained day and reloads it. Removed details offer refresh guidance.
