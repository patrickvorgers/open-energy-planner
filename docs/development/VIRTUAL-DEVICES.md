# Virtual device and entity contract

All command entities are read-only proposals from the app. User-owned Home Assistant automations translate them to physical equipment. The app's wizard owns capabilities and limits. This integration has no separate device-setting wizard.

For an operator-facing explanation of every non-diagnostic sensor, including
consumer forecasts, cycle tasks, boilers and EVs, see the
[virtual-device sensor reference](../users/virtual-device-sensors.md).

| Virtual device | Entity | Meaning |
| --- | --- | --- |
| Open Energy Planner | Enabled switch | Desired EMS enablement. Pause remains explicit until switched on. |
| Open Energy Planner | Status sensor | Actual operational state. Separate from enable intent. |
| Grid | Control mode | `inactive` or `zero_grid`. |
| Grid | Power target | Active zero-grid means `0 W`. Otherwise the sensor shows forecast net AC watts for the current interval, positive for import and negative for export. `applicable` is true only for the zero-grid command. |
| Each battery | Control mode and objective | `fixed_power` or `dynamic_power`. A dynamic instruction has a `follow_grid_target` or `charge_from_surplus` objective. |
| Each battery | Charge source and Discharge destination | Direction-specific permissions for an active instruction. |
| Each battery | Planned charge power limit and Planned discharge power limit | Whole DC watts authorized by the current instruction. Zero forbids that direction. |
| Each battery | Power target | Signed whole DC watts in fixed mode: positive discharge, negative charge, zero real idle. Dynamic control displays 0 W with `applicable: false`. The entity stays enabled. |
| Each configured battery | Effective charge power limit and Effective discharge power limit | Whole DC watts from the current measured SoC, configured ratings, operating window and directional limits. These values update independently of the plan. |
| Controllable solar source | Enabled target | Read-only `on`/`off` enum, only when on/off permission is configured. Fixed production has no command entity. |

Without a usable command, on expiry or explicit pause, command entities are `unavailable`. An inapplicable numeric value is never replaced by a stale previous target or a misleading zero. Measurements are separate from command entities. Changes to numeric targets do not recreate devices/entities. Capability removal withdraws its entity and creates an action-required notification about potentially affected automations. A configured battery exposes both its mode and power sensor under the same stable device.

## Zero-grid selection

The wizard asks **Can follow zero grid target** for each battery. Enable only when the user's physical automation/controller can implement it, whether on the battery, its hybrid inverter or another local controller. This is permission/capability, not an always-on strategy and not a claim that Energy metadata reveals physical control support.

For a validated plan, the app adds the magnitudes of expected grid import and
export, then divides by the interval duration to calculate average AC grid
exchange. Grid following is eligible at up to 50 W, equivalent to 12.5 Wh in a
15-minute interval. The same watt limit applies to a partial interval. Every
segment of the same control group must meet the limit. The selected battery
must permit following, start at or above its reserve and be outside calibration
charging or hold. Configured SoC limits do not remove following eligibility.

On a three-phase connection, the grid goal is the signed sum of L1, L2 and L3.
On a single-phase connection, it is the reading on L1. With grid following
enabled and the grid connected, both mapped and unmapped batteries receive
independent charge and discharge ceilings in whole DC watts at the battery
terminals. OEP rounds the configured battery ratings down. It keeps both
directions available throughout the qualifying control group even when the
quarter forecast uses only one. Grid-funded charging, calibration restrictions
and the existing reserve and 50 W eligibility checks still apply.

For a battery configured for 10 kW in each direction, the executable command
has `objective: follow_grid_target`, `charge_limit_w: 10000`,
`discharge_limit_w: 10000`, `charge_source: surplus_only` and
`discharge_destination: self_consumption_only`. The Grid target is 0 W.
These limits are concurrent permissions. The local controller chooses one
physical direction from live measurements and respects the tighter live battery,
converter, connection and phase limits. The setup permission assumes that the
user has designed the electrical installation for that control and that its
controller handles unavailable measurements safely.

An aggregate meter reading cannot establish the remaining capacity on any
individual phase. A single-phase inverter on a three-phase connection can
offset other phases through net metering only within the protection provided by
the local installation. The planner still checks configured phase bounds when
computing and independently validating expected flows. Replay of a bidirectional
phase-mapped command also prevents correction from taking energy from the grid,
exporting battery energy or transferring between batteries. Legacy archived
one-direction commands retain their original limits and replay semantics.

The device catalogue carries the optional battery-only `soc_power_limits` object.
Its `charge` and `discharge` arrays contain increasing `soc_percent` thresholds
and battery-terminal `power_w` limits. Existing catalogue fields supply the
SoC entity, normal operating window and rated directional maxima. The integration
validates this metadata and subscribes to the configured SoC entity. At an exact
transition the tighter limit applies. A missing or invalid SoC makes the two
limit sensors unavailable. The fixed-power command remains the separate output
of the validated plan, including during reserve recovery and calibration.
Publication still checks measured energy and fixed-power SoC caps.
A grid-following battery must have current permission and no fixed setpoint.

This selection changes the execution mode and keeps the validated forecast
flows, losses, state of charge and costs in the plan. The Grid device publishes
the shared 0 W goal. Batteries outside the selection retain their fixed
commands. Fast regulation, coordination between physical controllers and
equipment protection stay in Home Assistant or local equipment. Subsequent
measured state of charge informs replanning.

