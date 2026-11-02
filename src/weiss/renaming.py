"""Explicit approval, immutable rename plans, and journaled application."""
from __future__ import annotations

import csv
from importlib.resources import files
import os
from pathlib import Path
import platform
import re
import struct
import subprocess
import time
import hashlib

from .core import DEFAULT_SOURCE, assert_source, digest, fingerprint, inside, native_rows, now, read_json, write_json

BLOCKED = {"multiple_songs", "possible_multiple_songs", "pending_analysis", "audio_unavailable", "asr_unreliable"}


def is_multi(row):
    return bool(row.get("multiple_songs") or len(row.get("songs") or []) > 1 or
                {"multiple_songs", "possible_multiple_songs"} & set(row.get("review_flags", [])))


def approve(run, ids=None, all_supported=False, title=None):
    run = Path(run).resolve()
    manifest = read_json(run / "manifest.json")
    rows = {d["recording_id"]: d for d in read_json(run / "identifications.json")["recordings"]}
    if bool(ids) == bool(all_supported):
        raise ValueError("Choose --ids or --all-supported")
    if title is not None and (not ids or len(ids) != 1):
        raise ValueError("--title requires exactly one ID")
    selected = [r for r in manifest["recordings"] if all_supported or r["id"] in ids or str(r["pilot_number"]) in ids]
    if ids and len(selected) != len(set(ids)):
        raise ValueError("Unknown or duplicate recording ID")
    approvals_path = run / "approvals.json"
    approvals = read_json(approvals_path) if approvals_path.exists() else {"recordings": []}
    by_id = {r["recording_id"]: r for r in approvals["recordings"]}
    count = 0
    for r in selected:
        d = rows[r["id"]]
        flags = set(d.get("review_flags", []))
        if all_supported and (d.get("status") != "verified" or d.get("name_type") != "song" or flags & (BLOCKED | {"uncertain_song"}) or is_multi(d)):
            continue
        if is_multi(d) or flags & BLOCKED:
            raise ValueError(f"#{r['pilot_number']} is ambiguous, incomplete, or unavailable; it cannot be approved for renaming.")
        chosen = title if title is not None else (d.get("catalog_title") or d.get("proposed_title"))
        if not isinstance(chosen, str) or not chosen.strip() or len(chosen) > 200 or any(ord(c) < 32 for c in chosen):
            raise ValueError("Name must be 1–200 characters without control characters")
        if d.get("name_type") == "metadata" and title is None:
            raise ValueError("Metadata fallbacks need an explicit --title after you review the audio")
        assert_source(r)
        by_id[r["id"]] = {"recording_id": r["id"], "title": chosen.strip(), "approved_at": now(),
                           "decision_fingerprint": fingerprint(d), "source_sha256": r["source_sha256"]}
        count += 1
    approvals["recordings"] = list(by_id.values())
    write_json(approvals_path, approvals)
    return {"approved": count, "total_approvals": len(by_id)}


def safe_filename(title):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")
    # Leave space for extensions, including on filesystems with 255-byte limits.
    encoded = name.encode("utf-8")[:230]
    name = encoded.decode("utf-8", errors="ignore").rstrip(" .")
    if not name or name in {".", ".."}:
        raise ValueError("Proposed filename is empty")
    return name


