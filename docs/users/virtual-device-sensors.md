# Use virtual-device sensors

Use the non-diagnostic sensors on OEP's virtual Home Assistant devices to read
planning advice, inspect measurements and connect your own physical-device
automations. This reference explains each sensor by device type, including the
binary sensors for zero-grid, solar production, charging and heating requests. Diagnostic entities are
outside this reference.

Open **Settings > Devices & services > Open Energy Planner**, choose the planning
group and then the virtual device. General **Open Energy Planner** and **Grid**
devices are directly under the connection. The other groups are **Solar**,
**Batteries**, **Consumption and cycles**, **Electric boilers** and **EV charging**.
Only configured devices and supported capabilities appear.

This reference uses the default English entity labels. HA can translate enum labels,
and you can rename devices or entities. The values in backticks are the underlying
states used by automations. Select the actual entity from your installation
rather than assuming an entity ID from its display name.

Home Assistant shows device-class icons for plain power, energy, time, duration,
battery and temperature measurements. Target, forecast, readiness, mode and
control sensors use explicit or state-dependent icons so the device card shows
direction, purpose or state at a glance. You can override an icon in HA's entity
settings. Icons are presentation only and do not change the states or commands
used by automations.

## Read advice before controlling equipment

A target is a read-only proposal. It does not show that a physical action happened.
Measured sensors describe actual equipment readings. Forecast sensors describe
estimates. Your HA automation or local controller translates accepted targets
into physical actions and retains electrical limits and equipment protections.

| State or attribute | Meaning and automation use |
|---|---|
| Numeric `0` | A real numeric value, interpreted according to the sensor. A battery's fixed `0 W` target means idle. It does not mean a missing target. |
| `unknown` | The entity exists but has no value, for example a missing grid exchange forecast. Read its mode and `applicable` attribute. Never convert this automatically to zero. |
| `unavailable` | The entity cannot currently provide its value. Do not retain an old command as current authorization. Use your controller's defined fallback. |
| `applicable: false` | This numeric target is not used in the current mode. It is not an instruction to apply zero. |

An EMS pause, expired plan or missing current interval withdraws ordinary grid,
battery and solar commands. Boiler and EV permission have additional local checks,
explained below. A temporary app connection failure does not by itself prove that
a previously accepted plan has expired. The integration continues to enforce the
accepted execution deadline. Restoring the connection does not prove execution.

## Open Energy Planner: general EMS status

**Status**

`active`: a usable plan covers the current interval. `paused`: EMS intent is off. `waiting_for_new_plan`: resumed, but a plan generated after resuming is still needed. `not_ready`: no usable plan or no current interval. `expired`: the plan's validity ended. **Use:** Show overall readiness and gate an automation. `active` alone is insufficient for an individual device. Check its own target or permission too.

Planning still looks up to 48 hours ahead. Home Assistant executes up to 30 minutes of commands, measured from when it first accepts the plan. Fetching or acknowledging the same plan again does not extend that window. Recalculation and expired price or solar forecasts can change the next plan while the current commands remain available. An accepted replacement takes over immediately. If the execution window ends first, the command sensors become `unavailable`. Pause, a confirmed island transition, an installation configuration change or a required measurement failure can withdraw commands sooner.

**Status** remains readable without a usable plan. Its attributes give context:

| Attribute | Meaning and use |
|---|---|
| `plan_id` | Identity of the retained plan, if present. Correlate observations with a plan. Its presence does not make an expired plan usable. |
| `strategy` | The retained plan's strategy. Use it to interpret the plan, not as a physical command. |
| `connection_issue` | Current connection problem, if any. Use for connection troubleshooting. |
| `connection_type` | `supervisor` or `standalone`. Describes the connection route. |
| `execution_valid_until` | When Home Assistant can no longer execute the accepted plan. |
| `execution_reason` | Why the integration is no longer executing commands, when known. |
| `planning` | App planning-status information. Inspect why a new plan is pending or blocked. |
| `observations` | Integration observation information. Inspect input reporting alongside planning status. |

