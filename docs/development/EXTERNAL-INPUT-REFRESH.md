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

After a failed or empty refresh, keep the same accepted evidence until its
original deadline. Reading cached evidence again cannot extend that deadline.
Keep the provider's issue time distinct from OEP's receipt time. Use an admitted
alternative when the preferred source expires. Missing or expired evidence
cannot enter a newly published plan. Existing Home Assistant commands follow
their own execution window and direct revocation rules.

Log individual failures and their next attempts in Activity and technical logs.
When a price or forecast deadline prevents publication and a previously accepted
plan is still active, give recovery up to ten minutes before showing the planning
notification. Show the real blocker immediately when no current plan is
available. Required live measurements, device unavailability and topology or
authority changes retain their direct checks.

Healthy price comparison providers still contribute genuine observations from the same hourly polling round. Independent retries never manufacture comparison pairs from cached prices. These schedules indicate when a request becomes due. They do not guarantee that the provider has released new data by that time.

## Source inventory

| Source | Appropriate refresh and recovery |
|---|---|
| Energy Price Forecast EU | Six hours from the model issue time, when known. Reserve the final hour for recovery. Without the issue time, the response expires one hour after generation. Overlap is then at most half an hour and can be shorter when the received response is already older. |
| Epex Predictor | Two hours from receipt. The ordinary hourly refresh leaves one hour before expiry. |
| Jeroen.nl | Twenty-seven hours from model issue. Poll hourly as usual and reserve the last hour for recovery. |
| Nord Pool published day-ahead prices, through Home Assistant or directly | Request tomorrow's published prices at the market publication time, well before its delivery day begins. Keep 30-minute missing-day retries and the post-publication correction check. Final delivery prices have no forecast receipt expiry. Existing forecast fallback covers delivery intervals where final prices are absent. |
| Open-Meteo live ECMWF IFS metadata and forecasts | Refresh the admitted run in advance. Keep usable weather through failed and empty replies. Only a genuinely new applicable run can move its model deadline. PVWatts and demand use the same weather source. |
| Forecast.Solar, Solcast Solar and Open-Meteo Solar Forecast via Home Assistant Energy | The upstream HA integration owns its requests and quota. OEP reads the cache on provider events and on its existing five-minute cadence. A temporary coordinator failure can reuse a previously observed receipt from the same active configuration and coordinator until its original two-hour age limit. Use the existing PVWatts fallback when applicable. |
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
