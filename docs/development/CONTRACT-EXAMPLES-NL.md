# Dutch contract formulas and bonus building blocks

This catalogue explains how Dutch-style contract components map to the [implemented formula language](CONTRACT-PRICES.md). It separates runnable price arithmetic from the separate [implemented bonus rules and counters](BONUS-RULES.md). Documentation remains in English. The examples concern Netherlands contracts.

All amounts below are EUR/kWh unless explicitly stated otherwise. `market` is the bare wholesale price already converted from EUR/MWh by the source adapter. Use decimal points. Tax/fee figures in generic examples are illustrative inputs, not maintained Dutch tax rates or supplier quotes. Check the applicable contract and effective dates before applying real settings.

## Supported contract scope

Base import/export formulas and bonuses are separate components. The user explicitly removed permitted-energy-route selection from bonus configuration. Configured bonus rules use total grid export. They do not distinguish direct solar export from battery export. Price/time conditions and chronological period counters remain required. This is a product simplification, not a change to the published supplier terms described below. Source-dependent exclusions therefore remain outside exact supplier coverage. Physical routing for energy balances and losses is unchanged.

## What can be configured now?

| Building block | Available input/syntax | Example | Status |
|---|---|---|---|
| Wholesale price | `market` | `market` | Implemented |
| Fixed per-kWh surcharge or deduction | Numeric literal and `+` / `-` | `market + 0.02` | Implemented |
| Percentage or tax multiplier | `*`, parentheses | `(market + 0.02 + 0.10) * 1.21` | Implemented. Constants are user-entered |
| Unit/rate arithmetic | `/` | `market / 2` | Implemented. `market` itself is already per kWh |
| Separate import/export terms | `import_formula`, `export_formula` | Import includes tax. Export has a different deduction | Implemented |
| Nonnegative price floor | `max` | `max(market, 0)` | Implemented. Only when the contract actually guarantees that floor |
| Price ceiling or bounded rate | `min`, nested `max` | `min(max(market, 0), 0.30)` | Implemented price bound, not a kWh or monetary-period cap |
| Positive-price percentage component | `max` and arithmetic | `market + 0.5 * max(market, 0)` | Arithmetic implemented. Eligibility is separate |
| Absolute value / unary signs | `abs`, unary `+` / `-` | `abs(market)` | Implemented. Not a default bonus treatment |
| Dated rate or tax changes | Ordered half-open `effective_from` / `effective_until` periods | Separate rules before/after a specified instant | Implemented. Aware timestamps required |
| Repeated time window / daylight | Local-time or sunrise/sunset condition | Daytime-only bonus | Implemented as separate bonus window |
| Chronological energy cap | Counter, period definition and initial measured balance | First aggregate export volume within a contractual year | Implemented with confirmed counter seed |

