# Contract and prices

Your contract translates market prices into what grid imports cost and exports earn. Price sources supply market evidence. Configure both before interpreting expected costs. This guide describes OEP's supported marginal electricity calculation, not a complete supplier invoice.

## Keep three quantities separate

| Quantity | Meaning | Where to inspect it |
|---|---|---|
| Market price | Published or forecast electricity price before your contract formula | **Planning > Price inputs** |
| Effective import/export rate | Market price evaluated through the applicable dated formula | **Settings > Contract** and the price charts |
| Optional extra export bonus | Additional qualifying revenue with its own conditions and allowance | Contract bonus settings and **Bonus budget** |

Negative prices are valid inputs. An effective export rate can be negative, meaning export costs money for that interval. A favourable import price does not permit fictitious household consumption or charging beyond physical limits.

The **Market area** in **Settings > Contract** selects the electricity market
for the connection. The Home Assistant country prefills it when only one market
area is possible. For countries with multiple market areas, choose the
connection's market area from the list. If Home Assistant has no country, set it
in Home Assistant general settings before editing the contract.

## Review the effective price rule

1. Open **Settings > Contract** and select the intended rule.
2. Check its start date and whether it is active, scheduled or superseded.
3. Choose **Edit price rule** to change it, or **Add price rule** to create a dated replacement.
4. Enter import and base-export formulas using the supported formula help. Check their units and what is already included.
5. The app checks rates automatically after a change. Inspect the examples at negative, zero and positive market prices. If the check times out or the service is temporarily unavailable, choose **Retry rate check**.
6. Save the contract and wait for confirmation.

Give a price rule an optional name of up to 80 characters, such as **Winter 2027**. The rule selector shows the name alongside the start date and status. Clear the name to return to the default **Price rule** label. The name is for recognition and has no effect on rates or planning decisions. Older app versions can still read the tariffs after a rollback and use the standard unnamed label.

If the rate check identifies a price rule or bonus rule, correct the indicated field. Rule numbers in validation messages count from the oldest rule in the submitted list. Choose **Cancel** to close the editor and select another saved rule, including after restoring the original values.

To reuse a rule for a new year, select it and choose **More price rule actions > Duplicate price rule**. Confirm to open a draft with the same optional name, supplier start, import and export formulas, and optional export bonus settings. The default is 1 January of the year after the latest saved rule starts, even when you copy an older rule. Adjust the date and any changed terms, check the rate examples, then choose **Save contract** to apply them.

[![A saved January 2027 bonus rule with separate base export and bonus formulas, monthly hours, annual allowance and battery-export protection.](../assets/contract-rule.png)](../assets/contract-rule.png)

*This synthetic Budget Energie-style example enables the export bonus. Read the saved extra rate, monthly paid-window choice, 5,000-kWh cap, contract-anniversary reset and battery-export protection alongside the rate examples. The bonus is separate from the base export formula. The import formula is illustrative, not a supplier tariff.*

The January 2027 rule is scheduled before its start date. An inactive current
bonus budget at that point does not mean the selected future rule has no bonus.
The [phone screenshot](../assets/contract-rule-mobile.png) shows the same saved
rule and rate examples in the single-column layout.

OEP's [formula reference](../development/CONTRACT-PRICES.md#supported-formula-language) defines the actual supported syntax. Use [the worked Dutch contract examples](../development/CONTRACT-EXAMPLES-NL.md) to understand building blocks, then check them against your own contract. Price rule examples and Bonus examples both include Zonneplan, NextEnergy and Budget Energie. Example settings follow the editor order. Wider screens show two groups with vertically stacked settings, while phones keep one column. Price conditions, annual reset and paid hours stay together. Budget Energie shows its monthly hours directly below Paid window. Opening an example does not change saved terms. Do not assume that annual netting, tax refunds, subscriptions or investment costs are included.

The Home Assistant timezone governs calendar dates. A future rule does not rewrite the original prices saved with an older plan.

## Add a bonus only when your contract requires it

Keep the base export formula and extra bonus separate. Review qualifying price conditions, allowed hours, annual volume cap and reset date. The **Bonus budget** panel shows the remaining allowance, used volume and opening evidence.

The **Include export bonus** switch and all bonus controls share one bordered panel.
The price condition, battery export protection, annual reset and paid window belong
to that bonus. Base import and export formulas remain outside the panel.
The information button beside **Prevent battery export during paid window** explains the planning restriction. All three supplier examples enable it. The Zonneplan example assumes the described battery-export exclusion applies. This restriction covers all batteries, so check that assumption against your own terms. Opening an example never changes your saved setting.