def plan(run):
    run = Path(run).resolve()
    manifest = read_json(run / "manifest.json")
    decisions = {d["recording_id"]: d for d in read_json(run / "identifications.json")["recordings"]}
    approvals = {a["recording_id"]: a for a in read_json(run / "approvals.json")["recordings"]}
    operations, destinations = [], set()
    for r in manifest["recordings"]:
        a = approvals.get(r["id"])
        if not a:
            continue
        if a["decision_fingerprint"] != fingerprint(decisions[r["id"]]) or a["source_sha256"] != r["source_sha256"]:
            raise ValueError("Proposal changed after approval; review and approve it again")
        assert_source(r)
        prefix = a["title"] + " - "
        if r["title"].startswith(prefix):
            continue
        title = prefix + r["title"]
        path = inside(manifest["source"], r["path"])
        dest = path if manifest["source_kind"] == "voice-memos" else path.with_name(safe_filename(title) + path.suffix)
        if manifest["source_kind"] == "files":
            identity = str(dest).casefold()
            if identity in destinations or dest.exists():
                raise ValueError(f"Destination already exists or collides: {dest}")
            destinations.add(identity)
        operations.append({"recording_id": r["id"], "old_title": r["title"], "new_title": title,
                           "source_path": str(path), "destination_path": str(dest), "source_sha256": r["source_sha256"]})
    if not operations:
        raise ValueError("No new approved names to apply")
    data = {"schema_version": 1, "created_at": now(), "source_kind": manifest["source_kind"],
            "source": manifest["source"], "manifest_sha256": digest(run / "manifest.json"),
            "approvals_sha256": digest(run / "approvals.json"),
            "identifications_sha256": digest(run / "identifications.json"), "recordings": operations}
    data["fingerprint"] = fingerprint(data)
    dest = run / "rename-plan.json"
    if dest.exists():
        existing = read_json(dest)
        if existing["recordings"] == operations and all(existing.get(k) == data[k] for k in ("manifest_sha256", "approvals_sha256", "identifications_sha256")):
            return {"planned": len(operations), "path": str(dest)}
        raise ValueError("A different rename plan already exists; use a new run")
    write_json(dest, data)
    with (run / "rename-plan.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(operations[0]))
        writer.writeheader()
        for row in operations:
            # CSV opened in a spreadsheet should not execute a title as a formula.
            writer.writerow({k: "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v for k, v in row.items()})
    return {"planned": len(operations), "path": str(dest)}


def payload_hash(path):
    """Hash all MP4 mdat payloads, rejecting malformed/unsupported containers."""
    chunks = []
    size = Path(path).stat().st_size
    with Path(path).open("rb") as f:
        while f.tell() < size:
            start = f.tell()
            header = f.read(8)
            if len(header) < 8:
                raise ValueError("Truncated audio container; native rename blocked")
            length, kind = struct.unpack(">I4s", header)
            hsize = 8
            if length == 1:
                more = f.read(8)
                if len(more) != 8:
                    raise ValueError("Truncated extended audio atom")
                length, hsize = struct.unpack(">Q", more)[0], 16
            if length == 0:
                length = size - start
            if length < hsize or start + length > size:
                raise ValueError("Malformed audio container; native rename blocked")
            if kind == b"mdat":
                h = hashlib.sha256()
                remaining = length - hsize
                while remaining:
                    block = f.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError("Audio payload ended early")
                    h.update(block)
                    remaining -= len(block)
                chunks.append(h.hexdigest())
            f.seek(start + length)
    if not chunks:
        raise ValueError("Unsupported native audio container; use exported copies")
    return chunks


def native_titles(source):
    return {str(uid).upper(): title or old or "Recording" for uid, _, title, old, _, _ in native_rows(source)}


def native_rename(old, new):
    if platform.system() != "Darwin":
        raise ValueError("Voice Memos title changes require macOS")
    script = files("weiss").joinpath("rename.applescript")
    subprocess.run(["osascript", str(script), old, new], check=True, timeout=60, capture_output=True, text=True)


def apply(run, yes=False, native=False, renamer=None):
    run = Path(run).resolve()
    data = read_json(run / "rename-plan.json")
    if data.get("fingerprint") != fingerprint({k: v for k, v in data.items() if k != "fingerprint"}):
        raise ValueError("Rename plan changed; regenerate it from reviewed approvals")
    if data["manifest_sha256"] != digest(run / "manifest.json"):
        raise ValueError("Manifest changed since planning")
    for field, filename in (("approvals_sha256", "approvals.json"), ("identifications_sha256", "identifications.json")):
        if data.get(field) != digest(run / filename):
            raise ValueError("Review or approvals changed since planning; use a new run")
    is_native = data["source_kind"] == "voice-memos"
    if is_native and yes and not native:
        raise ValueError("Native app changes require both --yes and --native-ui (experimental)")
    if is_native and yes and renamer is None and Path(data["source"]).resolve() != DEFAULT_SOURCE.resolve():
        raise ValueError("Native UI can only apply a plan from the live Voice Memos library")
    journal_path = run / "rename-journal.json"
    journal = read_json(journal_path) if journal_path.exists() else {"plan_fingerprint": data["fingerprint"], "recordings": {}}
    if journal["plan_fingerprint"] != data["fingerprint"]:
        raise ValueError("Journal belongs to a different plan")
    titles = native_titles(data["source"]) if is_native else {}
    payload_baselines = {}
    for op in data["recordings"]:
        src, dest = inside(data["source"], op["source_path"]), inside(data["source"], op["destination_path"])
        if Path(op["source_path"]).is_symlink() or Path(op["destination_path"]).is_symlink():
            raise ValueError("Recording paths must not be symlinks")
        prior = journal["recordings"].get(op["recording_id"], {})
        if prior.get("status") == "completed":
            if not dest.exists() or digest(dest) != prior["after_sha256"] or (is_native and titles.get(op["recording_id"]) != op["new_title"]):
                raise ValueError("A previously renamed recording changed; stop and review")
            continue
        if is_native:
            current = titles.get(op["recording_id"])
            recovering = current == op["new_title"] and prior.get("status") == "prepared" and prior.get("payload_before")
            if recovering:
                if payload_hash(src) != prior["payload_before"]:
                    raise ValueError("Audio payload changed during an interrupted native rename")
            elif current != op["old_title"] or list(titles.values()).count(op["old_title"]) != 1:
                raise ValueError("Native title is missing, changed, or duplicated; rename this entry manually")
            elif digest(src) != op["source_sha256"]:
                raise ValueError("Audio file changed after planning")
            payload_baselines[op["recording_id"]] = payload_hash(src)
        else:
            if dest.exists():
                if not prior or digest(dest) != op["source_sha256"] or (src.exists() and not os.path.samefile(src, dest)):
                    raise ValueError(f"Destination collision: {dest}")
            elif not src.exists() or digest(src) != op["source_sha256"]:
                raise ValueError(f"Source changed: {src}")
    if not yes:
        return {"dry_run": True, "planned": len(data["recordings"]), "message": "Preflight passed. Add --yes to apply; native changes also need --native-ui."}
    renamer = renamer or native_rename
    for op in data["recordings"]:
        uid = op["recording_id"]
        prior = journal["recordings"].get(uid, {})
        if prior.get("status") == "completed":
            continue
        src, dest = Path(op["source_path"]), Path(op["destination_path"])
        before = prior.get("payload_before") if is_native else None
        if is_native and not before:
            before = payload_baselines[uid]
        journal["recordings"][uid] = {"status": "prepared", "payload_before": before, "prepared_at": now()}
        write_json(journal_path, journal)
        if is_native:
            live = native_titles(data["source"])
            if live.get(uid) != op["new_title"]:
                if live.get(uid) != op["old_title"] or list(live.values()).count(op["old_title"]) != 1 or digest(src) != op["source_sha256"]:
                    raise ValueError("Native source changed since preflight")
                renamer(op["old_title"], op["new_title"])
            for _ in range(20):
                if native_titles(data["source"]).get(uid) == op["new_title"]:
                    break
                time.sleep(.25)
            else:
                raise ValueError("Native app did not save the expected title. Stopped; see the journal.")
            if payload_hash(src) != before:
                raise ValueError("Audio payload differs after native rename. Stopped; no repair attempted.")
        else:
            if src.exists():
                if digest(src) != op["source_sha256"]:
                    raise ValueError("Source changed since preflight")
                if not dest.exists():
                    os.link(src, dest)  # Atomic no-overwrite creation, same directory/filesystem.
                elif not os.path.samefile(src, dest):
                    raise ValueError("Destination appeared during rename")
                src.unlink()
            if digest(dest) != op["source_sha256"]:
                raise ValueError("Renamed file hash differs; stopped")
        journal["recordings"][uid].update(status="completed", completed_at=now(), after_sha256=digest(dest))
        write_json(journal_path, journal)
    return {"completed": len(journal["recordings"]), "journal": str(journal_path),
            "icloud": "not verified" if is_native else "not applicable"}
