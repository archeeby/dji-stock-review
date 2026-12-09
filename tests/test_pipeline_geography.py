import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

from candidate_reviews import atomic_json, key_for
from geographic_enrichment import Overpass, map_url
from run_pipeline import open_geo_lookup, process_video

ROOT = Path(__file__).resolve().parents[1]
GPS = (44.2, 15.5)
OBJECT = {"type": "way", "id": 1, "lat": 44.201, "lon": 15.5,
          "tags": {"name": "Stone Bridge", "material": "concrete", "bridge:structure": "arch"}}
STOCK = {"title": "Concrete Arch Bridge over a River",
         "description": "A concrete arch bridge spans the river.",
         "keywords": ["bridge", "river", *(f"term {i}" for i in range(15))]}


class PipelineGeographyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "metadata/geographic_lookup_cache.json"
        self.calls = []
        self.video, self.work, self.clips = self.fixture("a.MP4")
        atomic_json(self.root / "metadata/location_details_cache.json",
                    {"44.2000,15.5000": {"city": "Example City", "country": "Example Country",
                                         "location": "Example City, Example Country"}})
        self.mock_run = self.enterContext(patch("run_pipeline.run", side_effect=self.produce))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def fixture(self, name, titles=None):
        video = self.root / "originals" / name
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"fixture original")
        folder = self.root / "metadata/videos" / video.stem
        clips = [{"id": f"auto_{i:02}", "start": i * 5, "end": i * 5 + 5}
                 for i in range(1, len(titles or [STOCK["title"]]) + 1)]
        atomic_json(folder / "camera_motion.json", {"filename": name})
        atomic_json(folder / "composition_analysis.json", {"filename": name})
        atomic_json(folder / "clip_candidates.json", {"source": name, "clips": clips})
        for clip, title in zip(clips, titles or [STOCK["title"]]):
            atomic_json(folder / "ai" / f"{clip['id']}.json",
                        {"source": name, "clip": clip, "analysis": {"scene": title}})
        return video, folder, clips

    def produce(self, script, candidates, ai_dir, stock_dir, *options):
        self.assertEqual(script, "generate_stock_metadata_batch.py")
        self.calls.append(options)
        data = json.loads(candidates.read_text())
        for clip in data["clips"]:
            target = stock_dir / f"{clip['id']}.json"
            if target.exists() and len(json.loads(target.read_text())["metadata"]["keywords"]) >= 15:
                continue
            analysis = json.loads((ai_dir / target.name).read_text())
            title = analysis["analysis"]["scene"]
            atomic_json(target, {"source": data["source"], "clip": clip, "location": options[1],
                                 "metadata": dict(STOCK, title=title)})

    def test_new_candidate_uses_cache_and_preserves_manual_review_on_rerun(self):
        atomic_json(self.cache, {Overpass.key(GPS, "bridge", 500): [OBJECT]})
        path = self.work / "reviews.json"
        key = key_for(self.video.name, self.clips[0]["id"])
        atomic_json(path, {key: {"description": "Manual concrete arch bridge description.",
                                 "note": "Preserve the scene note", "start": 5.25}})
        with patch("run_pipeline.source_gps", return_value=GPS) as gps, patch(
            "geographic_enrichment.urlopen", side_effect=AssertionError("offline")
        ):
            process_video(self.video, self.root, None, open_geo_lookup(self.root, False))
            before = path.read_bytes()
            process_video(self.video, self.root, None, open_geo_lookup(self.root, False))
        saved = json.loads(before)[key]
        self.assertEqual(saved["description"], "Manual concrete arch bridge description.")
        self.assertEqual(saved["note"], "Preserve the scene note")
        self.assertEqual(saved["start"], 5.25)
        self.assertTrue(saved["title"].startswith("Stone Bridge"))
        self.assertEqual(saved["geographic_origin"], "pipeline")
        self.assertEqual(map_url(saved["geographic_object"]["gps"]),
                         "https://www.google.com/maps/search/?api=1&query=44.201,15.5")
        self.assertNotIn("status", saved)
        still_generated = json.loads((self.work / "stock_metadata/auto_01.json").read_text())
        self.assertEqual(still_generated["metadata"], STOCK)
        self.assertEqual(path.read_bytes(), before)
        gps.assert_called_once()
        self.mock_run.assert_called_once()

    def test_cache_miss_saves_locality_and_allows_later_cli_upgrade(self):
        lookup = open_geo_lookup(self.root, False)
        with patch("run_pipeline.source_gps", return_value=GPS):
            process_video(self.video, self.root, None, lookup)
        path = self.work / "reviews.json"
        saved = next(iter(json.loads(path.read_text()).values()))
        self.assertNotIn("geographic_object", saved)
        self.assertIn("Example City", saved["geographic_locality_keywords"])
        self.assertEqual(lookup.requests, 0)
        from geographic_enrichment import run
        atomic_json(self.cache, {Overpass.key(GPS, "bridge", 500): [OBJECT]})
        with patch("geographic_enrichment.source_gps", return_value=GPS):
            rows = run(self.root, Overpass(self.cache), [{"source": self.video.name, "folder": self.work.name}],
                       {"pending"}, set(), 1, self.root / "backup")
        self.assertTrue(rows[0]["applied"])
        saved = next(iter(json.loads(path.read_text()).values()))
        self.assertEqual(saved["geographic_origin"], "cli")
        self.assertEqual(saved["geographic_object"]["name"], "Stone Bridge")

    def test_provider_failure_stops_requests_and_generation_still_succeeds(self):
        lookup = open_geo_lookup(self.root, True)
        with patch("run_pipeline.source_gps", return_value=GPS), patch(
            "geographic_enrichment.urlopen", side_effect=URLError("temporary failure")
        ) as request:
            process_video(self.video, self.root, None, lookup)
        request.assert_called_once()
        self.assertTrue(lookup.blocked)
        self.assertFalse(self.cache.exists())
        self.assertTrue((self.work / "stock_metadata/auto_01.json").is_file())
        saved = next(iter(json.loads((self.work / "reviews.json").read_text()).values()))
        self.assertIn("Example City", saved["keywords"])

    def test_existing_generated_and_nonpending_reviews_remain_unchanged(self):
        path = self.work / "reviews.json"
        key = key_for(self.video.name, self.clips[0]["id"])
        atomic_json(path, {key: {"status": "approved", "title": "Manual title"}})
        before_review = path.read_bytes()
        atomic_json(self.cache, {Overpass.key(GPS, "bridge", 500): [OBJECT]})
        with patch("run_pipeline.source_gps", return_value=GPS):
            process_video(self.video, self.root, None, open_geo_lookup(self.root, False))
        self.assertEqual(path.read_bytes(), before_review)
        metadata = self.work / "stock_metadata/auto_01.json"
        original = json.loads(metadata.read_text())
        atomic_json(metadata, dict(original, location="Historic locality"))
        before_metadata = metadata.read_bytes()
        with patch("run_pipeline.source_gps", side_effect=AssertionError("unchanged work")):
            process_video(self.video, self.root, None, open_geo_lookup(self.root, False))
        self.assertEqual(metadata.read_bytes(), before_metadata)
        self.assertEqual(path.read_bytes(), before_review)
        self.mock_run.assert_called_once()

    def test_short_previous_stock_metadata_still_reaches_the_generation_stage(self):
        target = self.work / "stock_metadata/auto_01.json"
        atomic_json(target, {"clip": self.clips[0], "location": "Historical locality",
                             "metadata": dict(STOCK, keywords=STOCK["keywords"][:8])})
        with patch("run_pipeline.source_gps", return_value=GPS):
            process_video(self.video, self.root, None, open_geo_lookup(self.root, False))
        self.mock_run.assert_called_once()
        self.assertEqual(json.loads(target.read_text())["metadata"], STOCK)
        self.assertFalse((self.work / "reviews.json").exists())

    def test_missing_gps_and_unreadable_cache_leave_ordinary_metadata(self):
        self.cache.write_text("{bad json")
        lookup = open_geo_lookup(self.root, True)
        self.assertIsNone(lookup)
        with patch("run_pipeline.source_gps", return_value=None):
            process_video(self.video, self.root, None, lookup)
        metadata = json.loads((self.work / "stock_metadata/auto_01.json").read_text())
        self.assertEqual(metadata["location"], "Unknown")
        self.assertFalse((self.work / "reviews.json").exists())
        self.assertEqual(self.cache.read_text(), "{bad json")

    def test_live_batch_shares_request_budget_across_videos(self):
        titles = ["A Concrete Bridge", "A River", "A Mountain"]
        self.fixture("a.MP4", titles)
        self.fixture("b.MP4", titles)
        with patch.dict(os.environ, {"DJI_STOCK_ROOT": str(self.root)}), patch.object(
            sys, "argv", ["run_batch.py", "--geo-live"]
        ), patch("run_pipeline.source_gps", side_effect=[GPS, (44.3, 15.6)]), patch(
            "geographic_enrichment.time.sleep"
        ) as pause, patch("geographic_enrichment.urlopen") as request, patch("subprocess.run") as command:
            request.return_value.__enter__.return_value.read.return_value = b'{"elements":[]}'
            command.return_value.returncode = 1  # Synthetic macOS health probes only.
            command.return_value.stdout = ""
            runpy.run_path(str(ROOT / "run_batch.py"), run_name="__main__")
        self.assertEqual(request.call_count, 4)
        self.assertEqual(pause.call_count, 3)
        self.assertEqual(len(json.loads(self.cache.read_text())), 4)
        self.assertEqual(len(self.calls), 2)
        logs = json.loads((self.root / "metadata/batch_results.json").read_text())
        self.assertEqual([entry["status"] for entry in logs], ["success", "success"])
