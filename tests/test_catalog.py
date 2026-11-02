"""Focused behavior tests for conservative local catalog suggestions."""
import json
import tempfile
import unittest
from pathlib import Path

from weiss.catalog import _catalog_songs, best_match, generate_candidates, match_recording


FIRST = "silver morning carries all my dreams"
SECOND = "dancing shadows find their way back home"


class CatalogTests(unittest.TestCase):
    def songs(self, extra=None):
        entries = [{"title": "Example song", "artist": "Example artist",
                    "source_urls": ["https://example.org/song"], "anchors": [FIRST, SECOND]}]
        if extra:
            entries.append(extra)
        return _catalog_songs({"songs": entries}, [])

    def test_normalization_fuzzy_omission_and_short_anchor(self):
        exact = best_match("SILVER morning, carries all my dreams!", FIRST)
        self.assertEqual(exact["score"], 1)
        fuzzy = best_match("Silver morning carries my dreams", FIRST)
        self.assertGreaterEqual(fuzzy["score"], .85)
        self.assertIsNone(best_match("I am here", "I am here"))
        self.assertIsNone(best_match("unrelated words have nothing in common", FIRST))

    def test_two_anchors_in_one_clip_cannot_qualify(self):
        result = match_recording({"id": "one"}, {"clips": [{"id": "a", "text": FIRST + ". " + SECOND}]}, self.songs())
        self.assertEqual(result["status"], "insufficient_evidence")

    def test_one_anchor_repeated_in_two_clips_cannot_qualify(self):
        result = match_recording({"id": "one"}, {"clips": [{"id": "a", "text": FIRST}, {"id": "b", "text": FIRST}]}, self.songs())
        self.assertEqual(result["status"], "insufficient_evidence")
        duplicate = _catalog_songs({"songs": [{"title": "Duplicate", "anchors": [FIRST, FIRST.upper() + "!"]}]}, [])
        self.assertEqual(len(duplicate[0]["anchors"]), 1)

    def test_qualifies_without_verification_and_propagates_timing(self):
        clips = [{"id": "a", "text": FIRST, "start_seconds": 30, "duration_seconds": 45,
                  "segments": [{"start": 3, "end": 8, "text": FIRST}]},
                 {"id": "b", "text": SECOND, "start_seconds": 150, "duration_seconds": 45}]
        result = match_recording({"id": "one"}, {"clips": clips}, self.songs())
        self.assertEqual(result["status"], "probable")
        candidate = result["candidates"][0]
        self.assertEqual(candidate["source_urls"], ["https://example.org/song"])
        evidence = candidate["evidence"][0]
        self.assertEqual((evidence["match_start_seconds"], evidence["match_end_seconds"]), (33, 38))
        self.assertEqual(evidence["timing_precision"], "segment")
        self.assertEqual(candidate["evidence"][1]["timing_precision"], "clip")
        competing = match_recording({"id": "one"}, {"clips": clips}, self.songs({"title": "Another song", "anchors": [FIRST, SECOND]}))
        self.assertEqual(competing["status"], "competing_candidates")
        self.assertEqual(len(competing["candidates"]), 2)

    def test_near_duplicate_and_nested_anchors_do_not_corroborate(self):
        anchor = "I keep finding little pieces of your heart"
        for second in ("I keep finding little pieces of your soul", anchor + " as the morning turns into night",
                       "I keep finding little pieces of your soul as the morning turns into night"):
            with self.subTest(second=second):
                songs = _catalog_songs({"songs": [{"title": "Similar anchors", "anchors": [anchor, second]}]}, [])
                clips = [{"id": "a", "text": anchor + " as the morning turns into night", "start_seconds": 0, "duration_seconds": 30},
                         {"id": "b", "text": anchor + " as the morning turns into night", "start_seconds": 90, "duration_seconds": 30}]
                result = match_recording({"id": "test"}, {"clips": clips}, songs)
                self.assertEqual(result["status"], "insufficient_evidence")
                self.assertEqual(result["candidates"][0]["qualifying_evidence_pair"], [])

    def test_duplicate_audio_windows_do_not_establish_independence(self):
        clips = [{"id": "a", "text": FIRST + ". " + SECOND, "start_seconds": 10, "duration_seconds": 30},
                 {"id": "b", "text": FIRST + ". " + SECOND, "start_seconds": 10, "duration_seconds": 30}]
        result = match_recording({"id": "test"}, {"clips": clips}, self.songs())
        self.assertEqual(result["status"], "insufficient_evidence")
        # Partially overlapping whole-clip bounds are also conservative.
        clips[1]["start_seconds"] = 35
        result = match_recording({"id": "test"}, {"clips": clips}, self.songs())
        self.assertEqual(result["status"], "insufficient_evidence")

    def test_nonoverlapping_segment_spans_can_qualify_inside_overlapping_clips(self):
        clips = [{"id": "a", "text": FIRST, "start_seconds": 0, "duration_seconds": 45,
                  "segments": [{"start": 10, "end": 15, "text": FIRST}]},
                 {"id": "b", "text": SECOND, "start_seconds": 10, "duration_seconds": 45,
                  "segments": [{"start": 15, "end": 20, "text": SECOND}]}]
        result = match_recording({"id": "test"}, {"clips": clips}, self.songs())
        self.assertEqual(result["status"], "probable")
        self.assertEqual(result["candidates"][0]["qualifying_evidence_pair"], [0, 1])

    def test_file_output_preserves_reviewed_decisions_and_handles_missing(self):
        with tempfile.TemporaryDirectory(prefix=".catalog-test-", dir=Path(__file__).parent) as folder:
            root = Path(folder)
            (root / "manifest.json").write_text(json.dumps({"recordings": [{"id": "missing"}]}))
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({"songs": []}))
            decisions = root / "identifications.json"
            original = '{"recordings": [{"recording_id": "missing", "status": "verified"}]}\n'
            decisions.write_text(original)
            output = generate_candidates(root, catalog)
            self.assertEqual(output.name, "catalog-candidates.json")
            result = json.loads(output.read_text())
            self.assertEqual(result["recordings"][0]["status"], "no_match")
            self.assertIn("unavailable", result["recordings"][0]["notes"])
            self.assertEqual(decisions.read_text(), original)


if __name__ == "__main__":
    unittest.main()