The **Enabled** switch changes EMS planning intent. It is a separate control, not
physical execution confirmation. The diagnostic plan-generation sensor is not
part of this sensor reference.

## Grid

**Zero on the meter requested**

Binary `on` when the current plan calls for a 0 W setpoint at the net meter, and
`off` when a current command does not request zero-grid control. The signal is
`unavailable` when there is no usable current command. Use it to decide when
your local controller should follow the Grid target. Each battery's **Control
mode** shows whether that battery participates. To see the physical result,
check measured net power.

**Control mode**

`zero_grid` means the current command activates the zero-grid goal. `inactive` means that goal is not active. **Use:** Select whether your local controller should follow the grid goal.

**Power target**

`0 W` when the plan requests zero on the meter. Otherwise it shows the expected average AC grid exchange for the current interval. Positive means import (for example `300 W`) and negative means export (for example `-300 W`). `unknown` means the active plan has no usable forecast for that interval. **Use:** Read the expected exchange here and read your meter for the measured exchange.


**Power target** attributes are `applicable`, `mode` and `measurement_side`.
`mode` is `follow_grid_target` when the grid goal is active, otherwise
`fixed_power`. `measurement_side: grid_ac` identifies the AC grid boundary.
`applicable` is true only when the `0 W` goal is active. Automations should use
**Zero on the meter requested** or **Control mode** to decide when to regulate.
Without a usable command, the sensor is `unavailable`.

There is one Grid device for the installation. Each participating battery follows
the same grid target. See [zero-grid examples](#zero-grid-examples) for how to use
the Grid and battery signals together.

## Solar

**Production permitted**

Binary `on` when the plan permits production and `off` when it proposes
switching production off. It is `unavailable` without a usable current command.
Only configured solar sources with on/off curtailment permission expose this
signal. Existing automations can continue using the **Enabled target** sensor.

**Enabled target**

`on`: the plan permits production. `off`: the plan proposes curtailment by switching production off. Unavailable without a usable current device command. **Use:** Map the proposal to your inverter's supported enable/disable action. This sensor is not a writable switch and does not confirm actual production.


If OEP forecasts zero production for the entire control interval, the plan permits production. A 0 kW graph value by itself can also mean that OEP planned curtailment during a period with available solar.

This sensor exists only for a configured solar source with on/off curtailment
permission. A fixed-production source has no command sensor. `on` does not imply
sunlight, a production level or a measured output in watts. No variable-power
solar setpoint is published here.

Its attributes are `mode: on_off`, `applicable` and
`measurement_side: solar_production`. `applicable` indicates that the current
command exists. The **Enabled target** sensor shown in HA's **Sensors** card is
the proposal your automation can follow. The separate **Diagnostic** card contains
configuration evidence rather than additional solar commands.

## Batteries

**Planned state of charge**

One sensor per configured battery gives the planned percentage at the end of the
current planning interval. Its `forecast` attribute contains the accepted
plan's points for that battery. Each point has `end` (an ISO timestamp with time
zone), `soc` (percent), and `zero_on_meter_requested` (whether the plan calls
for zero grid exchange in that interval). The sensor also exposes the current
`zero_on_meter_requested` flag. That flag describes the installation-wide
goal. The battery's **Control mode** shows whether it participates.

The sensor is unavailable without a usable current plan and matching battery
forecast. Later points describe expected operation even beyond the current
command's validity. Use the physical SoC sensor for actual charge. Home
Assistant Recorder can keep the numeric sensor history and the current NoM
flag. It skips the full `forecast` attribute.

### Battery command

Before updating, pause OEP and withdraw the current hardware setpoint if your
automations use the former battery mode or power target conventions. Update
your app and integration together, and adapt the automations to use the new
individual battery sensors below. Resume once your automations release the
setpoint when a required control sensor becomes unavailable.

The command sensors are **Control mode**, **Control objective**, **Charge source**, **Discharge destination**, **Planned charge power limit**, **Planned discharge power limit** and **Power target**. The planned limits and target are in whole DC watts at the battery terminals.

