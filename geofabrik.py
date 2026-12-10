import fcntl
import json
import math
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import httpx
import osmium
from shapely import affinity
from shapely.geometry import GeometryCollection, LineString, Point, Polygon, box, shape
from shapely.ops import polygonize, unary_union
from shapely.validation import make_valid

from manufacturing import is_manufacturing


CATALOG_URL = "https://download.geofabrik.de/index-v1.json"
REGION_TTL = 7 * 86400
CATALOG_TTL = 86400
EARTH_RADIUS_KM = 6371.0088
INDEX_VERSION = 1
GIB = 1024 ** 3
DISK_RESERVE_BYTES = GIB
REGION_NAMES = {"n": "node", "w": "way", "r": "relation"}
Progress = Callable[[str | None], None]


class ExtractError(Exception):
    pass


@dataclass(frozen=True)
class Region:
    slug: str
    name: str
    parent: str | None
    url: str
    geometry: object


def is_recent(path, max_age):
    try:
        return time.time() - path.stat().st_mtime < max_age
    except FileNotFoundError:
        return False


@lru_cache(maxsize=2)
def read_catalog(path, modified):
    return json.loads(path.read_bytes())["features"]


def load_catalog(directory):
    directory.mkdir(parents=True, exist_ok=True)
    catalog = directory / "index-v1.json"
    with (directory / "catalog.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not is_recent(catalog, CATALOG_TTL):
            try:
                response = httpx.get(CATALOG_URL, follow_redirects=True, timeout=20)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data.get("features"), list):
                    raise ValueError("Missing Geofabrik region list")
                temporary = catalog.with_suffix(".tmp")
                temporary.write_bytes(response.content)
                os.replace(temporary, catalog)
            except (httpx.HTTPError, ValueError) as error:
                if not catalog.exists():
                    raise ExtractError("The Geofabrik region catalog is currently unavailable.") from error
        return read_catalog(catalog, catalog.stat().st_mtime_ns)


def circle_geometry(lat, lon, radius_km):
    latitude = math.radians(lat)
    distance = radius_km / EARTH_RADIUS_KM
    # Circumscribe the search rather than leaving gaps between sample bearings.
    samples = 360
    distance /= math.cos(math.pi / samples)
    previous = lon
    outline = []
    for step in range(samples + 1):
        bearing = 2 * math.pi * step / samples
        sin_lat = math.sin(latitude) * math.cos(distance)
        sin_lat += math.cos(latitude) * math.sin(distance) * math.cos(bearing)
        phi = math.asin(max(-1, min(1, sin_lat)))
        delta = math.atan2(
            math.sin(bearing) * math.sin(distance) * math.cos(latitude),
            math.cos(distance) - math.sin(latitude) * math.sin(phi),
        )
        x = lon + math.degrees(delta)
        x = previous + (x - previous + 180) % 360 - 180
        outline.append((x, math.degrees(phi)))
        previous = x
    if abs(outline[-1][0] - outline[0][0]) > 180:
        pole = 90 if lat > 0 else -90
        outline.extend([(outline[-1][0], pole), (outline[0][0], pole)])
    circle = make_valid(Polygon(outline))
    left, _, right, _ = circle.bounds
    return unary_union([
        affinity.translate(circle.intersection(box(-180 + shift, -90, 180 + shift, 90)), xoff=-shift)
        for shift in (360 * x for x in range(math.floor((left + 180) / 360), math.floor((right + 180) / 360) + 1))
    ])


def select_regions(features, lat, lon, radius_km):
    circle = circle_geometry(lat, lon, radius_km)
    region_candidates = []
    for feature in features:
        props = feature["properties"]
        url = props["urls"].get("pbf")
        if not url:
            continue
        geometry = shape(feature["geometry"])
        if geometry.intersects(circle):
            if not geometry.is_valid:
                geometry = make_valid(geometry)
            region_candidates.append(Region(props["id"], props["name"], props.get("parent"), url, geometry))
    region_candidates.sort(key=lambda region: (region.geometry.area, region.slug))
    single = next((region for region in region_candidates if region.geometry.covers(circle)), None)
    if single and single.parent:
        return [single]

    remaining = circle
    choices = []
    candidates = [(region, region.geometry.intersection(circle)) for region in region_candidates]
    while candidates and not remaining.is_empty:
        scored = [(overlap.intersection(remaining).area / region.geometry.area, region, overlap)
                  for region, overlap in candidates if region.geometry.area > 0]
        if not scored:
            break
        score, best, _ = max(scored, key=lambda item: item[0])
        if not score:
            break
        choices.append(best)
        remaining = circle.difference(unary_union([region.geometry for region in choices]))
        candidates = [(region, part) for region, part in candidates if region.slug != best.slug]

    if remaining.is_empty:
        for region in list(choices):
            others = [other.geometry for other in choices if other.slug != region.slug]
            if others and unary_union(others).covers(circle):
                choices.remove(region)
        return choices
    if single:
        return [single]
    raise ExtractError("No Geofabrik extracts fully cover this search circle. Try a smaller radius or a different center.")