This bounded policy does not claim a general robust-control optimization or guarantee physically exact zero. Broader following decisions at binding physical limits remain product work. Both independent numerical and actual-HA transition tests protect the supported behavior.

## Charge-only solar surplus

A separate solar-surplus command can regulate towards 0 W without discharging.
The first implementation examines only the first unsplit control interval.
It requires surplus PV, no planned battery discharge, a positive import rate,
and a selected battery whose terminal charge or storage ceiling already binds.
One permitted battery follows. Other device commands and the original export
forecast, tariffs, and costs are preserved.

The admission proof removes the entire selected interval's stored charge and
checks the remaining scheduled stock against reserve, directional discharge
limits and the terminal valuation. It uses no extra solver run or hypothetical
cheap recharge. Newer lower stored energy restores the original fixed command
before publication. Normal 50 W following remains separate.

The HA plan endpoint projects a
`dynamic_power` battery instruction with objective `charge_from_surplus`,
`surplus_only` charging and zero allowed discharge. The Grid mode stays
`inactive`. The local automation observes available PV surplus and the live
effective battery cap. No fixed charging fallback is granted for this objective.

The integration validates the plan and updates the individual sensors before
emitting a command-change event. Local automations apply the live device and
shared inverter limits, and release their setpoints when a required command
sensor becomes unavailable.

## Entity icons

Home Assistant resolves entity icons from the entity registry override, an explicit entity icon, the integration's `icons.json` resource, and finally the device-class default. The integration uses these layers intentionally.

Translated enum sensors and translated appliance lifecycle sensors use `icons.json` for their default and state icons. This covers EMS status, grid and battery modes, solar permission, battery dispatch and reserve states, setup and permission states, consumer forecast status, appliance task and cycle sensors, and EV planning readiness and control states. Adding an enum state without its icon mapping leaves Home Assistant's fallback in place.

Entities without a translation key set an explicit icon in Python. Configuration diagnostics use stable icons from `PROPERTY_ICONS`, so sensor links, efficiencies, battery limits, calibration settings, and grid and inverter power limits are distinct. Action controls use separate icons for adding and removing a charging or planning request. Fixed-purpose icons distinguish planned battery state of charge and EV measurements, including state of charge, capacity, departure time, requested and measured power, shortfall and predicted state of charge. Binary signals and dynamic controls adjust their icon from state, such as zero-grid requested, solar production permitted, EV charging requested, room heating, buffer operating mode, EMS enablement, and grid and battery target direction. Thermal measurements distinguish measured water temperature, predicted temperature, planned heat pump power, and comfort shortfall.

Plain measurement entities keep Home Assistant's native power, energy, timestamp, duration, temperature, and battery icons where direction or purpose is already clear. The integration does not apply one shared icon to all entities of a platform or virtual device. Icons are presentation only. They do not change entity identifiers, automation-facing states, command validity or equipment safety.

## Settings and links

Devices open the app-owned configuration UI, using its ingress/explicit UI address rather than the restricted TLS synchronization listener. Power entities use HA's power device class, W and zero display decimals. Modes/solar proposals use enums. No command sensor is treated as a cumulative Energy meter or given an energy statistic class. The status connection-type attribute is diagnostic evidence, not a control setting.

## Home Assistant planning groups

On Home Assistant 2026.10 or newer, one app connection owns native configuration
subentries for Solar, Batteries, Consumption and cycles, Electric boilers and
EV charging. General EMS and Grid devices remain directly under the connection.
A group appears only when it has configured virtual devices. Multiple devices
share a group. These are configuration groups, not hub devices, physical topology,
areas or labels.

The app's installation and appliance roles determine membership. Display names
and weather sensitivity do not change the group. Forecast-only heat pumps and
air conditioners remain Consumption and cycles. All platforms for one virtual
device share its subentry. The native entity-platform registration receives the
subentry ID. Existing device associations move in place, preserving device IDs,
entity unique IDs, entity IDs, user names, areas, disabled settings and labels.

Configure membership in the app, not through a second HA editor. Catalogue
withdrawal uses the existing entity/device cleanup. A group is retired only after
its role is no longer configured and neither registry contains members. A
connection outage retains the last accepted catalogue and its groups. Unloading
or reloading the integration does not remove its groups.

HA's native Delete action on a subentry deletes its virtual registrations.
It is not an ungrouping action. The integration automatically reloads once when
a deleted group is still configured in the app, recreating its groups and devices
through normal platform setup. If the app is unreachable, recovery completes when
synchronization resumes. Remove devices in the app to withdraw them permanently.
Preservation of manually deleted registry metadata is not guaranteed.

## Device display names

The HA integration prefers a readable explicit Energy source name for a solar or
battery device, even when the source is linked to a physical HA device. If
Energy supplies no readable name, the integration uses the linked device's
`name_by_user`, then its default `name`. For example, a battery can use
`Test battery` when its source sensor is named `Test battery discharge` and Energy
supplies no name. The remaining fallbacks, in order, are the sensor's current
name, the entity registry's configured and original names, a readable name from
the app, and finally `Solar` or `Battery`. Empty labels and labels that repeat the
source entity ID or the app's device ID are skipped. HA owns the display name.
The app owns the model ID.

Users can rename a virtual device using HA's existing device edit button. The
integration updates only the registry's default `name`, never `name_by_user`.
Source renames therefore update defaults while preserving user overrides.
Device registry IDs, entity unique IDs and existing entity IDs remain unchanged.
A display-name change does not recreate devices or break their automation links.
