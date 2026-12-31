# Open Energy Planner

<p align="center">
  <img src="src/open_energy_planner/web/public/icons/app.svg" alt="Open Energy Planner" width="88" height="88">
</p>

### Turn the Home Assistant Energy dashboard you already use into a plan for what to run next.

Open Energy Planner is a local home energy management system for Home Assistant. It starts with the meters, devices and energy history you already have. Add your contract and equipment limits to see when to charge a battery or an EV, heat a room or hot water, or run a ready appliance.

**To install Open Energy Planner in Home Assistant, you need two components.**

1. **Open Energy Planner App** calculates your energy plan and provides the OEP web interface. [Add the OEP app repository](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/#1-add-the-app-repository-and-install-and-start-the-planner-app), then install and start the app through **Settings > Apps**. Install the app first.
2. **Open Energy Planner Integration** connects OEP to your energy data and provides virtual devices that your automations can use to control your equipment. Install it through **Marketplace**. If OEP is missing from the list, [add it as a custom Marketplace repository](docs/users/install.md#2-install-the-oep-integration-through-marketplace). Restart Home Assistant after installation.

Use the same stable OEP release for both components. The standard installation requires **Home Assistant OS on AMD64 or ARM64** and **Home Assistant Core 2026.11.0 or later**. The components connect automatically on Home Assistant OS. If the **Advanced manual connection** form appears, select **Cancel** and do not enter an address or token. That form is only for Home Assistant Container (Docker) and other standalone installations.

**[Documentation on GitHub Pages](https://patrickvorgers.github.io/open-energy-planner/)** · [Set up your first plan](docs/users/first-plan.md) · [Try the standalone demo](docs/users/demo.md) · [Installation guide](https://patrickvorgers.github.io/open-energy-planner/docs/users/install/)

[![Checks](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/checks.yaml/badge.svg?branch=main)](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/checks.yaml)
[![Documentation](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/pages.yaml/badge.svg?branch=main)](https://patrickvorgers.github.io/open-energy-planner/)

[![The Optimizer shows expected costs, separate AC and DC solar production, an EV charging to 90 percent and the bonus and ERE price series.](docs/assets/planning-example.png)](docs/assets/planning-example.png)

## Start with the data you already have

| What you already have or need | How the planner uses it | What you can do with it |
| --- | --- | --- |
| Your Home Assistant Energy dashboard | Detects configured grid, solar, battery and individual consumer sources. It reuses battery capacity and supported panel settings when available. | Review familiar meters and equipment instead of entering every source again. |
| Live power readings and battery state of charge | Uses the measured state as the starting point for the plan. It compares current targets with fresh readings. | Check whether Home Assistant received the plan and whether the battery is following its target. |
| Recorded energy history | Estimates annual household use when coverage is sufficient. It learns demand patterns and the energy, duration and power profile of supported appliance cycles. | Start forecasting from your own measurements and schedule a complete cycle around its actual energy use. |
| Your electricity contract and equipment limits | Applies the configured import and export formulas, bonuses, grid limits and equipment ratings. | Compare plans that use your rates and respect the limits of your installation. |

Review the proposed sources, confirm your grid and equipment limits, and add your contract. You can enter a whole-home annual-use estimate to start with a provisional demand profile if history is limited. Solar and batteries are optional. [Prepare your Home Assistant Energy dashboard](docs/users/before-you-start.md#prepare-home-assistant-energy)

## See how your installation fits together

Open **Settings > Installation > Overview** to see which solar groups supply AC or DC, where each battery connects and which routes share an inverter. The diagram highlights an example route and shows the power and efficiency at each step. The summary shows your configured grid limits, solar capacity and battery storage. [Explore the installation overview](docs/users/installation.md#review-the-installation-overview)

[![OEP Installation Overview with two solar groups, two batteries and a highlighted solar-to-battery route.](docs/assets/installation-multiple-devices.png)](docs/assets/installation-multiple-devices.png)

## Learn from the measurements you already collect

The planner uses your energy history to learn when your household and individual devices draw power. For supported devices, it compares a weekday profile with machine-learning models such as Ridge and, for temperature-sensitive devices, XGBoost using outdoor temperature. It uses measured forecast errors to choose a model when enough comparable history is available. Solar forecasts can use configured panels and weather, a learned production model or the Home Assistant forecast. [See how forecasts are learned and compared](docs/users/forecasts.md)

**Cycle detection** learns how much energy a dishwasher or another supported appliance uses, how long it runs and when it draws the most power. Open **Appliance cycles** to inspect the learned profile and detected runs. The planner can use that profile to schedule a complete cycle once you mark the appliance ready. [Inspect learned appliance cycles](docs/users/appliances.md#understand-learned-appliance-cycles)

[![Appliance cycles shows a learned average power profile, energy per phase and recent completed cycles.](docs/assets/appliance-cycles.png)](docs/assets/appliance-cycles.png)

## Choose what to plan

The planner combines household and device demand, available solar and electricity tariffs. Choose **Minimize cost** or **Minimize consumption** and see up to 48 hours of quarter-hour decisions when the input data covers that horizon. [Compare the two goals](docs/users/how-oep-works.md#choose-the-optimization-goal)

| What you want to do | What the planner can do |
| --- | --- |
| Use your home battery | Schedule charge and discharge around solar, demand and tariffs. The model accounts for separate or shared hybrid inverters, AC/DC routes, reserves, conversion losses and battery wear. Compare the optimizer with ordinary battery self-consumption and a without-battery baseline using the same inputs. |
| Run a dishwasher or another supported cycle appliance | Confirm it is ready, set a deadline and let the planner place the complete cycle using its learned or configured energy profile. [Schedule a cycle](docs/users/appliances.md#schedule-a-complete-appliance-cycle) |
| Charge an electric car | Configure the car, charge point, charging limits and efficiencies. Set a departure time and charge target, then follow the session in EV charging. For eligible Dutch installations, include your estimated net ERE credit. [Set up EV charging](docs/users/appliances.md#prepare-ev-charging) |
| Heat a Home Assistant area | Link the area to its heat source, such as a heat pump. The planner forecasts electricity use from the meter history and outdoor temperature. With one separately metered heat source, a reference thermostat and scheduling enabled, it can plan room heating and preheating within your configured limit. With an optional heating buffer, it can also plan when to store heat and when to use it. [Configure space heating](docs/users/appliances.md#configure-thermal-applications) · [Add a heating buffer](docs/users/appliances.md#add-a-space-heating-buffer) |
| Heat domestic hot water | Set up a named hot-water application. For a supported electric boiler, the planner can schedule tank heating within its configured temperature, power and readiness limits. [Configure thermal storage](docs/users/appliances.md#prepare-thermal-storage) |

[![Appliance planning shows a learned dishwasher energy estimate, a finish-by time and the Appliance is ready action.](docs/assets/appliance-request.png)](docs/assets/appliance-request.png)

## Use the rates from your contract

Set dated buy and sell formulas, including negative prices and conditional export bonuses. A bonus can depend on the spot price, eligible hours, a volume limit or restrictions on exporting battery energy. The chart and tooltip show the underlying rates and the applicable adjustments for the selected quarter. Supplier examples illustrate configurable formulas. Compare them with your own terms. [Configure your contract](docs/users/contract.md) · [See the bonus and ERE tooltip](docs/users/read-your-plan.md#read-the-energy-balance)

[![The saved Zonneplan rule shows base export at the market rate, its separate daylight bonus, De Bilt as the reference location and the 7,500 kWh annual cap.](docs/assets/contract-zonneplan.png)](docs/assets/contract-zonneplan.png)

The saved Zonneplan example shows the rule starting on 1 January 2027. It keeps the base export rate at `market` and adds a daylight bonus with a shared 7,500 kWh calendar-year allowance and battery-export protection. Measured export can establish the opening allowance usage. Future plans leave that measured counter unchanged. [See the Zonneplan formulas and conditions](docs/development/CONTRACT-EXAMPLES-NL.md#zonneplan-zonnebonus)

**Dutch renewable charging credits (ERE).** For eligible home charging in the Netherlands, enter what you receive per eligible kWh and your provider’s quarterly or yearly booking period. The planner can include the expected credit when choosing charging times and displays it separately from supplier prices. [See how ERE is estimated](docs/users/appliances.md#renewable-charging-credits-ere)

## Read the plan and verify the response

In **Planning**, select a quarter under **Understand this plan** to inspect the rates, energy flows and device commands used in the original plan. The Optimizer chart and tooltip show when the selected plan schedules **Zero on the meter**. Your meter shows the actual result. In **Installation**, the Home Assistant connection check shows whether Home Assistant received the plan and whether a fresh battery reading matches the target. [Read your plan](docs/users/read-your-plan.md#inspect-an-individual-decision) · [Check the Home Assistant connection](docs/users/installation.md#check-the-home-assistant-connection)

## Use the integration’s virtual devices

The integration creates and updates virtual devices for your configured equipment. Find them under **Settings > Devices & services > Open Energy Planner**. You can select their target, mode and request entities directly in Home Assistant automations. No template sensors are needed.

For example, a battery automation can read **Control mode**, then use **Power target** for a fixed battery setpoint or use the Grid device’s target in grid-following mode. A room-heating automation can use **Room heating requested** and **Requested preheating target**. Your automations or local controllers send the commands to the physical devices and enforce equipment limits. Expired commands become unavailable, so your automations can fall back to their normal control. [Find the virtual devices and sensors](docs/users/virtual-device-sensors.md) · [Connect Home Assistant](docs/users/home-assistant.md)

## Compare forecasts and measured results

- **Forecast quality** compares retained household, solar and supported device forecasts with measurements. Check the coverage and the selected model before interpreting an error. [Understand the forecasts](docs/users/forecasts.md)
- **Savings** compares recorded electricity costs with the same measured household and solar without the battery. Check the period and coverage before interpreting the result. Planning shows a separate expected benefit for the proposed plan. [Understand the Savings comparison](docs/users/savings.md)
- **Planning performance**, **Activity** and **Data storage** help you see when plans are produced, inspect events and check the size and health of retained data. [Planning performance](docs/users/planning-performance.md) · [Activity](docs/users/activity.md) · [Data storage](docs/users/data-storage.md)

[![Forecast quality compares the original household demand forecast with measured consumption and states how many hours were covered.](docs/assets/forecast-quality.png)](docs/assets/forecast-quality.png)

Optional [AI access](docs/users/access.md) lets a compatible assistant query live and historical energy data with read-only access.

## Get your first plan

1. [Check availability and prepare Energy](docs/users/before-you-start.md).
2. [Install the planner app first and then the integration](docs/users/install.md) through the app store and Marketplace, then [complete setup](docs/users/first-plan.md). Review detected sources, connection limits, solar, batteries and the final installation summary.
3. [Confirm contract rules and price sources](docs/users/contract.md), then add [optional appliances](docs/users/appliances.md).
4. Open **Energy > Planning** and [check your first result](docs/users/read-your-plan.md).

For a separate synthetic sandbox, use the [optional standalone demo](docs/users/demo.md). A [persistent simulated Home Assistant laboratory](docs/development/USER-TEST-ENVIRONMENT.md) is available for integration testing.

## Contribute to Open Energy Planner

Found a bug, a gap in the guide or something the app could do better? Start with an existing issue or open a new one. Describe what you expected, what happened and how to reproduce it. [Browse or open an issue](https://github.com/patrickvorgers/open-energy-planner/issues)

To contribute code or documentation, follow the contributor guide, run the checks for what you changed and open a draft pull request. The developer guide shows how to run the app with example data in an isolated Home Assistant environment. [Contributing guide](CONTRIBUTING.md) · [Developer setup](docs/development/README.md) · [Architecture and reference guides](docs/development/REFERENCE-INDEX.md)

## Help, security and licence

For ordinary problems, follow [troubleshooting](docs/users/troubleshooting.md) and include sanitized build/context information in an [issue](https://github.com/patrickvorgers/open-energy-planner/issues). Follow the [security policy](SECURITY.md) for vulnerabilities. Do not publish tokens, real Home Assistant configuration or private measurements.

Open Energy Planner uses [AGPL-3.0-only](LICENSE). Dependencies retain their [original notices](THIRD_PARTY_NOTICES.md). Public development began from a clean source snapshot. Its boundary is documented in [source provenance](docs/development/SOURCE-PROVENANCE.md).
