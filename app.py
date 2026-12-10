import csv
import io
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from geofabrik import EARTH_RADIUS_KM, ExtractError, load_catalog, prepare_index, query_indexes, select_regions
from manufacturing import CRAFTS, OFFICE_PATTERN


ROOT = Path(__file__).resolve().parent
CACHE_SECONDS = 3600
CACHE_DIR = Path(os.environ.get("MANUFACTURING_CACHE_DIR", Path.home() / ".local/share/manufacturing-scraper"))
USER_AGENT = os.environ.get(
    "OSM_USER_AGENT",
    "ManufacturingRadius/1.0 (+https://app.devin.ai/sessions/a4c06b0841694ca8ab69be01002b99c1)",
)
NOMINATIM_URL = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
OVERPASS_ENDPOINTS = tuple(os.environ.get("OVERPASS_ENDPOINTS", "").split())
CSV_FIELDS = ("name", "category", "address", "website", "phone", "email", "distance_km", "lat", "lon", "osm_url")
COORDINATES = re.compile(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*")
GEOCODE_LOCK = threading.Lock()
next_geocode = 0.0
JOB_LOCK = threading.Lock()
JOB_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="region-search")
JOBS = {}
logger = logging.getLogger(__name__)
app = FastAPI(title="Manufacturing Radius")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def connect_cache():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(CACHE_DIR / "cache.sqlite3")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, expires REAL NOT NULL, body TEXT NOT NULL)"
    )
    return connection


def cache_get(key):
    with closing(connect_cache()) as connection:
        hit = connection.execute("SELECT body FROM cache WHERE key = ? AND expires > ?", (key, time.time())).fetchone()
    return json.loads(hit[0]) if hit else None


def cache_put(key, value, ttl):
    now = time.time()
    with closing(connect_cache()) as connection, connection:
        connection.execute("DELETE FROM cache WHERE expires <= ?", (now,))
        connection.execute("REPLACE INTO cache VALUES (?, ?, ?)", (key, now + ttl, json.dumps(value)))


def find_location(client, location):
    global next_geocode
    match = COORDINATES.fullmatch(location)
    if match:
        lat, lon = map(float, match.groups())
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise HTTPException(422, "Use latitude from −90 to 90 and longitude from −180 to 180.")
        return {"lat": lat, "lon": lon, "label": f"{lat:g}, {lon:g}"}

    key = "place:" + location.casefold()
    place = cache_get(key)
    if place is None:
        if not GEOCODE_LOCK.acquire(timeout=3):
            raise HTTPException(503, "The location lookup is busy. Try again shortly or enter coordinates.")
        try:
            place = cache_get(key)
            if place is None:
                time.sleep(max(0, next_geocode - time.monotonic()))
                next_geocode = time.monotonic() + 1
                try:
                    response = client.get(
                        NOMINATIM_URL,
                        params={"q": location, "format": "jsonv2", "limit": 1},
                        timeout=10,
                    )
                    response.raise_for_status()
                    matches = response.json()
                    if matches:
                        first = matches[0]
                        place = {"lat": float(first["lat"]), "lon": float(first["lon"]), "label": first["display_name"]}
                    else:
                        place = {}
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                    raise HTTPException(502, "Location lookup is unavailable. Try again or enter lat, lon coordinates.") from error
                cache_put(key, place, 86400 if place else 3600)
        finally:
            GEOCODE_LOCK.release()

    if not place:
        raise HTTPException(404, "Location not found. Try a fuller address or enter lat, lon coordinates.")
    return place


def overpass_query(lat, lon, radius_km):
    around = f'(around:{radius_km * 1000:.12g},{lat},{lon})["name"]'
    selectors = (
        '["man_made"="works"]',
        '["industrial"]',
        f'["craft"~"^({CRAFTS})$"]',
        '["building"~"^(industrial|manufacture|factory)$"]',
        '["landuse"="industrial"]',
        f'["office"="company"]["industry"~"{OFFICE_PATTERN}",i]',
        f'["office"="company"]["office:type"~"{OFFICE_PATTERN}",i]',
        '["product"]',
    )
    return "[out:json][timeout:20];(" + "".join(f"nwr{around}{selector};" for selector in selectors) + ");out center;"


def haversine(lat, lon, other_lat, other_lon):
    delta_lat = math.radians(other_lat - lat)
    delta_lon = math.radians(other_lon - lon)
    a = math.sin(delta_lat / 2) ** 2 + math.cos(math.radians(lat)) * math.cos(math.radians(other_lat)) * math.sin(delta_lon / 2) ** 2
    return EARTH_RADIUS_KM * 2 * math.asin(min(1, math.sqrt(a)))


def tagged_address(tags):
    street = " ".join(filter(None, [tags.get("addr:housenumber"), tags.get("addr:street") or tags.get("addr:place")]))
    locality = " ".join(filter(None, [tags.get("addr:postcode"), tags.get("addr:city")]))
    return tags.get("addr:full") or ", ".join(filter(None, [street, locality, tags.get("addr:country")]))


