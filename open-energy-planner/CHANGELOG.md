## 0.5.0

## Updating Open Energy Planner

1. In Home Assistant, open *"Settings > Marketplace > Open Energy Planner"* and check the integration update. If the matching version is missing, open the repository menu and choose *"Refresh information"* as an administrator.
2. In *"Settings > Apps > Open Energy Planner"*, check the planner app update. Install both components from their respective channels at the same release version and build.
3. Restart Home Assistant to load the updated integration, then verify the app and integration are connected.

For administrator-managed installations, use the original update channel and a matched app and integration bundle.

[Installation and update guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#updates-and-existing-installations)

## Installation and preparation

- **See what to fix when setup is blocked.** If the Installation wizard cannot continue or save, it explains what is missing or invalid and opens the relevant section. It selects the affected source when possible and keeps your unsaved changes.
- **Fill in missing solar panel details yourself.** If Home Assistant Energy does not provide complete panel settings, choose *"Use manual panel settings"* and enter the capacity, tilt and direction. Clear the option to follow Home Assistant again.
- **Reuse energy sensors that Home Assistant Energy already recognises.** The wizard accepts a sensor without a device class when Home Assistant Energy assigns it to the correct role. If the sensor explicitly declares a conflicting class, the wizard shows what it expected and what the sensor reported.
- **Track first-time preparation while using the planner.** Open *"Notifications"* to see progress as Open Energy Planner collects history and forecasts and trains its models. You can keep using the planner and view your first plan while the remaining work runs in the background. The preparation notice clears when it finishes.
- **Use Solcast Solar or Open-Meteo Solar Forecast from Home Assistant Energy.** The planner can use either provider for your solar prediction. If the forecast is missing or outdated, Open Energy Planner explains what it is waiting for before it makes a new plan.

## Island mode (off-grid)

- **Keep planning when your home switches off-grid.** During a grid outage, plan around the energy available from your solar panels and battery. Choose which appliances, charge points and heating devices may start while off-grid. To enable this, select the Home Assistant binary sensor that reports island mode in *"Installation"*, then set the start permission for each device. When the sensor reports island mode, Open Energy Planner recalculates using the current battery charge and plans without grid import or export.

## Battery reserve and simulation

- **Fewer short top-ups at the minimum battery reserve.** When the planner restores your reserve, it charges to 2 percentage points above the minimum, capped at your maximum state of charge. For example, with a 20% reserve, it charges to 22%. That buffer reduces repeated top-ups. The planner can use the extra charge later while keeping your minimum reserve.
- **Simulate alternative battery periods in Planning.** Use this to answer what-if questions about the plan. Open *"Battery plan"*, select one or more quarters and choose *"Simulate period"*. Pick a battery or *"All batteries"*, the period, and what the battery should do: *"Do nothing"*, *"Skip charging"* or *"Skip discharging"*. In the chart, blue marks the selected period and orange marks later quarters whose energy flows change. Switch between *"Original"* and *"Simulated"* to compare the plan. The simulation uses the original inputs, limits and strategy. It does not change your saved plan or send commands to your devices.

![Battery simulation comparing the original plan with a period where all batteries do nothing](https://github.com/user-attachments/assets/b291d625-5ade-4ef0-ae4e-6e71fdff838a)

## Contract prices

- **Reuse your current price rule when taxes or supplier terms change.** In *"Settings > Contract"*, choose *"Duplicate price rule"* to copy the import and export formulas and any export bonus settings into an editable draft. Change the effective date and the terms that changed, such as a new energy tax rate from 1 January. The current rule remains in place until the new rule takes effect.

## Plans and savings

- **A new plan no longer needs to interrupt an EV that is already charging.** Previously, a planning update could briefly switch off a car charging at an on/off charge point while the new plan waited for the next eligible start. If the car is still connected and a recent meter reading confirms it is charging, the new plan can keep it charging across the handover.
- **A timeout no longer has to discard a plan the calculation already found.** Previously, if the calculation process reached its deadline before returning its final result, *"Planning"* could show no new plan even though the calculation had already found a complete one. Open Energy Planner now recovers that result and publishes it if it still passes the usual checks. The calculation details show that the result was time-limited.
- **See how much of your savings period could be compared.** If readings are incomplete, *"Energy > Savings"* shows the percentage of the selected period it could use and the time of the first recorded gap, when known. The savings total covers only the periods with usable readings. If none can be compared, Savings shows *"Not available"*.

## Interface improvements

- **Find the right sensor more easily.** The Installation sensor picker shows the integration, device and sensor together. You can search by any of those names. Your current selection stays visible while Home Assistant loads the list, and an unavailable sensor stays visible so you can replace it.
- **See which meters your charge points and electric boilers use.** Their settings show the energy meter and power sensor from Home Assistant Energy. To change the source, update it in Home Assistant Energy. The electric-boiler editor uses those selections.
- **Spot small amounts of DC solar production in Planning.** A lighter green makes narrow PV DC segments easier to see in the charts and matches the colour in the battery charging-source legend.

## More precise battery control

Open Energy Planner now gives your Home Assistant automation more control over how each battery charges and discharges. Your automation can follow the plan to charge only from solar surplus or allow the grid to top up charging. It can discharge only to cover household demand or allow export when the plan calls for it. It can also adjust the battery against the live meter to aim for zero grid exchange.

The battery sensors show which directions the plan permits, how much power it allows in each direction, and what the battery can handle at its current state of charge.

### Breaking changes for existing battery automations

1. *"Control mode"* now reports `dynamic_power` for a battery following the grid target. If your automation checks for `follow_grid_target` on *"Control mode"*, check *"Control objective"* for `follow_grid_target` instead.
2. *"Power target"* now displays 0 W and sets its `applicable` attribute to `false` during dynamic control, where it previously displayed `unknown`. Use the numeric target only when its `applicable` attribute is `true`. Fixed setpoints still use negative DC watts for charging, positive DC watts for discharging, and 0 W for idle.

If your automation relies on either former behavior, adapt your automation and then resume battery control.

### New and changed battery sensors

The tables show Home Assistant sensor states. For *"Power target"*, the numeric state is the value in watts. **`applicable` is a separate Home Assistant attribute**, set to `true` when the value is a setpoint and `false` when it is for display only.

| Sensor | Status | What it shows |
| --- | --- | --- |
| Control mode | Changed | `fixed_power`: apply the signed setpoint within its limits. `dynamic_power`: use Control objective to choose the regulation behavior. |
| Power target | Changed | The requested setpoint in fixed mode, in DC watts. Negative means charge, positive means discharge and 0 W (attribute `applicable: true`) means idle. During dynamic control your automation chooses a setpoint within the planned limits. The sensor displays 0 W and sets its `applicable` attribute to `false`. |
| Control objective | New | `follow_grid_target`: regulate toward 0 W at the grid meter. `charge_from_surplus`: charge from local surplus only. `not_applicable`: a fixed setpoint is active. |
| Charge source | New | `disabled`: do not charge. `surplus_only`: charge from local surplus only. `grid_allowed`: grid power may supplement local generation. |
| Discharge destination | New | `disabled`: do not discharge. `self_consumption_only`: discharge to cover local demand. `export_allowed`: battery output may flow to the grid within installation limits. |
| Planned charge power limit | New | Charging ceiling in DC watts. Limits both fixed and dynamic control. 0 W disables charging for this command. |
| Planned discharge power limit | New | Discharging ceiling in DC watts. Limits both fixed and dynamic control. 0 W disables discharging for this command. |
| Effective charge power limit | New | Charging ceiling at the measured state of charge. Updates independently of planning. |
| Effective discharge power limit | New | Discharging ceiling at the measured state of charge. Updates independently of planning. |

The *"Planned charge power limit"* and *"Planned discharge power limit"* show what the current plan permits in each direction. The *"Effective charge power limit"* and *"Effective discharge power limit"* show what the measured state of charge and the configured limits allow now. The effective limits update without waiting for a new plan. In normal operation, use the lower limit for the direction in use.

| Example | Power target | Planned charge power limit | Effective charge power limit | Planned discharge power limit | Effective discharge power limit | What the automation can do |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Fixed charge at 98%, near the upper end of the battery range | −3,000 W | 3,000 W | 800 W | 0 W | 4,000 W | Charge at up to 800 W. |
| Fixed discharge for the house, with plenty of charge remaining | +1,500 W | 0 W | 3,000 W | 1,500 W | 4,000 W | Discharge at up to 1,500 W, as local demand permits. |
| Dynamic control following the grid target | 0 W (attribute `applicable: false`) | 2,000 W | 800 W | 3,000 W | 3,000 W | The planned limits are the battery's configured charge and discharge ratings, 2,000 W and 3,000 W. The live grid meter determines the direction and power. The battery may charge at up to 800 W or discharge at up to 3,000 W. |
| Dynamic charging from solar surplus | 0 W (attribute `applicable: false`) | 2,500 W | 1,800 W | 0 W | 4,000 W | The original plan scheduled 0.625 kWh of battery charging in 15 minutes, which gives the 2,500 W planned charge limit. The current state of charge reduces it to 1,800 W. With 600 W of usable solar surplus at the battery, the automation charges at 600 W. The planned discharge limit is 0 W because this objective only allows charging. |

### Battery scenarios

Examples below show what your automation can read from the sensors.

| Scenario | Grid sensors | Battery sensors | What your automation does |
| --- | --- | --- | --- |
| Idle or calibration hold at zero power | Control mode: `inactive`; Zero on the meter requested: `off`; Power target: Expected grid exchange | Control mode: `fixed_power`; Control objective: `not_applicable`; Charge source: `disabled`; Discharge destination: `disabled`; Planned charge power limit: 0 W; Planned discharge power limit: 0 W; Power target: 0 W (attribute `applicable: true`) | Apply a real 0 W setpoint. |
| Fixed charging with grid power allowed | Control mode: `inactive`; Zero on the meter requested: `off`; Power target: Expected grid exchange | Control mode: `fixed_power`; Control objective: `not_applicable`; Charge source: `grid_allowed`; Discharge destination: `disabled`; Planned charge power limit: 3,000 W; Planned discharge power limit: 0 W; Power target: −3,000 W | The grid may supplement local production. |
| Fixed charging from local generation | Control mode: `inactive`; Zero on the meter requested: `off`; Power target: Expected grid exchange | Control mode: `fixed_power`; Control objective: `not_applicable`; Charge source: `surplus_only`; Discharge destination: `disabled`; Planned charge power limit: 2,000 W; Planned discharge power limit: 0 W; Power target: −2,000 W | Follow the setpoint within the available surplus. |
| Fixed discharge for the house | Control mode: `inactive`; Zero on the meter requested: `off`; Power target: Expected grid exchange | Control mode: `fixed_power`; Control objective: `not_applicable`; Charge source: `disabled`; Discharge destination: `self_consumption_only`; Planned charge power limit: 0 W; Planned discharge power limit: 1,500 W; Power target: +1,500 W | Reduce discharge as uncovered household demand falls. |
| Fixed discharge with planned grid export | Control mode: `inactive`; Zero on the meter requested: `off`; Power target: Negative when net export is forecast | Control mode: `fixed_power`; Control objective: `not_applicable`; Charge source: `disabled`; Discharge destination: `export_allowed`; Planned charge power limit: 0 W; Planned discharge power limit: 4,000 W; Power target: +4,000 W | Allow battery output beyond household demand to reach the grid within installation limits. |
| Zero on the meter | Control mode: `zero_grid`; Zero on the meter requested: `on`; Power target: 0 W (attribute `applicable: true`) | Control mode: `dynamic_power`; Control objective: `follow_grid_target`; Charge source: `surplus_only`; Discharge destination: `self_consumption_only`; Planned charge power limit: 2,000 W; Planned discharge power limit: 3,000 W; Power target: 0 W (attribute `applicable: false`) | Use live grid power to regulate toward 0 W within the permitted directions and limits. |
| Charge from solar surplus | Control mode: `inactive`; Zero on the meter requested: `off`; Power target: Expected grid exchange | Control mode: `dynamic_power`; Control objective: `charge_from_surplus`; Charge source: `surplus_only`; Discharge destination: `disabled`; Planned charge power limit: 2,500 W; Planned discharge power limit: 0 W; Power target: 0 W (attribute `applicable: false`) | Follow available surplus within the charging limits. Stop when surplus disappears. |
| Paused, expired or no valid command | Control mode, Zero on the meter requested and Power target are `unavailable`. | Control mode, Control objective, Charge source, Discharge destination, Planned charge power limit, Planned discharge power limit and Power target are `unavailable`. | Withdraw the previous hardware setpoint. |

See the [virtual-device sensor guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/virtual-device-sensors/#battery-command) for the exact sensor values, limit handling, island mode and multi-battery examples.

## Self-hosted Docker installation

You can now install Open Energy Planner yourself as a Docker container next to Home Assistant Container. This lets you use the planner when Home Assistant does not run on Home Assistant OS with the Supervisor app store. Add the planner as a separate Docker container on your own computer or server, and install the integration in Home Assistant as usual. After you connect the planner once, you get the same planning features. The [installation guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/) gives the steps, the update steps and the backup advice.