Saving a contract immediately rechecks planning prerequisites and requests the current price setup without waiting for its periodic refresh. When the required inputs are ready, planning starts automatically. Missing inputs remain explicit blockers. The saved bonus budget refreshes immediately, including after the first save, and updates automatically while its Home Assistant history is arriving.

If a background readiness check temporarily fails, it remains pending and retries on the normal price-check schedule. You do not need to save again or open Planning to trigger recovery.

Home Assistant history normally establishes the opening volume. If complete history is missing, use manual confirmation only when the panel offers that recovery. Confirm the amount against the displayed **Opening as of** measurement date. Do not enter today's estimate against an older baseline.

Planned export does not consume the measured annual allowance. OEP evaluates proposed scenarios with separate counters. Changing a rule does not reset actual exported energy or create a new allowance automatically.

### Battery export protection

Enable **Prevent battery export during paid window** when your terms prohibit
using a battery to increase the bonus. During those hours, the planner allows
batteries to cover residual local demand but prevents discharge while the
installation exports. The restriction applies to all installation batteries,
while bonus allowance remains at the start of the planning interval, even at a
zero bonus rate. Once export exhausts the allowance, battery export is allowed
from the next interval. An annual reset or increased cap restores protection.
Your inverter or Home Assistant automation must enforce the same rule using
live measurements. This setting plans the restriction. It does not configure
or verify your physical equipment.

### Budget Energie example