def result_rows(elements, lat, lon, radius_km):
    rows = []
    for element in elements:
        tags = element.get("tags", {})
        name = tags.get("name", "").strip()
        center = element.get("center", element)
        if not name or "lat" not in center or "lon" not in center:
            continue
        distance = haversine(lat, lon, center["lat"], center["lon"])
        if distance > radius_km:
            continue
        categories = dict.fromkeys(
            tags[key].replace("_", " ") for key in ("product", "industrial", "craft", "industry")
            if tags.get(key) and tags[key] not in {"yes", "no"}
        )
        kind = (
            "Manufacturing works" if tags.get("man_made") == "works" else
            "Industrial area" if tags.get("landuse") == "industrial" else
            "Industrial site"
        )
        rows.append({
            "name": name, "category": " · ".join(categories) or kind, "address": tagged_address(tags),
            **{field: tags.get("contact:" + field) or tags.get(field) or "" for field in ("phone", "website", "email")},
            "lat": center["lat"], "lon": center["lon"], "distance_km": round(distance, 3),
            "osm_url": f"https://www.openstreetmap.org/{element['type']}/{element['id']}",
        })

    unique = {}
    for row in sorted(rows, key=lambda item: item["distance_km"]):
        key = (
            " ".join(row["name"].casefold().split()), round(row["lat"], 3), round(row["lon"], 3),
            " ".join(row["address"].casefold().split()),
        )
        existing = unique.setdefault(key, row)
        for field in ("address", "phone", "website", "email"):
            existing[field] = existing[field] or row[field]
        if existing["category"] in {"Industrial site", "Industrial area", "Manufacturing works"}:
            existing["category"] = row["category"]
    return list(unique.values())


def fetch_manufacturers(client, lat, lon, radius_km):
    query = overpass_query(lat, lon, radius_km)
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            response = client.get(endpoint, params={"data": query}, timeout=httpx.Timeout(26, connect=4))
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or data.get("remark") or not isinstance(data.get("elements"), list):
                continue
            return result_rows(data["elements"], lat, lon, radius_km)
        except (httpx.HTTPError, ValueError):
            continue
    raise HTTPException(502, "OpenStreetMap search did not complete. Try a smaller radius or try again in a moment.")


def search_area(location, radius_km, progress):
    if not location.strip():
        raise HTTPException(422, "Enter a place, address or lat, lon coordinates.")
    with httpx.Client(headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, follow_redirects=True) as client:
        progress("Resolving the search location")
        center = find_location(client, location.strip())
        lat, lon = center["lat"], center["lon"]
        directory = CACHE_DIR / "pbf"
        try:
            progress("Checking Geofabrik extract coverage")
            regions = select_regions(load_catalog(directory), lat, lon, radius_km)
            indexes = [prepare_index(directory, region, progress) for region in regions]
            progress("Finding manufacturing sites within the radius")
            rows = result_rows(query_indexes(indexes, lat, lon, radius_km), lat, lon, radius_km)
            source = "Geofabrik · " + ", ".join(region.name for region in regions)
        except ExtractError as error:
            if not OVERPASS_ENDPOINTS:
                raise HTTPException(502, str(error)) from error
            progress("Geofabrik is unavailable; trying Overpass")
            rows = fetch_manufacturers(client, lat, lon, radius_km)
            source = "Overpass"
    return {"center": center, "radius_km": radius_km, "results": rows, "source": source}


@dataclass
class SearchJob:
    location: str
    radius_km: float
    stage: str = "queued"
    message: str = "Waiting to start"
    updated_at: float = field(default_factory=time.monotonic)
    result: dict | None = None
    error_code: int | None = None

    def report(self, message):
        with JOB_LOCK:
            self.message = message


class SearchInput(BaseModel):
    location: str = Field(min_length=1, max_length=200)
    radius_km: float = Field(default=40, ge=1, le=100)


def run_search(job):
    with JOB_LOCK:
        job.stage = "running"
    result = None
    error_code = None
    message = "Done"
    try:
        result = search_area(job.location, job.radius_km, job.report)
    except HTTPException as error:
        error_code, message = error.status_code, error.detail
    except Exception:
        logger.exception("Manufacturing search failed")
        error_code, message = 500, "The extract could not be indexed. Try again later."
    with JOB_LOCK:
        job.result = result
        job.error_code = error_code
        job.message = message
        job.stage = "error" if error_code else "done"
        job.updated_at = time.monotonic()


def safe_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@app.get("/", include_in_schema=False)
def homepage():
    return FileResponse(ROOT / "static" / "index.html")


@app.post("/api/search", status_code=202)
def start_search(request: SearchInput):
    location = request.location.strip()
    if not location:
        raise HTTPException(422, "Enter a place, address or lat, lon coordinates.")
    with JOB_LOCK:
        now = time.monotonic()
        for key, job in list(JOBS.items()):
            if job.stage in {"done", "error"} and now - job.updated_at > CACHE_SECONDS:
                del JOBS[key]
        if sum(job.stage in {"queued", "running"} for job in JOBS.values()) >= 12:
            raise HTTPException(503, "All search slots are busy. Try again shortly.")
        if len(JOBS) >= 80:
            oldest = min((key for key in JOBS if JOBS[key].stage in {"done", "error"}), key=lambda key: JOBS[key].updated_at)
            del JOBS[oldest]
        job_id = uuid.uuid4().hex
        job = JOBS[job_id] = SearchJob(location, request.radius_km)
        JOB_POOL.submit(run_search, job)
    return {"job_id": job_id}


@app.get("/api/search/{job_id}", response_model=None)
def search_status(job_id: str, format: str = Query(default="json", pattern="^(json|csv)$")):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Search expired. Run the search again.")
        status = {"stage": job.stage, "message": job.message}
        if job.stage == "error":
            raise HTTPException(job.error_code, job.message)
        if job.stage != "done":
            if format == "csv":
                raise HTTPException(409, "Search is still running.")
            return status
        result = job.result
    if format == "json":
        return {**status, "result": result}
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows({key: safe_cell(row[key]) for key in CSV_FIELDS} for row in result["results"])
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="manufacturing-results.csv"'},
    )
