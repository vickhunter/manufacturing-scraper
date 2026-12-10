# Manufacturing Radius

Search for manufacturing sites mapped by OpenStreetMap within a radius around a city, address, or latitude/longitude pair. The default radius is **40 km** (adjustable from 1 to 100 km). Browse locations on a map, filter and sort the results, or export the full search as CSV or JSON. Exports include website, phone, and email where available.

## Run

Requires Python 3.10+ and network access to Nominatim, Overpass, and the map/CDN hosts.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
```

From the directory containing `app.py`, use this production start command:

```sh
.venv/bin/uvicorn app:app --host 0.0.0.0 --port "${PORT:-8080}"
```

Open http://localhost:8080. Run the automated tests with `.venv/bin/python -m unittest -v`.

## Data and coverage

- Nominatim resolves place names and addresses. Use `latitude, longitude` to skip geocoding. For a publicly hosted instance, set `OSM_USER_AGENT` to a distinctive identifier with an operator contact. Set `NOMINATIM_URL` to use a different Nominatim search endpoint.
- Overpass looks up named OSM objects tagged as works, industrial sites, manufacturing crafts, and other manufacturing candidates. The exact distance filter uses the mapped point or the Overpass center of an area, not the area boundary or road distance.
- Results are **not an exhaustive list of companies**. A named industrial site may be a park or facility rather than a company; businesses not mapped or not tagged as such will not appear. Missing contact fields are left blank; no additional company websites are crawled.
- Successful location lookups and search results are cached in SQLite under `~/.local/share/manufacturing-scraper`. Override this with `MANUFACTURING_CACHE_DIR` (a directory). Searches are cached for one hour. Public OSM services may rate-limit or time out on large or dense areas; set `OVERPASS_ENDPOINTS` to a space-separated list of permitted Overpass interpreter URLs to use other providers.