def tags_json(tags):
    return json.dumps(dict(tags), ensure_ascii=False, separators=(",", ":"))


def way_geometry(refs, points):
    coordinates = [points.get(ref) for ref in refs]
    if not coordinates or any(point is None for point in coordinates):
        return None
    if len(coordinates) == 1:
        return Point(coordinates[0])
    if len(coordinates) >= 4 and refs[0] == refs[-1]:
        return Polygon(coordinates)
    return LineString(coordinates)


def relation_geometry(ref, members, ways, points, memo, visiting):
    if ref in memo:
        return memo[ref]
    if ref in visiting or ref not in members:
        return None
    visiting.add(ref)
    parts = []
    outer = []
    inner = []
    for kind, member, role in members[ref]:
        if kind == "w":
            geom = ways.get(member)
            if geom is not None and role in ("outer", "inner") and geom.geom_type in ("LineString", "Polygon"):
                target = inner if role == "inner" else outer
                target.append(geom.exterior if geom.geom_type == "Polygon" else geom)
        elif kind == "n" and member in points:
            geom = Point(points[member])
        elif kind == "r":
            geom = relation_geometry(member, members, ways, points, memo, visiting)
        else:
            geom = None
        if geom is not None:
            parts.append(geom)
    visiting.remove(ref)
    if outer:
        outers = list(polygonize(outer))
        if outers:
            area = unary_union(outers)
            holes = list(polygonize(inner))
            if holes:
                area = area.difference(unary_union(holes))
            if not area.is_empty:
                memo[ref] = area
                return area
    geometry = GeometryCollection(parts) if parts else None
    memo[ref] = geometry
    return geometry


def read_features(pbf, progress):
    relation_tags = {}
    all_members = {}
    for count, relation in enumerate(osmium.FileProcessor(pbf, osmium.osm.RELATION)):
        if count % 4096 == 0:
            progress(None)
        all_members[relation.id] = [(member.type, member.ref, member.role) for member in relation.members]
        if is_manufacturing(relation.tags):
            relation_tags[relation.id] = tags_json(relation.tags)

    needed_ways = set()
    needed_nodes = set()
    members = {}
    queue = list(relation_tags)
    while queue:
        progress(None)
        ref = queue.pop()
        if ref in members:
            continue
        members[ref] = all_members.get(ref, [])
        for kind, member, _ in members[ref]:
            if kind == "w":
                needed_ways.add(member)
            if kind == "n":
                needed_nodes.add(member)
            if kind == "r":
                queue.append(member)
    del all_members

    progress("Indexing manufacturing ways and their coordinates")
    way_tags = {}
    way_refs = {}
    for count, way in enumerate(osmium.FileProcessor(pbf, osmium.osm.WAY)):
        if count % 4096 == 0:
            progress(None)
        selected = is_manufacturing(way.tags)
        if selected:
            way_tags[way.id] = tags_json(way.tags)
        if selected or way.id in needed_ways:
            refs = [node.ref for node in way.nodes]
            way_refs[way.id] = refs
            needed_nodes.update(refs)

    progress("Indexing manufacturing nodes")
    points = {}
    for count, node in enumerate(osmium.FileProcessor(pbf, osmium.osm.NODE)):
        if count % 4096 == 0:
            progress(None)
        if node.id in needed_nodes:
            points[node.id] = (node.location.lon, node.location.lat)
        if is_manufacturing(node.tags):
            yield "n", node.id, node.location.lat, node.location.lon, tags_json(node.tags)

    progress("Computing way and relation centroids")
    geometries = {}
    for count, (ref, refs) in enumerate(way_refs.items()):
        if count % 4096 == 0:
            progress(None)
        geometries[ref] = way_geometry(refs, points)
    memo = {}
    iterable = (
        ("w", way_tags, geometries.get),
        ("r", relation_tags, lambda ref: relation_geometry(ref, members, geometries, points, memo, set())),
    )
    for kind, tagged, geometry_for in iterable:
        for ref, tags in tagged.items():
            progress(None)
            geometry = geometry_for(ref)
            if geometry is not None and not geometry.is_empty:
                center = geometry.centroid
                if not center.is_empty:
                    yield kind, ref, center.y, center.x, tags


def index_current(path):
    if not path.exists():
        return False
    try:
        with closing(sqlite3.connect(path)) as conn:
            downloaded, = conn.execute("SELECT downloaded_at FROM metadata").fetchone()
            return time.time() - downloaded < REGION_TTL
    except (sqlite3.Error, TypeError):
        return False


