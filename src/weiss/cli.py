"""The public command-line interface."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys

from . import __version__
from . import core, renaming, research
from .reporting import generate_report


@contextmanager
def run_lock(run):
    path = Path(run).resolve()
    locks = path.parent / ".locks"
    locks.mkdir(parents=True, exist_ok=True)
    with (locks / (core.fingerprint(str(path)) + ".lock")).open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another Weiss process is using this run") from exc
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def parser():
    p = argparse.ArgumentParser(description="Find the songs in your recordings. Review, then rename.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--run", type=Path, default=Path(".weiss/run"), help="Saved analysis directory (default: .weiss/run)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Check local tools and platform")
    scan = sub.add_parser("scan", help="Inventory audio without changing it")
    scan.add_argument("--source", type=Path, help="Exported audio folder, or database directory with --voice-memos")
    scan.add_argument("--voice-memos", action="store_true", help="Read your Mac Voice Memos library")
    scan.add_argument("--limit", type=int, help="Start with this many recordings, oldest first")
    scan.add_argument("--reuse", type=Path, help="Reuse a previous Weiss run with matching source/clip hashes")
    trans = sub.add_parser("transcribe", help="Transcribe excerpts locally; resumes completed clips")
    trans.add_argument("--model", default=core.MODEL)
    trans.add_argument("--language", default="en", help="Language code, or auto")
    identify = sub.add_parser("identify", help="Propose titles from transcripts")
    identify.add_argument("--provider", choices=["codex", "catalog"], default="catalog")
    identify.add_argument("--catalog", type=Path)
    identify.add_argument("--allow-cloud", action="store_true", help="Allow excerpt transcripts to the model provider and song queries to web search")
    identify.add_argument("--model", help="Optional Codex model; otherwise use its default")
    identify.add_argument("--limit", type=int, help="Maximum new research requests this invocation")
    sub.add_parser("report", help="Write an offline HTML review and CSV")
    approve = sub.add_parser("approve", help="Approve reviewed proposals; never changes recordings")
    which = approve.add_mutually_exclusive_group(required=True)
    which.add_argument("--ids", nargs="+", help="Recording numbers or UUIDs from the report")
    which.add_argument("--all-supported", action="store_true", help="Approve all supported single-song proposals after review")
    approve.add_argument("--title", help="Set a reviewed title for one recording")
    sub.add_parser("plan", help="Write an immutable rename plan and CSV from approvals")
    apply = sub.add_parser("apply", help="Preflight a plan; dry-run unless --yes")
    apply.add_argument("--yes", action="store_true", help="Apply the reviewed plan")
    apply.add_argument("--native-ui", action="store_true", help="Opt in to experimental native Voice Memos UI renaming")
    catalog = sub.add_parser("catalog", help="Extend your local catalog from approved song evidence")
    catalog.add_argument("--output", type=Path, default=Path(".weiss/catalog.json"))
    sub.add_parser("status", help="Show transcription and review counts")
    return p


def status(run):
    manifest = core.read_json(run / "manifest.json")
    done = expected = 0
    for r in manifest["recordings"]:
        expected += len(r["clips"])
        path = core.inside(run, f"transcripts/{r['id']}.json")
        if path.exists():
            done += len(core.read_json(path)["clips"])
    rows = core.read_json(run / "identifications.json")["recordings"]
    return {"recordings": len(rows), "transcribed_excerpts": done, "planned_excerpts": expected,
            "supported_songs": sum(r.get("status") == "verified" and r.get("name_type") == "song" for r in rows),
            "review_needed": sum(r.get("status") != "verified" for r in rows)}


def build_catalog(run, output):
    # Only explicitly reviewed songs are allowed to add reference anchors.
    from .expand_catalog import atomic_save, build_expansion
    approvals = {a["recording_id"]: a for a in core.read_json(run / "approvals.json")["recordings"]}
    doc = core.read_json(run / "identifications.json")
    rows = []
    for row in doc["recordings"]:
        approval = approvals.get(row["recording_id"])
        if not approval or approval["decision_fingerprint"] != core.fingerprint(row) or row.get("name_type") != "song" or renaming.is_multi(row):
            rows.append({**row, "status": "unresolved"})
            continue
        rows.append({**row, "status": "verified", "proposed_title": approval["title"], "catalog_title": approval["title"]})
    output = output.resolve()
    catalog = core.read_json(output) if output.exists() else {"schema_version": 1, "songs": []}
    # Review snapshot stays in memory; provenance retains the stable run path.
    updated, summary = build_expansion(run, catalog, reviews={"recordings": rows})
    atomic_save(output, updated, output.read_bytes() if output.exists() else None, output.parent / "catalog-backups")
    return {**summary, "path": str(output)}


def main(argv=None):
    args = parser().parse_args(argv)
    run = args.run.expanduser().resolve()
    try:
        if args.command == "doctor":
            result = {"version": __version__, "platform": platform.platform(), "python": platform.python_version(),
                      "apple_silicon": platform.system() == "Darwin" and platform.machine() == "arm64",
                      "tools": {name: bool(shutil.which(name)) for name in ("ffmpeg", "ffprobe", "codex", "osascript")}}
        else:
            with run_lock(run):
                if args.command == "scan":
                    if not args.source and not args.voice_memos:
                        raise ValueError("Choose --source /path/to/audio or --voice-memos")
                    result = core.prepare(run, args.source or core.DEFAULT_SOURCE, args.voice_memos, args.limit, args.reuse)
                elif args.command == "transcribe":
                    result = core.transcribe(run, args.model, args.language)
                elif args.command == "identify":
                    result = research.identify(run, args.provider, args.catalog, args.allow_cloud, args.model, args.limit)
                elif args.command == "report":
                    result = {k: str(v) for k, v in generate_report(run).items()}
                elif args.command == "approve":
                    result = renaming.approve(run, args.ids, args.all_supported, args.title)
                elif args.command == "plan":
                    result = renaming.plan(run)
                elif args.command == "apply":
                    result = renaming.apply(run, args.yes, args.native_ui)
                elif args.command == "catalog":
                    result = build_catalog(run, args.output)
                else:
                    result = status(run)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"weiss: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Saved results are kept; rerun the command to resume.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
