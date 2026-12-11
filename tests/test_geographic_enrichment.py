import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs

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


def offline_row(gps, kind="bridge", radius=500):
    return {"gps": gps, "subject": kind,
            "lookups": [{"status": "cache miss (offline)", "radius_m": radius}]}


def bulk_response(*groups):
    elements = []
    for group in groups:
        elements.extend(group)
        elements.append({"type": "count", "tags": {"total": str(len(group))}})
    return io.BytesIO(json.dumps({"elements": elements}).encode())


class BulkOverpassTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name) / "cache.json"
        self.journal = Path(temporary.name) / "journal.json"

    def test_ten_and_eleven_keys_use_one_and_two_posts(self):
        for size in (10, 11):
            with self.subTest(size=size):
                cache = self.cache.with_stem(f"cache-{size}")
                journal = self.journal.with_stem(f"journal-{size}")
                rows = [offline_row((44.22, 15.53 + i / 1000)) for i in range(size)]
                report = {"clips": [rows[0], *rows]}
                lookup = Overpass(cache, live=True)
                responses = [bulk_response(*([[]] * 10)), bulk_response([])]
                with patch("geographic_enrichment.urlopen", side_effect=responses) as http, patch(
                    "geographic_enrichment.time.sleep"
                ) as pause, patch("geographic_enrichment.time.time", return_value=100):
                    history = lookup.bulk_lookup(report, journal, request_budget=2)
                expected_sizes = [10] if size == 10 else [10, 1]
                self.assertEqual(http.call_count, len(expected_sizes))
                self.assertEqual([len(entry["keys"]) for entry in history], expected_sizes)
                self.assertEqual(pause.call_count, size - 10)
                if size == 11:
                    pause.assert_called_once_with(5)
                for call, count in zip(http.call_args_list, expected_sizes, strict=True):
                    request = call.args[0]
                    self.assertEqual(request.get_method(), "POST")
                    query = parse_qs(request.data.decode())["data"][0]
                    self.assertEqual(query.count("out count;"), count)
                self.assertEqual(len(json.loads(cache.read_text())), size)
                self.assertEqual(json.loads(journal.read_text()), history)

    def test_separate_selectors_and_geometry_for_overlapping_keys(self):
        near = dict(bridge(), geometry=[{"lat": 44.221, "lon": 15.53}])
        far = dict(bridge(2, "Outside radius"), lon=15.55,
                   geometry=[{"lat": 44.221, "lon": 15.55}])
        beach = {"type": "node", "id": 3, "lat": 44.22, "lon": 15.53,
                 "tags": {"natural": "beach", "name": "Beach"}}
        report = {"clips": [offline_row(GPS), offline_row(GPS, "beach"),
                            offline_row(GPS, radius=1000)]}
        lookup = Overpass(self.cache, live=True)
        with patch("geographic_enrichment.urlopen",
                   return_value=bulk_response([near, far], [beach], [near])) as http:
            lookup.bulk_lookup(report, self.journal, request_budget=1)
        request = http.call_args.args[0]
        query = parse_qs(request.data.decode())["data"][0]
        self.assertIn('nwr(around:500,44.22,15.53)["man_made"="bridge"]', query)
        self.assertIn('nwr(around:500,44.22,15.53)["natural"="beach"]["name"];)->.k1;', query)
        self.assertIn('nwr(around:1000,44.22,15.53)["man_made"="bridge"]', query)
        self.assertEqual(lookup.search(GPS, "beach", 500), ([beach], "cache hit"))
        self.assertEqual(lookup.search(GPS, "bridge", 1000), ([near], "cache hit"))
        outcome = enrich_metadata(TEXT, {}, GPS, lookup, {})
        self.assertEqual([item["name"] for item in outcome["candidates"]], [near["tags"]["name"]])

    def test_resume_reuses_legacy_cache_and_obeys_total_budget(self):
        rows = [offline_row(GPS, kind) for kind in ("bridge", "beach", "river")]
        seed_key = Overpass.key(GPS, "bridge", 500)
        atomic_json(self.cache, {seed_key: []})
        atomic_json(self.journal, [{"key": seed_key, "state": "success", "finished": 100}])
        report = {"clips": rows}
        with patch("geographic_enrichment.urlopen") as http:
            Overpass(self.cache, live=True).bulk_lookup(report, self.journal, request_budget=1)
            http.assert_not_called()
        with patch("geographic_enrichment.urlopen",
                   side_effect=[bulk_response([]), bulk_response([])]) as http, patch(
            "geographic_enrichment.time.sleep"
        ):
            for budget in (2, 3, 3):
                Overpass(self.cache, live=True).bulk_lookup(
                    report, self.journal, request_budget=budget, batch_size=1)
        self.assertEqual(http.call_count, 2)
        history = json.loads(self.journal.read_text())
        self.assertEqual([entry["keys"] for entry in history[1:]],
                         [[Overpass.key(GPS, kind, 500)] for kind in ("beach", "river")])
        self.assertEqual(len(json.loads(self.cache.read_text())), 3)

    def test_failed_or_incomplete_response_preserves_previous_batch_and_stops(self):
        report = {"clips": [offline_row(GPS, kind)
                            for kind in ("bridge", "beach", "river", "castle", "lake")]}
        failures = {
            "overload": URLError("overload"),
            "timeout": TimeoutError("timed out"),
            "invalid JSON": io.BytesIO(b"{"),
            "missing delimiter": bulk_response([]),
            "wrong count": io.BytesIO(b'{"elements":[{"type":"count","tags":{"total":"1"}}]}'),
            "provider remark": io.BytesIO(b'{"remark":"runtime error","elements":[]}'),
            "malformed geometry": bulk_response([], [dict(bridge(), geometry=[None])]),
        }
        for index, (case, failure) in enumerate(failures.items()):
            with self.subTest(case=case):
                cache = self.cache.with_stem(f"cache-{index}")
                journal = self.journal.with_stem(f"journal-{index}")
                lookup = Overpass(cache, live=True)
                with patch("geographic_enrichment.urlopen",
                           side_effect=[bulk_response([], []), failure]) as http, patch(
                    "geographic_enrichment.time.sleep"
                ):
                    history = lookup.bulk_lookup(report, journal, request_budget=3, batch_size=2)
                    self.assertEqual(http.call_count, 2)
                    with self.assertRaisesRegex(ValueError, "failed or interrupted"):
                        Overpass(cache, live=True).bulk_lookup(report, journal, request_budget=3)
                    self.assertEqual(http.call_count, 2)
                self.assertEqual([entry["state"] for entry in history], ["success", "failed"])
                self.assertEqual(json.loads(journal.read_text()), history)
                self.assertEqual(json.loads(cache.read_text()),
                                 {Overpass.key(GPS, kind, 500): [] for kind in ("bridge", "beach")})

    def test_interrupted_attempt_blocks_restart(self):
        atomic_json(self.journal, [{"keys": [Overpass.key(GPS, "bridge", 500)], "state": "in-flight"}])
        report = {"clips": [offline_row(GPS)]}
        with patch("geographic_enrichment.urlopen") as http:
            with self.assertRaisesRegex(ValueError, "failed or interrupted"):
                Overpass(self.cache, live=True).bulk_lookup(report, self.journal, request_budget=2)
            http.assert_not_called()
        self.assertFalse(self.cache.exists())


class GeographicEnrichmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "lookup.json"

    def lookup(self, entries):
        self.cache.write_text(json.dumps(entries))
        return Overpass(self.cache)

    def evaluate(self, elements, review=None, metadata=TEXT):
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): elements})
        return enrich_metadata(metadata, review or {}, GPS, lookup,
                               {"city": "Posedarje", "country": "Croatia"})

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
        self.assertEqual(result["after"]["keywords"], "Croatia, bridge, rocky valley, Maslenički most, Posedarje")
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(len(result["object"]["osm"]), 2)
        original = dict(TEXT, keywords=["Bridge", "rocky valley", " bridge ", "most", "overpass"])
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): [bridge()]})
        merged = enrich_metadata(original, {}, GPS, lookup, {})
        self.assertEqual(merged["after"]["keywords"],
                         "Bridge, rocky valley, most, overpass, Maslenički most")

    def test_prefers_english_name_and_keeps_distinct_local_name_in_description(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge"})
        metadata = dict(TEXT, title="Maslenički most at dawn",
                        description="A Croatian valley below Maslenički most.")
        result = self.evaluate([tagged], metadata=metadata)
        self.assertEqual(result["after"]["title"], "Maslenica Bridge at dawn")
        self.assertEqual(result["after"]["description"],
                         "A Croatian valley below Maslenica Bridge (Maslenički most).")
        self.assertEqual(result["object"]["map_url"], map_url(result["object"]["gps"]))

    def test_normalizes_an_existing_pair_without_repeating_either_name(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge"})
        metadata = dict(TEXT, title="Maslenica Bridge / Maslenički most at dawn",
                        description="A valley below Maslenički most — Maslenica Bridge.")
        result = self.evaluate([tagged], metadata=metadata)
        self.assertEqual(result["after"]["title"], "Maslenica Bridge at dawn")
        self.assertEqual(result["after"]["description"],
                         "A valley below Maslenica Bridge (Maslenički most).")

    def test_does_not_make_an_existing_title_exceed_pond5_limit(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge"})
        title = "Red Arch Bridge over a Rocky Valley under Overcast Skies at Dawn"
        result = self.evaluate([tagged], metadata=dict(TEXT, title=title))
        self.assertEqual(result["after"]["title"], title)
        self.assertTrue(result["after"]["description"].startswith("At Maslenica Bridge"))

    def test_uses_local_name_when_english_is_unavailable(self):
        result = self.evaluate([bridge(**{"name:en": " "})])
        self.assertTrue(result["after"]["title"].startswith("Maslenički most — "))
        self.assertTrue(result["after"]["description"].startswith("At Maslenički most, "))

    def test_32_existing_keywords_keep_order_and_only_distinct_additions_are_appended(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge",
                           "alt_name": "Stari maslenički most; STARI MASLENIČKI MOST; Maslenica Bridge"})
        words = ["CROATIA", "posedarje", "bridge", *[f"scene {i}" for i in range(29)]]
        result = self.evaluate([tagged], metadata=dict(TEXT, keywords=words))
        proposed = result["after"]["keywords"].split(", ")
        self.assertEqual(proposed, [*words, "Maslenica Bridge", "Maslenički most", "Stari maslenički most"])
        self.assertEqual(len({word.casefold() for word in proposed}), 35)
        self.assertNotIn("Stari maslenički most", result["after"]["title"])

    def test_named_object_gives_the_last_slot_to_its_primary_name(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge", "alt_name": "Old Crossing"})
        words = [f"scene {i}" for i in range(46)] + ["aerial view", "drone footage"]
        result = self.evaluate([tagged], metadata=dict(TEXT, keywords=words))
        self.assertEqual(result["after"]["keywords"].split(", "), [*words, "Maslenica Bridge"])

    def test_full_and_legacy_over_limit_lists_stay_unchanged(self):
        for count in (49, 52):
            with self.subTest(count=count):
                words = [f"scene {i}" for i in range(count - 2)] + ["aerial view", "drone footage"]
                metadata = dict(TEXT, keywords=words)
                named = self.evaluate([bridge()], metadata=metadata)
                self.assertEqual(named["after"]["keywords"], words)
                self.assertIn("Maslenički most", named["after"]["title"])
                self.assertEqual(named["object"]["name"], "Maslenički most")
                locality = self.evaluate([], metadata=metadata)
                self.assertEqual(locality["after"]["keywords"], words)
                self.assertIsNone(locality["proposal"])

    def test_deduplication_frees_the_last_slot_for_primary_name(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge", "alt_name": "Old Crossing"})
        unique = [f"scene {i}" for i in range(46)] + ["Aerial View", "drone footage"]
        words = [*unique, " aerial view "]
        result = self.evaluate([tagged], metadata=dict(TEXT, keywords=words))
        self.assertEqual(result["after"]["keywords"].split(", "), [*unique, "Maslenica Bridge"])

    def test_over_limit_deduplication_keeps_all_unique_existing_terms(self):
        words = [f"scene {i}" for i in range(49)] + ["Aerial View", "drone footage"]
        metadata = dict(TEXT, keywords=[*words, " aerial view ", "DRONE FOOTAGE"])
        for elements in ([bridge()], []):
            result = self.evaluate(elements, metadata=metadata)
            self.assertEqual(result["after"]["keywords"].split(", "), words)

    def test_locality_deduplication_is_idempotent_without_new_geography(self):
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): []})
        place = {"city": "Šibenik", "country": "Croatia"}
        original = "Šibenik, Croatia, aerial view,  CROATIA  , Sibenik, AERIAL VIEW"
        metadata = dict(TEXT, keywords=original)
        result = enrich_metadata(metadata, {}, GPS, lookup, place)
        expected = "Šibenik, Croatia, aerial view, Sibenik"
        self.assertEqual(result["proposal"], "locality-only")
        self.assertEqual(result["after"]["keywords"], expected)
        review = {"keywords": expected, "geographic_locality_keywords": expected}
        again = enrich_metadata(metadata, review, GPS, lookup, place)
        self.assertIsNone(again["proposal"])
        self.assertEqual(again["after"]["keywords"], expected)

    def test_local_alias_and_locality_order_with_available_capacity(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge", "alt_name": "Old Crossing"})
        proposed = self.evaluate([tagged])["after"]["keywords"].split(", ")
        self.assertEqual(proposed, [*TEXT["keywords"], "Maslenica Bridge",
                                    "Maslenički most", "Old Crossing", "Posedarje"])

    def test_alias_is_not_identity_evidence(self):
        tagged = bridge(colour="blue", **{"alt_name": "Old Crossing"})
        metadata = dict(TEXT, title="Red Arch Bridge at Old Crossing")
        self.assertIsNone(self.evaluate([tagged], metadata=metadata)["object"])

    def test_naming_policy_keeps_manually_edited_fields(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge", "alt_name": "Old Crossing"})
        review = {"description": "My description of the red bridge.", "keywords": "manual, Bridge, bridge"}
        result = self.evaluate([tagged], review)
        self.assertEqual(result["after"]["description"], review["description"])
        self.assertEqual(result["after"]["keywords"], review["keywords"])
        self.assertTrue(result["after"]["title"].startswith("Maslenica Bridge — "))

    def test_description_uses_primary_name_if_bilingual_form_exceeds_limit(self):
        tagged = bridge(**{"name:en": "Maslenica Bridge"})
        description = "A red arch bridge spans a rocky waterway. " + "x" * 280
        result = self.evaluate([tagged], metadata=dict(TEXT, description=description))
        proposed = result["after"]["description"]
        self.assertTrue(proposed.startswith("At Maslenica Bridge, "))
        self.assertNotIn("Maslenički most", proposed)
        self.assertLessEqual(len(proposed), 350)

    def test_proximity_and_multiple_plausible_objects_are_insufficient(self):
        for elements in ([bridge(colour="blue")], [bridge(), bridge(2, "Another bridge")]):
            result = self.evaluate(elements)
            self.assertIsNone(result["object"])
            self.assertEqual(result["before"]["title"], result["after"]["title"])
            self.assertEqual(result["before"]["description"], result["after"]["description"])
            self.assertEqual(result["proposal"], "locality-only")
        self.assertEqual(self.evaluate([])["reason"], "no named match")
        self.assertEqual(self.evaluate([bridge()], {"status": "rejected"})["reason"], "rejected")

    def test_castle_ruins_select_closer_fortress_over_palace(self):
        fortress = bridge(name="Stone Fortress", castle_type="fortress")
        palace = bridge(2, "Old Palace", castle_type="palace", colour="white")
        palace["lat"] = 44.223
        other_fortress = bridge(3, "Another Fortress", castle_type="fortress")
        cache_key = Overpass.key(GPS, "castle", 500)
        metadata = dict(TEXT, title="Castle Ruins over a Harbor",
                        description="A coastal castle ruins scene.")
        lookup = self.lookup({cache_key: [palace, fortress]})
        result = enrich_metadata(metadata, {}, GPS, lookup, {})
        self.assertEqual(result["object"]["name"], "Stone Fortress")
        for alternatives in ([fortress, other_fortress],
                             [fortress, bridge(4, "Unknown Castle")]):
            lookup = self.lookup({cache_key: alternatives})
            self.assertIsNone(enrich_metadata(metadata, {}, GPS, lookup, {})["object"])
        closer_palace = dict(palace, lat=44.2205)
        lookup = self.lookup({cache_key: [fortress, closer_palace]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, lookup, {})["object"])
        lookup = self.lookup({cache_key: [palace, fortress]})
        unrelated = dict(metadata, title="Coastal Castle", description="Roman bath ruins beside it.")
        self.assertIsNone(enrich_metadata(unrelated, {}, GPS, lookup, {})["object"])

    def test_river_requires_one_candidate_and_explicit_title_and_description(self):
        river = {"type": "way", "id": 1, "lat": 44.222, "lon": 15.53,
                 "tags": {"name": "Example Waterway"}}
        duplicate = dict(river, id=2)
        alternative = dict(river, id=3, tags={"name": "Another Waterway"})
        cache_key = Overpass.key(GPS, "river", 500)
        metadata = dict(TEXT, title="River Through a Valley", description="A river winds past hills.")
        lookup = self.lookup({cache_key: [river, duplicate]})
        self.assertEqual(enrich_metadata(metadata, {}, GPS, lookup, {})["object"]["name"], "Example Waterway")
        for incomplete in (dict(metadata, title="A Valley from Above"),
                           dict(metadata, description="Water winds past hills.")):
            self.assertIsNone(enrich_metadata(incomplete, {}, GPS, lookup, {})["object"])
        lookup = self.lookup({cache_key: [river, alternative]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, lookup, {})["object"])

    def test_locality_fallback_adds_only_missing_names_to_untouched_keywords(self):
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): []})
        place = {"city": "Lozovac", "region": "lozovac", "country": "Croatia"}
        full = dict(TEXT, keywords=[f"scene {i}" for i in range(31)] + ["CROATIA"])
        result = enrich_metadata(full, {}, GPS, lookup, place)
        words = result["after"]["keywords"].split(", ")
        self.assertEqual(result["proposal"], "locality-only")
        self.assertIsNone(result["object"])
        self.assertEqual(words, [*full["keywords"], "Lozovac"])
        again = enrich_metadata(full, {"keywords": result["after"]["keywords"],
                                       "geographic_locality_keywords": result["after"]["keywords"]},
                                GPS, lookup, place)
        self.assertIsNone(again["proposal"])
        self.assertEqual(again["after"]["keywords"], result["after"]["keywords"])
        for manual in ("my hand-edited keywords", ""):
            reviewed = enrich_metadata(TEXT, {"keywords": manual}, GPS, lookup, place)
            self.assertEqual(reviewed["after"]["keywords"], manual)
        self.assertIsNone(enrich_metadata(TEXT, {}, GPS, lookup, {"city": "Unknown"})["proposal"])

    def test_locality_fallback_does_not_prevent_later_named_proposal(self):
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): []})
        place = {"city": "Lozovac", "region": "Lake County", "country": "Croatia"}
        metadata = dict(TEXT, title="Maslenički most at dawn", description="Rocky terrain at dawn.")
        local = enrich_metadata(metadata, {}, GPS, lookup, place)["after"]["keywords"]
        self.assertIn("Lake County", local)
        lookup = self.lookup({Overpass.key(GPS, "bridge", 500): [bridge()]})
        reviewed = {"keywords": local, "geographic_locality_keywords": local}
        named = enrich_metadata(metadata, reviewed, GPS, lookup, place)
        self.assertEqual(named["proposal"], "named-object")
        self.assertIn("Maslenički most", named["after"]["keywords"])
        edited = dict(reviewed, keywords="my hand-edited keywords")
        self.assertEqual(enrich_metadata(TEXT, edited, GPS, lookup, place)["after"]["keywords"],
                         edited["keywords"])

    def test_geometry_uses_nearby_segment(self):
        way = {"geometry": [{"lat": 44.221, "lon": 15.52}, {"lat": 44.221, "lon": 15.54}]}
        latitude, longitude = nearest_point(GPS, way)
        self.assertAlmostEqual(latitude, 44.221)
        self.assertAlmostEqual(longitude, GPS[1])

    def test_explicit_beach_foreground_allows_only_distant_competitors(self):
        primary = {"type": "node", "id": 1, "lat": GPS[0], "lon": GPS[1],
                   "tags": {"name": "Primary beach", "name:en": "Main Beach"}}
        other = dict(primary, id=2, lat=GPS[0] + 0.002, tags={"name": "Another beach"})
        metadata = dict(TEXT, title="Sunny Beach Aerial", description="People swim along the beach.")
        key = Overpass.key(GPS, "beach", 500)
        with_distant = self.lookup({key: [other, primary]})
        outcome = enrich_metadata(metadata, {}, GPS, with_distant, {})
        self.assertEqual(outcome["object"]["name"], "Primary beach")
        self.assertIn("Main Beach", outcome["after"]["title"])
        self.assertIn("Primary beach", outcome["after"]["description"])
        close = self.lookup({key: [dict(other, lat=GPS[0] + 0.0007), primary]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, close, {})["object"])
        offset_pin = self.lookup({key: [other, dict(primary, lat=GPS[0] + 0.0003)]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, offset_pin, {})["object"])
        without_foreground = dict(metadata, description="A distant beach behind a hillside.")
        self.assertIsNone(enrich_metadata(without_foreground, {}, GPS, with_distant, {})["object"])
        pool = dict(metadata, description="People swim in a resort pool with a beach in the distance.")
        self.assertIsNone(enrich_metadata(pool, {}, GPS, with_distant, {})["object"])

    def test_stone_arch_scene_needs_unique_nearby_historic_stone_humpback_bridge(self):
        historic = bridge(name="Historic Crossing", **{
            "bridge:structure": "humpback", "historic": "yes", "material": "limestone"})
        competitor = dict(bridge(2, "Other crossing"), lat=GPS[0] + 0.002)
        metadata = dict(TEXT, title="Night Skyline with Stone Arch Bridge",
                        description="A stone arch bridge spans a waterway.", keywords=["stone bridge"])
        historic = dict(historic, lat=GPS[0])
        self.assertEqual(self.evaluate([competitor, historic], metadata=metadata)["object"]["name"],
                         "Historic Crossing")
        close = dict(competitor, lat=GPS[0] + 0.0003)
        self.assertIsNone(self.evaluate([close, historic], metadata=metadata)["object"])
        unclassified = dict(close, lat=GPS[0], tags={"name": "Unclassified crossing"})
        self.assertIsNone(self.evaluate([unclassified, historic], metadata=metadata)["object"])
        recent = dict(historic, tags=dict(historic["tags"], historic="no"))
        self.assertIsNone(self.evaluate([recent], metadata=metadata)["object"])

    def test_fortress_tower_and_walls_require_nearby_fortress_and_farther_palace(self):
        fortress = bridge(name="Stone Fortress", castle_type="fortress")
        fortress = dict(fortress, lat=GPS[0] + 0.0006)
        palace = dict(bridge(2, "City Palace", castle_type="palace"), lat=GPS[0] + 0.003)
        metadata = dict(TEXT, title="Cityscape with Castle and Harbor",
                        description="The historic castle tower and walls overlook a busy harbor.")
        key = Overpass.key(GPS, "castle", 500)
        lookup = self.lookup({key: [palace, fortress]})
        self.assertEqual(enrich_metadata(metadata, {}, GPS, lookup, {})["object"]["name"],
                         "Stone Fortress")
        unrelated_walls = dict(metadata, description="A castle tower overlooks the harbor. Garden walls surround a yard.")
        self.assertIsNone(enrich_metadata(unrelated_walls, {}, GPS, lookup, {})["object"])
        closer_palace = self.lookup({key: [dict(palace, lat=GPS[0]), fortress]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, closer_palace, {})["object"])
        another_fortress = dict(palace, tags=dict(palace["tags"], castle_type="fortress"))
        competing = self.lookup({key: [another_fortress, fortress]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, competing, {})["object"])
        distant = self.lookup({key: [palace, dict(fortress, lat=GPS[0] + 0.002)]})
        self.assertIsNone(enrich_metadata(metadata, {}, GPS, distant, {})["object"])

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
        words = [f"scene {i}" for i in range(46)] + ["aerial view", "drone footage"]
        stock = dict(TEXT, keywords=words)
        for clip in clips:
            atomic_json(folder / "stock_metadata" / (clip["id"] + ".json"), {"metadata": stock})
        reviews_path = folder / "reviews.json"
        reviews = {"drone_approved.mp4": {"status": "approved", "start": 3, "end": 9,
                                          "note": "keep", "title": "My edited red arch bridge title"},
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
                                        [export.name, reviews["drone_approved.mp4"]["title"], stock["description"], ", ".join(words)]])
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
            next_page = run(*args, {"approved", "pending"}, set(), 1, offset=1)
            self.assertEqual([row["clip"] for row in next_page], ["pending"])
            self.assertEqual(next_page[0]["reason"], "already enriched")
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
        expected = ", ".join([*words, "Maslenički most"])
        self.assertEqual(saved["drone_approved.mp4"]["keywords"], expected)
        self.assertEqual(saved["drone_pending.mp4"]["keywords"], expected)
        self.assertEqual(exported["metadata"]["Keywords"], expected)
        with csv_path.open(newline="") as file:
            self.assertEqual(next(csv.DictReader(file))["Keywords"], expected)
        self.assertEqual(export.read_bytes(), original[2])
        self.assertEqual(source.read_bytes(), original[0])
        self.assertEqual(protected[-1].read_bytes(), original[-1])
        self.assertEqual((root / "backup" / manifest.relative_to(root)).read_bytes(), original[3])