def check_download_space(directory, size, region, replacing):
    try:
        size_limit = float(os.environ.get("CACHE_MAX_GB", "20"))
        if not math.isfinite(size_limit) or size_limit <= 0:
            raise ValueError
    except ValueError as error:
        raise ExtractError("CACHE_MAX_GB must be a positive finite number.") from error

    used = 0
    for path in directory.rglob("*"):
        try:
            if path != replacing and path.is_file():
                used += path.stat().st_size
        except FileNotFoundError:
            continue
    if used + size > size_limit * GIB:
        raise ExtractError(
            f"Downloading {region.name} would exceed the {size_limit:g} GB extract cache limit. "
            "Free cache space or try a smaller search area."
        )
    if size + DISK_RESERVE_BYTES > shutil.disk_usage(directory).free:
        raise ExtractError(
            f"Not enough free disk space to download {region.name} while leaving 1 GB in reserve. "
            "Free disk space or try a smaller search area."
        )


def lock_with_progress(lock, progress, message):
    waiting = False
    while True:
        progress(None)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if not waiting:
                progress(message)
                waiting = True
            time.sleep(.25)


def download(region, path, progress, *, directory):
    temporary = path.with_suffix(".part")
    with (directory / "downloads.lock").open("a") as lock:
        lock_with_progress(lock, progress, f"Waiting to check download space for {region.name}")
        temporary.unlink(missing_ok=True)
        download_checked(region, path, temporary, directory, progress)


def download_checked(region, path, temporary, directory, progress):
    try:
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(45, connect=10),
                          headers={"Accept-Encoding": "identity"}) as client:
            head = client.head(region.url)
            head.raise_for_status()
            length = head.headers.get("Content-Length", "")
            if head.status_code != 200 or not length.isascii() or not length.isdecimal() or int(length) <= 0:
                raise ExtractError(f"Could not verify the download size for {region.name}. Try again later.")
            total = int(length)
            check_download_space(directory, total, region, replacing=path)
            progress(None)
            with client.stream("GET", str(head.url)) as response:
                response.raise_for_status()
                if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise ExtractError(f"Geofabrik returned an incomplete extract for {region.name}.")
                downloaded = 0
                reported = 0
                with temporary.open("wb") as output:
                    for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                        progress(None)
                        downloaded += len(chunk)
                        if downloaded > total:
                            raise ExtractError(f"The download size changed for {region.name}. Try again later.")
                        output.write(chunk)
                        if time.monotonic() - reported >= 1:
                            progress(f"Downloading {region.name}: {downloaded / 1_000_000:,.0f} MB / {total / 1_000_000:,.0f} MB")
                            reported = time.monotonic()
                if downloaded != total:
                    raise ExtractError(f"The download size changed for {region.name}. Try again later.")
        progress(None)
        os.replace(temporary, path)
    except httpx.HTTPError as error:
        raise ExtractError(f"Could not download the {region.name} extract from Geofabrik. Try again later.") from error
    finally:
        temporary.unlink(missing_ok=True)


def prepare_index(directory: Path, region: Region, progress: Progress):
    index = directory / f"{region.slug}.v{INDEX_VERSION}.sqlite3"
    if index_current(index):
        return index
    index.parent.mkdir(parents=True, exist_ok=True)
    with (directory / f"{region.slug}.lock").open("a") as lock:
        lock_with_progress(lock, progress, f"Waiting for the shared {region.name} extract")
        if index_current(index):
            return index
        pbf = directory / f"{region.slug}.osm.pbf"
        if not is_recent(pbf, REGION_TTL):
            progress(f"Starting download: {region.name}")
            download(region, pbf, progress, directory=directory)
        progress(f"Indexing {region.name}: reading manufacturing relations")
        temporary = index.with_suffix(".tmp")
        try:
            temporary.unlink(missing_ok=True)
            with closing(sqlite3.connect(temporary)) as conn, conn:
                conn.executescript(
                    "CREATE TABLE metadata (downloaded_at REAL NOT NULL);"
                    "CREATE TABLE features (kind TEXT, id INTEGER, lat REAL, lon REAL, tags TEXT, PRIMARY KEY (kind, id));"
                    "CREATE INDEX latitude ON features(lat);"
                )
                conn.execute("INSERT INTO metadata VALUES (?)", (pbf.stat().st_mtime,))
                conn.executemany("INSERT INTO features VALUES (?, ?, ?, ?, ?)", read_features(pbf, progress))
            progress(None)
            os.replace(temporary, index)
        finally:
            temporary.unlink(missing_ok=True)
    return index


def query_indexes(indexes, lat, lon, radius_km):
    circle = circle_geometry(lat, lon, radius_km)
    south, north = circle.bounds[1], circle.bounds[3]
    rows = {}
    for index in indexes:
        with closing(sqlite3.connect(index)) as conn:
            for kind, ref, latitude, longitude, tags in conn.execute(
                "SELECT kind, id, lat, lon, tags FROM features WHERE lat BETWEEN ? AND ?", (south, north),
            ):
                rows.setdefault((kind, ref), {
                    "type": REGION_NAMES[kind], "id": ref, "lat": latitude, "lon": longitude, "tags": json.loads(tags),
                })
    return rows.values()
