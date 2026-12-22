import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from stock.publications import POND5_PILOT, Publishing

FIXTURE = Path(__file__).parent / "fixtures" / "dji" / "354022_DJI_0408.MP4"
CSV_FIXTURES = Path(__file__).parent / "fixtures" / "publishing-csv"


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class PublishingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        gps = patch("stock.records.get_gps", side_effect=lambda path: (
            (43.21, 17.12) if path.stem.startswith("B") else (40.21, 19.12)))
        self.addCleanup(gps.stop)
        gps.start()
        self.probe = patch("stock.platforms.pond5._validate_video", return_value=None)
        self.probe.start()
        self.addCleanup(self.probe.stop)
        self.adobe_probe = patch("stock.platforms.adobe._validate_video", return_value=None)
        self.adobe_probe.start()
        self.addCleanup(self.adobe_probe.stop)
        save(self.root / "metadata/location_details_cache.json", {
            "43.2100,17.1200": {"country": "Croatia"}, "40.2100,19.1200": {"country": "Albania"},
        })
        self.publish = Publishing(self.root, "pond5")

    def add_clip(self, source, candidate="auto_01", status="approved", real_media=False):
        original = self.root / "originals" / f"{source}.MP4"
        original.parent.mkdir(exist_ok=True)
        if not original.exists():
            original.write_bytes(b"fixture original")
        filename = f"{source}_{candidate}.mp4"
        export = self.root / "exports/approved" / source / filename
        export.parent.mkdir(parents=True, exist_ok=True)
        if real_media:
            shutil.copyfile(FIXTURE, export)
        else:
            export.write_bytes(filename.encode())
        path = self.root / "metadata/videos" / source / "reviews.json"
        reviews = json.loads(path.read_text()) if path.exists() else {}
        reviews[filename] = dict(
            status=status, title=f"Aerial view of a {source} mountain valley", start=0, end=13,
            description="Forest landscape, mountain peaks and winding valley",
            keywords="forest, landscape, nature, drone, aerial, trees, hiking, green, mountains, valley",
        )
        save(path, reviews)
        save(export.with_suffix(".mp4.source.json"), dict(
            source=str(original), source_size=original.stat().st_size,
            source_mtime_ns=original.stat().st_mtime_ns, start=0, end=13,
        ))
        return f"{original.name}/{filename}", export, path

    def test_selection_counts_country_determinism_price_and_platform_isolation(self):
        b, _, _ = self.add_clip("B")
        a2, _, _ = self.add_clip("A", "auto_02")
        a1, original_export, _ = self.add_clip("A")
        self.add_clip("C", status="pending")
        records = self.publish.records()
        self.assertEqual(self.publish.counts(records, {})["eligible"], 3)
        self.assertEqual(list(self.publish.eligible(records, {}, country="Albania")), [a1, a2])
        self.assertEqual(list(self.publish.eligible(records, {}, country="Croatia")), [b])
        batch = self.publish.prepare(1, country="Albania", price="12.50")
        self.assertEqual(list(batch["entries"]), [a1])
        [entry] = batch["entries"].values()
        staged = self.publish.folder / entry["filename"]
        self.assertTrue(staged.samefile(original_export))
        with self.assertRaisesRegex(ValueError, "current batch"):
            self.publish.prepare(1)
        self.publish.update_batch(batch["id"], "submitted", [a1])
        self.assertEqual(self.publish.counts(records, self.publish.state()), {"eligible": 2, "submitted": 1})
        adobe = Publishing(self.root, "adobe")
        self.assertIn(a1, adobe.eligible(records, self.publish.state()))
        self.assertEqual(len(adobe.prepare(1)["entries"]), 1)

    def test_publishing_csv_matches_marketplace_golden_files(self):
        source = "Aerial_Coastline_Long_Source (2)"
        key, export, review_path = self.add_clip(source)
        reviews = json.loads(review_path.read_text())
        reviews[export.name].update(
            title="Vlorë Coast, at sunset",
            description='A cove, called "the inlet".\nRocky hills behind it.',
            keywords=", ".join(
                ["Vlorë", "coast", "COAST", "aerial", "water", "hill", "sunset", "travel",
                 "horizon", "Albania", "shore"] + [f"tag{i:02}" for i in range(1, 44)]
            ),
        )
        save(review_path, reviews)
        save(self.root / "metadata/location_details_cache.json", {
            "40.2100,19.1200": {"city": "Vlorë", "region": "Vlorë County", "country": "Albania"},
        })
        _, short_export, short_review = self.add_clip("00_Too_Few_Keywords")
        for platform, filename_column, minimum, options in (
            ("adobe", "Filename", 7, {}),
            ("pond5", "OriginalFilename", 10, {"price": "39"}),
        ):
            with self.subTest(platform=platform):
                review = json.loads(short_review.read_text())
                review[short_export.name]["keywords"] = ", ".join(f"short{i}" for i in range(minimum - 1))
                save(short_review, review)
                publishing = Publishing(self.root, platform)
                batch = publishing.prepare(1, **options)
                self.assertEqual(list(batch["entries"]), [key])
                actual = publishing.csv.read_bytes()
                self.assertEqual(actual, (CSV_FIXTURES / f"{platform}.csv").read_bytes())
                with publishing.csv.open(encoding="utf-8", newline="") as stream:
                    row, = csv.DictReader(stream)
                self.assertEqual(row, batch["entries"][key]["row"])
                staged, = publishing.folder.glob("*.mp4")
                self.assertEqual(row[filename_column], staged.name)
                self.assertTrue(staged.samefile(export))
                review[short_export.name]["keywords"] += ", last keyword"
                save(short_review, review)
                eligible = publishing.eligible(publishing.records(), {}, batch)
                self.assertEqual([entry["original_filename"] for entry in eligible.values()], [short_export.name])

    def test_restart_partial_confirmation_and_cancel_after_upload(self):
        a, export, _ = self.add_clip("A")
        b, _, _ = self.add_clip("B")
        c, _, _ = self.add_clip("C")
        batch = self.publish.prepare(3)
        restarted = Publishing(self.root, "pond5")
        self.assertEqual(restarted.batch(), batch)
        restarted.update_batch(batch["id"], "uploaded", [a, b])
        self.assertEqual(restarted.state()["pond5"][a]["status"], "uploaded")
        self.assertTrue(restarted.ready(batch, restarted.state(), restarted.records()))
        restarted.update_batch(batch["id"], "submitted", [a])
        self.assertEqual(set(restarted.remaining(batch, restarted.state())), {b, c})
        self.assertFalse((restarted.folder / export.name).exists())
        self.assertTrue(export.is_file())
        unknown = restarted.folder / "keep.txt"
        unknown.write_text("owner file")
        restarted.update_batch(batch["id"], "cancel")
        self.assertTrue(unknown.is_file())
        self.assertIsNone(restarted.batch())
        self.assertEqual(restarted.state()["pond5"][a]["status"], "submitted")
        self.assertEqual(restarted.state()["pond5"][b]["status"], "uploaded")
        restarted.submit_uploaded([b])
        self.assertEqual(restarted.state()["pond5"][b]["status"], "submitted")
        self.assertNotIn(c, restarted.state()["pond5"])

    def test_submitted_records_survive_cleanup_failure_then_resume(self):
        key, export, _ = self.add_clip("A")
        batch = self.publish.prepare(1)
        staged = self.publish.folder / export.name
        with patch("stock.publications.remove_verified_managed_file", side_effect=OSError("cleanup blocked")):
            with self.assertRaisesRegex(OSError, "cleanup blocked"):
                self.publish.update_batch(batch["id"], "submitted", [key])
        self.assertEqual(self.publish.state()["pond5"][key]["status"], "submitted")
        self.assertTrue(staged.exists())
        self.publish.update_batch(batch["id"], "resume")
        self.assertIsNone(self.publish.batch())
        self.assertFalse(staged.exists())
        self.assertTrue(export.is_file())
        self.publish.moderate(key, "returned")
        self.assertEqual(self.publish.eligible(self.publish.records(), self.publish.state()), {})
        retried = self.publish.prepare(1, retry=True)
        self.assertIn(key, retried["entries"])
        self.assertTrue(self.publish.ready(retried, self.publish.state(), self.publish.records()))

    def test_replaced_link_and_unmanaged_batch_folder_are_preserved(self):
        key, export, _ = self.add_clip("A")
        legacy = self.root / "platforms/pond5/upload/legacy.mp4"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"historical copy")
        self.publish.folder.mkdir()
        unknown = self.publish.folder / "keep.mp4"
        unknown.write_bytes(b"unmanaged")
        with self.assertRaisesRegex(ValueError, "without a batch manifest"):
            self.publish.prepare(1)
        self.assertFalse(self.publish.manifest.exists())
        unknown.unlink()
        batch = self.publish.prepare(1)
        staged = self.publish.folder / export.name
        staged.unlink()
        staged.write_bytes(b"replacement")
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.publish.update_batch(batch["id"], "cancel")
        self.assertEqual(staged.read_bytes(), b"replacement")
        self.assertEqual(legacy.read_bytes(), b"historical copy")
        self.assertEqual(export.read_bytes(), export.name.encode())
        self.assertEqual(self.publish.state(), {})
        self.assertTrue(self.publish.batch()["cancelled"])

    def test_malformed_state_and_manifest_fail_closed(self):
        self.add_clip("A")
        save(self.publish.ledger, {"pond5": {"bad": {"status": "invalid"}}})
        previous = self.publish.ledger.read_bytes()
        with self.assertRaisesRegex(ValueError, "Malformed publications"):
            self.publish.prepare(1)
        self.assertEqual(self.publish.ledger.read_bytes(), previous)
        self.assertFalse(self.publish.folder.exists())
        save(self.publish.ledger, {})
        save(self.publish.manifest, [])
        with self.assertRaisesRegex(ValueError, "Malformed publishing batch"):
            self.publish.prepare(1)
        self.assertEqual(self.publish.manifest.read_text(), "[]")

    def test_pilot_reserved_then_explicitly_registered_and_not_overwritten(self):
        keys = {}
        for filename, marketplace_id in POND5_PILOT.items():
            source, suffix = filename[:-4].rsplit("_auto_", 1)
            key, _, _ = self.add_clip(source, f"auto_{suffix}")
            keys[key] = marketplace_id
        self.assertFalse(self.publish.eligible(self.publish.records(), {}))
        self.assertFalse(self.publish.ledger.exists())
        self.publish.register_pond5_pilot()
        for key, marketplace_id in keys.items():
            entry = self.publish.state()["pond5"][key]
            self.assertEqual((entry["status"], entry["item_id"]), ("submitted", marketplace_id))
        key = next(iter(keys))
        self.publish.moderate(key, "published")
        self.publish.register_pond5_pilot()
        self.assertEqual(self.publish.state()["pond5"][key]["status"], "published")

    def test_changed_review_warns_but_already_submitted_file_can_be_recorded(self):
        key, export, review_path = self.add_clip("A")
        batch = self.publish.prepare(1)
        reviews = json.loads(review_path.read_text())
        reviews[export.name]["title"] = "New approved title"
        save(review_path, reviews)
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        self.publish.update_batch(batch["id"], "submitted", [key])
        self.assertEqual(self.publish.state()["pond5"][key]["status"], "submitted")

    def test_interrupted_preparation_resumes_with_csv_and_matching_hardlink(self):
        key, export, _ = self.add_clip("A")
        with patch("stock.publications.write_csv", side_effect=OSError("interrupted CSV")):
            with self.assertRaisesRegex(OSError, "interrupted CSV"):
                self.publish.prepare(1)
        batch = self.publish.batch()
        self.assertIn(key, batch["entries"])
        (self.publish.folder / ".pond5.csv-interrupted.tmp").write_text("partial")
        (self.publish.folder / "..managed-files.json-interrupted.tmp").write_text("partial")
        self.publish.update_batch(batch["id"], "resume")
        self.assertTrue(self.publish.ready(batch, {}, self.publish.records()))
        self.assertTrue((self.publish.folder / export.name).samefile(export))

    def test_pond5_csv_corrects_known_vlora_typo_without_editing_review(self):
        key, export, review_path = self.add_clip("Vlora")
        reviews = json.loads(review_path.read_text())
        reviews[export.name]["description"] = "Aerial view of Vl:ora's coastline in Vlora."
        save(review_path, reviews)
        before = review_path.read_bytes()
        batch = self.publish.prepare(1)
        with self.publish.csv.open(newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual(row["Description"], "Aerial view of Vlora's coastline in Vlora.")
        self.assertNotIn("Price", row)
        self.assertEqual(batch["entries"][key]["row"], row)
        self.assertEqual(review_path.read_bytes(), before)

    def test_adobe_regenerates_legacy_csv_after_interruption_without_touching_links(self):
        key, export, review_path = self.add_clip("Vlorë")
        adobe = Publishing(self.root, "adobe")
        batch = adobe.prepare(1)
        adobe.update_batch(batch["id"], "uploaded", [key])
        latest = adobe.batch()
        entry = latest["entries"][key]
        self.assertTrue(adobe.csv.read_bytes().startswith(b"Filename,Title,Keywords,Category,Releases\n"))
        row = dict(entry["row"])
        row.pop("Releases")
        row["Category"] = ""
        entry["row"] = row
        save(adobe.manifest, latest)
        with adobe.csv.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
        before_csv = adobe.csv.read_bytes()
        staged = adobe.folder / entry["filename"]
        before = (staged.stat(), export.stat(), adobe.ledger.read_bytes(), review_path.read_bytes(),
                  (adobe.folder / ".managed-files.json").read_bytes())
        self.assertFalse(adobe.ready(adobe.batch(), adobe.state(), adobe.records()))
        with patch("stock.publications.write_csv", side_effect=OSError("interrupted Adobe CSV")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                adobe.regenerate_csv(batch["id"])
        self.assertEqual(adobe.csv.read_bytes(), before_csv)
        with patch("stock.publications.apply_sync", side_effect=AssertionError("staging must not run")):
            adobe.regenerate_csv(batch["id"])
        self.assertEqual(adobe.batch(), batch)
        self.assertTrue(adobe.ready(batch, adobe.state(), adobe.records()))
        data = adobe.csv.read_bytes()
        self.assertIn("Vlorë".encode(), data)
        self.assertNotIn(b"\r", data)
        self.assertTrue(staged.samefile(export))
        after = (staged.stat(), export.stat(), adobe.ledger.read_bytes(), review_path.read_bytes(),
                 (adobe.folder / ".managed-files.json").read_bytes())
        self.assertEqual(after, before)

    def test_adobe_regeneration_refuses_unrelated_csv(self):
        self.add_clip("A")
        adobe = Publishing(self.root, "adobe")
        batch = adobe.prepare(1)
        adobe.csv.write_text("Filename,Title,Keywords\nother.mp4,Other,Landscape\n")
        original = adobe.csv.read_bytes()
        with self.assertRaisesRegex(ValueError, "unexpected content"):
            adobe.regenerate_csv(batch["id"])
        self.assertEqual(adobe.csv.read_bytes(), original)
        self.assertEqual(adobe.batch(), batch)

    def test_shutterstock_cli_and_publishing_share_category_validation(self):
        key, export, review_path = self.add_clip("A")
        reviews = json.loads(review_path.read_text())
        reviews[export.name]["keywords"] += ", Albania, Croatia, Greece, resort, tourism, travel"
        save(review_path, reviews)
        shutterstock = Publishing(self.root, "shutterstock")

        def run_cli():
            return subprocess.run(
                [sys.executable, "export_stock_platforms.py", "--root", str(self.root),
                 "--platform", "shutterstock"],
                check=True, capture_output=True, text=True, timeout=30,
            )

        run_cli()
        with (shutterstock.folder.parent / "shutterstock.csv").open(newline="") as stream:
            cli_row, = csv.DictReader(stream)
        self.assertEqual(cli_row["Categories"], "Nature")
        self.assertIn("Albania, Croatia, Greece", cli_row["Keywords"])
        overrides = self.root / "metadata/platform_category_overrides.json"
        save(overrides, {export.name: "Travel"})
        self.assertIn("Unsupported Shutterstock video category: Travel", run_cli().stdout)
        exclusions = {}
        self.assertEqual(shutterstock.eligible(shutterstock.records(), {}, exclusions=exclusions), {})
        self.assertIn("Unsupported Shutterstock video category: Travel", exclusions[export])
        save(overrides, {})
        batch = shutterstock.prepare(1)
        self.assertEqual(batch["entries"][key]["row"], cli_row)
        self.assertTrue(shutterstock.ready(batch, shutterstock.state(), shutterstock.records()))

    def test_shutterstock_regenerates_both_legacy_category_orders_after_interruption(self):
        a, export_a, review_a = self.add_clip("A")
        b, export_b, review_b = self.add_clip("B")
        shutterstock = Publishing(self.root, "shutterstock")
        batch = shutterstock.prepare(2)
        shutterstock.update_batch(batch["id"], "uploaded", [a])
        legacy = shutterstock.batch()
        for key, categories in ((a, "Nature, Travel"), (b, "Travel, Nature")):
            legacy["entries"][key]["row"]["Categories"] = categories
        save(shutterstock.manifest, legacy)
        with shutterstock.csv.open("w", newline="") as stream:
            rows = [entry["row"] for entry in legacy["entries"].values()]
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

        staged = [shutterstock.folder / export.name for export in (export_a, export_b)]
        metadata = [shutterstock.ledger, review_a, review_b, shutterstock.folder / ".managed-files.json"]
        before = ([path.stat() for path in [export_a, export_b, *staged]],
                  [path.read_bytes() for path in metadata])
        self.assertFalse(shutterstock.ready(legacy, shutterstock.state(), shutterstock.records()))
        before_csv = shutterstock.csv.read_bytes()
        overrides = self.root / "metadata/platform_category_overrides.json"
        save(overrides, {export_b.name: ["Nature", "Parks/Outdoor"]})
        with self.assertRaisesRegex(ValueError, "Unsupported Shutterstock video category: Parks/Outdoor"):
            shutterstock.regenerate_csv(batch["id"])
        self.assertEqual(shutterstock.batch(), legacy)
        self.assertEqual(shutterstock.csv.read_bytes(), before_csv)
        save(overrides, {})
        with patch("stock.publications.write_csv", side_effect=OSError("interrupted Shutterstock CSV")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                shutterstock.regenerate_csv(batch["id"])
        self.assertEqual(shutterstock.csv.read_bytes(), before_csv)
        with patch("stock.publications.apply_sync", side_effect=AssertionError("staging must not run")):
            shutterstock.regenerate_csv(batch["id"])
        self.assertEqual(shutterstock.batch(), batch)
        with shutterstock.csv.open(newline="") as stream:
            self.assertEqual(list(csv.DictReader(stream)), [entry["row"] for entry in batch["entries"].values()])
        self.assertTrue(shutterstock.ready(batch, shutterstock.state(), shutterstock.records()))
        save(overrides, {export_b.name: ["Buildings/Landmarks", "Nature"]})
        shutterstock.regenerate_csv(batch["id"])
        with shutterstock.csv.open(newline="") as stream:
            self.assertEqual([row["Categories"] for row in csv.DictReader(stream)],
                             ["Nature", "Buildings/Landmarks, Nature"])
        self.assertTrue(shutterstock.ready(shutterstock.batch(), shutterstock.state(), shutterstock.records()))
        self.assertEqual(before, ([path.stat() for path in [export_a, export_b, *staged]],
                                  [path.read_bytes() for path in metadata]))

    def test_platform_media_duration_boundaries_and_bad_probes(self):
        self.probe.stop()
        self.adobe_probe.stop()
        samples = {
            "A149": "4.971633", "AJustShort": "4.999999", "AExact": "5.000000",
            "A150": "5.005000", "AMax": "60.000000", "ATooLong": "60.000001",
            "AMissing": None, "AInvalid": "N/A", "ANonfinite": "NaN",
        }
        paths = {name: self.add_clip(name)[1] for name in samples}

        def fake_probe(command, **kwargs):
            name = Path(command[-1]).parent.name
            duration = samples[name]
            stream = {"codec_name": "h264", "avg_frame_rate": "30000/1001"}
            if duration is not None:
                stream["duration"] = duration
            payload = {"streams": [stream], "format": {"format_name": "mov,mp4", "duration": "5.000000",
                                                              "tags": {"major_brand": "isom"}}}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload).encode())

        records = self.publish.records()
        with patch("stock.media.subprocess.run", side_effect=fake_probe):
            for platform in ("adobe", "pond5"):
                with self.subTest(platform=platform):
                    publishing = Publishing(self.root, platform)
                    excluded = {}
                    eligible = publishing.eligible(records, {}, exclusions=excluded)
                    valid = {"AExact", "A150", "AMax"}
                    self.assertEqual({entry["original_filename"] for entry in eligible.values()},
                                     {paths[name].name for name in valid})
                    for name in ("A149", "AJustShort", "ATooLong"):
                        self.assertIn(f"{float(samples[name])} s", excluded[paths[name]])
                    for name in ("AMissing", "AInvalid", "ANonfinite"):
                        self.assertIn("Unable to verify", excluded[paths[name]])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_real_149_and_150_frame_exports_stage_only_the_150_frame_file(self):
        self.probe.stop()
        self.adobe_probe.stop()
        _, short, _ = self.add_clip("A149")
        key, valid, _ = self.add_clip("A150")
        for path, frames in ((short, 149), (valid, 150)):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            "testsrc2=size=128x72:rate=30000/1001", "-frames:v", str(frames),
                            "-c:v", "libx264", str(path)], check=True)
            sidecar_path = path.with_suffix(".mp4.source.json")
            spec = json.loads(sidecar_path.read_text())
            spec["end"] = 5
            save(sidecar_path, spec)
            review_path = self.root / "metadata/videos" / path.parent.name / "reviews.json"
            reviews = json.loads(review_path.read_text())
            reviews[path.name]["end"] = 5
            save(review_path, reviews)
        for platform, filename_column in (("adobe", "Filename"), ("pond5", "OriginalFilename")):
            with self.subTest(platform=platform):
                publishing = Publishing(self.root, platform)
                batch = publishing.prepare(1)
                self.assertEqual(list(batch["entries"]), [key])
                staged, = publishing.folder.glob("*.mp4")
                self.assertTrue(staged.samefile(valid))
                with publishing.csv.open(newline="") as stream:
                    row, = csv.DictReader(stream)
                self.assertEqual(row[filename_column], staged.name)

    def test_media_failure_in_active_batch_does_not_change_membership_or_status(self):
        key, approved, _ = self.add_clip("Ashort")
        publishing = Publishing(self.root, "adobe")
        batch = publishing.prepare(1)
        publishing.update_batch(batch["id"], "uploaded", [key])
        before = (publishing.manifest.read_bytes(), publishing.ledger.read_bytes(), publishing.csv.read_bytes())
        reason = "Video duration is 4.971633 s."
        with patch("stock.platforms.adobe._validate_video", return_value=reason):
            self.assertFalse(publishing.ready(batch, publishing.state(), publishing.records()))
            self.assertEqual(publishing.media_issues([approved]), {approved: reason})
        self.assertEqual((publishing.manifest.read_bytes(), publishing.ledger.read_bytes(),
                          publishing.csv.read_bytes()), before)
        self.assertTrue((publishing.folder / approved.name).samefile(approved))

    def test_publishing_page_prepares_95_after_explicit_pilot_registration(self):
        for filename in POND5_PILOT:
            source, suffix = filename[:-4].rsplit("_auto_", 1)
            self.add_clip(source, f"auto_{suffix}")
        for index in range(95):
            self.add_clip(f"Fixture{index:03d}")
        with patch.dict("os.environ", {"DJI_STOCK_ROOT": str(self.root)}), patch(
            "stock.publishing_page.get_library_stats", return_value=({"approved": 100, "exported": 100}, [])
        ):
            app = AppTest.from_file(str(FIXTURE.parents[3] / "review_app.py"))
            # Start on Publishing so Review never resolves media from the live library.
            app.session_state["publish-page"] = "Publishing"
            app.run()
            next(button for button in app.button if button.label == "Record these five as submitted").click().run()
            app.number_input[0].set_value(95).run()
            next(button for button in app.button if button.label == "Prepare batch").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            batch = self.publish.batch()
            self.assertEqual(len(batch["entries"]), 95)
            self.assertTrue(any("Finish or cancel the current batch" in text.value for text in app.caption))
            self.assertEqual(len(self.publish.state()["pond5"]), 5)
            self.assertTrue(self.publish.ready(batch, self.publish.state(), self.publish.records()))

    def test_pond5_explains_length_invalid_filename_and_collision(self):
        accepted, _, _ = self.add_clip("A 1")
        _, collision, _ = self.add_clip("A_1")
        _, excluded, review_path = self.add_clip("B")
        reviews = json.loads(review_path.read_text())
        reviews[excluded.name]["title"] = "x" * 81
        save(review_path, reviews)
        records = self.publish.records()
        records[accepted]["review"]["title"] = "x" * 80
        reasons = {}
        self.assertEqual(list(self.publish.eligible(records, {}, exclusions=reasons)), [accepted])
        self.assertIn("Duplicate staging filename", reasons[collision])
        self.assertIn("exceeds 80 characters (81 characters)", reasons[excluded])
        with patch("stock.platforms.pond5.publishing_row", return_value=({}, "invalid", None)):
            reasons.clear()
            self.assertFalse(self.publish.eligible(records, {}, exclusions=reasons))
        self.assertEqual(set(reasons.values()), {"Invalid staging filename"})

    def test_publishing_moderation_requires_a_choice_and_resets_on_clip_change(self):
        a, export_a, _ = self.add_clip("A")
        b, export_b, _ = self.add_clip("B")
        save(self.publish.ledger, {"pond5": {
            a: {"filename": export_a.name, "status": "returned"},
            b: {"filename": export_b.name, "status": "rejected"},
        }})
        with patch.dict("os.environ", {"DJI_STOCK_ROOT": str(self.root)}), patch(
            "stock.publishing_page.get_library_stats", return_value=({"approved": 2, "exported": 2}, [])
        ):
            app = AppTest.from_file(str(FIXTURE.parents[3] / "review_app.py"))
            app.session_state["publish-page"] = "Publishing"
            app.run()
            button = lambda: next(w for w in app.button if w.label == "Save moderation status")
            select = lambda label: next(w for w in app.selectbox if w.label == label)
            self.assertIsNone(select("Moderation outcome").value)
            self.assertTrue(button().disabled)
            select("Moderation outcome").set_value("published").run()
            self.assertFalse(button().disabled)
            select("Clip").set_value(b).run()
            self.assertTrue(button().disabled)
            self.assertIsNone(select("Moderation outcome").value)
            select("Moderation outcome").set_value("published").run()
            button().click().run()
        self.assertEqual(self.publish.state()["pond5"][a]["status"], "returned")
        self.assertEqual(self.publish.state()["pond5"][b]["status"], "published")

    def test_publishing_scopes_counts_and_hides_registered_legacy_pilot(self):
        for filename in POND5_PILOT:
            source, suffix = filename[:-4].rsplit("_auto_", 1)
            self.add_clip(source, f"auto_{suffix}")
        self.publish.register_pond5_pilot()
        for key in self.publish.state()["pond5"]:
            self.publish.moderate(key, "published")
        a, export, _ = self.add_clip("A")
        self.add_clip("B")
        state = self.publish.state()
        state["pond5"][a] = {"filename": export.name, "status": "returned"}
        save(self.publish.ledger, state)
        with patch.dict("os.environ", {"DJI_STOCK_ROOT": str(self.root)}), patch(
            "stock.publishing_page.get_library_stats", return_value=({"approved": 7, "exported": 7}, [])
        ):
            app = AppTest.from_file(str(FIXTURE.parents[3] / "review_app.py"))
            app.session_state["publish-page"] = "Publishing"
            app.run()
            self.assertFalse(any("Register the five" in panel.label for panel in app.expander))
            self.assertTrue(any("Pond5 has approved clips" in caption.value for caption in app.caption))
            self.assertTrue(any("Advisory submission limit" in caption.value for caption in app.caption))
            next(w for w in app.selectbox if w.label == "Country").set_value("Croatia").run()
            self.assertTrue(any("Locally eligible for a new batch (Croatia) **1**" in text.value
                                for text in app.markdown))
            self.assertTrue(any("all countries" in text.value and "Published 5" in text.value
                                for text in app.caption))
            next(w for w in app.checkbox if "retry batch" in w.label).check().run()
            self.assertTrue(any("Returned clips eligible for retry (Croatia) · 0" in text.value
                                for text in app.caption))
            self.assertTrue(next(w for w in app.button if w.label == "Prepare batch").disabled)
            next(w for w in app.selectbox if w.label == "Platform").set_value("istock").run()
            self.assertTrue(any("Candidates for preparation" in text.value for text in app.markdown))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_pond5_checks_mp4_brand_instead_of_shared_demuxer_name(self):
        from stock.media import probe_video
        from stock.platforms import pond5
        mov = self.root / "mislabeled.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(FIXTURE), "-map", "0:v:0",
                        "-c", "copy", "-f", "mov", str(mov)], check=True)
        self.assertEqual(probe_video(mov)[1]["format_name"], probe_video(FIXTURE)[1]["format_name"])
        self.probe.stop()
        self.assertIsNone(pond5._validate_video(FIXTURE, 0, 0, 0))
        self.assertIn("verified H.264 or HEVC MP4", pond5._validate_video(mov, 0, 0, 0))
        video, container, duration = probe_video(FIXTURE)
        for index, tags in enumerate((None, {}, {"major_brand": 123}), 1):
            with self.subTest(tags=tags), patch("stock.platforms.pond5.probe_video", return_value=(
                video, dict(container, tags=tags), duration
            )):
                self.assertIn("verified H.264 or HEVC MP4", pond5._validate_video(mov, 0, 0, index))

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe required")
    def test_real_media_validation_and_filename_normalization(self):
        self.probe.stop()
        key, export, _ = self.add_clip("A (2)", real_media=True)
        batch = self.publish.prepare(1)
        self.assertEqual(batch["entries"][key]["filename"], "A_2__auto_01.mp4")
        self.assertTrue((self.publish.folder / "A_2__auto_01.mp4").samefile(export))
