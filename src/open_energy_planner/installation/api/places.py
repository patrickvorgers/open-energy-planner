"""Authenticated read-only place search for OEP editors."""

from dataclasses import asdict

from aiohttp import ClientError, web

from .. import places
from ..location import MAX_PLACE_NAME, valid_country


def register(app, catalogue):
    """Use the accepted Home Assistant country for all place searches."""

    async def search(request):
        """Return suggestions, keeping provider failures separate from empty results."""
        query = request.query.get("q", "").strip()
        if not 3 <= len(query) <= MAX_PLACE_NAME:
            raise web.HTTPBadRequest(text="Enter a place name of at least three characters")
        country = (catalogue.value or {}).get("country")
        if not valid_country(country):
            raise web.HTTPConflict(text="Home Assistant installation country is unavailable")
        try:
            results = await places.search_places(query, country)
        except (ClientError, TimeoutError, TypeError, ValueError):
            raise web.HTTPServiceUnavailable(
                text="Place search is temporarily unavailable"
            ) from None
        return web.json_response({"places": [asdict(place) for place in results]})

    app.router.add_get("/v1/locations/search", search)
