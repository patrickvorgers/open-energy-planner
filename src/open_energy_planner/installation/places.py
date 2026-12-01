"""Look up named reference locations independently of the installed site's coordinates."""

from aiohttp import ClientSession, ClientTimeout

from .location import ReferencePlace

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
MAX_PLACE_RESULTS = 8


def _provider_places(payload, country):
    """Translate only valid, distinct provider places in the requested country."""
    rows = payload.get("results", []) if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise TypeError("Invalid geocoding response")
    places = {}
    for row in rows[:MAX_PLACE_RESULTS]:
        if not isinstance(row, dict) or row.get("country_code") != country:
            continue
        feature = row.get("feature_code")
        if not isinstance(feature, str) or not feature.startswith("PPL"):
            continue
        try:
            place = ReferencePlace(
                latitude=row["latitude"],
                longitude=row["longitude"],
                timezone=row["timezone"],
                name=row["name"],
                country=country,
                region=row.get("admin1") or "",
            )
        except (ValueError, KeyError, TypeError):
            continue
        places.setdefault(place, None)
    return list(places)


async def search_places(query, country):
    """Fetch a bounded list of suggestions without using the installation coordinates."""
    params = {"name": query, "countryCode": country, "count": MAX_PLACE_RESULTS, "language": "en"}
    async with (
        ClientSession(timeout=ClientTimeout(total=5)) as session,
        session.get(GEOCODING_URL, params=params, allow_redirects=False) as response,
    ):
        if response.status != 200:
            raise ValueError("Geocoding request failed")
        return _provider_places(await response.json(), country)
