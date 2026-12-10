import csv
import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from shapely.geometry import box

import app
from geofabrik import ExtractError, Region


class SearchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cache = patch.object(app, "CACHE_DIR", Path(directory.name))
        cache.start()
        self.addCleanup(cache.stop)
        self.client = TestClient(app.app)
        self.addCleanup(self.client.close)

    def start_job(self, **params):
        response = self.client.post("/api/search", json=params)
        self.assertEqual(response.status_code, 202)
        return "/api/search/" + response.json()["job_id"]

    def wait_for_job(self, url):
        for _ in range(100):
            response = self.client.request("GET", url)
            if response.is_error or response.json()["stage"] in {"done", "cancelled"}:
                return response
            time.sleep(.01)
        self.fail("Search job did not complete")

    def test_coordinate_search_optional_overpass_and_csv(self):
        elements = [
            {"type": "node", "id": 1, "lat": 0, "lon": 0, "tags": {
                "name": "Factory", "man_made": "works", "contact:email": "  ", "email": " info@example.com ",
            }},
            {"type": "way", "id": 2, "center": {"lat": 0, "lon": .0001}, "tags": {
                "name": "factory", "product": "steel", "contact:phone": " ", "phone": "+123",
                "contact:website": "\t", "website": "https://example.com",
            }},
            {"type": "relation", "id": 3, "center": {"lat": 0, "lon": .36}, "tags": {"name": "Just outside"}},
            {"type": "node", "id": 4, "lat": 0, "lon": .15, "tags": {"name": "Foundry", "man_made": "works"}},
            {"type": "node", "id": 5, "lat": 0, "lon": .1, "tags": {"product": "widgets"}},
        ]
        urls = []

        def upstream(client, url, **kwargs):
            urls.append(url)
            self.assertIn('nwr(around:40000,0.0,0.0)["name"]["product"]', kwargs["params"]["data"])
            return httpx.Response(
                503 if len(urls) == 1 else 200, json={"elements": elements}, request=httpx.Request("GET", url),
            )

        endpoints = ("https://first.example.com", "https://second.example.com")
        with patch.object(httpx.Client, "get", upstream), \
             patch.object(app, "load_catalog", side_effect=ExtractError("Uncovered")), \
             patch.object(app, "OVERPASS_ENDPOINTS", endpoints):
            params = {"location": "0, 0"}
            url = self.start_job(**params)
            response = self.wait_for_job(url)
            self.assertEqual(response.status_code, 200)
            result = response.json()["result"]
            self.assertEqual(result["radius_km"], 40)
            rows = result["results"]
            self.assertEqual([row["name"] for row in rows], ["Factory", "Foundry"])
            self.assertEqual(rows[0]["category"], "steel")
            self.assertEqual(rows[0]["phone"], "+123")
            self.assertEqual(rows[0]["osm_url"], "https://www.openstreetmap.org/node/1")
            exported = self.client.request("GET", url, params={"format": "csv"})
            self.assertEqual(exported.status_code, 200)
            self.assertIn("attachment", exported.headers["Content-Disposition"])
            row = next(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
            self.assertEqual(row["website"], "https://example.com")
            self.assertEqual(row["phone"], "+123")
            self.assertEqual(row["email"], "info@example.com")
            for format in ("csv", "json"):
                subset = self.client.post(f"{url}/export", params={"format": format}, json={"sites": [rows[1]["osm_url"]]})
                self.assertEqual(subset.status_code, 200)
                selected = subset.json()["results"] if format == "json" else list(
                    csv.DictReader(io.StringIO(subset.content.decode("utf-8-sig")))
                )
                self.assertEqual([row["name"] for row in selected], ["Foundry"])
        self.assertEqual(urls, list(endpoints))

    def test_place_lookup_is_cached_and_coordinates_are_validated(self):
        def upstream(client, url, **kwargs):
            self.assertEqual(kwargs["params"]["q"], "Example City")
            return httpx.Response(
                200, json=[{"lat": "12.5", "lon": "45.6", "display_name": "Example City, Country"},
                           {"lat": "-12.5", "lon": "-45.6", "display_name": "Other Example City"}],
                request=httpx.Request("GET", url),
            )

        with patch.object(httpx.Client, "get", autospec=True, side_effect=upstream) as places, \
             patch.object(app, "load_catalog", side_effect=ExtractError("Uncovered")), \
             patch.object(app, "OVERPASS_ENDPOINTS", ("https://overpass.example.com",)):
            with patch.object(app, "fetch_manufacturers", return_value=[]):
                response = self.wait_for_job(self.start_job(location="Example City"))
                self.assertEqual(response.json()["result"]["center"], {"lat": 12.5, "lon": 45.6, "label": "Example City, Country"})
                matches = self.client.request("GET", "/api/locations", params={"location": "Example City"}).json()["candidates"]
                self.assertEqual(len(matches), 2)
                chosen = self.wait_for_job(self.start_job(location="Example City", candidate=1))
                self.assertEqual(chosen.json()["result"]["center"], matches[1])
                self.wait_for_job(self.start_job(location="example city", radius_km=20))
                self.assertEqual(places.call_count, 1)
            self.assertEqual(self.client.post("/api/search", json={"location": "95,2"}).status_code, 400)
            self.assertEqual(self.client.post("/api/search", json={"location": "0,0", "radius_km": 101}).status_code, 422)

    def test_partial_overpass_responses_are_not_success(self):
        def upstream(client, url, **kwargs):
            return httpx.Response(
                200, json={"elements": [], "remark": "runtime error: timeout"}, request=httpx.Request("GET", url),
            )

        with patch.object(httpx.Client, "get", upstream), \
             patch.object(app, "load_catalog", side_effect=ExtractError("Uncovered")), \
             patch.object(app, "OVERPASS_ENDPOINTS", ("https://overpass.example.com",)):
            response = self.wait_for_job(self.start_job(location="0,0"))
        self.assertEqual(response.status_code, 502)
        self.assertIn("smaller radius", response.json()["detail"])

    def test_search_publishes_progress_and_does_not_use_overpass_by_default(self):
        ready = threading.Event()
        resume = threading.Event()

        def index(directory, region, progress):
            progress("Downloading Example Region: 10 MB / 30 MB")
            ready.set()
            resume.wait(timeout=3)
            raise ExtractError("Download unavailable")

        with patch.object(app, "load_catalog", return_value=[]), patch.object(app, "select_regions", return_value=[object()]), \
             patch.object(app, "prepare_index", side_effect=index), patch.object(app, "OVERPASS_ENDPOINTS", ()), \
             patch.object(app, "fetch_manufacturers") as overpass:
            url = self.start_job(location="0,0")
            try:
                self.assertTrue(ready.wait(timeout=3))
                status = self.client.get(url).json()
                self.assertEqual(status, {"stage": "running", "message": "Downloading Example Region: 10 MB / 30 MB"})
                self.assertEqual(self.client.get(url, params={"format": "csv"}).status_code, 409)
            finally:
                resume.set()
            response = self.wait_for_job(url)
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json()["detail"], "Download unavailable")
            overpass.assert_not_called()

    def test_rejects_bad_coordinates_before_queueing_or_geocoding(self):
        with patch.object(app.JOB_POOL, "submit") as enqueue, patch.object(httpx.Client, "get") as geocode:
            for location, message in (("95, 181", "latitude from"), ("45.4642, abc", "two numbers")):
                with self.subTest(location=location):
                    search = self.client.post("/api/search", json={"location": location})
                    lookup = self.client.request("GET", "/api/locations", params={"location": location})
                    for response in (search, lookup):
                        self.assertEqual(response.status_code, 400)
                        self.assertIn(message, response.json()["detail"])
            enqueue.assert_not_called()
            geocode.assert_not_called()

    def test_cancel_running_index_removes_temporary_database(self):
        ready = threading.Event()
        resume = threading.Event()
        root = app.CACHE_DIR / "pbf"
        root.mkdir()
        extract = root / "demo.osm.pbf"
        extract.write_bytes(b"complete download")
        region = Region("demo", "Demo", None, "https://example.com/demo", box(-1, -1, 1, 1))

        def features(pbf, progress):
            yield "n", 1, 0, 0, "{}"
            ready.set()
            resume.wait(timeout=3)
            progress(None)

        with patch.object(app, "load_catalog", return_value=[]), patch.object(app, "select_regions", return_value=[region]), \
             patch("geofabrik.read_features", side_effect=features):
            url = self.start_job(location="0,0")
            try:
                self.assertTrue(ready.wait(timeout=3))
                self.assertTrue(list(root.glob("*.tmp")))
                self.assertEqual(self.client.delete(url).json()["stage"], "cancelling")
            finally:
                resume.set()
            self.assertEqual(self.wait_for_job(url).json(), {"stage": "cancelled", "message": "Search cancelled."})
        self.assertEqual(extract.read_bytes(), b"complete download")
        self.assertFalse(list(root.glob("*.tmp*")))
        self.assertFalse(list(root.glob("*.sqlite3")))

    def test_keeps_same_name_sites_at_different_street_addresses(self):
        elements = [
            {"type": "node", "id": ref, "lat": 0, "lon": ref * .0001,
             "tags": {"name": "Factory", "man_made": "works", "addr:housenumber": address, "addr:street": "Mill Road"}}
            for ref, address in ((1, "1"), (2, "2"), (3, "1"))
        ]
        rows = app.result_rows(elements, 0, 0, 40)
        self.assertEqual([row["address"] for row in rows], ["1 Mill Road", "2 Mill Road"])

    def test_classifies_and_dedupes_nearby_overlapping_sites(self):
        tags = [
            {"name": "Works 4", "industrial": "factory"},
            {"name": "Works-4", "landuse": "industrial", "website": "https://example.com"},
            {"name": "Tailor", "craft": "tailor", "product": "clothing"},
            {"name": "Scrap", "industrial": "scrap_yard"},
            {"name": "Food plant", "product": "cheese"},
            {"name": "Electronics repair", "craft": "electronics_repair", "product": "phone;tablet"},
        ]
        elements = [
            {"type": "node", "id": ref, "lat": 0, "lon": ref * .001, "tags": value}
            for ref, value in enumerate(tags)
        ]
        rows = app.result_rows(elements, 0, 0, 40)
        self.assertEqual([(row["name"], row["kind"]) for row in rows], [
            ("Works 4", "factory"), ("Tailor", "craft"), ("Scrap", "industrial_zone"), ("Food plant", "factory"),
            ("Electronics repair", "craft"),
        ])
        self.assertEqual(rows[0]["website"], "https://example.com")

    def test_csv_formula_guard_only_allows_phone_like_plus_prefixes_in_phone_fields(self):
        self.assertEqual(app.safe_cell("phone", "+49 711 123456"), "+49 711 123456")
        self.assertEqual(app.safe_cell("phone", "+SUM(1,2)"), "'+SUM(1,2)")
        self.assertEqual(app.safe_cell("name", "+49 711 123456"), "'+49 711 123456")
