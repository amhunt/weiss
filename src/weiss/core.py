"""Read-only inventory, stable run identities, and resumable local transcription."""
from __future__ import annotations

import datetime as dt
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import wave

MODEL = "mlx-community/whisper-large-v3-turbo"
EXTENSIONS = {".m4a", ".qta", ".wav", ".mp3", ".flac", ".aac", ".aiff", ".aif", ".ogg", ".opus"}
DEFAULT_SOURCE = Path.home() / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.write("\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def inside(root, relative):
    path = (Path(root) / relative).resolve()
    if not path.is_relative_to(Path(root).resolve()):
        raise ValueError(f"Path escapes its directory: {relative}")
    return path


def require_tool(name):
    if not shutil.which(name):
        raise ValueError(f"{name} is missing. See the README setup steps.")


def native_rows(source):
    """Read Apple's private schema defensively. Never open the database writable."""
    source = Path(source).expanduser().resolve()
    with closing(sqlite3.connect((source / "CloudRecordings.db").as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA query_only=ON")
        columns = {r[1] for r in con.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
        fields = ["ZUNIQUEID", "ZPATH", "ZENCRYPTEDTITLE", "ZCUSTOMLABEL", "ZDATE", "ZDURATION"]
        if not set(fields) <= columns:
            raise ValueError("Unsupported Voice Memos database schema. Export your recordings and use --source instead.")
        # Unknown private flags are deliberately not interpreted as deletion state.
        return con.execute("SELECT " + ",".join(fields) + " FROM ZCLOUDRECORDING").fetchall()


def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration:stream=index,codec_type,codec_name", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=60)
    if p.returncode:
        return {"error": p.stderr.strip()[:1000]}
    return json.loads(p.stdout)


def inventory(source, native=False):
    require_tool("ffprobe")
    source = Path(source).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"Source directory does not exist: {source}")
    if not native and (source / "CloudRecordings.db").exists():
        raise ValueError("This is a live Voice Memos library. Use --voice-memos so it stays read-only.")
    raw = []
    if native:
        epoch = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)
        for uid, name, title, old_title, date, duration in native_rows(source):
            # Require an ID suitable for artifact paths, not arbitrary database text.
            uid = str(uuid.UUID(str(uid))).upper()
            raw.append((uid, source / Path(name).name, title or old_title or "Recording",
                        (epoch + dt.timedelta(seconds=date or 0)).isoformat(), duration))
    else:
        for path in sorted(source.rglob("*")):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in EXTENSIONS:
                continue
            if ".weiss" in path.relative_to(source).parts:
                continue
            uid = str(uuid.uuid5(uuid.NAMESPACE_URL, path.as_uri())).upper()
            recorded = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat()
            raw.append((uid, path, path.stem, recorded, 0))
    records = []
    for uid, path, title, recorded, fallback_duration in raw:
        path = inside(source, path)
        stat = path.stat() if path.is_file() else None
        info = probe(path) if stat and stat.st_size else {"error": "Missing or empty local audio"}
        streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        duration = float(info.get("format", {}).get("duration", fallback_duration) or 0)
        if not math.isfinite(duration) or duration < 0:
            duration = 0
        records.append({"id": uid, "path": str(path), "title": title, "recorded_at": recorded,
                        "date_basis": "recorded" if native else "file_modified",
                        "duration_seconds": duration, "usable": bool(streams and duration > 0),
                        "audio_stream_index": streams[0]["index"] if streams else None,
                        "probe_error": info.get("error"), "format": path.suffix,
                        "size_bytes": stat.st_size if stat else None})
    return sorted(records, key=lambda r: (r["recorded_at"], r["id"]))


def clip_plan(duration):
    if duration < 2:
        return []
    if duration <= 90:
        return [(0, duration)]
    length = min(45.0, duration / 3)
    starts = [min(10, duration * .05), (duration - length) / 2,
              max(0, duration - length - min(10, duration * .05))]
    result = [(round(s, 3), length) for s in starts]
    if duration > 600:
        for start in range(180, int(duration - 60), 180):
            if all(abs(start - s) >= 35 for s, _ in result):
                result.append((start, 60))
    return sorted(result)


def coverage(clips, duration):
    end = total = 0
    for c in sorted(clips, key=lambda c: c["start_seconds"]):
        a, b = c["start_seconds"], c["start_seconds"] + c["duration_seconds"]
        total += max(0, b - max(end, a))
        end = max(end, b)
    return min(1, total / duration) if duration else 0


def fallback(recording):
    label = recording["title"]
    if label.lower().startswith("new recording"):
        label = "Recording"
    return {"recording_id": recording["id"], "pilot_number": recording["pilot_number"],
            "status": "unresolved", "name_type": "metadata",
            "proposed_title": f"{label} — {recording['recorded_at'][:10]}",
            "naming_basis": "Existing label and date only; contents not identified.",
            "review_flags": ["pending_analysis"] if recording["usable"] else ["audio_unavailable"],
            "artist": None, "evidence": []}


def prepare(run, source, native=False, limit=None, reuse=None):
    run, source = Path(run).resolve(), Path(source).expanduser().resolve()
    if run.is_relative_to(source):
        raise ValueError("Keep the run directory outside the source directory.")
    if run.exists() and any(run.iterdir()):
        raise ValueError("Run directory is not empty. Resume transcribe/identify or choose a new run.")
    records = inventory(source, native)
    if limit is not None:
        if limit < 1:
            raise ValueError("--limit must be positive")
        records = records[:limit]
    if not records:
        raise ValueError("No supported audio files found.")
    previous, decisions = {}, {}
    if reuse:
        reuse = Path(reuse).resolve()
        previous = {r["id"]: r for r in read_json(reuse / "manifest.json")["recordings"]}
        if (reuse / "identifications.json").exists():
            decisions = {r["recording_id"]: r for r in read_json(reuse / "identifications.json")["recordings"]}
    selected = []
    for n, r in enumerate(records, 1):
        r.update(pilot_number=n, library_number=n)
        r["source_sha256"] = digest(r["path"]) if Path(r["path"]).is_file() else None
        r["clips"] = [{"id": f"clip-{i:02}", "start_seconds": s, "duration_seconds": d,
                       "path": f"clips/{r['id']}/clip-{i:02}.wav"}
                      for i, (s, d) in enumerate(clip_plan(r["duration_seconds"]), 1)] if r["usable"] else []
        r["coverage_fraction"] = coverage(r["clips"], r["duration_seconds"])
        r["asr_skip_reason"] = "audio unavailable" if not r["usable"] else ("under 2 seconds" if not r["clips"] else None)
        prior = previous.get(r["id"], {})
        same = bool(r["source_sha256"] and prior.get("source_sha256") == r["source_sha256"] and prior.get("clips") == r["clips"])
        row = fallback(r)
        if same:
            r["reused_from"] = str(reuse)
            for clip in r["clips"]:
                src, dest = inside(reuse, clip["path"]), inside(run, clip["path"])
                if src.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
            src = reuse / "transcripts" / f"{r['id']}.json"
            if src.exists():
                dest = run / "transcripts" / src.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
            # Proposals can be reused; approvals deliberately cannot.
            if r["id"] in decisions:
                row = {**decisions[r["id"]], "pilot_number": n}
        selected.append(row)
    write_json(run / "manifest.json", {"schema_version": 1, "scope": "library", "created_at": now(),
               "source": str(source), "source_kind": "voice-memos" if native else "files",
               "sampling": "Full audio up to 90 seconds; distributed excerpts otherwise. Long sessions include windows every three minutes. Songs between windows may be missed.",
               "recordings": records})
    write_json(run / "identifications.json", {"recordings": selected})
    return {"recordings": len(records), "reused": sum("reused_from" in r for r in records), "run": str(run)}


def assert_source(recording):
    if not recording.get("source_sha256") or digest(recording["path"]) != recording["source_sha256"]:
        raise ValueError(f"Source changed: {recording['path']}. Prepare a new run.")


def extract(run, r, clip):
    dest = inside(run, clip["path"])
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_suffix(".partial.wav")
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(clip["start_seconds"]),
                        "-i", r["path"], "-t", str(clip["duration_seconds"]), "-map", f"0:{r['audio_stream_index']}",
                        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(temp)], check=True, timeout=300)
        with wave.open(str(temp), "rb") as w:
            if w.getnframes() == 0 or abs(w.getnframes() / 16000 - clip["duration_seconds"]) > .2:
                raise ValueError("Decoded excerpt has unexpected duration")
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)
    return dest


