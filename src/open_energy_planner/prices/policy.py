"""Named price-fetch and forecast-selection policy values, in explicit units."""

from datetime import timedelta
from math import ceil

from ..planning_policy import PRICE_COVERAGE_HOURS

MIN_RELATIVE_MAE_IMPROVEMENT = 0.10
MIN_ABSOLUTE_MAE_IMPROVEMENT_EUR_PER_KWH = 0.001
REQUIRED_CONSECUTIVE_ASSESSMENTS = 3
MAE_WINDOW_DAYS = 30
MIN_SETTLED_DAYS = 7
MIN_MATCHED_HOURS = 168
LEAD_BUCKET_HOURS = 24
LEAD_BUCKET_COUNT = ceil(PRICE_COVERAGE_HOURS / LEAD_BUCKET_HOURS)
FORECAST_REFRESH_INTERVAL_HOURS = 1
FORECAST_COMPARISON_HOURS = 12
FORECAST_REFRESH_PERIODS = {
    "energy_price_forecast_eu": timedelta(hours=6),
    "epex_predictor": timedelta(hours=2),
    "jeroen_nl": timedelta(days=1),
}
FORECAST_STALE_GRACE = timedelta(days=1)
FORECAST_OUTAGE_NOTICE = timedelta(days=1)
FORECAST_FAILURE_RETRY_MINUTES = 30
PUBLISHED_RETRY_MINUTES = 30
MAX_COMPARISON_INTERVAL_HOURS = 24
MAE_THRESHOLD_TOLERANCE = 1e-12
