#!/usr/bin/env python3
"""Extend a lyric catalog from reviewed, transcript-grounded song decisions.

Usage: python expand_catalog.py --run outputs/pilot-20 --catalog song-catalog.json
Use --dry-run to inspect the summary without writing. No ASR or network calls.
Only verified song decisions are eligible; descriptive names and mixed sessions
are excluded. Support withdrawn by this run's later reviews is reconciled before
expansion. Existing files are backed up before an atomic catalog replacement.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .catalog import MIN_ANCHOR_WORDS, tokenize


BACKUP_DIR = None  # Default beside the caller's catalog, never inside the installed package.


def normalized(text: str) -> tuple[str, ...]:
    return tuple(word for word, _, _ in tokenize(text))


def url_key(value: str) -> str:
    """Deduplicate spelling differences without discarding meaningful queries."""
    parts = urlsplit(value.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(),
                       parts.path.rstrip("/"), parts.query, ""))


def unique(values: list, key=lambda value: value) -> list:
    seen, result = set(), []
    for value in values:
        identity = key(value)
        if identity not in seen:
            seen.add(identity)
            result.append(value)
    return result


def clean_song(song: dict) -> dict:
    result = copy.deepcopy(song)
    # These are recording annotations, not separate compositions.
    result['title'] = re.sub(r'\s+—\s+(?:group\s+)?rehearsal$', '', result['title'], flags=re.I)
    result['artist'] = re.sub(r'\s*\(reference artist\)\s*$', '', result.get('artist') or '', flags=re.I)
    result["anchors"] = unique(
        [value for value in result.get("anchors", []) if isinstance(value, str)], normalized)
    result["source_urls"] = unique(
        [value for value in result.get("source_urls", []) if isinstance(value, str)], url_key)
    for key in ("recording_ids", "pilot_recording_ids"):
        if key in result:
            result[key] = unique([value for value in result[key] if isinstance(value, str)])
    if "anchor_provenance" in result:
        result["anchor_provenance"] = unique(
            result["anchor_provenance"], lambda item: json.dumps(item, sort_keys=True))
    return result


def song_key(song: dict) -> tuple:
    return normalized(song["title"]), normalized(song.get("artist") or "")


def merge_song(target: dict, source: dict) -> None:
    for key, identity in (("anchors", normalized), ("source_urls", url_key),
                          ("recording_ids", lambda item: item),
                          ("pilot_recording_ids", lambda item: item),
                          ("anchor_provenance", lambda item: json.dumps(item, sort_keys=True))):
        if key in source:
            target[key] = unique(target.get(key, []) + source[key], identity)


def is_multiple(row: dict) -> bool:
    """Conservatively exclude explicit mixed-session flags and combined titles."""
    if row.get("multiple_songs") or row.get("is_medley") or 'multiple_songs' in row.get('review_flags', []):
        return True
    for key in ("songs", "identified_songs"):
        if isinstance(row.get(key), list) and len(row[key]) > 1:
            return True
    title = row.get("proposed_title") or ""
    notes = row.get("notes") or ""
    return bool(re.search(r"\s[+/;]\s|^session\b|\bmedley\b", title, re.IGNORECASE)
                or re.match(r"\s*multiple[ -]songs\b", notes, re.IGNORECASE))


def ineligible_reason(row: dict) -> str | None:
    if row.get("status") != "verified":
        return "skipped_status"
    if "name_type" in row and row["name_type"] != "song":
        return "skipped_name_type"
    if is_multiple(row):
        return "skipped_multiple_songs"
    return None


def reconcile_support(songs: list[dict], rows: list, run_dir: Path,
                      counts: Counter) -> list[dict]:
    """Revoke only support owned by explicit, now-ineligible reviews in this run.

    An absent decision is not a withdrawal: partial review files are permitted.
    Legacy anchors without provenance and support from other runs/recordings are
    preserved. Earlier reviews are not reopened or inferred from current status.
    """
    withdrawn = {row["recording_id"] for row in rows
                 if isinstance(row, dict) and isinstance(row.get("recording_id"), str)
                 and row["recording_id"] and ineligible_reason(row)}
    if not withdrawn:
        return songs

    def owned(entry: dict) -> bool:
        value = entry.get("run")
        if not isinstance(value, str) or not value:
            return False
        try:
            return Path(value).resolve() == run_dir
        except (OSError, ValueError, RuntimeError):
            return False

    retained = []
    for song in songs:
        provenance = song.get("anchor_provenance", [])
        removed, surviving = [], []
        for entry in provenance:
            if (isinstance(entry, dict) and isinstance(entry.get("recording_id"), str)
                    and entry["recording_id"] in withdrawn
                    and owned(entry)):
                removed.append(entry)
            else:
                surviving.append(entry)
        if not removed:
            retained.append(song)
            continue

        def anchor_keys(entries: list) -> set:
            return {normalized(entry["anchor"]) for entry in entries
                    if isinstance(entry, dict) and isinstance(entry.get("anchor"), str)}

        unsupported = anchor_keys(removed) - anchor_keys(surviving)
        old_anchors = song["anchors"]
        song["anchors"] = [anchor for anchor in old_anchors
                           if normalized(anchor) not in unsupported]
        song["anchor_provenance"] = surviving
        counts["provenance_removed"] += len(removed)
        counts["anchors_removed"] += len(old_anchors) - len(song["anchors"])

        # These legacy IDs predate this run's provenance and cannot be revoked
        # solely because a later review of the same recording changed status.
        supported_ids = set(song.get("pilot_recording_ids", []))
        supported_ids.update(entry.get("recording_id") for entry in surviving
                             if isinstance(entry, dict)
                             and isinstance(entry.get("recording_id"), str))
        obsolete_ids = {entry["recording_id"] for entry in removed} - supported_ids
        if "recording_ids" in song:
            old_ids = song["recording_ids"]
            song["recording_ids"] = [value for value in old_ids if value not in obsolete_ids]
            counts["recording_ids_removed"] += len(old_ids) - len(song["recording_ids"])

        if old_anchors and not song["anchors"]:
            counts["songs_removed"] += 1
        else:
            retained.append(song)
    return retained


def load_clips(run_dir: Path, recording_id: str) -> dict[str, str]:
    transcript_dir = (run_dir / "transcripts").resolve()
    path = (transcript_dir / f"{recording_id}.json").resolve()
    if path.parent != transcript_dir:
        raise ValueError("Recording ID would leave the transcript directory")
    transcript = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(transcript, dict):
        raise ValueError("Transcript is not a JSON object")
    if transcript.get("recording_id", recording_id) != recording_id:
        raise ValueError("Transcript recording ID does not match the decision")
    clips = {}
    for clip in transcript.get("clips", []):
        if not isinstance(clip, dict) or clip.get("error") or not isinstance(clip.get("id"), str):
            continue
        text = clip.get("text")
        if not isinstance(text, str) or not text.strip():
            text = " ".join(segment.get("text", "") for segment in clip.get("segments", [])
                            if isinstance(segment, dict) and isinstance(segment.get("text"), str))
        clips[clip["id"]] = text
    return clips


def contains_quote(text: str, quote: str) -> bool:
    words, needle = normalized(text), normalized(quote)
    return len(needle) >= MIN_ANCHOR_WORDS and any(
        words[start:start + len(needle)] == needle
        for start in range(len(words) - len(needle) + 1))


def build_expansion(run_dir: Path, catalog: dict, reviews: dict | None = None) -> tuple[dict, dict]:
    run_dir = run_dir.resolve()
    reviewed = reviews if reviews is not None else json.loads((run_dir / "identifications.json").read_text(encoding="utf-8"))
    if not isinstance(reviewed, dict) or not isinstance(reviewed.get("recordings"), list):
        raise ValueError("identifications.json must contain a recordings list")
    if not isinstance(catalog, dict) or not isinstance(catalog.get("songs"), list):
        raise ValueError("Catalog must contain a songs list")
    result = copy.deepcopy(catalog)
    songs, identities = [], {}
    for raw in catalog["songs"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("title"), str) or not raw["title"].strip():
            raise ValueError("Existing catalog contains an invalid song; refusing to discard it")
        song = clean_song(raw)
        identity = song_key(song)
        if identity in identities:
            merge_song(identities[identity], song)
        else:
            songs.append(song)
            identities[identity] = song
    counts, warnings = Counter(), []
    songs = reconcile_support(songs, reviewed["recordings"], run_dir, counts)
    identities = {song_key(song): song for song in songs}
    result["songs"] = songs
    before_anchors = sum(len(song.get("anchors", [])) for song in songs)
    initial_song_count = len(songs)
    for index, row in enumerate(reviewed["recordings"], 1):
        if not isinstance(row, dict):
            counts["skipped_invalid_decision"] += 1
            continue
        reason = ineligible_reason(row)
        if reason:
            counts[reason] += 1
            continue
        single_song = row.get('songs', [{}])[0] if len(row.get('songs') or []) == 1 else {}
        recording_id = row.get("recording_id")
        title = row.get('catalog_title') or single_song.get('title') or row.get("proposed_title")
        artist = row.get('catalog_artist') or single_song.get('artist') or row.get('artist') or ''
        if not isinstance(recording_id, str) or not recording_id or not isinstance(title, str) or not title.strip():
            counts["skipped_invalid_decision"] += 1
            continue
        try:
            clips = load_clips(run_dir, recording_id)
        except (OSError, ValueError, TypeError) as exc:
            counts["skipped_transcript"] += 1
            warnings.append(f"{recording_id}: {exc}")
            continue
        anchors, urls, provenance = [], [], []
        for evidence in row.get("evidence", []) or []:
            if not isinstance(evidence, dict):
                counts["rejected_evidence"] += 1
                continue
            quote, clip_id = evidence.get("quote"), evidence.get("clip_id")
            if (not isinstance(quote, str) or not isinstance(clip_id, str)
                    or clip_id not in clips or not contains_quote(clips[clip_id], quote)):
                counts["rejected_evidence"] += 1
                continue
            quote = quote.strip()
            anchors.append(quote)
            entry = {"anchor": quote, "recording_id": recording_id,
                     "clip_id": clip_id, "run": str(run_dir)}
            source_url = evidence.get("source_url")
            if isinstance(source_url, str) and source_url.strip():
                try:
                    parts = urlsplit(source_url)
                    valid_url = parts.scheme.lower() in ("http", "https") and bool(parts.netloc)
                except ValueError:
                    valid_url = False
                if valid_url:
                    urls.append(source_url.strip())
                    entry["source_url"] = source_url.strip()
                else:
                    warnings.append(f"{recording_id}/{clip_id}: ignored invalid source URL")
            provenance.append(entry)
        if not anchors:
            counts["skipped_no_grounded_anchors"] += 1
            continue
        if not urls:
            counts['skipped_no_sources'] += 1
            continue
        incoming = clean_song({"title": title.strip(), "artist": artist,
                               "anchors": anchors, "source_urls": urls,
                               "recording_ids": [recording_id], "anchor_provenance": provenance})
        identity = song_key(incoming)
        target = identities.get(identity)
        if target is None:
            # Reference artists can differ between covers of the same song.
            # Shared transcript anchors establish reuse; title alone does not.
            incoming_anchors = {normalized(anchor) for anchor in incoming["anchors"]}
            alternatives = [song for song in songs
                            if normalized(song["title"]) == identity[0]
                            and incoming_anchors.intersection(normalized(anchor) for anchor in song["anchors"])]
            if len(alternatives) == 1:
                target = alternatives[0]
        if target is None:
            songs.append(incoming)
            identities[identity] = incoming
        else:
            merge_song(target, incoming)
        counts["eligible_recordings"] += 1
    counts["songs_added"] = len(songs) - initial_song_count
    counts["anchors_added"] = sum(len(song["anchors"]) for song in songs) - before_anchors
    return result, {"counts": dict(counts), "warnings": warnings,
                    "song_count": len(songs), "changed": result != catalog}


def atomic_save(path: Path, data: dict, original: bytes | None, backup_dir: Path) -> Path | None:
    """Write complete JSON beside its destination; back up exact previous bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary, backup = None, None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        current = path.read_bytes() if path.exists() else None
        if current != original:
            raise RuntimeError("Catalog changed while preparing expansion; rerun to merge current contents")
        if original is not None:
            os.chmod(temporary, path.stat().st_mode & 0o777)
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = backup_dir / f"{path.stem}-{stamp}{path.suffix}"
            with backup.open("xb") as stream:
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return backup


def expand_catalog(run_dir: Path, catalog_path: Path, dry_run: bool = False) -> dict:
    run_dir, catalog_path = Path(run_dir).resolve(), Path(catalog_path).resolve()
    original = catalog_path.read_bytes() if catalog_path.exists() else None
    catalog = json.loads(original) if original is not None else {"version": 1, "songs": []}
    expanded, summary = build_expansion(run_dir, catalog)
    summary.update(catalog_path=str(catalog_path), run=str(run_dir), dry_run=dry_run)
    if summary["changed"] and not dry_run:
        backup = atomic_save(catalog_path, expanded, original, BACKUP_DIR or catalog_path.parent / "catalog-backups")
        summary["backup_path"] = str(backup) if backup else None
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(expand_catalog(args.run, args.catalog, args.dry_run), indent=2))
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        parser.exit(1, f"Catalog expansion failed: {exc}\n")


if __name__ == "__main__":
    main()
