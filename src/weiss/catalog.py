#!/usr/bin/env python3
"""Suggest repeated songs from a local lyric-anchor catalog; never verify titles.

Usage: python match_catalog.py --run outputs/pilot-20 --catalog catalog.json
Only catalog-candidates.json is written. Human-reviewed identifications.json is
never read or modified. No model, network service, or extra package is required.
"""

from __future__ import annotations

import argparse
import difflib
import functools
import json
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path


THRESHOLD = 0.85
MIN_ANCHOR_WORDS = 5
TOKEN_PATTERN = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)


@functools.lru_cache(maxsize=8192)
def tokenize(text: str) -> list[tuple[str, int, int]]:
    """Return normalized words with offsets into the original text."""
    words = []
    for match in TOKEN_PATTERN.finditer(text):
        normalized = unicodedata.normalize("NFKD", match[0].casefold())
        normalized = "".join(char for char in normalized if char.isalnum())
        if normalized:
            words.append((normalized, match.start(), match.end()))
    return words


@functools.lru_cache(maxsize=8192)
def _token_counts(text: str) -> Counter:
    return Counter(word for word, _, _ in tokenize(text))


def best_match(text: str, anchor: str) -> dict | None:
    """Best token-window match, requiring at least five words in the anchor.

    SequenceMatcher compares word sequences, not character strings. Window sizes
    span every length that could reach the threshold, including omitted or extra
    transcribed words. Ties prefer the anchor's length, then the earliest window.
    """
    anchor_tokens = [word for word, _, _ in tokenize(anchor)]
    if len(anchor_tokens) < MIN_ANCHOR_WORDS:
        return None
    text_tokens = tokenize(text)
    words = [word for word, _, _ in text_tokens]
    if not words:
        return None
    length = len(anchor_tokens)
    minimum = max(1, math.ceil(THRESHOLD * length / (2 - THRESHOLD)))
    maximum = min(len(words), math.floor((2 - THRESHOLD) * length / THRESHOLD))
    if maximum < minimum:
        return None
    # A safe upper bound: even the whole clip must contain enough matching
    # words to reach the threshold in the smallest eligible window.
    text_counts = _token_counts(text)
    overlap = sum(min(count, text_counts[word]) for word, count in _token_counts(anchor).items())
    if 2 * overlap / (length + minimum) + 1e-12 < THRESHOLD:
        return None
    matcher = difflib.SequenceMatcher(None, (), anchor_tokens, autojunk=False)
    best = None
    best_key = None
    for start in range(len(words)):
        for size in range(minimum, min(maximum, len(words) - start) + 1):
            matcher.set_seq1(words[start:start + size])
            if matcher.quick_ratio() < THRESHOLD:
                continue
            score = matcher.ratio()
            if score < THRESHOLD:
                continue
            key = (score, -abs(size - length), -start)
            if best_key is None or key > best_key:
                best_key = key
                best = {"score": round(score, 6), "token_start": start,
                        "token_end": start + size,
                        "excerpt": text[text_tokens[start][1]:text_tokens[start + size - 1][2]]}
    return best


def _number(value: object, default: float = 0.0) -> float:
    try:
        value = float(value)
        return value if math.isfinite(value) else default
    except (ValueError, TypeError):
        return default


def _match_timing(clip: dict, text: str, match: dict) -> dict:
    """Use segment bounds only when segment and full-text tokens align exactly."""
    offset = _number(clip.get("start_seconds"))
    duration = _number(clip.get("duration_seconds"))
    result = {"clip_start_seconds": offset, "clip_duration_seconds": duration,
              "match_start_seconds": offset, "match_end_seconds": offset + duration,
              "timing_precision": "clip"}
    segment_tokens, token_segments = [], []
    for segment in clip.get("segments", []) or []:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            continue
        words = [word for word, _, _ in tokenize(segment["text"])]
        segment_tokens.extend(words)
        token_segments.extend([segment] * len(words))
    words = [word for word, _, _ in tokenize(text)]
    if segment_tokens == words and words:
        first = token_segments[match["token_start"]]
        last = token_segments[match["token_end"] - 1]
        if all(key in segment for key, segment in (("start", first), ("end", last))):
            start, end = _number(first["start"], -1), _number(last["end"], -1)
            if 0 <= start < end <= duration + .1:
                result.update(match_start_seconds=offset + start,
                              match_end_seconds=offset + min(end, duration),
                              timing_precision="segment")
    return result


