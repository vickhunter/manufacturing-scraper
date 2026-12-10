import csv
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import app


class SearchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cache = patch.object(app, "CACHE_DIR", Path(directory.name))
        cache.start()
        self.addCleanup(cache.stop)
        self.client = TestClient(app.app)
        self.addCleanup(self.client.close)

    def test_coordinate_search_cache_and_csv(self):
        elements = [
            {"type": "node", "id": 1, "lat": 0, "lon": 0, "tags": {"name": "Factory", "contact:email": "info@example.com"}},
            {"type": "way", "id": 2, "center": {"lat": 0, "lon": .0001}, "tags": {
                "name": "factory", "product": "steel", "contact:phone": "+123", "website": "https://example.com",
            }},
            {"type": "relation", "id": 3, "center": {"lat": 0, "lon": .36}, "tags": {"name": "Just outside"}},
            {"type": "node", "id": 4, "lat": 0, "lon": .15, "tags": {"name": "Foundry"}},
            {"type": "node", "id": 5, "lat": 0, "lon": .1, "tags": {"product": "widgets"}},
        ]
        urls = []

        def upstream(client, url, **kwargs):
            urls.append(url)
            self.assertIn('nwr(around:40000,0.0,0.0)["name"]["product"]', kwargs["params"]["data"])
            return httpx.Response(
                503 if len(urls) == 1 else 200, json={"elements": elements}, request=httpx.Request("GET", url),
            )

        with patch.object(httpx.Client, "get", upstream):
            params = {"location": "0, 0"}
            response = self.client.request("GET", "/api/search", params=params)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["radius_km"], 40)
            rows = response.json()["results"]
            self.assertEqual([row["name"] for row in rows], ["Factory", "Foundry"])
            self.assertEqual(rows[0]["category"], "steel")
            self.assertEqual(rows[0]["phone"], "+123")
            self.assertEqual(rows[0]["osm_url"], "https://www.openstreetmap.org/node/1")
            exported = self.client.request("GET", "/api/search", params={**params, "format": "csv"})
            self.assertEqual(exported.status_code, 200)
            self.assertIn("attachment", exported.headers["Content-Disposition"])
            row = next(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
            self.assertEqual(row["website"], "https://example.com")
            self.assertEqual(row["phone"], "'+123")
            self.assertEqual(row["email"], "info@example.com")
        self.assertEqual(urls, list(app.OVERPASS_ENDPOINTS))

    def test_place_lookup_is_cached_and_coordinates_are_validated(self):
        def upstream(client, url, **kwargs):
            self.assertEqual(kwargs["params"]["q"], "Example City")
            return httpx.Response(
                200, json=[{"lat": "12.5", "lon": "45.6", "display_name": "Example City, Country"}],
                request=httpx.Request("GET", url),
            )

        with patch.object(httpx.Client, "get", autospec=True, side_effect=upstream) as places:
            with patch.object(app, "fetch_manufacturers", return_value=[]):
                response = self.client.request("GET", "/api/search", params={"location": "Example City"})
                self.assertEqual(response.json()["center"], {"lat": 12.5, "lon": 45.6, "label": "Example City, Country"})
                self.client.request("GET", "/api/search", params={"location": "example city", "radius_km": 20})
                self.assertEqual(places.call_count, 1)
            self.assertEqual(self.client.request("GET", "/api/search?location=95,2").status_code, 422)
            self.assertEqual(self.client.request("GET", "/api/search?location=0,0&radius_km=101").status_code, 422)

    def test_partial_overpass_responses_are_not_cached_as_success(self):
        def upstream(client, url, **kwargs):
            return httpx.Response(
                200, json={"elements": [], "remark": "runtime error: timeout"}, request=httpx.Request("GET", url),
            )

        with patch.object(httpx.Client, "get", upstream):
            response = self.client.request("GET", "/api/search?location=0,0")
        self.assertEqual(response.status_code, 502)
        self.assertIn("smaller radius", response.json()["detail"])
        self.assertIsNone(app.cache_get("search:v1:0.0:0.0:40.0"))