Open **Bonus examples > Budget Energie** for the terms dated 20 October 2026.
Use `market` as the base export formula and
`0.30 * min(max(market, 0), 0.20)` as the separate extra rate. The twelve monthly
clock windows, 5,000 kWh allowance and battery restriction are listed there.
Copy your import formula from your signed terms. No 2027 import tariff is assumed.
At a market price of EUR 0.10/kWh, an eligible kWh earns EUR 0.10 base export
income and EUR 0.03 bonus. At EUR 0.25/kWh, the bonus is capped at EUR 0.06.
The preview tests only the rate and price condition. Actual payment also needs
an eligible paid hour and remaining allowance. See the [complete worked example](../development/CONTRACT-EXAMPLES-NL.md#budget-energie-zonnebonus).

For a contract that started on 1 June 2026, keep that **Contract starts** date
and add a price rule starting on 1 January 2027 with the bonus enabled.
The June rule has no bonus. Choose **Contract anniversary** for the annual reset.
The first allowance runs from 1 January to 1 June 2027. The next runs until
1 June 2028. Later versions within the same contract do not reset used volume.
There is no separate date for counting exports. The first bonus date starts it.
Check eligibility and subsequent supplier changes against your own terms.

## Inspect price sources

Open **Settings > Installation > Price sources**. Review source availability and the selected preference for each forecast lead bucket. **Automatic** is a source-selection choice. It does not mean a price forecast is guaranteed correct.

Published prices and forecast prices remain separate. On charts, solid and dotted segments identify the distinction. A source's current status is not proof that its prices cover the whole requested horizon. Missing coverage can shorten or block a plan rather than becoming zero-priced electricity.

If a preferred provider is unavailable, inspect the actual source and fallback shown by the screen. Provider fetching, screen refreshing and planning have separate schedules. Repeatedly refreshing the browser does not bypass provider access limits.

## Check the result

Return to **Planning**. **Price inputs** shows the original prices of the selected latest or historical plan. New market data and saved contract changes do not overwrite those frozen inputs. When no plan is available, the same graph is labelled **Current tariff preview** and uses current cached prices and saved rules. Contract repricing can evaluate the old flows under changed terms, but it does not make that old plan optimal under those terms.

**Next:** [Understand forecasts](forecasts.md), then [read your plan](read-your-plan.md).
## Use a Home Assistant script for tariff rates

A script can supply local supplier rates outside the built-in market coverage,
including Octopus Energy in the UK. Use the country and currency under
**Settings > System > General** in Home Assistant. OEP uses that currency for
script rates and shows it under **Your contract**. Built-in sources use the
Home Assistant currency when supported, otherwise they use EUR.

Open **Settings > Contract > Edit price rule** and set **Tariff source** to
**Home Assistant script**. Choose a script from the connected installation.
Download a starting point for [fixed night and day tariffs](../assets/oep-night-and-day-tariffs.yaml){:download}
or [Octopus Energy UK](../assets/oep-octopus-uk-tariffs.yaml){:download}.

**Rule name** stays at the top. When editing a saved rule, OEP hides the
effective dates, market formulas, export-bonus controls and current bonus
budget for this source. **Add price rule** still asks for the new rule's dates.
Select **Test script** and check the returned import and export rates in the
preview. Select **Save contract** to use the script for new plans. The choice
applies across the dated price rules in that contract.

The script receives an ordered list named `slots` with an ISO 8601 `start` and
`end` for each requested quarter. Each timestamp includes its UTC offset. Return
a mapping with a `prices` list. Keep the requested timestamps and offsets.
Each price row contains both `import` and `export` as numbers.

```yaml
prices:
  - start: "2027-01-08T05:30:00+00:00"
    end: "2027-01-08T05:45:00+00:00"
    import: 0.18
    export: 0.08
available_until: "2027-01-08T05:45:00+00:00"
```

Include `available_until` only when the provider publishes a shorter horizon.
Set it to the last covered requested slot end. Return every requested quarter
from the start through that boundary, without gaps or duplicates. For full
coverage, omit `available_until`.

OEP reads the currency from Home Assistant. The script only needs to return
the final amounts per kWh in that currency, including applicable taxes, VAT
and per-kWh surcharges. A negative import rate pays for using electricity. A
negative export rate charges for returning it. Include any per-kWh export
premium that the script can model in the export rate. OEP suspends its separate
export bonus calculations and related planning restrictions while this source
is selected. Contracts that depend on a metered allowance or a battery-export
restriction should use OEP contract rules unless that requirement is handled
independently. Fixed monthly charges are outside these per-kWh rates.

OEP identifies a missing slot in the test result. It never substitutes spot
prices or extends the last rate. A gap within the advertised period prevents
the response from being used for planning. Historic plans retain their original tariff
evidence. Measured cash savings require historical effective prices, which
this forward-looking script connection does not collect.

### Example: fixed night and day tariffs

[Download the night and day tariff script](../assets/oep-night-and-day-tariffs.yaml){:download}.

In Home Assistant, open **Settings > Automations & scenes > Scripts**, create a
script and choose **Edit in YAML**. Paste the contents of the downloaded file.
The three rates are at the top. Replace them with your final contract rates.

To test the script in Home Assistant, call its named action under **Tools >
Actions** with sample slots as action data. For an installation in
`Europe/Amsterdam`, this winter example crosses the tariff change at 06:00.

```yaml
action: script.oep_night_and_day_tariffs
data:
  slots:
    - start: "2027-01-08T05:45:00+01:00"
      end: "2027-01-08T06:00:00+01:00"
    - start: "2027-01-08T06:00:00+01:00"
      end: "2027-01-08T06:15:00+01:00"
```

The expected import rates are €0.18 and €0.27, with €0.08 export in both
quarters. Then select the script in OEP and run **Test script** before saving.

To use another Home Assistant integration, call its price action once before
the loop or read its forecast attributes. Match each requested slot to the
price covering that instant, apply any per-kWh tax and supplier rules, and emit
the same response fields. If the underlying integration reports EUR/MWh,
divide by 1,000 before adding charges expressed in EUR/kWh. Preserve the
requested timestamps in the response. Leave an unavailable slot missing so
OEP can report it. Keep the script dedicated to reading and computing prices,
since OEP calls it during normal planning.
### Example: Octopus Energy UK

[Download the Octopus UK tariff script](../assets/oep-octopus-uk-tariffs.yaml){:download}.

This example reads the current-day and next-day electricity rate events from
the [Home Assistant Octopus Energy integration](https://bottlecapdave.github.io/HomeAssistant-OctopusEnergy/community/).
Enable the rate entities for import and export and replace the example entity
IDs at the top of the file. If your export tariff is fixed, set
`fixed_export_gbp_per_kwh` to its actual rate instead. Set it to `0` only if you
receive no payment for export.

Set the Home Assistant currency to **GBP** for this example. The script uses
the integration's VAT-inclusive values in GBP/kWh. A half-hour
rate covers both quarters within it. The script omits any quarter it cannot
match in full for both import and export. Octopus only publishes rates for a
limited period. The script reports the last quarter covered by both tariffs,
and OEP limits planning to that period. When Octopus publishes the next day,
the following refresh can extend the horizon. Missing quarters before the
reported end still block the response.
