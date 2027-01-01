# External input refresh and expiry

## Design decision

Refresh independently of planning. For data with a hard expiry and an upstream
source that OEP can safely poll, reserve up to one hour to recover before expiry.
For shorter-lived inputs reserve up to half their admitted lifetime. A source
whose run expires at 13:00 and admits a full hour of overlap can first be checked
at 12:00, then at 12:10, 12:20, 12:30, 12:40 and 12:50 if it has no usable
replacement. The ordinary refresh can run earlier. Respect provider publication
times, transport limits and rate-limit backoff. An HTTP rate-limit response keeps
the ordinary failure cadence.

For market-price forecasts, keep a separate regular interval per configured
market and source. An accepted first receipt anchors that interval. For legacy
caches, the first refresh uses the receipt already retained. Retries can replace
prices, but do not move the anchor. An app restart restores the anchor and can
recover sooner when the current forecast is close to expiry. A currently usable
fallback source does not suppress early refresh while the contract admits market
forecasts for planning.

For example, an EPEX response accepted at 15:00 is usable as current input until
03:00. The next regular call remains 23:00. A failed call at 23:00 followed by a
successful retry at 00:10 admits new prices until 12:10, and the next regular call
remains 07:00 even after a restart.

Keep the provider's model issue time separate from OEP's receipt time. An
unchanged run does not renew its original freshness deadline. Provider-specific
receipt limits apply when the model issue time is unavailable.

Market prices distinguish three cases per delivery interval. Final published
prices rank first. Current forecasts rank next, including valid alternatives to
an expired preferred source. Previously accepted market forecasts may fill the
remaining command-horizon gaps for up to 24 hours after their original expiry.
Beyond that horizon, optional terminal battery valuation uses a contiguous
prefix of current prices. If that prefix is empty, the normal trailing-window
proxy applies. Original timestamps and price references remain intact. Historical valuation and price
quality comparisons still exclude expired input. If none of these options covers
the horizon, shorten it at the first missing price. A gap at the start blocks
a new plan. Home Assistant script rates and physical inputs keep their own
validity rules. Previously accepted commands retain their own execution window
and direct revocation rules.

Log individual failures and their next attempts in Activity and technical logs.
Planning excludes prices likely to expire before publication using a recent
comparable calculation duration, with a 30-second startup minimum. Activity
records when the published plan left out near-expiry prices. Publication reuses
the calculation's original price cutoff and still checks the actual input deadline.
When a price or forecast deadline prevents publication and a previously accepted
plan is still active, give recovery up to ten minutes before showing the planning
notification. Show the real blocker immediately when no current plan is
available. Required live measurements, device unavailability and topology or
authority changes retain their direct checks.

The runtime keeps a common comparison round every 12 hours. Independent retries
never manufacture pairs from cached prices. When an effective Home Assistant script supplies the contract rates, external market forecasts continue comparison polling without planning recovery retries. With a
gap to fill, retries continue after expiry. An HTTP rate limit uses the existing
30-minute recovery cadence. An individual source gets a non-blocking warning
after 24 hours without a current forecast. When planning can use older prices, the
notice identifies their sources. An unused source cannot change a plan's price
version or its deadline.

## Source inventory

| Source | Appropriate refresh and recovery |
|---|---|
| Energy Price Forecast EU | Six hours from the model issue time, when known. Reserve the final hour for recovery. Without the issue time, the response expires one hour after generation. Overlap is then at most half an hour and can be shorter when the received response is already older. |
| Epex Predictor | Pull every eight hours. A usable response is current for twelve hours from receipt. The response has no model issue time. |
| Jeroen.nl | Twenty-seven hours from model issue. Poll around once per day for ongoing planning, with earlier recovery if its accepted run expires sooner. Healthy providers can also join the twice-daily comparison. |
| Nord Pool published day-ahead prices, through Home Assistant or directly | Request tomorrow's published prices at the market publication time, well before its delivery day begins. Retry missing days every ten minutes after their expected publication. Respect longer provider-directed backoff and keep the post-publication correction check. Final delivery prices have no forecast receipt expiry. Existing forecast fallback covers delivery intervals where final prices are absent. |
| Open-Meteo live ECMWF IFS metadata and forecasts | Refresh the admitted run in advance. Keep usable weather through failed and empty replies. Only a genuinely new applicable run can move its model deadline. PVWatts and demand use the same weather source. |
| Forecast.Solar, Solcast Solar and Open-Meteo Solar Forecast via Home Assistant Energy | The upstream HA integration owns its requests and quota. OEP reads the cache on provider events and on its existing five-minute cadence. A temporary coordinator failure can reuse a previously observed receipt from the same active configuration and coordinator until its original two-hour age limit. Discard elapsed history outside the receiver window and keep the original receipt time. Use the existing PVWatts fallback when applicable. |
| Open-Meteo historical temperatures, original-run backfill and satellite irradiance | These are bounded date or run requests. Keep their existing availability delays, caches and independent backoff. They do not have a live control deadline and should not be downloaded repeatedly to extend one. |
| Effective tariffs from a configured Home Assistant script | The script-rate route requests replacement rates every five minutes during input refresh. It retains accepted rates for up to fifteen minutes and only within their declared delivery coverage. Keep the existing request timeout and exact script/currency binding. |
| Home Assistant live readings, Energy discovery and Recorder statistics | Live control readings must meet their own freshness and safety checks. Discovery retries and Recorder backfill retain their own lifecycle. A genuine disconnection or changed binding must not be masked as a forecast refresh. |
| Location search, installation discovery and Supervisor requests | These are user-initiated lookups or local lifecycle requests. They have no rolling planning-data deadline. |

Upstream references include the
[Home Assistant Nord Pool integration](https://www.home-assistant.io/integrations/nordpool),
[Open-Meteo's original run schedule](https://open-meteo.com/en/docs/single-runs-api),
[Open-Meteo API rate limits](https://github.com/open-meteo/open-meteo/blob/main/docs/api-rate-limiting.md),
[Energy Price Forecast EU's integration documentation](https://energypriceforecast.eu/en/home-assistant-electricity-price-co2-forecast/),
[EpexPredictor fair use](https://github.com/b3nn0/EpexPredictor#public-api),
[Jeroen.nl's public limits](https://jeroen.nl/api-voorwaarden),
[Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar) and
[Solcast's update FAQ](https://github.com/BJReplay/ha-solcast-solar/blob/main/FAQ.md).

See [price inputs](PRICE-INPUTS.md), [price forecast selection](PRICE-FORECAST-SELECTION.md)
and [solar forecasting](SOLAR-FORECASTING.md) for the source-specific guarantees.
