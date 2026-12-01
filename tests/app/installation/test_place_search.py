"""Exercise authenticated place search through the app and a synthetic geocoder."""

import asyncio

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.installation import places
from tests.ha_contract.support.metadata import setup_metadata


def test_place_search_uses_installation_country(tmp_path, monkeypatch):
    """Send only a name and configured country, and keep settlements from that country."""

    async def geocode(request):
        """Return a settlement alongside a duplicate, an airport and unusable results."""
        if request.query["name"] == "Offline":
            return web.Response(status=503)
        assert dict(request.query) == {
            "name": "De Bilt",
            "countryCode": "NL",
            "count": "8",
            "language": "en",
        }
        row = {
            "name": "De Bilt",
            "latitude": 52.11,
            "longitude": 5.18056,
            "timezone": "Europe/Amsterdam",
            "admin1": "Utrecht",
            "admin2": "De Bilt Municipality",
            "country_code": "NL",
            "feature_code": "PPL",
        }
        return web.json_response(
            {
                "results": [
                    row,
                    row,
                    {**row, "feature_code": "AIRP"},
                    {**row, "country_code": "BE"},
                    {**row, "timezone": "Invalid/Zone"},
                ]
            }
        )

    async def scenario():
        """Use normal HA discovery and prove unauthenticated or incomplete input never searches."""
        provider = web.Application()
        provider.router.add_get("/search", geocode)
        async with TestServer(provider) as endpoint:
            monkeypatch.setattr(places, "GEOCODING_URL", str(endpoint.make_url("/search")))
            token = "setup-test-token-0123456789"
            headers = {"Authorization": f"Bearer {token}"}
            async with TestClient(
                TestServer(create_app(tmp_path, token, source="home_assistant"))
            ) as client:
                url = "/v1/locations/search?q=De%20Bilt&country=BE"
                assert (await client.get(url)).status == 401
                assert (await client.get(url, headers=headers)).status == 409
                assert (
                    await client.get("/v1/locations/search?q=De", headers=headers)
                ).status == 400
                catalogue = setup_metadata()
                catalogue["country"] = "NL"
                assert (
                    await client.post("/v1/ha/catalogue", headers=headers, json=catalogue)
                ).status == 200
                unavailable = await client.get("/v1/locations/search?q=Offline", headers=headers)
                assert unavailable.status == 503
                response = await client.get(url, headers=headers)
                assert response.status == 200
                assert (await response.json())["places"] == [
                    {
                        "name": "De Bilt",
                        "country": "NL",
                        "region": "Utrecht",
                        "district": "De Bilt Municipality",
                        "latitude": 52.11,
                        "longitude": 5.18056,
                        "timezone": "Europe/Amsterdam",
                    }
                ]

    asyncio.run(scenario())