@functools.lru_cache(maxsize=4096)
def _anchors_independent(first: str, second: str) -> bool:
    """Near duplicates or nested phrases cannot corroborate each other."""
    first_words = tuple(word for word, _, _ in tokenize(first))
    second_words = tuple(word for word, _, _ in tokenize(second))
    shorter, longer = sorted((first_words, second_words), key=len)
    if any(longer[start:start + len(shorter)] == shorter for start in range(len(longer) - len(shorter) + 1)):
        return False
    # SequenceMatcher may break ties differently by order; use the larger ratio.
    similarity = max(difflib.SequenceMatcher(None, first_words, second_words, autojunk=False).ratio(),
                     difflib.SequenceMatcher(None, second_words, first_words, autojunk=False).ratio())
    if similarity >= THRESHOLD:
        return False
    # Also reject fuzzy containment: a minor ASR error must not make a nested
    # fragment count as separate corroboration of its longer parent phrase.
    return best_match(" ".join(longer), " ".join(shorter)) is None


def _independent_evidence_pair(evidence: list[dict]) -> list[int]:
    """Return two qualifying evidence indexes, or [] if corroboration is weak.

    Two clip IDs alone do not establish independent audio. Segment timestamps
    narrow the spans when reliable; otherwise whole clip windows must not overlap.
    Missing/zero duration cannot establish separation and therefore abstains.
    """
    for first_index, first in enumerate(evidence):
        for second_index in range(first_index + 1, len(evidence)):
            second = evidence[second_index]
            if first["clip_id"] == second["clip_id"] or not _anchors_independent(first["anchor"], second["anchor"]):
                continue
            first_start, first_end = first["match_start_seconds"], first["match_end_seconds"]
            second_start, second_end = second["match_start_seconds"], second["match_end_seconds"]
            if first_end <= first_start or second_end <= second_start:
                continue
            if first_end <= second_start or second_end <= first_start:
                return [first_index, second_index]
    return []


def _catalog_songs(catalog: dict, warnings: list[str]) -> list[dict]:
    songs = []
    for index, item in enumerate(catalog.get("songs", []) or [], start=1):
        if not isinstance(item, dict) or not isinstance(item.get("title"), str) or not item["title"].strip():
            warnings.append(f"Catalog entry {index} has no title and was ignored.")
            continue
        anchors, seen = [], set()
        for anchor in item.get("anchors", []) or []:
            if not isinstance(anchor, str):
                continue
            words = tuple(word for word, _, _ in tokenize(anchor))
            if len(words) < MIN_ANCHOR_WORDS:
                warnings.append(f"Ignored anchor shorter than {MIN_ANCHOR_WORDS} words for {item['title']}.")
                continue
            if words not in seen:
                anchors.append(anchor)
                seen.add(words)
        if len(anchors) < 2:
            warnings.append(f"{item['title']} has fewer than two distinct usable anchors; it cannot qualify alone.")
        songs.append({"catalog_index": index, "title": item["title"],
                      "artist": item.get("artist") or "", "anchors": anchors,
                      "source_urls": [url for url in item.get("source_urls", []) or [] if isinstance(url, str)]})
    return songs


