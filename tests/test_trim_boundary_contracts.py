"""Precision, boundary and safety regressions for review trim edits."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from trim_bounds import MIN_TRIM_SECONDS, adjust_trim_end, editor_duration, normalize_trim, valid_trim


class TrimBoundaryTests(unittest.TestCase):
    def test_editor_duration_rounds_inward_not_past_media(self):
        self.assertEqual(editor_duration(116.817), 116.81)
        self.assertEqual(editor_duration(5.009), 5.0)

    def test_normalization_clamps_to_source_and_five_second_minimum(self):
        for start, end, duration in (
            (-10, 2, 10), (9, 20, 10), (4, 4, 10),
            (0, 100, 10), (2.345, 7.345, 10),
        ):
            with self.subTest(start=start, end=end, duration=duration):
                a, b = normalize_trim(start, end, duration)
                self.assertTrue(valid_trim(a, b, duration))
                self.assertLessEqual(b, editor_duration(duration))

    def test_source_shorter_than_five_seconds_is_rejected(self):
        for duration in (0, 4.99, 4.999):
            with self.subTest(duration=duration):
                with self.assertRaises(ValueError):
                    normalize_trim(0, duration, duration)

    def test_end_adjustment_never_moves_start_or_exceeds_source(self):
        self.assertEqual(adjust_trim_end(2, 8, 10, 100), 10)
        self.assertEqual(adjust_trim_end(2, 8, 10, -100), 7)
        self.assertEqual(adjust_trim_end(0, 5, 5.009, 1), 5)

    def test_valid_trim_rejects_nonfinite_negative_or_too_short_values(self):
        for start, end, duration in (
            (float("nan"), 6, 10), (0, float("inf"), 10),
            (-1, 6, 10), (0, 4.99, 10), (6, 5, 10),
            (0, 11, 10),
        ):
            with self.subTest(start=start, end=end, duration=duration):
                self.assertFalse(valid_trim(start, end, duration))

    def test_editor_margin_accepts_boundary_and_keeps_start_when_near_eof(self):
        self.assertFalse(valid_trim(0, 5.099999, 10, minimum=MIN_TRIM_SECONDS))
        self.assertTrue(valid_trim(7.21, 12.31, 15, minimum=MIN_TRIM_SECONDS))
        self.assertEqual(adjust_trim_end(2, 8, 10, -2, minimum=MIN_TRIM_SECONDS), 7.1)
        self.assertEqual(adjust_trim_end(5, 10, 10.04, 1, minimum=MIN_TRIM_SECONDS), 10.04)

    def test_candidate_generator_checks_inward_rounded_boundaries(self):
        script = Path(__file__).resolve().parents[1] / "detect_scenes_v4_batch.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            composition, motion, output = (root / f"{name}.json" for name in ("composition", "motion", "output"))
            for duration, warnings, expected in (
                (5.099999, [], []),
                (5.1, [], [(0.0, 5.1)]),
                (6.309, [0.405], []),  # The usable tail rounds inward to 1.21–6.30.
                (6.310, [0.405], [(1.21, 6.31)]),
            ):
                with self.subTest(duration=duration):
                    composition.write_text(json.dumps(dict(filename="test.mp4", duration=duration, measurements=[])))
                    motion.write_text(json.dumps({"measurements": [
                        dict(time=time, jerk_warning=True, dx=0, dy=0) for time in warnings
                    ]}))
                    subprocess.run([sys.executable, "-B", str(script), str(composition), str(motion), str(output)],
                                   check=True, capture_output=True, timeout=15)
                    clips = json.loads(output.read_text())["clips"]
                    self.assertEqual([(clip["start"], clip["end"]) for clip in clips], expected)


if __name__ == "__main__":
    unittest.main()