def transcribe(run, model=MODEL, language="en", backend=None):
    run = Path(run).resolve()
    require_tool("ffmpeg")
    if backend is None:
        if platform.system() != "Darwin" or platform.machine() != "arm64":
            raise ValueError("Local transcription requires an Apple Silicon Mac and the transcribe extra.")
        cache = run.parent / ".cache"
        os.environ.setdefault("HF_HOME", str(cache / "huggingface"))
        os.environ.setdefault("NUMBA_CACHE_DIR", str(cache / "numba"))
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        try:
            import mlx_whisper
        except ImportError as exc:
            raise ValueError("Install the transcribe extra and run in a Mac GPU session: uv sync --extra transcribe") from exc
        backend = mlx_whisper.transcribe
    failures = []
    options = {"language": None if language == "auto" else language, "temperature": 0.0,
               "condition_on_previous_text": False, "word_timestamps": False}
    for r in read_json(run / "manifest.json")["recordings"]:
        if r.get("asr_skip_reason"):
            continue
        assert_source(r)
        out = inside(run, f"transcripts/{r['id']}.json")
        data = read_json(out) if out.exists() else {"recording_id": r["id"], "model": model, "options": options, "clips": []}
        if data.get("model") != model or data.get("options") != options:
            raise ValueError("Cached model/options differ. Keep matching options or prepare a new run.")
        for clip in r["clips"]:
            prior = next((c for c in data["clips"] if c["id"] == clip["id"]), None)
            dest = inside(run, clip["path"])
            if prior:
                if any(prior.get(k) != clip[k] for k in ("path", "start_seconds", "duration_seconds")):
                    raise ValueError("Cached clip plan differs. Prepare a new run.")
                if not dest.exists() or not prior.get("wav_sha256") or digest(dest) != prior["wav_sha256"]:
                    raise ValueError("Cached audio proof differs. Prepare a new run.")
                continue
            print(f"Transcribing {r['pilot_number']} / {clip['id']}", flush=True)
            try:
                dest = extract(run, r, clip)
                result = backend(str(dest), path_or_hf_repo=model, verbose=None, **options)
                assert_source(r)
                warnings = ["ASR diagnostics need review"] if any(s.get("avg_logprob", 0) < -1 or s.get("no_speech_prob", 0) > .6 or s.get("compression_ratio", 0) > 2.4 for s in result.get("segments", [])) else []
                data["clips"].append({**clip, "text": result["text"], "segments": result.get("segments", []),
                                      "warnings": warnings, "wav_sha256": digest(dest)})
                write_json(out, data)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                failures.append({"recording_id": r["id"], "clip_id": clip["id"], "error": str(exc)})
                write_json(run / "transcription-errors.json", failures)
    write_json(run / "transcription-errors.json", failures)
    if failures:
        raise ValueError(f"{len(failures)} excerpts failed; details saved. Rerun transcribe to retry.")
    return {"status": "complete", "run": str(run)}
