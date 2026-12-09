# Open Energy Planner

<p align="center">
  <img src="src/open_energy_planner/web/public/icons/app.svg" alt="Open Energy Planner" width="88" height="88">
</p>

**Turn the Home Assistant Energy dashboard you already use into a plan for what to run next.**

Open Energy Planner (OEP) is a local home energy management system for Home Assistant. It starts with the meters, devices and energy history you already have. Add your contract and equipment limits to see when to charge a battery or an EV, heat stored water or run a ready appliance.

**[Set up your first plan](docs/users/first-plan.md)** · [Try the standalone demo](docs/users/demo.md) · [Check installation availability](#install-in-home-assistant) · [Open the user guide](https://patrickvorgers.github.io/open-energy-planner/)

[![Checks](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/checks.yaml/badge.svg?branch=main)](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/checks.yaml)
[![Documentation](https://github.com/patrickvorgers/open-energy-planner/actions/workflows/pages.yaml/badge.svg?branch=main)](https://patrickvorgers.github.io/open-energy-planner/)

[![The Optimizer shows the expected cost, energy flows and five quarter-hour price series, including export with bonus and import with ERE.](docs/assets/planning-example.png)](docs/assets/planning-example.png)

*The two-day simulation uses Dutch quarter-hour spot prices and example Zonneplan-style export rules. The Price inputs chart shows the bonus-inclusive export rate and the ERE-adjusted import rate alongside the base rates. Click any screenshot to inspect it at full size.*

## Start with the data you already have

| What you already have or need | How OEP uses it | What you can do with it |
| --- | --- | --- |
| Your Home Assistant Energy dashboard | Detects configured grid, solar, battery and individual consumer sources. It reuses battery capacity and supported panel settings when available. | Review familiar meters and equipment instead of entering every source again. |
| Live power readings and battery state of charge | Uses the measured state as the starting point for the plan. It compares current targets with fresh readings. | Check whether Home Assistant received the plan and whether the battery is following its target. |
| Recorded energy history | Estimates annual household use when coverage is sufficient. It learns demand patterns and the energy, duration and power profile of supported appliance cycles. | Start forecasting from your own measurements and schedule a complete cycle around its actual energy use. |
| Your electricity contract and equipment limits | Applies the configured import and export formulas, bonuses, grid limits and equipment ratings. | Compare plans that use your rates and respect the limits of your installation. |

Review the proposed sources, confirm your grid and equipment limits, and add your contract. You can enter a whole-home annual-use estimate to start with a provisional demand profile if history is limited. Solar and batteries are optional. [Prepare your Home Assistant Energy dashboard](docs/users/before-you-start.md#prepare-home-assistant-energy)

[![The Installation page shows the detected Home Assistant meters and battery above its connection check. The plan was received and battery execution is unverified.](docs/assets/installation-connection-check.png)](docs/assets/installation-connection-check.png)

## Choose what OEP plans

OEP combines household and device demand, available solar and electricity tariffs. Choose **Minimize cost** or **Minimize consumption** and see up to 48 hours of quarter-hour decisions when the input data covers that horizon. [Compare the two goals](docs/users/how-oep-works.md#choose-the-optimization-goal)

| What you want to do | What OEP can plan |
| --- | --- |
| Use your home battery | Schedule charge and discharge around solar, demand and tariffs. The plan respects capacity, reserves, inverter and grid limits, conversion losses and battery wear. Compare the optimizer with ordinary battery self-consumption and a without-battery baseline. |
| Run a dishwasher or another supported cycle appliance | Confirm it is ready, set a deadline and let OEP place the complete cycle using its learned or configured energy profile. [Schedule a cycle](docs/users/appliances.md#schedule-a-complete-appliance-cycle) |
| Charge an electric car | Configure the car, charge point, charging limits and efficiencies. Set a departure time and charge target, then follow the session in EV charging. For eligible Dutch installations, include your estimated net ERE credit. [Set up EV charging](docs/users/appliances.md#prepare-ev-charging) |
| Manage heating or hot water | Use weather-sensitive device forecasts and configure supported thermal applications. For a controllable thermal store, plan heating within its configured temperature, power and readiness limits. [Configure thermal applications](docs/users/appliances.md#configure-thermal-applications) |

[![Appliance planning shows a learned dishwasher energy estimate, a finish-by time and the Appliance is ready action.](docs/assets/appliance-request.png)](docs/assets/appliance-request.png)

## Use the rates from your contract

Set dated buy and sell formulas, including negative prices and conditional export bonuses. A bonus can depend on the spot price, eligible hours, a volume limit or restrictions on exporting battery energy. The chart and tooltip show the underlying rates and the applicable adjustments for the selected quarter. Supplier examples illustrate configurable formulas. Compare them with your own terms. [Configure your contract](docs/users/contract.md) · [See the bonus and ERE tooltip](docs/users/read-your-plan.md#read-the-energy-balance)

[![Contract settings show a saved Budget Energie-style bonus rule with a paid-hours schedule, an annual 5,000 kWh allowance and battery-export protection.](docs/assets/contract-rule.png)](docs/assets/contract-rule.png)

## Read the plan and verify the response

Above the Optimizer, OEP explains the current battery instruction. In this example, the battery charges at a lower import price than at its next planned discharge. The two badges distinguish whether Home Assistant received the plan and whether a fresh battery reading matches the target. Installation shows the same checks alongside the readings and their timestamps. [Read your plan](docs/users/read-your-plan.md) · [Understand the connection check](docs/users/installation.md#check-the-home-assistant-connection)

[![Planning explains why the battery charges now and shows separate badges for receipt and measured response.](docs/assets/planning-battery-decision.png)](docs/assets/planning-battery-decision.png)

The integration publishes targets, modes and permissions as virtual Home Assistant devices and entities. Your existing automations or local controllers decide how to act on those values and enforce equipment safety. [Use the virtual devices and sensors](docs/users/virtual-device-sensors.md)

## Compare forecasts and measured results

- **Forecast quality** compares retained household, solar and supported device forecasts with measurements. Check the coverage and the selected model before interpreting an error. [Understand the forecasts](docs/users/forecasts.md)
- **Appliance cycles** shows learned power profiles, individual cycles and recent activity. [Inspect learned cycles](docs/users/appliances.md#understand-learned-appliance-cycles)
- **Savings** compares recorded electricity costs with the same measured household and solar without the battery. Check the period and coverage before interpreting the result. Planning shows a separate expected benefit for the proposed plan. [Understand the Savings comparison](docs/users/savings.md)
- **Planning performance**, **Activity** and **Data storage** help you see when plans are produced, inspect events and check the size and health of retained data. [Planning performance](docs/users/planning-performance.md) · [Activity](docs/users/activity.md) · [Data storage](docs/users/data-storage.md)

[![Forecast quality compares the original household demand forecast with measured consumption and states how many hours were covered.](docs/assets/forecast-quality.png)](docs/assets/forecast-quality.png)

## Install in Home Assistant

Use Home Assistant OS on AMD64 with Home Assistant Core 2026.11.0 or newer. The Home Assistant integration is installed through the built-in Marketplace and the matching planner through the Home Assistant app store. Both use a published, tested release. [Check available releases](https://github.com/patrickvorgers/open-energy-planner/releases) · [Follow the installation guide](docs/users/install.md)

While you wait for a stable release, use the standalone demo to explore synthetic equipment and data. After installing, review the detected installation, add your contract and open **Energy > Planning**. [Try the demo](docs/users/demo.md) · [Make your first plan](docs/users/first-plan.md)

[Full user guide](https://patrickvorgers.github.io/open-energy-planner/) · [Developer guide](docs/development/README.md) · [Report an issue](https://github.com/patrickvorgers/open-energy-planner/issues)
