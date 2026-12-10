# Manufacturing Radius

Search for manufacturing sites mapped by OpenStreetMap within a radius around a city, address, or latitude/longitude pair. The default radius is **40 km** (adjustable from 1 to 100 km). Browse locations on a map, filter and sort the results, or export the full search as CSV or JSON. Exports include website, phone, and email where available.

## Run

Requires Python 3.10+ on Linux and network access to Geofabrik, Nominatim, and the map/CDN hosts.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
```

From the directory containing `app.py`, use this production start command:

```sh
.venv/bin/uvicorn app:app --host 0.0.0.0 --port "${PORT:-8080}"
```

Open http://localhost:8080. Run a single Uvicorn worker so background search status is visible to subsequent polls. Run the automated tests with `.venv/bin/python -m unittest -v`.

## Data and coverage

- Nominatim resolves place names and addresses. Use `latitude, longitude` to skip geocoding. For a publicly hosted instance, set `OSM_USER_AGENT` to a distinctive identifier with an operator contact. Set `NOMINATIM_URL` to use a different Nominatim search endpoint.
- Geofabrik extracts are selected by catalog polygon coverage. Each first search downloads the required extracts and indexes named works, industrial sites, manufacturing crafts, and other candidates in the background. The distance filter uses the mapped point or computed centroid, not the area boundary or road distance. Later searches reuse the index until a refresh is due.
- Results are **not an exhaustive list of companies**. A named industrial site may be a park or facility rather than a company; businesses not mapped or not tagged as such will not appear. Missing contact fields are left blank; no additional company websites are crawled.
- Geocoding is cached under `~/.local/share/manufacturing-scraper`. The `pbf` subdirectory stores the regional downloads and their SQLite indexes. Regions refresh on demand after seven days. Use `MANUFACTURING_CACHE_DIR` to change the cache root, including to a persistent volume in a hosted environment. Extracts can take several minutes and use hundreds of MB (or more) of disk.
- Downloads are refused if their advertised size would take the extract cache above `CACHE_MAX_GB` (default 20, in GiB) or leave less than 1 GiB of free disk space.
- Overpass is off by default. Set `OVERPASS_ENDPOINTS` to a space-separated list of permitted interpreter URLs to use Overpass if Geofabrik is unavailable or does not cover a circle.