- **Power target** is the requested setpoint in `fixed_power` mode. Positive means discharge, negative means charge and zero means idle. Use the value only when `applicable: true`.
- **Planned charge power limit** and **Planned discharge power limit** cap the allowed power in each direction. They constrain both fixed and dynamic control. A limit of 0 W disables that direction.
- **Control objective** is `not_applicable` in fixed mode. In dynamic mode it tells the local controller which measurement to follow. The controller chooses the actual setpoint within the two limits. In that mode **Power target** displays 0 W with `applicable: false`.

For example, a battery following the grid target can be allowed to charge up to 2,000 W or discharge up to 3,000 W. The live grid meter determines which direction and how much power to use. For a fixed −2,000 W charge, **Power target** requests charging at 2,000 W, and the charge limit still caps the command.

Read the current sensors together when evaluating a command. An automation can use the integration's command-change event as a trigger after the sensor updates. Release the setpoint when a required control sensor becomes unavailable.

### Effective charge power limit and Effective discharge power limit

These sensors use live measured SoC and the configured limits. For normal operation, take the lower of the planned and effective limit for each direction. On invalid SoC, use the local safety behavior instead of substituting a nameplate rating. Preserve the special fixed instructions and applicable physical protection during reserve recovery and calibration.

### Battery command scenarios

| Scenario | Grid sensors | Battery sensors | Local control |
| --- | --- | --- | --- |
| Pause, expiry or missing plan | **Control mode**, **Zero on the meter requested** and **Power target** are unavailable. | **Control mode** and the planned command sensors are unavailable. | Withdraw the previous setpoint. |
| Valid idle or calibration hold at zero power | **Control mode** `inactive`, **Zero on the meter requested** `off`. | `fixed_power`, `disabled` charging and discharge, both limits 0 W, **Power target** 0 W. | Set 0 W. |
| Fixed charging using the grid | `inactive`, `off`. | `fixed_power`, **Charge source** `grid_allowed`, **Discharge destination** `disabled`, for example **Power target** −3000 W and charge limit 3000 W. | Charge within both charge limits. The grid may supplement local generation. |
| Fixed discharge for the house | `inactive`, `off`. | `fixed_power`, `disabled` charging, **Discharge destination** `self_consumption_only`, for example **Power target** +1500 W and discharge limit 1500 W. | Reduce discharge when uncovered household demand drops. |
| Fixed discharge with planned battery export | `inactive`, `off`, negative **Power target** when net export is forecast. | `fixed_power`, `disabled` charging, `export_allowed`, for example **Power target** +4000 W and discharge limit 4000 W. | Allow surplus battery output to reach the grid within installation constraints. Use the actual meter for observed export. |
| Zero on the meter | `zero_grid`, `on`, **Power target** 0 W. | `dynamic_power`, `follow_grid_target`, `surplus_only` for enabled charging, `self_consumption_only` for enabled discharge. A disabled direction has a 0 W planned limit. **Power target** shows 0 W with `applicable: false`. | Close the loop against the live meter. Only use allowed directions. |
| Charge from solar surplus | `inactive`, `off`. | `dynamic_power`, `charge_from_surplus`, `surplus_only`, `disabled` discharge with a 0 W discharge limit. **Power target** shows 0 W with `applicable: false`. | Charge from actual surplus up to both charge limits. Stop charging when it is gone. Allow remaining PV to export only within installation constraints. |
| Reserve recovery or calibration charge | Read the grid's current forecast and mode. | Use the specific fixed charge, explicit charge source and 0 W discharge cap. | Apply the authorized charge within the physical protection and active operating limits. |
| Island transition | The previous grid command expires immediately on a confirmed change. The new island plan has zero grid transfer capacity. | A previous grid permission no longer applies. New battery advice carries `island_mode`. | Withdraw the previous command and apply only a valid command for the confirmed mode. |

A plug-in battery with a setpoint expressed in AC watts needs an AC conversion at the local controller. Honor the hardware's supported steps and minimum power. A hybrid inverter can charge with direct DC solar while the house imports for other loads. The live AC meter cannot establish the amount of available direct DC solar.

