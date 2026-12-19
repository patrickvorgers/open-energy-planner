"""Look up named reference locations independently of the installed site's coordinates."""

from dataclasses import asdict

from aiohttp import ClientSession, ClientTimeout

from .location import MAX_PLACE_NAME, ReferencePlace

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
MAX_PLACE_RESULTS = 8
PLACE_SEARCH_TIMEOUT_SECONDS = 5


def _provider_places(payload, country):
    """Translate only valid, distinct provider places in the requested country."""
    rows = payload.get("results", []) if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise TypeError("Invalid geocoding response")
    places = {}
    for row in rows[:MAX_PLACE_RESULTS]:
        place = _provider_place(row, country)
        if place is not None:
            places.setdefault(place, _district_name(row))
    return [{**asdict(place), "district": district} for place, district in places.items()]


def _provider_place(row, country):
    """Admit one row only when it is a valid settlement in the requested country."""
    if not isinstance(row, dict) or row.get("country_code") != country:
        return None
    feature = row.get("feature_code")
    if not isinstance(feature, str) or not feature.startswith("PPL"):
        return None
    try:
        return ReferencePlace(
            latitude=row["latitude"],
            longitude=row["longitude"],
            timezone=row["timezone"],
            name=row["name"],
            country=country,
            region=row.get("admin1") or "",
        )
    except (ValueError, KeyError, TypeError):
        return None


def _district_name(row):
    """Use a provider-supplied administrative name only as a search hint."""
    for key in ("admin3", "admin2"):
        value = row.get(key)
        if isinstance(value, str) and 1 <= len(value.strip()) <= MAX_PLACE_NAME:
            return value.strip()
    return ""


async def search_places(query, country):
    """Fetch a bounded list of suggestions without using the installation coordinates."""
    params = {"name": query, "countryCode": country, "count": MAX_PLACE_RESULTS, "language": "en"}
    async with (
        ClientSession(timeout=ClientTimeout(total=PLACE_SEARCH_TIMEOUT_SECONDS)) as session,
        session.get(GEOCODING_URL, params=params, allow_redirects=False) as response,
    ):
        if response.status != 200:
            raise ValueError("Geocoding request failed")
        return _provider_places(await response.json(), country)
