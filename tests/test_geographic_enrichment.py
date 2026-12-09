import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

from candidate_reviews import atomic_json
from geographic_enrichment import (Overpass, enrich_metadata, map_url, nearest_point,
                                   run, subject)
from resolve_location import get_gps, valid_gps
from workspace_paths import same_export


GPS = (44.22, 15.53)
TEXT = {
    "title": "Red Arch Bridge over a Rocky Valley",
    "description": "A red arch bridge spans a rocky waterway.",
    "keywords": ["Croatia", "bridge", "rocky valley"],
}


def bridge(osm_id=1, name="Maslenički most", **tags):
    return {"type": "way", "id": osm_id, "lat": 44.221, "lon": 15.53,
            "tags": {"name": name, "bridge:structure": "arch", "colour": "red", **tags}}


class GeographicEnrichmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "lookup.json"

    def lookup(self, entries):
        self.cache.write_text(json.dumps(entries))
        return Overpass(self.cache)

    def evaluate(self, elements, review=None):
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): elements})
        return enrich_metadata(TEXT, review or {}, GPS, lookup, {"city": "Posedarje"})

    def test_valid_gps_and_maps(self):
        for invalid in [(0, 0), (False, 1), (float("nan"), 1), (50, 181), (None, 1)]:
            self.assertFalse(valid_gps(*invalid))
            self.assertIsNone(map_url(invalid))
        self.assertEqual(map_url(GPS), "https://www.google.com/maps/search/?api=1&query=44.22,15.53")
        with patch("resolve_location._cached_enrichment", return_value=None), patch(
            "resolve_location.subprocess.run"
        ) as process:
            process.return_value.stdout = "[]"
            self.assertIsNone(get_gps(self.root / "original.MP4"))

    def test_subject_selection(self):
        self.assertEqual(subject(TEXT), "bridge")
        self.assertIsNone(subject(dict(TEXT, title="Coastal Cityscape with Beach", description="A beach fronts the city")))
        self.assertEqual(subject(dict(TEXT, title="Historic Castle and Cityscape")), "castle")
        self.assertEqual(subject(dict(TEXT, title="Beach Swimming and Distant Mountains")), "beach")
        self.assertEqual(subject(dict(TEXT, title="Mountain Valley with River")), "river")
        self.assertEqual(subject(dict(TEXT, title="From Above", description="", keywords=["lake"])), "lake")
        self.assertIsNone(subject(dict(TEXT, title="Lake and River", description="Lake and river")))

    def test_match_deduplicates_and_preserves_manual_fields(self):
        result = self.evaluate([bridge(), bridge(), bridge(2)], {"title": "My red arch bridge"})
        self.assertEqual(result["after"]["title"], "My red arch bridge")
        self.assertIn("Maslenički most", result["after"]["description"])
        self.assertEqual(result["after"]["keywords"], "Croatia, bridge, rocky valley, Maslenički most")
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(len(result["object"]["osm"]), 2)
        original = dict(TEXT, keywords=["bridge", "rocky valley", "Bridge"])
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): [bridge()]})
        deduped = enrich_metadata(original, {}, GPS, lookup, {})
        self.assertEqual(deduped["after"]["keywords"].lower().split(", ").count("bridge"), 1)

    def test_proximity_and_multiple_plausible_objects_are_insufficient(self):
        for elements in ([bridge(colour="blue")], [bridge(), bridge(2, "Another bridge")]):
            result = self.evaluate(elements)
            self.assertIsNone(result["object"])
            self.assertEqual(result["before"], result["after"])
        self.assertEqual(self.evaluate([])["reason"], "no named match")
        self.assertEqual(self.evaluate([bridge()], {"status": "rejected"})["reason"], "rejected")

    def test_geometry_uses_nearby_segment(self):
        way = {"geometry": [{"lat": 44.221, "lon": 15.52}, {"lat": 44.221, "lon": 15.54}]}
        latitude, longitude = nearest_point(GPS, way)
        self.assertAlmostEqual(latitude, 44.221)
        self.assertAlmostEqual(longitude, GPS[1])

    def test_cache_distinguishes_empty_result_from_failure(self):
        lookup = Overpass(self.cache, live=True)
        with patch("geographic_enrichment.urlopen", side_effect=URLError("timeout")) as request:
            self.assertIsNone(lookup.search(GPS, "bridge", 500)[0])
            self.assertIsNone(lookup.search(GPS, "river", 500)[0])
            request.assert_called_once()
        self.assertFalse(self.cache.exists())
        lookup = Overpass(self.cache, live=True)
        with patch("geographic_enrichment.urlopen") as request:
            request.return_value.__enter__.return_value.read.return_value = b'{"elements":[]}'
            self.assertEqual(lookup.search(GPS, "bridge", 500), ([], "live lookup"))
            request.assert_called_once()
        self.assertEqual(Overpass(self.cache).search(GPS, "bridge", 500), ([], "cache hit"))

    def test_dry_run_apply_and_rerun_preserve_decisions_and_video(self):
        root = self.root
        source = root / "originals/drone.MP4"
        source.parent.mkdir()
        source.write_bytes(b"original")
        folder = root / "metadata/videos/folder"
        clips = [{"id": clip, "start": 2, "end": 8} for clip in ("approved", "pending", "rejected")]
        atomic_json(folder / "clip_candidates.json", {"clips": clips, "source": source.name})
        for clip in clips:
            atomic_json(folder / "stock_metadata" / (clip["id"] + ".json"), {"metadata": TEXT})
        reviews_path = folder / "reviews.json"
        reviews = {"drone_approved.mp4": {"status": "approved", "start": 3, "end": 9,
                                          "note": "keep", "keywords": "hand,edited"},
                   "drone_rejected.mp4": {"status": "rejected"}}
        atomic_json(reviews_path, reviews)
        export = root / "exports/approved/folder/drone_approved.mp4"
        export.parent.mkdir(parents=True)
        export.write_bytes(b"approved video")
        spec = {"source": str(source), "source_size": len(b"original"),
                "source_mtime_ns": source.stat().st_mtime_ns, "start": 3, "end": 9}
        manifest = export.with_name(export.name + ".source.json")
        atomic_json(manifest, spec)
        csv_path = export.with_name("approved_metadata.csv")
        with csv_path.open("w", newline="") as file:
            csv.writer(file).writerows([["Filename", "Title", "Description", "Keywords"],
                                        [export.name, TEXT["title"], TEXT["description"], "hand,edited"]])
        protected = [source, reviews_path, export, manifest, csv_path,
                     folder / "stock_metadata/approved.json"]
        original = [path.read_bytes() for path in protected]
        args = (root, self.lookup({Overpass.key(GPS, "bridge", 500): [bridge()]}),
                [{"source": source.name, "folder": folder.name}])
        with patch("geographic_enrichment.source_gps", return_value=GPS):
            preview = run(*args, {"approved"}, set(), 10)
            self.assertEqual([row["clip"] for row in preview], ["approved"])
            self.assertFalse(preview[0]["applied"])
            self.assertEqual([path.read_bytes() for path in protected], original)
            first = run(*args, {"approved", "pending"}, set(), 10, root / "backup")
            second = run(*args, {"approved", "pending"}, set(), 10, root / "backup2")
        self.assertEqual([row["clip"] for row in first], ["approved", "pending"])
        self.assertTrue(all(row["applied"] for row in first))
        self.assertTrue(all(row["reason"] == "already enriched" for row in second))
        self.assertFalse((root / "backup2").exists())
        saved = json.loads(reviews_path.read_text())
        self.assertEqual({key: saved["drone_approved.mp4"][key] for key in reviews["drone_approved.mp4"]},
                         reviews["drone_approved.mp4"])
        self.assertEqual(saved["drone_rejected.mp4"], reviews["drone_rejected.mp4"])
        self.assertNotIn("status", saved["drone_pending.mp4"])
        exported = json.loads(manifest.read_text())
        self.assertTrue(same_export(exported, spec, root))
        self.assertEqual(exported["metadata"]["Keywords"], "hand,edited")
        with csv_path.open(newline="") as file:
            self.assertEqual(next(csv.DictReader(file))["Keywords"], "hand,edited")
        self.assertEqual(export.read_bytes(), original[2])
        self.assertEqual(source.read_bytes(), original[0])
        self.assertEqual(protected[-1].read_bytes(), original[-1])
        self.assertEqual((root / "backup" / manifest.relative_to(root)).read_bytes(), original[3])