### Zero-grid examples

With two batteries on one grid connection, a fixed battery contributes its planned power and a following battery corrects the residual grid exchange. If both follow, the local automation must allocate one correction across them. Also enforce the single AC limit of a shared inverter and use one physical command when battery banks expose only one shared setpoint.

On a three-phase connection, **Zero on the meter** uses the sum of L1, L2 and
L3. One phase can export while another imports. On a single-phase connection,
the meter uses L1 alone. A phase-mapped inverter can follow the shared meter
during eligible discharge intervals and during eligible solar charging
intervals while connected to the grid. This also applies to a single-phase
inverter on a three-phase connection. In either case, the command enables
one direction up to the planned power and the live battery limit. Enable
meter following only when the automation or local controller enforces the
inverter's live phase limits.

See the [zero-grid contract](../development/VIRTUAL-DEVICES.md#zero-grid-selection) for selection and the automation boundary.

## Consumption and cycles: forecast consumers

Each selected Energy consumer can expose the following sensors. A weather-sensitive
heat pump or air conditioner is still a consumption device. Forecast membership
does not grant temperature control or physical start permission.

**Forecast power**

Estimated mean watts for the forecast interval containing the current time. Computed from interval kWh divided by interval hours, multiplied by 1,000. Unknown if no interval covers now. **Use:** Display expected load or provide context to your own automation. It is not a measured power sensor or a dispatch target.

**Forecast horizon energy**

Sum of all interval estimates in the published forecast, in kWh. It includes the whole published horizon, not just the remainder after now. **Use:** Understand predicted consumption. Do not use it as a cumulative Energy meter.

**Forecast status**

The readiness states below. Remains readable without a forecast. **Use:** Explain why an estimate is available, in shadow evaluation or blocked. It does not authorize physical execution.


The two numeric sensors are unavailable when no forecast exists or its generation
time is in the future or at least 30 minutes old. They can have a different
availability from the EMS command sensors.

| Forecast status | Meaning |
|---|---|
| `waiting_for_history` | No usable forecast evidence is ready yet. |
| `active` | The individual consumer forecast is active. |
| `shadow_waiting_for_decision_evidence` | The candidate is still gathering evidence before it may affect planning. |
| `history_or_weather_not_ready` | Required history or weather is not ready. |
| `energy_consumer_removed` | The source is no longer a configured Energy consumer. |
| `existing_exclusions_unsupported` | The existing household exclusions cannot be combined with this selection. |
| `consumer_overlaps_household_boundary` | This consumer overlaps the household boundary and would double count energy. |
| `energy_consumer_hierarchy_inconsistent` | The consumer hierarchy does not provide a consistent selection. |
| `household_boundary_missing` | The required household consumption boundary is missing. |

Forecast sensor attributes are `source_entity` (the original Energy meter), `model`
(the forecast model), `forecast_generated_at` (generation time), and
`estimated: true`. Use them to identify the source and interpret the estimate.
They are not physical execution feedback.

## Consumption and cycles: shiftable appliances

Enabling complete-cycle shifting adds these sensors to the consumer's virtual
device. Its forecast sensors remain separate from cycle authorization.

**Task status**

The states below, or `idle` when there is no task. **Use:** Follow the task lifecycle and detect uncertain execution.

**Planned start**

Scheduled start timestamp, or unknown when unscheduled. **Use:** Display the schedule. A timestamp alone does not authorize a physical start.

**Planned completion**

Scheduled start plus the accepted profile duration, or unknown without both. **Use:** Display expected finishing time. It is not actual completion feedback.

**Expected cycle duration**

Profile duration in minutes. Uses the task's frozen profile when present, otherwise the device profile. **Use:** Explain how much work is scheduled.

**Average cycle energy**

Energy of the current device profile, in kWh, including an explicit estimate when that is the available profile. Unknown without a profile. **Use:** Interpret the expected cycle cost/load. This may differ from an already accepted task's frozen profile. It is not a measured completed-cycle total.

**Start request**

`start` while a current unexpired request and usable plan command exist. Otherwise `idle`, or unavailable when no usable plan command exists. **Use:** Use an automation that claims the attempt and reports observed execution. Reading `start` alone is insufficient authorization.


| Task status | Meaning |
|---|---|
| `idle` | No current task. |
| `pending` | Task accepted and waiting for scheduling. |
| `scheduled` | A start has been scheduled. |
| `requested` | A start attempt has been issued. Physical start is not yet confirmed. |
| `start_not_confirmed` | The confirmation window ended without conclusive feedback. Do not retry automatically. |
| `running` | Actual start has been recorded. |
| `completed` | Completion has been recorded. |
| `cancelled` | Planning was cancelled. This does not prove a physical stop. |
| `deadline_not_achievable` | The task cannot currently meet its deadline. |
| `forecast_not_ready` | Required forecasting/profile evidence is not ready. |

Task evidence remains visible during plan outages. Every cycle sensor carries
`source_entity`, `task_id`, `attempt_id`, `expires_at` and `deadline` attributes.
The expiry describes the recorded attempt. It does not grant a new execution
lease. The claim response supplies the current authorization and its expiry.
Use these identities for correlation, not to fabricate or replay an attempt.

Follow the [appliance execution contract](../development/SHIFTABLE-APPLIANCES.md#from-dashboard-intent-to-physical-execution).
It claims the exact attempt once, checks authorization immediately before the
physical action and reports the outcome. A repeated request, restart or lost
confirmation must not start another cycle. Planning cancellation and EMS pause
do not prove that an already running appliance stopped.

## Electric boilers

These sensors apply to the fixed-power resistive water-heater model, not a
heat-pump or room-temperature controller.

**Water temperature**

Current accepted local measurement in °C, or unknown without usable temperature/power evidence. **Use:** Observe actual tank temperature. It is separate from the prediction.

**Requested heating power**

The configured full heater power in W when heating is permitted, `0 W` for an accepted off interval, or unknown when permission cannot be established. **Use:** Read the planned on/off demand. This is not continuously variable heater control.

**Predicted interval-end temperature**

Forecast tank temperature in °C at the end of the current planned interval. Unknown without an accepted matching interval. **Use:** Inspect the expected result of the plan, not a thermostat setpoint.

**Predicted comfort shortfall**

Modelled thermal energy deficit in kWh for the current interval's minimum-temperature comfort requirement. Unknown without an accepted matching interval. **Use:** Recognize predicted comfort shortage. This is thermal energy, not missing electrical meter consumption.

**Heating requested**

Binary `on` only with current accepted local heating permission. Otherwise `off`. **Use:** Use an automation to start or stop the physical heater. Missing permission must select the configured stop action.

**Measured heating**

Binary `on` when accepted measured power is at least half the configured heater rating. `off` below that threshold. Unknown without usable measurements. **Use:** Compare actual heater activity with the request. It is a power-based indication, not proof of a completed heating programme.


Thermal numeric sensors carry `plan_id`, `configuration_version` and `issue`
attributes. They identify the retained plan, current configuration and app-reported
readiness problem. Their presence does not make an unknown prediction usable.

Permission is withdrawn for missing ownership or local evidence, a plan/configuration
mismatch, disabled thermal planning or temperature at the configured maximum.
The **Thermal planning enabled** switch and **Minimum water temperature** number
change planning intent. Neither physically switches the heater.
Use the [thermal execution safeguards](../development/THERMAL-STORAGE.md#home-assistant-execution),
retaining the thermostat, over-temperature protection and hygiene programme.

## EV charging: vehicles

Vehicle intent and measurements belong to the car. Physical charging permission
belongs to the charge point. These are separate virtual devices.

**State of charge**

The best available measured or estimated car charge in percent. The last genuine
measurement remains available when old or temporarily unavailable. `basis`,
`measured_soc`, `observed_at`, `stored_kwh` and `estimate_updated_at` explain the
source. Driving since the measurement is unknown. A newer real sample corrects
the estimate. Unknown means no usable anchor has ever been received. **Use:**
Compare available charge with the target while checking its age and basis.

**Usable battery capacity**

Configured usable capacity in kWh. **Use:** Interpret required battery energy. It is a rating, not current stored energy or a cumulative meter.

**Maximum charging power**

Configured vehicle charging limit in W. **Use:** Interpret the car-side ceiling. The charge point has its own limit too.

**Next departure**

Next resolved departure timestamp, using the installation's HA timezone for daily/one-off intent. **Use:** Understand the charging deadline. It is not a start time.


The separate **Target state of charge**, daily departure and one-off departure
controls change saved intent. See [Prepare EV charging](appliances.md#prepare-ev-charging).

## EV charging: charge points

**Requested charging power**

Current guarded charging target in nonnegative W. Returns `0` when no command is authorized while the entity itself remains available. **Use:** Use it in your charging automation according to charge-point capability. Zero withdraws charging demand, not proof of physical stop.

**Charging requested**

Binary `on` only when a guarded target is greater than zero. Otherwise `off`. **Use:** Drive the supported start/stop permission flow together with the requested watts. It is not measured charging activity.

**Measured charging power**

Accepted local charge-point measurement in W, or unknown without usable evidence. **Use:** Verify actual intake and compare it with requested power.

**Planning readiness**

The states below. **Use:** Explain the app's readiness decision. Also check current **Charging requested**, which applies local guards.

**Predicted energy shortfall**

Scheduled `shortfall_kwh`, in kWh, or unknown without a schedule. **Use:** See how much required battery energy is predicted to remain unmet at departure. It is not a physical power target.

**Predicted departure state of charge**

Scheduled SoC at departure in percent, or unknown without a schedule. **Use:** Compare the predicted outcome with the vehicle's target.

**Maximum charging power**

Configured charge-point ceiling in W. **Use:** Combine with the vehicle limit when interpreting the target.

**Minimum charging power**

Configured minimum active charging power in W. **Use:** Interpret the nonzero operating range. It does not require charging when permission is off.

**Control capability**

`read_only`: measurement only. `on_off`: start/stop control. `variable`: variable-power control within configured limits. **Use:** Select actions that the configured equipment actually supports. This field grants no permission by itself.


| Planning readiness | Meaning |
|---|---|
| `energy_source_unavailable` | The required Energy source is unavailable. |
| `telemetry_unavailable` | Current telemetry needed for planning is unavailable. |
| `disconnected` | The charge point reports no connected vehicle. |
| `connection_unknown` | Connection cannot be established reliably. |
| `vehicle_unknown` | No vehicle is identified for this connection session. |
| `measurement_only` | The charge point is configured read-only. |
| `ready` | The app has the required planning evidence. This alone does not mean charging is requested. |
| `soc_or_limits_unavailable` | Required vehicle SoC or charging-limit evidence is unavailable. |
| `request_missing` | No planned charging request exists. |
| `request_finished` | This connection's charging request completed, expired or was cancelled. Polling will not recreate it. |

EV sensors remain available while their device exists and the coordinator is not
closed. Missing measurements or schedules are therefore commonly `unknown`, while
withdrawn command permission produces `0 W` and **Charging requested** off.
Predictions and app readiness can still describe a retained schedule after current
permission is withdrawn. Never use them as a substitute for current permission.

The local guards require a plugged-in connection, matching vehicle/session
identity, usable SoC below target and a supported power limit. A disconnect,
reached target, missing evidence or invalid plan withdraws permission. Select the
**Connected vehicle** for each new session through the supported control or a
reliable identification automation. A previous session's assignment is insufficient.

For a charging session already in progress, a replacement plan can continue
charging immediately, including at a different allowed power on a variable
charge point. Continuation requires recent measured charging power. For a
variable charge point, the reading must come from the current connection.
Starting a new session still leaves time for planning and delivery of the command.
Use the [EV execution contract](../development/EV-CHARGING.md) to translate the
current request to physical charger actions. This model has no V2G discharge.
