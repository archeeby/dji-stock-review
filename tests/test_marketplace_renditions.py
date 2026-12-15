"""FFmpeg and Publishing coverage in disposable workspaces only."""

from dataclasses import replace
from fractions import Fraction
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
        self.assertFalse(self.publish.csv.exists())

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

    def test_fail_closed_for_ambiguous_historical_export(self):
        _, approved = self.clip("A")
        manifest = approved.with_suffix(".mp4.source.json")
        spec = json.loads(manifest.read_text())
        del spec["rendering"]
        save(manifest, spec)
        with patch("stock.renditions._encode") as encode:
            with self.assertRaisesRegex(ValueError, "historical approved frames cannot be uniquely verified"):
                self.publish.prepare(1, profile="fixture")
        encode.assert_not_called()
        batch = self.publish.batch()
        self.assertFalse(self.publish.ready(batch, {}, self.publish.records()))
        self.publish.update_batch(batch["id"], "cancel")

    def test_retry_reuses_completed_rendition_and_cleanup_preserves_status_and_unmanaged_files(self):
        _, a = self.clip("A")
        _, b = self.clip("B")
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
            with self.assertRaisesRegex(ValueError, "does not support"):
                self.publish.regenerate_csv(batch["id"])
            self.publish.update_batch(batch["id"], "submitted", [a_key])
            self.assertFalse((folder / a.name).exists())
            self.assertTrue((folder / b.name).exists())
            self.publish.update_batch(batch["id"], "uploaded", [b_key])
            self.publish.update_batch(batch["id"], "cancel")
        self.assertEqual(self.publish.state()["istock"][a_key]["status"], "submitted")
        self.assertEqual(self.publish.state()["istock"][b_key]["status"], "uploaded")
        self.assertFalse((folder / b.name).exists())
        self.assertEqual(unmanaged.read_bytes(), b"keep")
        self.assertTrue(a.is_file() and b.is_file())

    def test_interrupted_encode_cleans_tracked_scratch_on_retry(self):
        _, approved = self.clip("A")

        def interrupt(*args, **kwargs):
            args[4].write_bytes(b"partial output")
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
        self.assert_ready(batch)
        with patch("stock.renditions.render", side_effect=AssertionError("unexpected render")):
            self.publish.retry_preparation(batch["id"])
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

    def test_istock_ui_exposes_manual_metadata_profile(self):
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
            next(w for w in app.button if w.label == "Prepare batch").click().run()
        self.assertFalse(app.exception or app.error, [item.value for item in app.error])
        self.assertTrue(any("Complete metadata" in caption.value for caption in app.caption))
        self.assertFalse(any(w.label == "Regenerate CSV" for w in app.button))
        self.assertEqual(set(PLATFORMS), {"adobe", "pond5", "shutterstock"})


if __name__ == "__main__":
    unittest.main()
