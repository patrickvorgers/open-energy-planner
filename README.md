# Open Energy Planner

<p align="center">
  <img src="src/open_energy_planner/web/public/icons/app.svg" alt="Open Energy Planner" width="88" height="88">
</p>

**Turn the Home Assistant Energy dashboard you already use into a plan for what to run next.**

Open Energy Planner (OEP) is a local home energy management system (HEMS) for Home Assistant. It starts with the meters, devices and energy history you already have. Add your contract and equipment limits to see when to charge a battery or an EV, heat a room or hot water, or run a ready appliance.

**[Set up your first plan](docs/users/first-plan.md)** · [Try the standalone demo](docs/users/demo.md) · [Install in Home Assistant](docs/users/install.md) · [Open the user guide](https://patrickvorgers.github.io/open-energy-planner/)

[![Checks](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/checks.yaml/badge.svg?branch=main)](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/checks.yaml)
[![Documentation](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/pages.yaml/badge.svg?branch=main)](https://patrickvorgers.github.io/open-energy-planner/)

[![The Optimizer shows expected costs, separate AC and DC solar production, an EV charging to 90 percent and the bonus and ERE price series.](docs/assets/planning-example.png)](docs/assets/planning-example.png)

*The two-day simulation shows AC and DC solar production separately and an EV charging to 90.0%. It uses Dutch quarter-hour spot prices and example Zonneplan-style export rules. Price inputs shows the bonus-inclusive export rate and the ERE-adjusted import rate alongside the base rates. Click any screenshot to inspect it at full size.*

## Start with the data you already have

| What you already have or need | How OEP uses it | What you can do with it |
| --- | --- | --- |
| Your Home Assistant Energy dashboard | Detects configured grid, solar, battery and individual consumer sources. It reuses battery capacity and supported panel settings when available. | Review familiar meters and equipment instead of entering every source again. |
| Live power readings and battery state of charge | Uses the measured state as the starting point for the plan. It compares current targets with fresh readings. | Check whether Home Assistant received the plan and whether the battery is following its target. |
| Recorded energy history | Estimates annual household use when coverage is sufficient. It learns demand patterns and the energy, duration and power profile of supported appliance cycles. | Start forecasting from your own measurements and schedule a complete cycle around its actual energy use. |
| Your electricity contract and equipment limits | Applies the configured import and export formulas, bonuses, grid limits and equipment ratings. | Compare plans that use your rates and respect the limits of your installation. |

Review the proposed sources, confirm your grid and equipment limits, and add your contract. You can enter a whole-home annual-use estimate to start with a provisional demand profile if history is limited. Solar and batteries are optional. [Prepare your Home Assistant Energy dashboard](docs/users/before-you-start.md#prepare-home-assistant-energy)

[![The Installation page shows detected grid meters, a rooftop solar source and a battery above the Home Assistant connection check.](docs/assets/installation-connection-check.png)](docs/assets/installation-connection-check.png)

## Learn from the measurements you already collect

OEP uses your energy history to learn when your household and individual devices draw power. For supported devices, it compares a weekday profile with machine-learning models such as Ridge and, for temperature-sensitive devices, XGBoost using outdoor temperature. It uses measured forecast errors to choose a model when enough comparable history is available. Solar forecasts can use configured panels and weather, a learned production model or the Home Assistant forecast. [See how forecasts are learned and compared](docs/users/forecasts.md)

**Cycle detection** learns how much energy a dishwasher or another supported appliance uses, how long it runs and when it draws the most power. Open **Appliance cycles** to inspect the learned profile and detected runs. OEP can use that profile to schedule a complete cycle once you mark the appliance ready. [Inspect learned appliance cycles](docs/users/appliances.md#understand-learned-appliance-cycles)

[![Appliance cycles shows a learned average power profile, energy per phase and recent completed cycles.](docs/assets/appliance-cycles.png)](docs/assets/appliance-cycles.png)

## Choose what OEP plans

OEP combines household and device demand, available solar and electricity tariffs. Choose **Minimize cost** or **Minimize consumption** and see up to 48 hours of quarter-hour decisions when the input data covers that horizon. [Compare the two goals](docs/users/how-oep-works.md#choose-the-optimization-goal)

| What you want to do | What OEP can plan |
| --- | --- |
| Use your home battery | Schedule charge and discharge around solar, demand and tariffs. OEP models separate or shared hybrid inverters, AC/DC routes, reserves, conversion losses and battery wear. Compare the optimizer with ordinary battery self-consumption and a without-battery baseline using the same inputs. |
| Run a dishwasher or another supported cycle appliance | Confirm it is ready, set a deadline and let OEP place the complete cycle using its learned or configured energy profile. [Schedule a cycle](docs/users/appliances.md#schedule-a-complete-appliance-cycle) |
| Charge an electric car | Configure the car, charge point, charging limits and efficiencies. Set a departure time and charge target, then follow the session in EV charging. For eligible Dutch installations, include your estimated net ERE credit. [Set up EV charging](docs/users/appliances.md#prepare-ev-charging) |
| Heat a Home Assistant area | Link the area to its heat source, such as a heat pump. OEP forecasts electricity use from the meter history and outdoor temperature. With one separately metered heat source, a reference thermostat and scheduling enabled, OEP can plan room heating and preheating within your configured limit. [Configure space heating](docs/users/appliances.md#configure-thermal-applications) |
| Heat domestic hot water | Set up a named hot-water application. For a supported electric boiler, OEP can plan when to heat the tank within its configured temperature, power and readiness limits. [Configure thermal storage](docs/users/appliances.md#prepare-thermal-storage) |

[![Appliance planning shows a learned dishwasher energy estimate, a finish-by time and the Appliance is ready action.](docs/assets/appliance-request.png)](docs/assets/appliance-request.png)

## Use the rates from your contract

Set dated buy and sell formulas, including negative prices and conditional export bonuses. A bonus can depend on the spot price, eligible hours, a volume limit or restrictions on exporting battery energy. The chart and tooltip show the underlying rates and the applicable adjustments for the selected quarter. Supplier examples illustrate configurable formulas. Compare them with your own terms. [Configure your contract](docs/users/contract.md) · [See the bonus and ERE tooltip](docs/users/read-your-plan.md#read-the-energy-balance)

[![Contract settings show a saved Budget Energie-style bonus rule with a paid-hours schedule, an annual 5,000 kWh allowance and battery-export protection.](docs/assets/contract-rule.png)](docs/assets/contract-rule.png)

The Budget Energie example keeps the base export rate at `market` and adds the bonus separately. The allowance resets on the contract anniversary. Measured export can establish the opening allowance usage. Future plans leave that measured counter unchanged. The examples cover Zonneplan, NextEnergy and Budget Energie. [Compare the worked formulas](docs/development/CONTRACT-EXAMPLES-NL.md)

**Dutch renewable charging credits (ERE).** For eligible home charging in the Netherlands, enter what you receive per eligible kWh and your provider’s quarterly or yearly booking period. OEP can include the expected credit when choosing charging times and displays it separately from supplier prices. [See how ERE is estimated](docs/users/appliances.md#renewable-charging-credits-ere)

## Read the plan and verify the response

Above the Optimizer, OEP explains the current battery instruction. In this example, the battery charges at a lower import price than at its next planned discharge. The two badges distinguish whether Home Assistant received the plan and whether a fresh battery reading matches the target. Installation shows the same checks alongside the readings and their timestamps. [Read your plan](docs/users/read-your-plan.md) · [Understand the connection check](docs/users/installation.md#check-the-home-assistant-connection)

[![Planning explains why the battery charges now and shows separate badges for receipt and measured response.](docs/assets/planning-battery-decision.png)](docs/assets/planning-battery-decision.png)

The integration creates and updates virtual Home Assistant devices and entities so you can select the targets, modes and permissions directly in your automations. Your automations or local controllers act on those values and enforce equipment safety. For batteries, read **Control mode** first. In `fixed_power`, **Power target** gives signed DC watts. In `follow_grid_target`, use the Grid device’s target. Missing measurements stay unknown and expired commands become unavailable. [Use the virtual devices and sensors](docs/users/virtual-device-sensors.md)

## Compare forecasts and measured results

- **Forecast quality** compares retained household, solar and supported device forecasts with measurements. Check the coverage and the selected model before interpreting an error. [Understand the forecasts](docs/users/forecasts.md)
- **Savings** compares recorded electricity costs with the same measured household and solar without the battery. Check the period and coverage before interpreting the result. Planning shows a separate expected benefit for the proposed plan. [Understand the Savings comparison](docs/users/savings.md)
- **Planning performance**, **Activity** and **Data storage** help you see when plans are produced, inspect events and check the size and health of retained data. [Planning performance](docs/users/planning-performance.md) · [Activity](docs/users/activity.md) · [Data storage](docs/users/data-storage.md)

[![Forecast quality compares the original household demand forecast with measured consumption and states how many hours were covered.](docs/assets/forecast-quality.png)](docs/assets/forecast-quality.png)

## Install in Home Assistant

OEP runs on AMD64 Home Assistant OS with Home Assistant Core 2026.11.0 or newer. Install the integration through Marketplace and the matching planner through the Home Assistant app store. The installation guide covers the requirements, exact repository links, first connection and how to update both components together. [Follow the installation guide](docs/users/install.md)

Installation through those channels requires a stable release with both packages. Check availability or explore the example data in the standalone demo. [Check available releases](https://github.com/patrickvorgers/open-energy-planner/releases) · [Try the demo](docs/users/demo.md)

## Get your first plan

1. [Check availability and prepare Energy](docs/users/before-you-start.md).
2. [Install through Marketplace and the app store](docs/users/install.md), then [complete setup](docs/users/first-plan.md). Review detected sources, connection limits, solar, batteries and the final installation summary.
3. [Confirm contract rules and price sources](docs/users/contract.md), then add [optional appliances](docs/users/appliances.md).
4. Open **Energy > Planning** and [check your first result](docs/users/read-your-plan.md).

For a separate synthetic sandbox, use the [optional standalone demo](docs/users/demo.md). A [persistent simulated Home Assistant laboratory](docs/development/USER-TEST-ENVIRONMENT.md) is available for integration testing. Neither is a prerequisite for configuring an installed OEP app.

## Develop against real boundaries

The [developer guide](docs/development/README.md) explains checkout preparation, the matched CI package, the isolated Supervisor environment and focused tests. The [architecture overview](docs/development/ARCHITECTURE-OVERVIEW.md) maps code and ownership. Detailed contracts live in the [reference library](docs/development/REFERENCE-INDEX.md), with formal requirements and independent scenarios in `design/`.

Contributions use signed commits, Draft PRs, affected regression checks and a completed independent provider review before candidate CI. GitHub CI binds suite completion and artifacts to the exact tested source tree. See [Contributing](CONTRIBUTING.md) and [CI stages](docs/development/CI-STAGES.md) for the current procedure.

## Help, security and licence

For ordinary problems, follow [troubleshooting](docs/users/troubleshooting.md) and include sanitized build/context information in an [issue](https://github.com/patrickvorgers/open-energy-planner/issues). Follow the [security policy](SECURITY.md) for vulnerabilities. Do not publish tokens, real Home Assistant configuration or private measurements.

OEP uses [AGPL-3.0-only](LICENSE). Dependencies retain their [original notices](THIRD_PARTY_NOTICES.md). Public development began from a clean source snapshot. Its boundary is documented in [source provenance](docs/development/SOURCE-PROVENANCE.md).
