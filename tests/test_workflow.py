"""End-to-end tests use generated audio and fictional transcript evidence only."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid
import wave

from weiss import core, renaming, research
from weiss.cli import build_catalog, main, run_lock
from weiss.reporting import generate_report

FIRST = "silver morning carries all my dreams"
SECOND = "dancing shadows find their way back home"


def audio(path, seconds=120):
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(16000)
        f.writeframes(b"\0\0" * int(16000 * seconds))


def backend(path, **kwargs):
    # Distinct phrases in distributed, nonoverlapping excerpts.
    text = FIRST if "clip-01" in path else SECOND
    return {"text": text, "segments": []}


def answer(payload=None, model=None):
    return {"kind": "song", "title": "Example Song", "artist": "Example Artist", "explanation": "Two source-backed passages.",
            "uncertain": False, "multiple_songs": False, "songs": ["Example Song"], "evidence": [
                {"clip_id": "clip-01", "quote": FIRST, "source_url": "https://example.org/song"},
                {"clip_id": "clip-02", "quote": SECOND, "source_url": "https://example.org/song"}]}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "audio"
        self.source.mkdir()
        self.original = self.source / "New Recording 12.wav"
        audio(self.original)
        self.before = core.digest(self.original)
        self.run = self.root / "run"

    def prepared(self):
        core.prepare(self.run, self.source)
        core.transcribe(self.run, backend=backend)

    def reviewed(self):
        self.prepared()
        research.identify(self.run, provider="codex", allow_cloud=True, researcher=answer)
        renaming.approve(self.run, all_supported=True)

    def test_full_export_workflow_and_idempotent_resume(self):
        self.reviewed()
        report = generate_report(self.run)
        self.assertTrue((self.run / "report.html").is_file())
        self.assertIn("Example Song", (self.run / "report.html").read_text())
        self.assertTrue(report)
        renaming.plan(self.run)
        self.assertTrue(renaming.apply(self.run)["dry_run"])
        self.assertEqual(core.digest(self.original), self.before)
        result = renaming.apply(self.run, yes=True)
        self.assertEqual(result["completed"], 1)
        renamed = self.source / "Example Song - New Recording 12.wav"
        self.assertFalse(self.original.exists())
        self.assertEqual(core.digest(renamed), self.before)
        self.assertEqual(renaming.apply(self.run, yes=True)["completed"], 1)

    def test_transcription_resume_research_resume_and_new_run_reuse(self):
        self.prepared()
        with patch("weiss.core.extract", side_effect=AssertionError("must not re-extract")):
            core.transcribe(self.run, backend=backend)
        research.identify(self.run, "codex", allow_cloud=True, researcher=answer)
        with patch("weiss.research.codex_research", side_effect=AssertionError("must not research again")):
            result = research.identify(self.run, "codex", allow_cloud=True)
        self.assertEqual(result["analyzed"], 0)
        other = self.root / "other"
        self.assertEqual(core.prepare(other, self.source, reuse=self.run)["reused"], 1)
        with patch("weiss.core.extract", side_effect=AssertionError("must not re-extract")):
            core.transcribe(other, backend=backend)
        self.assertFalse((other / "approvals.json").exists())

    def test_changed_source_prevents_transcription_and_application(self):
        self.reviewed()
        renaming.plan(self.run)
        with self.original.open("ab") as f:
            f.write(b"changed")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            core.transcribe(self.run, backend=backend)
        with self.assertRaisesRegex(ValueError, "Source changed"):
            renaming.apply(self.run, yes=True)
        self.assertTrue(self.original.exists())

    def test_collision_preflights_entire_plan(self):
        self.reviewed()
        renaming.plan(self.run)
        dest = self.source / "Example Song - New Recording 12.wav"
        dest.write_bytes(b"keep me")
        with self.assertRaisesRegex(ValueError, "collision"):
            renaming.apply(self.run, yes=True)
        self.assertEqual(dest.read_bytes(), b"keep me")
        self.assertEqual(core.digest(self.original), self.before)

    def test_interrupted_link_resumes_without_clobber(self):
        self.reviewed()
        renaming.plan(self.run)
        plan = core.read_json(self.run / "rename-plan.json")
        row = plan["recordings"][0]
        core.write_json(self.run / "rename-journal.json", {"plan_fingerprint": plan["fingerprint"],
                        "recordings": {row["recording_id"]: {"status": "prepared"}}})
        os.link(self.original, row["destination_path"])
        renaming.apply(self.run, yes=True)
        self.assertFalse(self.original.exists())
        self.assertEqual(core.digest(row["destination_path"]), self.before)

    def test_changed_proposal_invalidates_approval(self):
        self.reviewed()
        p = self.run / "identifications.json"
        d = core.read_json(p)
        d["recordings"][0]["proposed_title"] = "Different"
        core.write_json(p, d)
        with self.assertRaisesRegex(ValueError, "changed after approval"):
            renaming.plan(self.run)

    def test_changed_review_invalidates_existing_plan(self):
        self.reviewed()
        renaming.plan(self.run)
        p = self.run / "identifications.json"
        d = core.read_json(p)
        d["recordings"][0]["status"] = "unresolved"
        core.write_json(p, d)
        with self.assertRaisesRegex(ValueError, "changed since planning"):
            renaming.apply(self.run, yes=True)
        self.assertTrue(self.original.exists())

    def test_failed_excerpt_retries_and_partial_research_is_skipped(self):
        core.prepare(self.run, self.source)
        def failing(path, **kwargs):
            if "clip-02" in path:
                raise RuntimeError("synthetic interruption")
            return backend(path, **kwargs)
        with self.assertRaisesRegex(ValueError, "1 excerpts failed"):
            core.transcribe(self.run, backend=failing)
        self.assertEqual(research.identify(self.run, "codex", allow_cloud=True, researcher=answer)["analyzed"], 0)
        called = []
        def resumed(path, **kwargs):
            called.append(path)
            return backend(path, **kwargs)
        core.transcribe(self.run, backend=resumed)
        self.assertEqual(len(called), 1)
        self.assertIn("clip-02", called[0])

    def test_multisong_is_visible_but_not_approved(self):
        self.prepared()
        def mixed(*args, **kwargs):
            value = answer()
            value.update(multiple_songs=True, songs=["First Song", "Second Song"])
            return value
        research.identify(self.run, "codex", allow_cloud=True, researcher=mixed)
        self.assertEqual(renaming.approve(self.run, all_supported=True)["approved"], 0)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            renaming.approve(self.run, ids=["1"])

    def test_cloud_opt_in_required(self):
        self.prepared()
        with self.assertRaisesRegex(ValueError, "--allow-cloud"):
            research.identify(self.run, "codex", researcher=answer)

    def test_catalog_expansion_and_offline_match(self):
        self.reviewed()
        catalog = self.root / "catalog.json"
        build_catalog(self.run, catalog)
        self.assertEqual(len(core.read_json(catalog)["songs"]), 1)
        result = research.identify(self.run, catalog=catalog)
        self.assertEqual(result["analyzed"], 1)
        row = core.read_json(self.run / "identifications.json")["recordings"][0]
        self.assertEqual(row["status"], "probable")
        # Changed research invalidates the approval and withdraws its catalog support.
        build_catalog(self.run, catalog)
        self.assertFalse(core.read_json(catalog)["songs"])

    def test_corrupt_cached_clip_is_rejected(self):
        self.prepared()
        manifest = core.read_json(self.run / "manifest.json")
        (self.run / manifest["recordings"][0]["clips"][0]["path"]).write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "Cached audio proof"):
            core.transcribe(self.run, backend=backend)

    def test_speech_description_needs_individual_review(self):
        self.prepared()
        def speech(*args, **kwargs):
            result = answer()
            result.update(kind="descriptive", title="Piano lesson", songs=[], evidence=[])
            return result
        research.identify(self.run, "codex", allow_cloud=True, researcher=speech)
        self.assertEqual(renaming.approve(self.run, all_supported=True)["approved"], 0)
        self.assertEqual(renaming.approve(self.run, ids=["1"])["approved"], 1)

    def test_cli_errors_are_actionable_and_output_is_outside_source(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result = main(["--run", str(self.run), "scan"])
        self.assertEqual(result, 1)
        self.assertIn("Choose --source", err.getvalue())
        with self.assertRaisesRegex(ValueError, "outside"):
            core.prepare(self.source / "run", self.source)


class ValidationTests(unittest.TestCase):
    def test_codex_adapter_uses_structured_output_and_empty_workspace(self):
        def fake_run(command, **kwargs):
            self.assertIn("--ignore-user-config", command)
            self.assertIn("--ephemeral", command)
            self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
            self.assertIn('web_search="live"', command)
            cwd = Path(kwargs["cwd"])
            self.assertEqual({p.name for p in cwd.iterdir()}, {"schema.json"})
            self.assertIn("synthetic transcript", kwargs["input"])
            output = Path(command[command.index("--output-last-message") + 1])
            core.write_json(output, answer())
            return subprocess.CompletedProcess(command, 0, "", "")
        with patch("weiss.research.require_tool"), patch("weiss.research.subprocess.run", side_effect=fake_run):
            self.assertEqual(research.codex_research({"text": "synthetic transcript"}), answer())

    def test_source_grounding_and_independent_passages(self):
        r = {"id": "test", "pilot_number": 1, "coverage_fraction": .5}
        t = {"clips": [{"id": "clip-01", "text": FIRST, "start_seconds": 0, "duration_seconds": 10},
                       {"id": "clip-02", "text": SECOND, "start_seconds": 50, "duration_seconds": 10}]}
        self.assertEqual(research.validate_answer(answer(), r, t)["status"], "verified")
        value = answer()
        value["evidence"][1]["quote"] = "invented lyrics are not in the supplied transcript"
        self.assertEqual(research.validate_answer(value, r, t)["status"], "probable")
        t["clips"][1]["start_seconds"] = 0
        self.assertEqual(research.validate_answer(answer(), r, t)["status"], "probable")

    def test_payload_hash_ignores_metadata_not_audio(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.m4a"
            path.write_bytes(struct.pack(">I4s", 13, b"mdat") + b"audio" + struct.pack(">I4s", 11, b"moov") + b"old")
            original = renaming.payload_hash(path)
            path.write_bytes(struct.pack(">I4s", 13, b"mdat") + b"audio" + struct.pack(">I4s", 11, b"moov") + b"new")
            self.assertEqual(renaming.payload_hash(path), original)
            path.write_bytes(struct.pack(">I4s", 13, b"mdat") + b"other")
            self.assertNotEqual(renaming.payload_hash(path), original)

    def test_native_adapter_checks_db_uuid_title_and_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, run = root / "library", root / "run"
            source.mkdir(); run.mkdir()
            uid = str(uuid.uuid4()).upper()
            recording = source / "test.m4a"
            recording.write_bytes(struct.pack(">I4s", 13, b"mdat") + b"audio")
            database = source / "CloudRecordings.db"
            with sqlite3.connect(database) as con:
                con.execute("CREATE TABLE ZCLOUDRECORDING (ZUNIQUEID TEXT, ZPATH TEXT, ZENCRYPTEDTITLE TEXT, ZCUSTOMLABEL TEXT, ZDATE REAL, ZDURATION REAL)")
                con.execute("INSERT INTO ZCLOUDRECORDING VALUES (?, ?, ?, NULL, 0, 1)", (uid, "test.m4a", "Original"))
            con.close()
            core.write_json(run / "manifest.json", {"test": "fixture"})
            core.write_json(run / "approvals.json", {"test": "fixture"})
            core.write_json(run / "identifications.json", {"test": "fixture"})
            plan = {"source_kind": "voice-memos", "source": str(source), "manifest_sha256": core.digest(run / "manifest.json"),
                    "approvals_sha256": core.digest(run / "approvals.json"),
                    "identifications_sha256": core.digest(run / "identifications.json"),
                    "recordings": [{"recording_id": uid, "source_path": str(recording), "destination_path": str(recording),
                                    "source_sha256": core.digest(recording), "old_title": "Original", "new_title": "Song - Original"}]}
            plan["fingerprint"] = core.fingerprint(plan)
            core.write_json(run / "rename-plan.json", plan)
            before_db = core.digest(database)
            self.assertTrue(renaming.apply(run)["dry_run"])
            self.assertEqual(core.digest(database), before_db)
            with self.assertRaisesRegex(ValueError, "--native-ui"):
                renaming.apply(run, yes=True)
            def fake_ui(old, new):
                # Only the synthetic database is writable in this fixture.
                with sqlite3.connect(database) as con:
                    con.execute("UPDATE ZCLOUDRECORDING SET ZENCRYPTEDTITLE=? WHERE ZUNIQUEID=?", (new, uid))
                con.close()
            result = renaming.apply(run, yes=True, native=True, renamer=fake_ui)
            self.assertEqual(result["completed"], 1)
            self.assertEqual(result["icloud"], "not verified")

    def test_run_lock_and_safe_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            with run_lock(Path(tmp) / "run"):
                with self.assertRaisesRegex(ValueError, "Another Weiss process"):
                    with run_lock(Path(tmp) / "run"):
                        pass
        self.assertNotIn("/", renaming.safe_filename("A/B: C"))
        self.assertLessEqual(len(renaming.safe_filename("🎵" * 100).encode()), 230)


if __name__ == "__main__":
    unittest.main()