def match_recording(recording: dict, transcript: dict, songs: list[dict]) -> dict:
    """Match one transcript against prevalidated songs and retain competitors."""
    candidates = []
    for song in songs:
        evidence = []
        for clip in transcript.get("clips", []) or []:
            if not isinstance(clip, dict) or clip.get("error") or not clip.get("id"):
                continue
            text = clip.get("text") or " ".join(s.get("text", "") for s in clip.get("segments", []) or [] if isinstance(s, dict))
            if not isinstance(text, str) or not text.strip():
                continue
            for anchor_index, anchor in enumerate(song["anchors"], start=1):
                match = best_match(text, anchor)
                if match is None:
                    continue
                evidence.append({"anchor_id": anchor_index, "anchor": anchor,
                    "clip_id": clip["id"], "score": match["score"],
                    "matched_excerpt": match["excerpt"], **_match_timing(clip, text, match),
                    "source_urls": song["source_urls"],
                    "asr_warnings": clip.get("warnings") or []})
        if not evidence:
            continue
        anchor_count = len({item["anchor_id"] for item in evidence})
        clip_count = len({item["clip_id"] for item in evidence})
        independent_pair = _independent_evidence_pair(evidence)
        qualifies = bool(independent_pair)
        candidates.append({"catalog_index": song["catalog_index"], "title": song["title"],
            "artist": song["artist"], "status": "probable" if qualifies else "insufficient_evidence",
            "distinct_anchor_count": anchor_count, "distinct_clip_count": clip_count,
            "qualifying_evidence_pair": independent_pair,
            "best_match_score": max(item["score"] for item in evidence),
            "source_urls": song["source_urls"], "evidence": evidence})
    candidates.sort(key=lambda item: (item["status"] != "probable", -item["distinct_anchor_count"],
                                     -item["distinct_clip_count"], -item["best_match_score"], item["catalog_index"]))
    qualifying = [item for item in candidates if item["status"] == "probable"]
    if len(qualifying) > 1:
        status, note = "competing_candidates", "Multiple songs meet the threshold; manual review is required."
    elif qualifying:
        status, note = "probable", "Catalog similarity is a suggestion, not independent verification."
    elif candidates:
        status, note = "insufficient_evidence", "Matches lack two independent anchors in distinct clips with nonoverlapping recording-time spans."
    else:
        status, note = "no_match", "No catalog anchor met the matching threshold."
    return {"recording_id": recording.get("id"), "pilot_number": recording.get("pilot_number"),
            "status": status, "notes": note, "candidates": candidates}


def generate_candidates(run_dir: Path, catalog_path: Path) -> Path:
    """Write a separate candidate artifact without touching reviewed decisions."""
    run_dir, catalog_path = Path(run_dir).resolve(), Path(catalog_path).resolve()
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(catalog, dict):
        raise ValueError("Manifest and catalog must each be JSON objects.")
    warnings: list[str] = []
    songs = _catalog_songs(catalog, warnings)
    results = []
    for recording in manifest.get("recordings", []) or []:
        if not isinstance(recording, dict):
            continue
        recording_id = str(recording.get("id", ""))
        path = (run_dir / "transcripts" / f"{recording_id}.json").resolve()
        transcript, error = {}, None
        if not path.is_relative_to(run_dir / "transcripts"):
            error = "Invalid recording ID; transcript path would leave this run."
        elif not path.exists():
            error = "Transcript is unavailable."
        else:
            try:
                transcript = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(transcript, dict):
                    raise ValueError("Transcript is not a JSON object.")
            except (ValueError, OSError) as exc:
                transcript, error = {}, f"Transcript could not be read: {exc}"
        row = match_recording(recording, transcript, songs)
        if error:
            row["notes"] = error
        results.append(row)
    output = {"schema_version": 1, "catalog_path": str(catalog_path),
              "method": {"name": "difflib.SequenceMatcher token windows", "threshold": THRESHOLD,
                         "minimum_anchor_words": MIN_ANCHOR_WORDS, "minimum_distinct_anchors": 2,
                         "minimum_distinct_clip_ids": 2,
                         "independence": "Two matched spans must not overlap in source-recording time. Use aligned segment bounds, otherwise full clip bounds. Nested or >=0.85-similar anchors cannot corroborate each other."},
              "notice": "Local catalog suggestions only. Never verified; identifications.json is unchanged. Matches can reuse the same transcription error, so review audio and sources.",
              "counts": dict(Counter(row["status"] for row in results)),
              "warnings": warnings, "recordings": results}
    destination = run_dir / "catalog-candidates.json"
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    args = parser.parse_args()
    print(generate_candidates(args.run, args.catalog))


if __name__ == "__main__":
    main()
