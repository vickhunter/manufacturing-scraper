import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import osmium
from shapely.geometry import box, mapping

from geofabrik import ExtractError, REGION_TTL, prepare_index, query_indexes, select_regions


def feature(slug, geometry, parent="world"):
    return {
        "properties": {"id": slug, "name": slug, "parent": parent, "urls": {"pbf": f"https://example.com/{slug}"}},
        "geometry": mapping(geometry),
    }


class RegionSelectionTests(unittest.TestCase):
    def test_selects_smallest_full_cover_and_falls_back_to_multiple(self):
        regions = [
            feature("continent", box(-10, -5, 10, 5), parent=None),
            feature("west", box(-5, -3, 0, 3)),
            feature("east", box(0, -3, 5, 3)),
            feature("small", box(.5, -.5, 1.5, .5)),
        ]
        self.assertEqual([region.slug for region in select_regions(regions, 0, 1, 40)], ["small"])
        self.assertEqual({region.slug for region in select_regions(regions, 0, 0, 40)}, {"west", "east"})
        with self.assertRaisesRegex(ExtractError, "fully cover"):
            select_regions(regions, 0, 20, 40)

    def test_combines_top_level_regions_when_no_single_region_covers(self):
        regions = [
            feature("north", box(-3, 0, 3, 3), parent=None),
            feature("south", box(-3, -3, 3, 0), parent=None),
        ]
        self.assertEqual({region.slug for region in select_regions(regions, 0, 0, 100)}, {"north", "south"})

    def test_splits_search_across_antimeridian(self):
        regions = [
            feature("west", box(-180, -3, -178, 3)),
            feature("east", box(178, -3, 180, 3)),
        ]
        self.assertEqual({region.slug for region in select_regions(regions, 0, 179.9, 40)}, {"west", "east"})


class RegionIndexTests(unittest.TestCase):
    def test_creates_cache_parents_for_nested_region(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            region, = select_regions([feature("us/texas", box(-1, -1, 1, 1))], 0, 0, 40)
            with patch("geofabrik.download", side_effect=ExtractError("Stop before downloading")) as fetch:
                with self.assertRaisesRegex(ExtractError, "Stop before downloading"):
                    prepare_index(root, region, lambda message: None)
            self.assertEqual(fetch.call_args.args[1], root / "us/texas.osm.pbf")
            self.assertTrue((root / "us/texas.lock").exists())

    def test_indexes_named_nodes_way_centroids_and_relation_centroids_once(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            data = root / "fixture.osm"
            data.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
  <node id="1" lat="0" lon="0"><tag k="name" v="Steel mill"/><tag k="man_made" v="works"/><tag k="contact:phone" v="+123"/></node>
  <node id="2" lat="0" lon="0.01"><tag k="name" v="Park"/><tag k="leisure" v="park"/></node>
  <node id="3" lat="0.02" lon="0.01"/>
  <node id="4" lat="0.02" lon="0"/>
  <way id="1"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/>
    <tag k="name" v="Cutlery"/><tag k="industrial" v="factory"/><tag k="website" v="https://example.com"/>
  </way>
  <relation id="1"><member type="way" ref="1" role="outer"/>
    <tag k="type" v="multipolygon"/><tag k="name" v="Metalworks"/><tag k="product" v="steel"/><tag k="email" v="info@example.com"/>
  </relation>
</osm>""")
            fixture = root / "fixture.osm.pbf"
            with osmium.SimpleWriter(fixture) as writer:
                for obj in osmium.FileProcessor(data):
                    writer.add(obj)
            region, = select_regions([feature("demo", box(-1, -1, 1, 1))], 0, 0, 40)
            progress = []
            with patch("geofabrik.download", side_effect=lambda region, path, report: shutil.copyfile(fixture, path)) as fetch:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    indexes = list(pool.map(lambda _: prepare_index(root, region, progress.append), range(2)))
                self.assertEqual(indexes[0], indexes[1])
                self.assertEqual(fetch.call_count, 1)
                with sqlite3.connect(indexes[0]) as conn:
                    downloaded, = conn.execute("SELECT downloaded_at FROM metadata").fetchone()
                with patch("geofabrik.time.time", return_value=downloaded + REGION_TTL + 1):
                    prepare_index(root, region, progress.append)
                    self.assertEqual(fetch.call_count, 2)
            rows = {row["type"]: row for row in query_indexes(indexes, 0, 0, 40)}
            self.assertEqual({row["tags"]["name"] for row in rows.values()}, {"Steel mill", "Cutlery", "Metalworks"})
            self.assertAlmostEqual(rows["way"]["lat"], .01)
            self.assertAlmostEqual(rows["relation"]["lon"], .005)
            self.assertEqual(rows["node"]["tags"]["contact:phone"], "+123")
            self.assertEqual(rows["relation"]["tags"]["email"], "info@example.com")
            self.assertTrue(any("centroids" in message for message in progress))
