"""Regression tests for withdrawing catalog support after a review changes."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from weiss.expand_catalog import build_expansion, expand_catalog


DROP = "silver morning carries all my dreams"
SHARED = "dancing shadows find their way back home"
CURRENT = "summer rain is falling on the window"
PRIOR = "golden evening brings the distant stars"
LEGACY = "ancient rivers carry stories to the sea"
UNKNOWN = "gentle winds will carry us away"


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".expansion-test-", dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.run = self.root / "current"
        self.run.mkdir()

    def write_reviews(self, rows):
        (self.run / "identifications.json").write_text(json.dumps({"recordings": rows}))

    def provenance(self, anchor, recording, previous=False):
        return {"anchor": anchor, "recording_id": recording, "clip_id": "clip-01",
                "run": str(self.root / "earlier" if previous else self.run)}

    def fixture(self):
        self.write_reviews([
            {"recording_id": "downgraded", "status": "probable", "name_type": "song"},
            {"recording_id": "same-recording", "status": "probable", "name_type": "song"},
            {"recording_id": "still-verified", "status": "verified", "name_type": "song",
             "proposed_title": "Example"},
        ])
        return {"songs": [{"title": "Example", "artist": "Example artist",
                            "anchors": [DROP, SHARED, CURRENT, PRIOR, LEGACY, UNKNOWN],
                            "source_urls": ["https://example.org/song"],
                            "recording_ids": ["downgraded", "earlier-recording", "still-verified",
                                              "same-recording", "legacy-recording", "not-reviewed"],
                            "pilot_recording_ids": ["legacy-recording"],
                            "anchor_provenance": [
                                self.provenance(DROP, "downgraded"),
                                self.provenance(SHARED, "downgraded"),
                                self.provenance(SHARED.upper(), "earlier-recording", previous=True),
                                self.provenance(CURRENT, "downgraded"),
                                self.provenance(CURRENT, "still-verified"),
                                self.provenance(PRIOR, "same-recording"),
                                self.provenance(PRIOR, "same-recording", previous=True),
                                self.provenance(UNKNOWN, "not-reviewed"),
                            ]}]}

    def test_downgrade_preserves_prior_current_and_legacy_support(self):
        catalog = self.fixture()
        original = copy.deepcopy(catalog)
        result, summary = build_expansion(self.run, catalog)
        song = result["songs"][0]
        self.assertEqual(song["anchors"], [SHARED, CURRENT, PRIOR, LEGACY, UNKNOWN])
        self.assertNotIn("downgraded", song["recording_ids"])
        self.assertIn("same-recording", song["recording_ids"])
        self.assertIn("legacy-recording", song["recording_ids"])
        self.assertEqual(len(song["anchor_provenance"]), 4)
        self.assertEqual(summary["counts"]["provenance_removed"], 4)
        self.assertEqual(summary["counts"]["anchors_removed"], 1)
        self.assertEqual(catalog, original, "The supplied catalog must not be mutated")
        again, repeated = build_expansion(self.run, result)
        self.assertEqual(again, result)
        self.assertFalse(repeated["changed"])

    def test_non_song_and_multisong_withdrawals_remove_emptied_songs(self):
        for decision in (
            {"status": "unresolved", "name_type": "song"},
            {"status": "verified", "name_type": "descriptive"},
            {"status": "verified", "name_type": "song", "review_flags": ["multiple_songs"]},
        ):
            with self.subTest(decision=decision):
                self.write_reviews([dict(decision, recording_id="changed")])
                catalog = {"songs": [{"title": "Old song", "anchors": [DROP],
                                       "recording_ids": ["changed"],
                                       "anchor_provenance": [self.provenance(DROP, "changed")]}]}
                result, summary = build_expansion(self.run, catalog)
                self.assertEqual(result["songs"], [])
                self.assertEqual(summary["counts"]["songs_removed"], 1)
                self.assertEqual(summary["counts"]["recording_ids_removed"], 1)

    def test_dry_run_backup_and_second_write_are_safe(self):
        catalog = self.fixture()
        path = self.root / "catalog.json"
        original = json.dumps(catalog, indent=3).encode() + b"\n"
        path.write_bytes(original)
        backups = self.root / "backups"
        with patch("weiss.expand_catalog.BACKUP_DIR", backups):
            preview = expand_catalog(self.run, path, dry_run=True)
            self.assertTrue(preview["changed"])
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(backups.exists())
            written = expand_catalog(self.run, path)
            self.assertEqual(Path(written["backup_path"]).read_bytes(), original)
            saved = path.read_bytes()
            repeated = expand_catalog(self.run, path)
            self.assertFalse(repeated["changed"])
            self.assertEqual(path.read_bytes(), saved)
            self.assertEqual(len(list(backups.iterdir())), 1)

    def test_new_verified_support_is_expanded_after_withdrawal(self):
        self.write_reviews([
            {"recording_id": "old", "status": "probable", "name_type": "song"},
            {"recording_id": "new", "status": "verified", "name_type": "song",
             "proposed_title": "Example", "evidence": [
                 {"clip_id": "clip-01", "quote": CURRENT,
                  "source_url": "https://example.org/song"}]},
        ])
        (self.run / "transcripts").mkdir()
        (self.run / "transcripts" / "new.json").write_text(json.dumps({
            "recording_id": "new", "clips": [{"id": "clip-01", "text": CURRENT}]}))
        catalog = {"songs": [{"title": "Example", "anchors": [DROP],
                               "recording_ids": ["old"],
                               "anchor_provenance": [self.provenance(DROP, "old")]}]}
        result, summary = build_expansion(self.run, catalog)
        self.assertEqual(len(result["songs"]), 1)
        self.assertEqual(result["songs"][0]["anchors"], [CURRENT])
        self.assertEqual(result["songs"][0]["recording_ids"], ["new"])
        self.assertEqual(summary["counts"]["songs_removed"], 1)
        self.assertEqual(summary["counts"]["songs_added"], 1)


if __name__ == "__main__":
    unittest.main()
