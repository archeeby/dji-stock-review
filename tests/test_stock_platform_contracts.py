"""Stock-platform adapter contract tests; no real library or network access."""
import unittest

from stock.platforms import PLATFORMS, make_row
from stock.platforms import adobe, pond5, shutterstock
from stock.records import clean_keywords


class StockPlatformContractTests(unittest.TestCase):
    def setUp(self):
        self.record = {
            "filename": "DJI_coast_auto_01.mp4",
            "review": {
                "title": "Croatia coast, boats at sunset",
                "description": "Aerial travel footage of boats along the coast.",
                "keywords": "Croatia, coast, sea, boats, sunset, travel, aerial, drone",
            },
            "location": {"city": "Split", "region": "Dalmatia", "country": "Croatia"},
            "created": "2025-06-01",
        }

    def test_all_platform_rows_match_declared_column_contracts(self):
        columns = {"adobe": adobe.COLUMNS, "pond5": pond5.COLUMNS,
                   "shutterstock": shutterstock.COLUMNS}
        self.assertEqual(set(PLATFORMS), set(columns))
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                row, name, reason = make_row(platform, self.record)
                self.assertIsNone(reason)
                self.assertEqual(set(row), set(columns[platform]))
                self.assertTrue(name.endswith(".mp4"))
                self.assertTrue(all(isinstance(value, str) for value in row.values()))

    def test_keyword_normalization_deduplicates_case_and_caps_at_fifty(self):
        values = [" Coast ", "coast", "", "SEA", "sea"] + [
            f"keyword{i}" for i in range(60)
        ]
        result = clean_keywords(values)
        self.assertEqual(result[:2], ["Coast", "SEA"])
        self.assertEqual(len(result), 50)
        self.assertEqual(len({x.casefold() for x in result}), len(result))

    def test_all_adapters_reject_insufficient_keywords(self):
        record = dict(self.record)
        record["review"] = dict(self.record["review"], keywords="sea, coast")
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                row, filename, reason = make_row(platform, record)
                self.assertIsNone(row)
                self.assertIsNone(filename)
                self.assertIn("fewer than 7", reason)

    def test_adobe_filename_is_stable_bounded_and_collision_resistant(self):
        long_name = "very_long_drone_source_filename_with_a_unique_suffix_auto_01.mp4"
        other = "very_long_drone_source_filename_with_a_unique_suffix_auto_02.mp4"
        a = adobe.destination_name(long_name)
        self.assertEqual(a, adobe.destination_name(long_name))
        self.assertLessEqual(len(a), 30)
        self.assertTrue(a.endswith(".mp4"))
        self.assertNotEqual(a, adobe.destination_name(other))

    def test_adobe_advisory_matches_csv_default(self):
        row, _, error = make_row("adobe", self.record)
        self.assertIsNone(error)
        self.assertIn(f"defaults to category {row['Category']}.", adobe.PUBLISHING_NOTE)

    def test_adobe_requires_numeric_category_and_preserves_keyword_order(self):
        row, filename, reason = make_row("adobe", self.record)
        self.assertIsNone(reason)
        self.assertEqual(list(row), ["Filename", "Title", "Keywords", "Category", "Releases"])
        self.assertEqual(row["Filename"], filename)
        self.assertEqual(row["Category"], "21")
        self.assertEqual(row["Releases"], "")
        self.assertEqual(row["Keywords"], self.record["review"]["keywords"])
        categories = {"adobe": {self.record["filename"]: 11}}
        self.assertEqual(make_row("adobe", self.record, categories)[0]["Category"], "11")
        categories["adobe"][self.record["filename"]] = "Travel"
        with self.assertRaisesRegex(ValueError, "Invalid Adobe category"):
            make_row("adobe", self.record, categories)

    def test_pond5_rejects_overlong_title_and_description(self):
        for key, value in (("title", "T" * 81), ("description", "D" * 501)):
            with self.subTest(field=key):
                record = dict(self.record)
                record["review"] = dict(self.record["review"], **{key: value})
                row, filename, reason = make_row("pond5", record)
                self.assertIsNone(row)
                self.assertIsNone(filename)
                self.assertIn("exceeds", reason)

    def test_shutterstock_override_validation_and_precedence(self):
        filename = self.record["filename"]
        for invalid in ([], ["Nature", "Travel", "Other"], [""], 42, "Travel",
                        "Parks/Outdoor", ["Nature", "Nature"], "Abstract"):
            with self.subTest(override=invalid):
                row, _, reason = make_row("shutterstock", self.record,
                                          {filename: invalid})
                self.assertIsNone(row)
                self.assertIn("Shutterstock", reason)
        row, _, reason = make_row("shutterstock", self.record,
                                  {filename: ["Sports/Recreation", "Nature"]})
        self.assertIsNone(reason)
        self.assertEqual(row["Categories"], "Sports/Recreation, Nature")

    def test_shutterstock_does_not_score_destinations_or_outdoor_terms(self):
        for title in ("Forest landscape at a resort", "Beach vacation"):
            with self.subTest(title=title):
                record = dict(self.record, review={
                    "title": title,
                    "description": "A holiday destination in Croatia.",
                    "keywords": "Albania, Croatia, Greece, tourism, travel, park, hiking",
                })
                row, _, reason = make_row("shutterstock", record)
                self.assertIsNone(reason)
                self.assertEqual(row["Categories"], "Nature")
                self.assertTrue(row["Keywords"].startswith("Albania, Croatia, Greece"))
                record["review"]["title"] = "Mediterranean destination"
                row, _, reason = make_row("shutterstock", record)
                self.assertIsNone(row)
                self.assertIn("no category suggestion", reason)

    def test_shutterstock_requires_category_or_manual_override(self):
        record = dict(self.record)
        record["review"] = {
            "title": "Abstract textures",
            "description": "Geometric patterns.",
            "keywords": "abstract, geometric, pattern, texture, detail, closeup, shapes",
        }
        row, _, reason = make_row("shutterstock", record)
        self.assertIsNone(row)
        self.assertIn("no category suggestion", reason)
        row, _, reason = make_row("shutterstock", record,
                                  {record["filename"]: "Backgrounds/Textures"})
        self.assertIsNone(reason)
        self.assertEqual(row["Categories"], "Backgrounds/Textures")


if __name__ == "__main__":
    unittest.main()
