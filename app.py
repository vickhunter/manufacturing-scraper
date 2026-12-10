import csv
import io
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


ROOT = Path(__file__).resolve().parent
CACHE_DIR = Path(os.environ.get("MANUFACTURING_CACHE_DIR", Path.home() / ".local/share/manufacturing-scraper"))
USER_AGENT = os.environ.get(
    "OSM_USER_AGENT",
    "ManufacturingRadius/1.0 (+https://app.devin.ai/sessions/a4c06b0841694ca8ab69be01002b99c1)",
)
NOMINATIM_URL = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
OVERPASS_ENDPOINTS = tuple(
    endpoint for endpoint in os.environ.get(
        "OVERPASS_ENDPOINTS",
        "https://overpass.private.coffee/api/interpreter https://maps.vk.com/osm/tools/overpass/api/interpreter",
    ).split()
)
CRAFTS = (
    "bakery|basket_maker|blacksmith|bookbinder|brewery|cabinet_maker|candle_maker|"
    "carpenter|carpet_maker|ceramist|cheese|chocolatier|distillery|dressmaker|"
    "furniture_maker|glassblower|handicraft|jeweller|leather|metal_construction|"
    "mill|musical_instrument|optician|paper_maker|pottery|printer|saddler|"
    "sawmill|shoemaker|stonemason|tailor|textile|tinsmith|turner|weaver|winery"
)
CSV_FIELDS = ("name", "category", "address", "website", "phone", "email", "distance_km", "lat", "lon", "osm_url")
COORDINATES = re.compile(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*")
GEOCODE_LOCK = threading.Lock()
next_geocode = 0.0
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
        '["office"="company"]["industry"~"manufactur|industrial|factory",i]',
        '["office"="company"]["office:type"~"manufactur|industrial|factory",i]',
        '["product"]',
    )
    return "[out:json][timeout:20];(" + "".join(f"nwr{around}{selector};" for selector in selectors) + ");out center;"


def haversine(lat, lon, other_lat, other_lon):
    delta_lat = math.radians(other_lat - lat)
    delta_lon = math.radians(other_lon - lon)
    a = math.sin(delta_lat / 2) ** 2 + math.cos(math.radians(lat)) * math.cos(math.radians(other_lat)) * math.sin(delta_lon / 2) ** 2
    return 6371.0088 * 2 * math.asin(min(1, math.sqrt(a)))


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
        key = (" ".join(row["name"].casefold().split()), round(row["lat"], 3), round(row["lon"], 3))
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


def search_area(location, radius_km):
    if not location.strip():
        raise HTTPException(422, "Enter a place, address or lat, lon coordinates.")
    with httpx.Client(headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, follow_redirects=True) as client:
        center = find_location(client, location.strip())
        lat, lon = center["lat"], center["lon"]
        key = f"search:v1:{lat}:{lon}:{float(radius_km)}"
        rows = cache_get(key)
        if rows is None:
            rows = fetch_manufacturers(client, lat, lon, radius_km)
            cache_put(key, rows, 3600)
    return {"center": center, "radius_km": radius_km, "results": rows}


def safe_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@app.get("/", include_in_schema=False)
def homepage():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/search", response_model=None)
def search(
    location: str = Query(min_length=1, max_length=200),
    radius_km: float = Query(default=40, ge=1, le=100),
    format: str = Query(default="json", pattern="^(json|csv)$"),
):
    result = search_area(location, radius_km)
    if format == "json":
        return result
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows({key: safe_cell(row[key]) for key in CSV_FIELDS} for row in result["results"])
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="manufacturing-results.csv"'},
    )
