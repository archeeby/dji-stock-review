"""FFmpeg and Publishing coverage in disposable workspaces only."""

from dataclasses import replace
from fractions import Fraction
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import export_approved
from stock import renditions
from stock.media import file_digest, probe_video
from stock.platforms import PLATFORMS, istock
from stock.publications import Publishing


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
class MarketplaceRenditionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.publish = Publishing(self.root, "istock")
        save(self.root / "metadata/location_details_cache.json", {"40.4353,19.4945": {"country": "Albania"}})
        self.profile = replace(istock.FULL_HD, name="Test HD", width=128, height=72)
        profiles = patch.dict(istock.PROFILES, {"fixture": self.profile})
        profiles.start()
        self.addCleanup(profiles.stop)

    def clip(self, name, size="160x90", frames=190, rate="30000/1001",
             start=0, end=5.1, export=True, encoder="libx264"):
        source = self.root / "originals" / f"{name}.mp4"
        source.parent.mkdir(parents=True, exist_ok=True)
        args = ["-x265-params", "pools=1:frame-threads=1"] if encoder == "libx265" else []
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}",
                        "-frames:v", str(frames), "-vf",
                        "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
                        "-c:v", encoder, "-threads", "2", *args,
                        "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709",
                        "-color_primaries", "bt709", "-pix_fmt", "yuv420p",
                        "-metadata", "creation_time=2025-06-11T12:30:44Z",
                        "-metadata", "comment=Type=Normal, HQ=Normal, Mode=P",
                        "-metadata", "location=+40.4353+019.4945/",
                        "-video_track_timescale", str(Fraction(rate).numerator), str(source)],
                       check=True, capture_output=True)
        folder = self.root / "metadata/videos" / name
        filename = f"{name}_auto_01.mp4"
        candidate = "auto_01"
        duration = float(probe_video(source)[2])
        review = dict(status="approved", title="Contributor title", description="Contributor description",
                      keywords="one, two, three, four, five, six, seven", start=start, end=end)
        save(folder / "clip_candidates.json", dict(source=source.name, duration=duration,
                                                   clips=[dict(id=candidate, start=start, end=end)]))
        save(folder / "reviews.json", {filename: review})
        save(folder / "stock_metadata/auto_01.json", {"metadata": {}})
        approved = self.root / "exports/approved" / name / filename
        if export:
            with patch.multiple(export_approved, WORK=folder.parent, ORIGINALS=source.parent,
                                DEST=approved.parent.parent):
                export_approved.export(name)
        return source, approved

    def assert_ready(self, batch):
        self.assertTrue(self.publish.ready(batch, self.publish.state(), self.publish.records()))
        with self.publish.csv.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["file name"] for row in rows],
                         [entry["filename"] for entry in self.publish.remaining(batch, self.publish.state()).values()])

    def test_real_full_hd_source_render_and_passthrough(self):
        original, approved = self.clip("A", size="2720x1530", frames=155)
        _, compatible = self.clip("B", size="1920x1080", frames=155)
        source_hash, approved_hash = file_digest(original), file_digest(approved)
        commands = []
        progress = []

        def observe(command, **kwargs):
            commands.append(command)
            return real_run(command, **kwargs)

        real_run = subprocess.run
        with patch("stock.renditions.subprocess.run", side_effect=observe):
            batch = self.publish.prepare(2, profile="full-hd", progress=lambda *args: progress.append(args))
        self.assert_ready(batch)
        converted = self.publish.folder / approved.name
        passthrough = self.publish.folder / compatible.name
        self.assertTrue(passthrough.samefile(compatible))
        self.assertFalse(converted.samefile(approved))
        self.assertTrue(converted.samefile(self.publish._rendition_folder(batch) / approved.name))
        self.assertTrue(all(command[command.index("-i") + 1] == str(original)
                            for command in commands if command[0] == "ffmpeg"))
        self.assertEqual(sum(cmd[0] == "ffmpeg" for cmd in commands), 2)
        self.assertEqual(progress[-1][:2], (2, 2))
        self.assertEqual((file_digest(original), file_digest(approved)), (source_hash, approved_hash))
        renditions.validate(converted, istock.FULL_HD)
        self.assertEqual(renditions._timeline(converted), renditions._timeline(approved))
        subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(converted), "-f", "null", "-"],
                       check=True, capture_output=True)

    def test_fallback_replays_150_original_frames_without_changing_legacy_approval(self):
        _, approved = self.clip("A", frames=300, start=1.01, end=6.01)
        spec = json.loads(approved.with_suffix(".mp4.source.json").read_text())
        self.assertEqual(spec["rendering"]["mode"], export_approved.PTS_TRIM)
        with patch("stock.renditions._encode", wraps=renditions._encode) as encode:
            batch = self.publish.prepare(1, profile="fixture")
        self.assert_ready(batch)
        for call in encode.call_args_list:
            command = call.args[0]
            self.assertIn("trim=start=1.01:end=6.01,setpts=PTS-STARTPTS", command[command.index("-vf") + 1])
        staged = self.publish.folder / approved.name
        self.assertEqual(probe_video(staged)[2], Fraction(1001, 200))
        self.assertEqual(len(renditions._timeline(staged)), 150)

    def test_mp4_movie_clock_rounding_preserves_exact_sample_timing(self):
        _, approved = self.clip("A", frames=155)
        output = self.root / "different-movie-clock.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(approved), "-c", "copy",
                        "-movie_timescale", "1000", str(output)], check=True)
        self.assertEqual(renditions._movie_timescale(output), 1000)
        samples = renditions._sample_timing(approved)
        self.assertEqual(len(samples), 153)
        exact = Fraction(153153, 30000)
        rounded = Fraction(153150, 30000)
        self.assertTrue(renditions._same_sample_timing(approved, output, exact, rounded))
        self.assertFalse(renditions._same_sample_timing(approved, output, exact, rounded - Fraction(1, 1000)))
        with patch("stock.renditions._movie_timescale", return_value=1):
            self.assertFalse(renditions._same_sample_timing(approved, output, exact, Fraction(5)))
        shifted = (*samples[:-1], (samples[-1][0], samples[-1][1] - Fraction(1, 30000)))
        with patch("stock.renditions._sample_timing", side_effect=[samples, shifted]):
            self.assertFalse(renditions._same_sample_timing(approved, output, exact, rounded))

    def test_esp_speed_accepts_only_verified_movie_clock_rounding(self):
        _, approved = self.clip("A", frames=155)
        path = self.root / "movie-clock.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(approved), "-c", "copy",
                        "-movie_timescale", "1000", str(path)], check=True)
        video, container, _ = probe_video(path)
        # Ubuntu FFmpeg 8 reports 5.105 s, while the actual 153 packets span 5.1051 s.
        rate = Fraction(30000, 1001)
        review = dict(start=0, end=5.1)
        rounded = Fraction(5105, 1000)
        with patch("stock.platforms.istock.probe_video", return_value=(video, container, rounded)):
            istock._verify_speed(path, rate, review)
            samples = renditions._sample_timing(path)
            shifted = samples[:1] + ((samples[1][0] + Fraction(1, 30000), samples[1][1]),) + samples[2:]
            with patch("stock.renditions._sample_timing", return_value=shifted):
                with self.assertRaisesRegex(ValueError, "shot speed"):
                    istock._verify_speed(path, rate, review)
        with patch("stock.platforms.istock.probe_video", return_value=(video, container, Fraction(5104, 1000))):
            with self.assertRaisesRegex(ValueError, "shot speed"):
                istock._verify_speed(path, rate, review)

    def test_hevc_preserves_codec_from_original_instead_of_approved_export(self):
        original, approved = self.clip("A", encoder="libx265")
        self.assertEqual(probe_video(original)[0]["codec_name"], "hevc")
        self.assertEqual(probe_video(approved)[0]["codec_name"], "h264")
        batch = self.publish.prepare(1, profile="fixture")
        self.assert_ready(batch)
        staged = self.publish.folder / approved.name
        self.assertEqual(probe_video(staged)[0]["codec_name"], "hevc")
        self.assertTrue(renditions._main_hevc_tier(staged))

    def test_exact_five_second_video_is_ready_and_short_video_is_not(self):
        _, approved = self.clip("A", size="128x72", rate="30", frames=155, end=5)
        batch = self.publish.prepare(1, profile="fixture")
        self.assert_ready(batch)
        self.assertEqual(probe_video(self.publish.folder / approved.name)[2], 5)
        self.publish.update_batch(batch["id"], "cancel")
        _, short = self.clip("B", size="128x72", frames=155, end=5)
        # Reproduce historical output without the duration-aware fallback.
        spec = json.loads(short.with_suffix(".mp4.source.json").read_text())
        # Use a full 149-frame stream to exercise the exact duration validator.
        command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                   "testsrc2=size=128x72:rate=30000/1001", "-frames:v", "149",
                   "-c:v", "libx264", str(short)]
        subprocess.run(command, check=True, capture_output=True)
        self.assertLess(probe_video(short)[2], 5)
        self.assertEqual(len(renditions._timeline(short)), 149)
        with self.assertRaisesRegex(ValueError, "duration.*below 5"):
            renditions.render(Path(spec["source"]), short, spec, self.profile,
                              self.root / "should-not-exist.mp4", file_digest)

    def legacy(self, approved):
        manifest = approved.with_suffix(".mp4.source.json")
        spec = json.loads(manifest.read_text())
        del spec["rendering"]
        save(manifest, spec)
        return manifest

    def test_legacy_recovery_retries_same_batch_and_reports_progress(self):
        source, approved = self.clip("A", frames=300, start=1.01, end=6.01)
        manifest = self.legacy(approved)
        _, compatible = self.clip("B", size="128x72")
        self.legacy(compatible)
        inputs = [source, approved, manifest, self.root / "metadata/videos/A/reviews.json"]
        before = list(map(file_digest, inputs))
        with patch("stock.renditions._recover_selection", side_effect=ValueError("legacy failure")):
            with self.assertRaisesRegex(ValueError, "legacy failure"):
                self.publish.prepare(2, profile="fixture")
        failed = self.publish.batch()
        self.assertTrue(all(entry.get("media") is None for entry in failed["entries"].values()))
        events = []
        batch = self.publish.retry_preparation(failed["id"], lambda *args: events.append(args))
        self.assertEqual(batch["id"], failed["id"])
        self.assert_ready(batch)
        self.assertEqual(list(map(file_digest, inputs)), before)
        self.assertTrue((self.publish.folder / compatible.name).samefile(compatible))
        self.assertEqual(len(renditions._timeline(self.publish.folder / approved.name)), 150)
        messages = [message for _, _, message in events]
        self.assertEqual(sum("Verifying legacy" in m for m in messages), 2)
        for stage in ("1/2 (output)", "2/2 (source-pts)", "Encoding pass 2/2", "Checking frames"):
            self.assertTrue(any(approved.name in m and stage in m for m in messages))
        self.assertEqual(events[-1], (2, 2, "Media prepared"))

    def test_legacy_equivalent_modes_and_invalid_evidence(self):
        source, approved = self.clip("A")
        spec = json.loads(self.legacy(approved).read_text())

        def replay(command, original, lock_fd):
            shutil.copyfile(approved, command[-1])

        for signatures, error in [(("a", "a"), None), (("a", None), "timestamps")]:
            with self.subTest(signatures=signatures), patch("stock.renditions._encode", side_effect=replay), \
                    patch("stock.renditions.frame_signature", side_effect=signatures):
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        renditions.selection_mode(source, approved, spec, file_digest, self.root, None)
                else:
                    self.assertEqual(renditions.selection_mode(source, approved, spec, file_digest,
                                                               self.root, None), (export_approved.OUTPUT_TRIM, "a"))

    def test_legacy_changed_trim_or_bytes_cannot_establish_identity(self):
        source, approved = self.clip("A")
        spec = json.loads(self.legacy(approved).read_text())
        with self.assertRaisesRegex(ValueError, "cannot be uniquely verified"):
            renditions.selection_mode(source, approved, dict(spec, start=0.1, end=5.2),
                                      file_digest, self.root, None)
        with approved.open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "cannot be uniquely verified"):
            renditions.selection_mode(source, approved, spec, file_digest, self.root, None)

    def test_legacy_requires_scratch_space_before_encoding(self):
        source, approved = self.clip("A")
        spec = json.loads(self.legacy(approved).read_text())
        with patch("stock.renditions.shutil.disk_usage") as usage, patch("stock.renditions._encode") as encode:
            usage.return_value.free = approved.stat().st_size - 1
            with self.assertRaisesRegex(ValueError, "insufficient free space"):
                renditions.selection_mode(source, approved, spec, file_digest, self.root, None)
        encode.assert_not_called()

    def test_legacy_rejects_different_source(self):
        _, approved = self.clip("A")
        other, _ = self.clip("B", size="192x108", export=False)
        spec = json.loads(self.legacy(approved).read_text())
        with self.assertRaisesRegex(ValueError, "cannot be uniquely verified"):
            renditions.selection_mode(other, approved, spec, file_digest, self.root, None)

    def test_inconsistent_provenance_never_enters_recovery(self):
        source, approved = self.clip("A")
        spec = json.loads(approved.with_suffix(".mp4.source.json").read_text())
        spec["rendering"]["original_sha256"] = "changed"
        with patch("stock.renditions._recover_selection") as recover:
            with self.assertRaisesRegex(ValueError, "provenance does not match"):
                renditions.selection_mode(source, approved, spec, file_digest, self.root, None)
        recover.assert_not_called()

    def test_legacy_recovery_still_rejects_changed_rendition_frames(self):
        _, approved = self.clip("A")
        self.legacy(approved)
        signature = renditions.frame_signature
        with patch("stock.renditions.frame_signature",
                   side_effect=lambda path: "wrong" if path.name == "render.pts" else signature(path)):
            with self.assertRaisesRegex(ValueError, "changed the selected original frames"):
                self.publish.prepare(1, profile="fixture")
        self.assertFalse((self.publish.folder / approved.name).exists())

    def test_fail_closed_for_ambiguous_historical_export(self):
        _, approved = self.clip("A")
        self.legacy(approved)

        # Model two byte-identical encodes with conflicting source timestamps.
        def replay(command, original, lock_fd):
            self.assertEqual(Path(command[-1]).name, "legacy.mp4")
            shutil.copyfile(approved, command[-1])

        with patch("stock.renditions._encode", side_effect=replay) as encode, \
                patch("stock.renditions.frame_signature", side_effect=["a", "b"]):
            with self.assertRaisesRegex(ValueError, "historical approved frames cannot be uniquely verified"):
                self.publish.prepare(1, profile="fixture")
        self.assertEqual(encode.call_count, 2)
        self.assertFalse((self.publish.folder / approved.name).exists())
        batch = self.publish.batch()
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        self.publish.update_batch(batch["id"], "cancel")

    def test_retry_reuses_completed_rendition_and_cleanup_preserves_status_and_unmanaged_files(self):
        _, a = self.clip("A")
        _, b = self.clip("B")
        self.legacy(a)
        self.legacy(b)
        render = renditions.render

        def fail_second(original, *args, **kwargs):
            if original.name == "B.mp4":
                raise ValueError("fixture failure")
            return render(original, *args, **kwargs)

        with patch("stock.renditions.render", side_effect=fail_second):
            with self.assertRaisesRegex(ValueError, "fixture failure"):
                self.publish.prepare(2, profile="fixture")
        batch = self.publish.batch()
        folder = self.publish._rendition_folder(batch)
        first = (folder / a.name).stat().st_ino
        with patch("stock.renditions.render", wraps=render) as retry:
            batch = self.publish.retry_preparation(batch["id"])
            self.assertEqual(retry.call_count, 1)
        self.assert_ready(batch)
        self.assertEqual((folder / a.name).stat().st_ino, first)
        a_key, b_key = batch["entries"]
        unmanaged = folder / "unmanaged.mp4"
        unmanaged.write_bytes(b"keep")
        with patch("stock.renditions.render", side_effect=AssertionError("unexpected conversion")):
            self.publish.regenerate_csv(batch["id"])
            self.assertEqual((folder / a.name).stat().st_ino, first)
            self.publish.update_batch(batch["id"], "submitted", [a_key])
            self.assertFalse((folder / a.name).exists())
            self.assert_ready(self.publish.batch())
            self.assertTrue((folder / b.name).exists())
            self.publish.update_batch(batch["id"], "uploaded", [b_key])
            self.publish.update_batch(batch["id"], "cancel")
        self.assertEqual(self.publish.state()["istock"][a_key]["status"], "submitted")
        self.assertEqual(self.publish.state()["istock"][b_key]["status"], "uploaded")
        self.assertFalse((folder / b.name).exists())
        self.assertFalse(self.publish.csv.exists())
        self.assertEqual(unmanaged.read_bytes(), b"keep")
        self.assertTrue(a.is_file() and b.is_file())

    def test_interrupted_encode_cleans_tracked_scratch_on_retry(self):
        _, approved = self.clip("A")

        def interrupt(*args, **kwargs):
            args[4].write_bytes(b"partial output")
            (args[4].parent / "legacy.mp4").write_bytes(b"partial reproduction")
            (args[4].parent / "pass-0.log").write_bytes(b"partial log")
            raise KeyboardInterrupt

        with patch("stock.renditions.render", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.publish.prepare(1, profile="fixture")
        batch = self.publish.batch()
        entry, = batch["entries"].values()
        scratch = self.publish._work_path(batch, entry)
        self.assertTrue(scratch.is_dir())
        batch = self.publish.retry_preparation(batch["id"])
        self.assert_ready(batch)
        self.assertFalse(scratch.exists())
        self.assertTrue((self.publish.folder / approved.name).exists())

    def test_descriptive_edit_keeps_rendition_ready(self):
        _, approved = self.clip("A")
        batch = self.publish.prepare(1, profile="fixture")
        staged = self.publish.folder / approved.name
        before = (staged.stat().st_ino, file_digest(staged))
        review = self.root / "metadata/videos/A/reviews.json"
        data = json.loads(review.read_text())
        data[approved.name]["description"] = "Updated description"
        save(review, data)
        self.assertTrue(self.publish.media_ready(batch, {}, self.publish.records()))
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        with patch("stock.renditions.render", side_effect=AssertionError("unexpected render")):
            self.publish.retry_preparation(batch["id"])
        self.assert_ready(self.publish.batch())
        self.assertIn("Updated description", self.publish.csv.read_text())
        self.assertEqual((staged.stat().st_ino, file_digest(staged)), before)

    def test_interruption_after_receipt_resumes_without_rerendering(self):
        _, approved = self.clip("A")
        with patch.object(self.publish, "_finish_rendition", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.publish.prepare(1, profile="fixture")
        batch = self.publish.batch()
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        with patch("stock.renditions.render", side_effect=AssertionError("unexpected conversion")):
            batch = self.publish.retry_preparation(batch["id"])
        self.assert_ready(batch)
        self.assertTrue((self.publish.folder / approved.name).exists())

    def test_profile_original_and_approved_changes_invalidate_preparation(self):
        original, approved = self.clip("A", size="128x72")
        batch = self.publish.prepare(1, profile="fixture")
        self.assert_ready(batch)
        with patch.dict(istock.PROFILES, {"fixture": replace(self.profile, revision=2)}):
            self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
            with self.assertRaisesRegex(ValueError, "profile changed"):
                self.publish.retry_preparation(batch["id"])
        stat = original.stat()
        os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        with self.assertRaisesRegex(ValueError, "original footage"):
            self.publish.retry_preparation(batch["id"])
        original.unlink()
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        self.publish.update_batch(batch["id"], "cancel")
        self.assertTrue(approved.is_file())

    def test_legacy_batch_csv_matches_esp_bytes_and_preserves_receipts(self):
        source, approved = self.clip("DJI_0064 (2)")
        _, native = self.clip("Z", size="128x72")
        review = self.root / "metadata/videos/DJI_0064 (2)/reviews.json"
        data = json.loads(review.read_text())
        data[approved.name].update(title='Vlorë "Bay"', description="Beach, Albania",
                                   keywords="Sea, Sea, Vlorë")
        save(review, data)
        # Reproduce the filename-only manifest from before CSV support.
        with patch.object(self.publish, "prepared_csv", None):
            batch = self.publish.prepare(2, profile="fixture")
        self.assertNotIn("csv_file", batch)
        self.assertFalse(self.publish.csv.exists())
        self.assertTrue(self.publish.media_ready(batch, {}, self.publish.records()))
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        paths = [source, review, approved, approved.with_suffix(".mp4.source.json"), native,
                 self.publish.folder / native.name, self.publish.folder / approved.name]
        before = [(p.stat().st_ino, file_digest(p)) for p in paths]
        expected = (
            'file name,description,title,country,poster timecode,keywords,shot speed,date created\r\n'
            'DJI_0064 (2)_auto_01.mp4,"Beach, Albania","Vlorë ""Bay""",Albania,,'
            '"Sea, Sea, Vlorë",Real Time,06/11/2025\r\n'
            'Z_auto_01.mp4,Contributor description,Contributor title,Albania,,'
            '"one, two, three, four, five, six, seven",Real Time,06/11/2025\r\n'
        ).encode()
        with patch("stock.renditions.render", side_effect=AssertionError("unexpected render")), \
                patch("stock.publications.apply_sync", side_effect=AssertionError("unexpected staging")):
            for _ in range(2):
                self.publish.regenerate_csv(batch["id"])
                current = self.publish.batch()
                self.assertEqual(current["entries"], batch["entries"])
                self.assertEqual(self.publish.csv.read_bytes(), expected)
                self.assert_ready(current)
        self.assertEqual([(p.stat().st_ino, file_digest(p)) for p in paths], before)
        self.assertFalse(self.publish.ledger.exists())

    def test_csv_evidence_errors_leave_media_repairable(self):
        _, approved = self.clip("A", size="128x72")
        cache = self.root / "metadata/location_details_cache.json"
        location = cache.read_bytes()
        save(cache, {})
        with self.assertRaisesRegex(ValueError, "country"):
            self.publish.prepare(1, profile="fixture")
        batch = self.publish.batch()
        self.assertTrue((self.publish.folder / approved.name).samefile(approved))
        cache.write_bytes(location)
        with patch("stock.platforms.istock.get_source_date", return_value=""):
            with self.assertRaisesRegex(ValueError, "recording date"):
                self.publish.regenerate_csv(batch["id"])
        for comment, rate in [("", "30"), ("Type=SlowMotion, HQ=Normal", "30"),
                              ("Type=Normal, HQ=Normal, HQ=SlowMotion", "30"),
                              ("Type=Normal, HQ=Normal", "0/0")]:
            tags = {"creation_time": "2025-06-11T12:30:44Z", "comment": comment}
            with self.subTest(comment=comment, rate=rate), patch(
                    "stock.platforms.istock.probe_video",
                    return_value=({"avg_frame_rate": rate}, {"tags": tags}, 5)):
                with self.assertRaisesRegex(ValueError, "shot speed"):
                    self.publish.regenerate_csv(batch["id"])
        review = self.root / "metadata/videos/A/reviews.json"
        data = json.loads(review.read_text())
        original = review.read_bytes()
        for field in ("title", "description", "keywords"):
            save(review, {approved.name: dict(data[approved.name], **{field: " "})})
            with self.assertRaisesRegex(ValueError, field):
                self.publish.regenerate_csv(batch["id"])
        review.write_bytes(original)
        self.assertFalse(self.publish.csv.exists())
        self.publish.regenerate_csv(batch["id"])
        self.assert_ready(self.publish.batch())

    def test_csv_speed_requires_matching_timing_and_mode(self):
        source, approved = self.clip("A", size="128x72")
        review = dict(start=0, end=5.1)
        with self.assertRaisesRegex(ValueError, "shot speed"):
            istock._verify_speed(approved, Fraction(60), review)
        with self.assertRaisesRegex(ValueError, "shot speed"):
            istock._verify_speed(approved, Fraction(30000, 1001), dict(review, end=6))
        tags = {"creation_time": "2025-06-11T12:30:44Z", "comment": "Type=QuickShot, HQ=Normal"}
        with patch("stock.platforms.istock.probe_video",
                   return_value=({"avg_frame_rate": "30000/1001"}, {"tags": tags}, 5)):
            self.assertEqual(istock._recording(source), ("06/11/2025", Fraction(30000, 1001)))

    def test_csv_initial_write_failure_preserves_rendition_for_retry(self):
        _, approved = self.clip("A")
        with patch("stock.publications.write_csv", side_effect=OSError("interrupted CSV")):
            with self.assertRaisesRegex(OSError, "interrupted CSV"):
                self.publish.prepare(1, profile="fixture")
        batch = self.publish.batch()
        staged = self.publish.folder / approved.name
        identity = staged.stat().st_ino
        self.assertTrue(self.publish.media_ready(batch, {}, self.publish.records()))
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        with patch("stock.renditions.render", side_effect=AssertionError("unexpected render")):
            self.assert_ready(self.publish.retry_preparation(batch["id"]))
        self.assertEqual(staged.stat().st_ino, identity)

    def test_csv_interrupted_replace_and_partial_submission(self):
        _, a = self.clip("A", size="128x72")
        _, b = self.clip("B", size="128x72")
        batch = self.publish.prepare(2, profile="fixture")
        first, second = batch["entries"]
        old = self.publish.csv.read_bytes()
        replace_path = Path.replace

        def interrupt(path, target):
            if target == self.publish.csv:
                raise OSError("CSV rename interrupted")
            return replace_path(path, target)

        with patch.object(Path, "replace", interrupt):
            with self.assertRaisesRegex(OSError, "CSV rename"):
                self.publish.update_batch(batch["id"], "submitted", [first])
        self.assertEqual(self.publish.state()["istock"][first]["status"], "submitted")
        self.assertEqual(self.publish.csv.read_bytes(), old)
        self.assertFalse(self.publish.ready(self.publish.batch(), self.publish.state(), self.publish.records()))
        self.publish.regenerate_csv(batch["id"])
        self.assert_ready(self.publish.batch())
        self.assertNotIn(a.name, self.publish.csv.read_text())
        self.assertIn(b.name, self.publish.csv.read_text())
        self.publish.update_batch(batch["id"], "submitted", [second])
        self.assertFalse(self.publish.csv.exists() or self.publish.manifest.exists())
        self.assertTrue(a.exists() and b.exists())

    def test_foreign_csv_and_symlink_are_never_adopted_or_deleted(self):
        self.clip("A", size="128x72")
        batch = self.publish.prepare(1, profile="fixture")
        path = self.publish.csv
        foreign = self.root / "foreign.csv"
        foreign.write_bytes(path.read_bytes())
        foreign.replace(path)
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            self.publish.regenerate_csv(batch["id"])
        path.rename(foreign)
        path.symlink_to(foreign)
        with self.assertRaisesRegex(ValueError, "Unsafe CSV"):
            self.publish.update_batch(batch["id"], "cancel")
        self.assertTrue(path.is_symlink() and foreign.is_file())
        path.unlink()
        self.publish.update_batch(batch["id"], "resume")
        self.assertTrue(foreign.is_file())

    def test_csv_replaced_during_validation_is_preserved(self):
        self.clip("A", size="128x72")
        batch = self.publish.prepare(1, profile="fixture")
        records = self.publish.records
        calls = 0

        def replace_during_check(entries):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.publish.csv.write_bytes(b"foreign")
            return records(entries)

        with patch.object(self.publish, "records", side_effect=replace_during_check):
            with self.assertRaisesRegex(ValueError, "Unmanaged"):
                self.publish.regenerate_csv(batch["id"])
        self.assertEqual(self.publish.csv.read_bytes(), b"foreign")

    def test_streamlit_progress_shows_current_clip_and_stage(self):
        from stock.publishing_page import _progress

        with patch("stock.publishing_page.st.progress") as bar:
            update = _progress()
            update(1, 4, "A.mp4 · Encoding pass 1/2")
            bar.return_value.progress.assert_called_once_with(
                0.25, text="Clip 2 of 4 · A.mp4 · Encoding pass 1/2")
            update(4, 4, "Media prepared")
            bar.return_value.progress.assert_called_with(1.0, text="4 clips prepared · Media prepared")

    def test_istock_ui_regenerates_missing_csv(self):
        self.clip("A", size="128x72")
        with patch.dict(os.environ, {"DJI_STOCK_ROOT": str(self.root)}), patch("stock.publishing_page.get_library_stats",
                                                                             return_value=({"approved": 1, "exported": 1}, [])):
            app = AppTest.from_string(
                "from workspace_paths import data_root\nfrom stock.publishing_page import show_publishing\n"
                "show_publishing(data_root())"
            ).run()
            app.selectbox[0].set_value("istock").run()
            profile = next(w for w in app.selectbox if w.label == "Video profile")
            profile.set_value("fixture").run()
            next(w for w in app.button if w.label == "Prepare batch").click().run(timeout=15)
            self.publish.csv.unlink()
            app.run()
            self.assertTrue(any("CSV missing" in w.value for w in app.warning))
            next(w for w in app.button if w.label == "Regenerate CSV").click().run(timeout=15)
        self.assertFalse(app.exception or app.error, [item.value for item in app.error])
        self.assertTrue(any("Review metadata" in caption.value for caption in app.caption))
        self.assertTrue(any(str(self.publish.csv) in w.value for w in app.text))
        self.assertEqual(set(PLATFORMS), {"adobe", "pond5", "shutterstock"})


if __name__ == "__main__":
    unittest.main()