Only `market` is a formula variable. Names such as `tax`, `vat`, `hour`, `pv_export`, `soc` or `remaining_bonus` are not accepted identifiers. Substitute confirmed numeric values into arithmetic expressions. Do not put pseudocode into the API. Operators/functions and their limits are specified in [the grammar](CONTRACT-PRICES.md#supported-formula-language).

## Runnable generic recipes

| Recipe | Runnable formula | Result at market -0.10 | Result at 0 | Result at +0.10 |
|---|---|---:|---:|---:|
| Import with 0.02 fee, 0.10 tax, then illustrative 21% VAT | `(market + 0.02 + 0.10) * 1.21` | 0.0242 | 0.1452 | 0.2662 |
| Export at wholesale price | `market` | -0.10 | 0 | 0.10 |
| Export with 0.02 deduction | `market - 0.02` | -0.12 | -0.02 | 0.08 |
| Export with unconditional 0.02 addition | `market + 0.02` | -0.08 | 0.02 | 0.12 |
| Export guaranteed never to cost money | `max(market - 0.02, 0)` | 0 | 0 | 0.08 |
| Export with illustrative 0.30 rate ceiling | `min(market, 0.30)` | -0.10 | 0 | 0.10 |
| Constant import price | `0.25` | 0.25 | 0.25 | 0.25 |

A negative export result is a cost, not zero revenue. Do not use `abs(market)` to hide it. A price floor changes the financial terms and must not be added merely because negative prices are inconvenient.

For a dated tax change, create adjacent contract periods with different confirmed constants. For example, an illustrative import formula could change from `(market + 0.02 + 0.10) * 1.21` to `(market + 0.02 + 0.09) * 1.21` at `2027-01-01T00:00:00+01:00`. The timestamp and figures are an example, not a claim about enacted 2027 tax rates. The base model prices imported and exported energy separately.

## Reading the supplier examples

Each example first describes the public bonus, then maps it to OEP fields and
shows accepted bonus JSON. These are **configuration fragments**, not complete
API requests: put `export_formula` in the applicable base-price period and
`bonuses` at the contract root. Supply contract identity, import formula, base
period dates and `expected_version` as described in [contract settings](CONTRACT-PRICES.md#configuration-api).

Zonneplan's revised terms apply from 1 January 2027. NextEnergy's effective date
illustrates the customer's configuration. Budget's example starts on its stated
1 January 2027 launch date. Always retain the customer's actual contract start.
The supplier examples are alternatives, not rewards to enable together on one contract.

## Zonneplan Zonnebonus

### From 1 January 2027

Zonneplan continues to pay the quarter-hour market price for export. The purchase-fee
refund and the extra 10% now share one allowance of 7,500 kWh per calendar year and
apply during De Bilt daylight hours. Only the 10% part requires a positive market
price plus purchase fee. Zonneplan excludes export from its own home battery. No
separate export charge is included. [Product terms changes](https://www.zonneplan.nl/energie/wijzigingen-in-onze-productvoorwaarden-2027)
and [Zonnebonus details](https://www.zonneplan.nl/energie/zonnebonus).

### Translation into OEP rules

| Component | OEP configuration |
|---|---|
| Price rule starts | 1 January 2027. Retain the original supplier contract start |
| Import price | `(market + 0.088) * 1.21 + 0.02` |
| Base export price | `market` |
| Separate bonus rate | `0.02 + 0.10 * max(market + 0.02, 0)` |
| Price condition | Disabled. The formula applies the positive-price test to the percentage alone |
| Paid window | Daylight. Choose **Change location** and select **De Bilt** |
| Annual cap | 7,500 kWh shared by both components |
| Battery protection | Enabled |
| Annual reset | Calendar year (1 January, Europe/Amsterdam in this example) |

The [corrected 2027 tax table](https://www.rijksfinancien.nl/sites/default/files/bestanden/belastingplan-2027/pakket-belastingplan-2027/Fiscale-sleuteltabel-2027-incl-correctie-tarieven-energiebelasting-zelfstandigenaftrek.pdf)
lists 0.0880 EUR/kWh before VAT for the first 10,000 kWh per year. That is about
0.1065 EUR/kWh including VAT. The example applies VAT once and uses the example purchase fee of 0.02 EUR/kWh including VAT.
At a market price of 0.10 EUR/kWh, the import price is 0.24748 EUR/kWh before display
rounding. The annual tax reduction of EUR 628.69 and local network charges stay
outside the marginal rates. The example uses the gross import tariff from 2027,
when netting ends. Keep the previous dated rule for terms through 2026.

```json
{
  "import_formula": "(market + 0.088) * 1.21 + 0.02",
  "export_formula": "market",
  "bonuses": [{
    "rule_id": "zonneplan-zonnebonus",
    "effective_from": "2027-01-01T00:00:00+01:00",
    "rate_formula": "0.02 + 0.10 * max(market + 0.02, 0)",
    "cap_kwh": 7500,
    "prevent_battery_export": true,
    "timezone": "Europe/Amsterdam",
    "reset_month": 1,
    "reset_day": 1,
    "window": "daylight",
    "daylight_location": {
      "name": "De Bilt",
      "region": "Utrecht",
      "country": "NL",
      "latitude": 52.11,
      "longitude": 5.18056,
      "timezone": "Europe/Amsterdam"
    }
  }]
}
```

### Worked calculation

Assume one exported kWh in daylight with at least one kWh of remaining quota:

| Market | Base income | Separate bonus income | Total income |
|---:|---:|---:|---:|
| -0.03 | -0.03 | 0.02 | -0.01 |
| -0.02 | -0.02 | 0.02 | 0 |
| -0.01 | -0.01 | 0.021 | 0.011 |
| 0 | 0 | 0.022 | 0.022 |
| 0.06 | 0.06 | 0.028 | 0.088 |

At night or after the cap, the last row earns 0.06 EUR. With just 0.2 kWh of
quota left, the same export earns `0.2 * 0.028 = 0.0056` bonus plus 0.06 EUR base income.

### Exactness boundary

This example models marginal contract rates and leaves Zonneplan's minimum
quarter-hour compensation and monthly settlement floor outside the calculation.
OEP counts all grid export towards the cap. The example uses the selected De Bilt
reference for daylight. Its battery protection applies to every battery in the plan. Actual
enforcement belongs to the inverter or HA automation. Use the signed contract
and supplier settlement for billing.

### Home battery energy tax correction

The example uses the gross import tariff. A separate supplier correction may
apply to electricity imported from the grid, stored in a home battery and
later exported. A flat export bonus would also credit unrelated exports,
including solar generation.
[Zonneplan method](https://www.zonneplan.nl/thuisbatterij/zonneplan-methode).

OEP could support this correction using Home Assistant quarter-hour history
for grid import and export and battery charge and discharge. Check that the
meter boundaries and data quality match the supplier's requirements. Use measured
history to estimate the correction and establish the eligible starting stock
for planning. The supplier performs the official settlement.

Implementation is deferred until the supplier's calculation rules and enough
worked settlement examples are available to verify them. Confirm how the rules
treat mixed solar and grid charging, battery losses, missing intervals and
settlement period boundaries. Validate the estimate in Savings against those
examples before using the correction to optimize future plans.

## NextEnergy Zonnebonus

### What the bonus means

Public explanation and FAQ checked on **24 October 2026**: the bonus adds 50% of a positive
wholesale price for export between 06:00 and 22:00, up to 6,000 kWh per contract year.
Stored energy subsequently exported from a home battery is excluded. Existing
customers must activate the applicable bonus contract. Source:
[NextEnergy's explanation](https://www.nextenergy.nl/zonnebonus).

### Translation into OEP rules

| Component | OEP configuration |
|---|---|
| Base export price | `export_formula: market` in this illustration. Use the actual signed base tariff |
| Separate bonus rate | `rate_formula: 0.50 * market` |
| Positive wholesale price | `price_condition`: expression `market`, operator `greater_than`, threshold `"0"` |
| Local payment window | `window: clock`, `start_time: 06:00`, `end_time: 22:00` |
| Annual cap | `cap_kwh: 6000` |
| Reset anchor | Contract anniversary: use that price rule's Contract starts date |
| Activation | Customer's actual bonus-contract `effective_from` |

**Period assumption in the JSON below:** the illustrated contract starts on January 1. The [NextEnergy FAQ](https://www.nextenergy.nl/veelgestelde-vragen/ik-ben-al-klant-bij-nextenergy-hoe-krijg-ik-de-zonnebonus) explicitly says per contract year. The UI derives the anniversary from that price rule's Contract starts date. Replace the example dates with the actual customer's start. OEP uses local time with an inclusive start and exclusive end. The
supplier's precise endpoint and timezone semantics also require confirmation.

```json
{
  "export_formula": "market",
  "bonuses": [{
    "rule_id": "nextenergy-zonnebonus",
    "effective_from": "2027-01-01T00:00:00+01:00",
    "rate_formula": "0.50 * market",
    "price_condition": {"expression": "market", "operator": "greater_than", "threshold": "0"},
    "cap_kwh": 6000,
    "timezone": "Europe/Amsterdam",
    "reset_month": 1,
    "reset_day": 1,
    "window": "clock",
    "start_time": "06:00",
    "end_time": "22:00"
  }]
}
```

### Worked calculation

Assume one exported kWh inside the configured window and sufficient quota:

| Market | Base income | Separate bonus income | Total income |
|---:|---:|---:|---:|
| -0.03 | -0.03 | 0 | -0.03 |
| 0 | 0 | 0 | 0 |
| 0.06 | 0.06 | 0.03 | 0.09 |

Outside the window or after the cap, the last row earns 0.06. With only 0.2 kWh
quota remaining it earns `0.06 + 0.2 * 0.03 = 0.066`. Multiplying every market
price by 1.5 would wrongly increase the negative-price charge.

### Exactness boundary

OEP does not distinguish stored exports from direct solar exports, so it cannot
enforce NextEnergy's battery exclusion. Its all-export counter is also not a
verified interpretation of the supplier's cap. Confirm the signed period,
counter and tax/VAT terms before actual use. The fragment does not claim exact
supplier settlement where those conditions differ. Source:
[NextEnergy terms index](https://www.nextenergy.nl/meer-info/voorwaarden).

## Budget Energie ZonneBonus

### What the bonus means

The [Budget Thuis action terms dated 20 October 2026](https://www.budgetthuis.nl/docs/Actievoorwaarden_ZonneBonus.pdf),
checked on **17 November 2026**, describe a bonus from 1 January 2027. It adds
30.0% of a positive wholesale price, with that price capped at EUR 0.20/kWh for
the bonus calculation. The extra rate therefore cannot exceed EUR 0.06/kWh.
The allowance is 5,000 kWh per supply year. Payment uses a different daytime
window each month. Battery use to obtain more bonus is prohibited.

### Translation into OEP rules

| Component | OEP configuration |
|---|---|
| Base export price | `export_formula: market` |
| Separate bonus rate | `rate_formula: 0.30 * min(max(market, 0), 0.20)` |
| Nonpositive wholesale price | The formula returns zero. No separate price condition is needed |
| Payment window | `window: monthly_schedule`, using all twelve ranges below |
| Annual allowance | `cap_kwh: 5000` |
| Annual reset | **Contract anniversary**, derived from **Contract starts** |
| Battery protection | `prevent_battery_export: true` |
| Import formula | Copy the signed tariff. The bonus terms do not define an import tariff |

The app's **Bonus examples > Budget Energie** panel describes these same fields.
Use local hours in the Home Assistant installation timezone. OEP includes the
start and excludes the end of each window.

| Month | Start | End |
|---|---|---|
| January | 09:00 | 17:00 |
| February | 08:00 | 18:00 |
| March | 07:00 | 19:00 |
| April | 07:00 | 21:00 |
| May | 06:00 | 21:00 |
| June | 05:00 | 22:00 |
| July | 06:00 | 22:00 |
| August | 06:00 | 21:00 |
| September | 07:00 | 20:00 |
| October | 08:00 | 19:00 |
| November | 08:00 | 17:00 |
| December | 09:00 | 17:00 |

For example, keep **Contract starts** at 1 June 2026 and add a price rule
starting on 1 January 2027 with the bonus enabled. The earlier June rule has no
bonus. The first bonus allowance covers 1 January to 1 June 2027. Export before
January is excluded. The next allowance starts on 1 June 2027 and ends on
1 June 2028. A later price-rule revision does not restart consumed allowance.

This fragment belongs to that January rule. Its June reset comes from the
original contract start. Include the earlier base-price period and complete
request fields described above when reproducing the two-rule example.

```json
{
  "export_formula": "market",
  "bonuses": [{
    "rule_id": "budget-zonnebonus",
    "effective_from": "2027-01-01T00:00:00+01:00",
    "rate_formula": "0.30 * min(max(market, 0), 0.20)",
    "price_condition": null,
    "cap_kwh": 5000,
    "timezone": "Europe/Amsterdam",
    "reset_month": 6,
    "reset_day": 1,
    "prevent_battery_export": true,
    "window": "monthly_schedule",
    "monthly_schedule": [
      {"start_time": "09:00", "end_time": "17:00"},
      {"start_time": "08:00", "end_time": "18:00"},
      {"start_time": "07:00", "end_time": "19:00"},
      {"start_time": "07:00", "end_time": "21:00"},
      {"start_time": "06:00", "end_time": "21:00"},
      {"start_time": "05:00", "end_time": "22:00"},
      {"start_time": "06:00", "end_time": "22:00"},
      {"start_time": "06:00", "end_time": "21:00"},
      {"start_time": "07:00", "end_time": "20:00"},
      {"start_time": "08:00", "end_time": "19:00"},
      {"start_time": "08:00", "end_time": "17:00"},
      {"start_time": "09:00", "end_time": "17:00"}
    ]
  }]
}
```

### Worked calculation

Assume one exported kWh during that month's paid window with allowance remaining:

| Market | Base income | Separate bonus income | Total income |
|---:|---:|---:|---:|
| -0.10 | -0.10 | 0.00 | -0.10 |
| 0.00 | 0.00 | 0.00 | 0.00 |
| 0.10 | 0.10 | 0.03 | 0.13 |
| 0.20 | 0.20 | 0.06 | 0.26 |
| 0.25 | 0.25 | 0.06 | 0.31 |

Outside the paid window or after the allowance is exhausted, only base income
remains. If 0.2 kWh remains and the market price is EUR 0.25/kWh, one exported
kWh earns `0.25 + 0.2 * 0.06 = 0.262` EUR before display rounding. Keep the bonus
outside the base export formula so that it is not paid twice or outside its
conditions.

### Exactness boundary

OEP advances its allowance with all grid export, including unpaid hours and
battery export. It does not identify direct solar export. Battery protection
prevents planned battery discharge alongside grid export during paid windows
while allowance remains at the interval start. It allows discharge for residual
local demand. It does not enforce physical equipment behavior or reproduce
supplier source exclusions. See [battery-export protection](BONUS-RULES.md).

Budget settles on the annual or final bill and can change or end the action.
OEP does not reproduce supplier estimates for missing meter data or guarantee
settlement. Confirm eligibility, current signed terms and the tax/VAT basis.

## Starting counters and later rule changes

All examples require a confirmed seed for the corresponding `rule_id` and active
period, tied to the same cumulative HA grid-export sensor. If period exports were
1,200 kWh when that meter read 4,500 kWh, a current reading of 4,700 means 1,400
kWh has been counted. Candidate plans never update that actual counter. See the
[counter request example](BONUS-RULES.md#actual-counters-versus-candidate-plans).
The normal HA history adapter automatically derives missing starting volumes by summing all configured grid-export sensors when coverage is complete. Only missing/incomplete evidence needs a confirmed starting volume.

For changed bonus terms, add a newer version with the **same** `rule_id` and the
new `effective_from`, rate and/or cap. Keep the period definition unchanged.
The newest applicable version wins without resetting consumed quota. Earlier
plans retain their original rules and expectations.

## How the bonus blocks combine

The following is a synthetic numerical example, not supplier wording. Suppose a bonus counter has a 100-kWh limit, starts at 98 kWh, and the next eligible aggregate grid export is 5 kWh. In the implemented aggregate-export model, only 2 kWh receive the extra rate. The remaining 3 kWh retain base compensation. At an extra rate of 0.03, bonus revenue is 0.06. `min(market, 100)` cannot express this: a price and an energy cap have different units.

Counter advancement is separate from the payment gate: all aggregate grid export advances the counter. A supplier whose terms count only selected volumes is not represented exactly by this model. Process volumes in chronological order. The solver cannot reserve remaining bonus quota for a later, more lucrative interval when the contract credits earlier exports first. Each reference/optimized scenario has its own evolving counter after an equal, historically determined starting balance. Replanning does not consume the actual measured counter.

| Separate block | Required meaning | Why a scalar price formula is insufficient |
|---|---|---|
| Eligibility conditions | Price sign, active contract and time/daylight | `market` alone has no clock |
| Period | Explicit calendar/contract year, timezone and reset instant | Dated rate periods do not maintain counters |
| Counter seed | Automatically derived from complete HA history, or explicitly confirmed when evidence is missing or incomplete | Starting every candidate with an unused budget overstates benefit |
| Chronological cap | Split interval energy when remaining eligible volume runs out | A global free allocation to any profitable interval changes contract meaning |
| Independent settlement evaluation | Recompute rates, eligibility, credited volume and revenue from plain flows | A native solver expression is not an independent financial check |

These are implemented generic building blocks under PRICE-06–11. See the [accepted JSON schema](BONUS-RULES.md#configuration). Supported supplier terms should populate those blocks. Provider-specific branches must not leak into the planner. Source-dependent export exclusions are not among those configurable blocks after the scope decision. Expose unsupported supplier exclusions explicitly rather than claiming a complete supplier preset.


The formula kernels above combine base and extra amounts only to explain arithmetic. In production configuration the base export rate and the extra bonus rate remain separate. Display and independently evaluate base export income and bonus income separately. The simplified total-grid-export assumption must not be hidden when comparing results with a supplier settlement that excludes selected sources.


Chronological counters enforce bonus budgets and caps. Dated base-price and bonus-rule versions support contract changes.
