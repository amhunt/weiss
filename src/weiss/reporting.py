"""Build a portable, offline naming-review report for Voice Memos.

The report is a proposal: this module never changes recording files or Voice
Memos metadata. It uses only Python's standard library.
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlparse


STATUSES = ("verified", "probable", "unresolved", "not_a_song")
STATUS_LABELS = {
    "verified": "Song identified in excerpts",
    "probable": "Probable — review required",
    "unresolved": "Unresolved",
    "not_a_song": "Spoken excerpts",
}
STATUS_COUNT_LABELS = {"verified": "identified in excerpts", "probable": "probable",
                       "unresolved": "unresolved", "not_a_song": "with spoken excerpts"}
NAME_TYPE_LABELS = {"song": "Song title", "descriptive": "Descriptive name",
                    "metadata": "Metadata name", "": "No proposed name"}
FLAG_LABELS = {"uncertain_song": "Uncertain song", "multiple_songs": "Multiple songs",
               "incomplete_coverage": "Incomplete coverage", "audio_unavailable": "Audio unavailable",
               "too_short": "Too short to identify", "uncertain_content": "Uncertain content",
               "asr_unreliable": "Unreliable transcript", "possible_multiple_songs": "Possible additional songs"}
FILTER_STATUS_LABELS = {"verified": "Verified / supported", "probable": "Probable",
                        "unresolved": "Unresolved", "not_a_song": "Spoken excerpts"}


def _read_json(path: Path, default: object, warnings: list[str]) -> object:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warnings.append(f"Could not read {path.name}: {exc}")
        return default


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _escape(value: object) -> str:
    return html.escape(_text(value), quote=True)


def _markdown(value: object) -> str:
    value = html.escape(_text(value), quote=False).replace("\\", "\\\\")
    for character in "|*_[]`":
        value = value.replace(character, "\\" + character)
    return value.replace("\r", " ").replace("\n", " ")


def _time(value: object) -> str:
    try:
        seconds = max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return "?"
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _format_date(value: object, include_time: bool = False) -> str:
    text = _text(value)
    try:
        date = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        label = f"{date:%b} {date.day}, {date.year}"
        if include_time:
            label += f" at {date.hour % 12 or 12}:{date:%M %p}"
            offset = date.strftime("%z")
            if offset:
                label += f" (UTC{offset[:3]}:{offset[3:]})"
        return label
    except ValueError:
        return text or "Date unavailable"


def _proposed_name(identification: dict) -> str:
    return _text(identification.get("proposed_name") or identification.get("proposed_title"))


def _name_type(identification: dict) -> str:
    value = identification.get("name_type")
    if value in ("song", "descriptive", "metadata"):
        return value
    # Preserve the original pilot schema, whose proposed titles were all songs.
    return "song" if _proposed_name(identification) else ""


def _review_flags(identification: dict) -> list[str]:
    values = identification.get("review_flags") or []
    values = values if isinstance(values, list) else [values]
    return list(dict.fromkeys(_text(flag) for flag in values if _text(flag)))


def _flag_label(flag: str) -> str:
    return FLAG_LABELS.get(flag, flag.replace("_", " ").capitalize())


def _status_label(status: str, name_type: str) -> str:
    if status == "verified":
        return {"song": STATUS_LABELS[status], "descriptive": "Description supported by excerpts",
                "metadata": "Name based on metadata"}.get(name_type, "Supporting evidence reviewed")
    if status == "probable":
        return {"descriptive": "Suggested description — review", "metadata": "Metadata suggestion — review"}.get(name_type, STATUS_LABELS[status])
    return STATUS_LABELS[status]


def _source_link(evidence: dict) -> str:
    url = _text(evidence.get("source_url"))
    label = _text(evidence.get("source_title")) or url or ("Local recording excerpt" if evidence.get("clip_id") else "No source supplied")
    if urlparse(url).scheme.lower() in ("http", "https"):
        return f'<a href="{_escape(url)}" target="_blank" rel="noopener noreferrer">{_escape(label)}</a>'
    return _escape(label)


def _clip_audio_path(run_dir: Path, recording_id: str, clip: dict) -> str | None:
    """Only embed saved clips inside this run, never arbitrary source audio."""
    candidates = []
    for key in ("audio_path", "path"):
        if clip.get(key):
            path = Path(_text(clip[key]))
            candidates.append(path if path.is_absolute() else run_dir / path)
    candidates.append(run_dir / "clips" / recording_id / f"{_text(clip.get('id'))}.wav")
    for path in candidates:
        try:
            relative = path.resolve().relative_to(run_dir.resolve())
            if path.is_file():
                return quote(relative.as_posix(), safe="/")
        except (ValueError, OSError):
            continue
    return None


def _clips(recording: dict, transcript: dict) -> list[dict]:
    """Merge extraction metadata with transcript clips while preserving order."""
    combined = {}
    for clip in recording.get("clips", []) or []:
        if isinstance(clip, dict):
            combined[_text(clip.get("id"))] = dict(clip)
    for clip in transcript.get("clips", []) or []:
        if isinstance(clip, dict):
            clip_id = _text(clip.get("id"))
            combined[clip_id] = {**combined.get(clip_id, {}), **clip}
    return sorted(combined.values(), key=lambda clip: (float(clip.get('start_seconds') or 0),
                                                       bool(clip.get('is_retry')), _text(clip.get('id'))))


def _clip_html(run_dir: Path, recording_id: str, clip: dict) -> str:
    start = clip.get("start_seconds", 0)
    duration = clip.get("duration_seconds", 0)
    try:
        end = float(start) + float(duration)
    except (TypeError, ValueError):
        end = None
    timing = f"{_time(start)}–{_time(end)}" if end is not None else _time(start)
    audio_path = _clip_audio_path(run_dir, recording_id, clip)
    audio = (
        f'<audio controls preload="none" src="{audio_path}">Your browser does not support audio playback.</audio>'
        if audio_path
        else '<p class="muted">Clip audio is unavailable.</p>'
    )
    text = _text(clip.get("text")).strip()
    if not text:
        text = " ".join(_text(s.get("text")) for s in clip.get("segments", []) or [] if isinstance(s, dict)).strip()
    transcript = f'<p class="transcript">{_escape(text)}</p>' if text else '<p class="muted">No transcript available.</p>'
    error = f'<p class="warning">{_escape(clip["error"])}</p>' if clip.get("error") else ""
    diagnostics = []
    for warning in clip.get("warnings", []) or []:
        if isinstance(warning, dict):
            span = f'{_time(warning.get("start"))}–{_time(warning.get("end"))} into clip: '
            diagnostics.append(f'<li>{span}{_escape(warning.get("reason") or warning)}</li>')
        else:
            diagnostics.append(f'<li>{_escape(warning)}</li>')
    warning_html = ('<div class="warning"><strong>ASR diagnostics — check the audio</strong><ul>' + "".join(diagnostics) + '</ul></div>') if diagnostics else ""
    clip_model = f'<p class="muted small">{_escape(clip["model"])}</p>' if clip.get("model") else ""
    return f'<section class="clip"><h4>{_escape(clip.get("id", "Clip"))} <span class="muted">{timing}</span></h4>{clip_model}{audio}{transcript}{error}{warning_html}</section>'


def _record_html(run_dir: Path, row: dict, index: int) -> str:
    recording, identification, transcript = row["recording"], row["identification"], row["transcript"]
    recording_id, status = row["id"], row["status"]
    proposed = _proposed_name(identification) or "No proposed name"
    name_type = row.get("name_type", _name_type(identification))
    flags = row.get("review_flags", _review_flags(identification))
    artist = _text(identification.get("artist"))
    evidence = []
    for item in identification.get("evidence", []) or []:
        if not isinstance(item, dict):
            continue
        excerpt = f'<blockquote>{_escape(item["quote"])}</blockquote>' if item.get("quote") else ""
        clip_id = f'<span class="muted">{_escape(item["clip_id"])} · </span>' if item.get("clip_id") else ""
        evidence.append(f'<li>{clip_id}{_source_link(item)}{excerpt}</li>')
    evidence_html = '<h4>Supporting evidence</h4><ul class="evidence">' + "".join(evidence) + "</ul>" if evidence else '<p class="muted">No excerpt evidence supplied.</p>'
    notes = _text(identification.get("notes"))
    notes_html = f'<p class="notes">{_escape(notes)}</p>' if notes else ""
    clips = _clips(recording, transcript)
    unavailable = "audio_unavailable" in flags or recording.get("usable") is False
    empty_message = "Audio unavailable locally. No saved clip or transcript is available for review." if unavailable else "No extracted clips or transcripts available."
    clips_html = "".join(_clip_html(run_dir, recording_id, clip) for clip in clips) or f'<p class="muted">{empty_message}</p>'
    model = f'<p class="muted">Transcription model: {_escape(transcript["model"])}</p>' if transcript.get("model") else ""
    basis = _text(identification.get("naming_basis"))
    basis_html = f'<p class="naming-basis"><strong>Naming basis:</strong> {_escape(basis)}</p>' if basis else ""
    songs = [song for song in identification.get("songs", []) or [] if isinstance(song, dict)]
    songs_html = '<h4>Songs listed for this recording</h4><ul>' + "".join(
        f'<li>{_escape(song.get("title"))}' + (f' — {_escape(song["artist"])}' if song.get("artist") else "") + '</li>'
        for song in songs) + '</ul>' if songs else ""
    flag_html = '<div class="review-flags">' + "".join(f'<span class="flag">{_escape(_flag_label(flag))}</span>' for flag in flags) + '</div>' if flags else ""
    type_html = f'<div class="name-type muted small">{NAME_TYPE_LABELS[name_type]}</div>'
    search_text = " ".join(_text(value) for value in (recording.get("title"), proposed, artist, recording.get("recorded_at"), _format_date(recording.get("recorded_at")), recording_id,
                                                     *[song.get("title") for song in songs]))
    metadata = f'<dl class="record-metadata"><div><dt>Recorded</dt><dd>{_escape(_format_date(recording.get("recorded_at"), True))}</dd></div><div><dt>Recording ID</dt><dd class="id">{_escape(recording_id)}</dd></div></dl>'
    if 'coverage_fraction' in recording:
        coverage_note = ' Unsampled sections may contain other songs or topics.' if float(recording['coverage_fraction']) < .999 else ''
        metadata += f'<p class="muted small">Sampled coverage: {float(recording["coverage_fraction"])*100:.0f}% of the recording.{coverage_note}</p>'
    return (
        f'<tr class="record-row" data-search="{_escape(search_text)}" data-status="{status}" data-name-type="{name_type}" data-flags="{_escape(json.dumps(flags))}"><td class="number">{index}</td><td><strong>{_escape(recording.get("title") or recording_id)}</strong>'
        f'<div class="muted small">{_escape(_format_date(recording.get("recorded_at")))}</div></td>'
        f'<td>{_time(recording.get("duration_seconds"))}</td><td><strong>{_escape(proposed)}</strong>'
        f'<div class="muted">{_escape(artist)}</div>{type_html}</td><td><span class="status {status}">{_status_label(status, name_type)}</span>{flag_html}</td></tr>'
        f'<tr class="detail-row"><td></td><td colspan="4"><details><summary>Review evidence and excerpts</summary>'
        f'{metadata}{basis_html}{notes_html}{songs_html}{evidence_html}{model}<div class="clips">{clips_html}</div></details></td></tr>'
    )


def generate_report(run_dir: Path) -> dict[str, Path]:
    """Write report.html, results.csv and summary.md; return their absolute paths.

    Missing identification entries become ``unresolved``. Missing transcripts or
    clips remain visible as unavailable, so reports also work for partial runs.
    Evidence fields: clip_id, quote, source_url, source_title. Extra input fields
    are ignored. Original manifest titles are always displayed unchanged.
    """
    run_dir = Path(run_dir).expanduser().resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    manifest = _read_json(run_dir / "manifest.json", {}, warnings)
    identities = _read_json(run_dir / "identifications.json", {}, warnings)
    manifest = manifest if isinstance(manifest, dict) else {}
    identities = identities if isinstance(identities, dict) else {}
    is_library = manifest.get("scope") == "library"
    report_title = "Voice Memos naming review" if is_library else "Singing identification pilot"
    by_id = {
        _text(item.get("recording_id")): item
        for item in identities.get("recordings", []) or []
        if isinstance(item, dict)
    }
    rows = []
    for recording in manifest.get("recordings", []) or []:
        if not isinstance(recording, dict):
            continue
        recording_id = _text(recording.get("id"))
        identification = by_id.get(recording_id, {})
        status = identification.get("status", "unresolved")
        if status not in STATUSES:
            warnings.append(f"Unknown status for {recording_id}; displayed as unresolved.")
            status = "unresolved"
        transcript_path = run_dir / "transcripts" / f"{recording_id}.json"
        # A malformed manifest ID must not read outside this run.
        if transcript_path.resolve().is_relative_to(run_dir / "transcripts"):
            transcript = _read_json(transcript_path, {}, warnings)
        else:
            transcript = {}
        rows.append({"id": recording_id, "recording": recording, "identification": identification,
                     "transcript": transcript if isinstance(transcript, dict) else {}, "status": status,
                     "name_type": _name_type(identification), "review_flags": _review_flags(identification)})
    counts = Counter(row["status"] for row in rows)
    count_labels = {**STATUS_COUNT_LABELS, "verified": "with supporting evidence"} if is_library else STATUS_COUNT_LABELS
    count_text = " · ".join(f"{counts[status]} {count_labels[status]}" for status in STATUSES
                            if not is_library or counts[status])
    type_counts = Counter(row["name_type"] for row in rows)
    flag_counts = Counter(flag for row in rows for flag in row["review_flags"])
    type_count_text = " · ".join(f"{type_counts[name_type]} {label}" for name_type, label in
                                 {"song": "song titles", "descriptive": "descriptive names", "metadata": "metadata names", "": "without proposed names"}.items())
    primary_flags = ('uncertain_song', 'multiple_songs', 'possible_multiple_songs', 'audio_unavailable', 'too_short', 'incomplete_coverage')
    flag_count_text = " · ".join(f"{flag_counts[flag]} {_flag_label(flag).lower()}" for flag in primary_flags if flag_counts[flag]) or "No review flags recorded"
    status_options = "".join(f'<option value="{status}">{FILTER_STATUS_LABELS[status]} ({counts[status]})</option>' for status in STATUSES)
    type_options = "".join(f'<option value="{name_type or "__none__"}">{label} ({type_counts[name_type]})</option>' for name_type, label in NAME_TYPE_LABELS.items())
    flag_options = '<option value="__any__">Any review flag</option><option value="__none__">No review flags</option>' + "".join(
        f'<option value="{_escape(flag)}">{_escape(_flag_label(flag))} ({count})</option>' for flag, count in sorted(flag_counts.items()))
    warning_html = "".join(f'<li>{_escape(warning)}</li>' for warning in warnings)
    warning_html = f'<aside class="warning"><h2>Report warnings</h2><ul>{warning_html}</ul></aside>' if warnings else ""
    table_rows = "".join(_record_html(run_dir, row, i) for i, row in enumerate(rows, start=1))
    if not rows:
        table_rows = '<tr><td colspan="5">No recordings are present in manifest.json.</td></tr>'
    document = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{color-scheme:light dark;font:16px/1.5 system-ui,sans-serif;background:#f6f7f9;color:#182335}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0}main{max-width:1200px;margin:auto;padding:36px 24px 64px}
h1{font-size:2rem;line-height:1.2;margin:0 0 12px}h2{font-size:1.15rem}h4{margin:0 0 10px;font-size:1rem}
p{margin:0 0 14px}a{color:#155cab}header{margin-bottom:28px}.counts{font-weight:600;margin-top:20px}
.muted{color:#576477}.small{font-size:.82rem}.id{overflow-wrap:anywhere;font-family:ui-monospace,monospace;font-size:.8rem}
.notice{padding:14px 18px;background:#e9eef7;border-radius:8px}.table-wrap{overflow-x:auto}
.filters{display:grid;grid-template-columns:minmax(220px,2fr) repeat(3,minmax(150px,1fr));gap:12px;margin:24px 0 12px}
.filters label{font-size:.8rem;font-weight:600}.filters input,.filters select{display:block;min-width:0;width:100%;margin-top:5px;padding:10px 9px;border:1px solid #bbc5d2;border-radius:6px;background:#fff;color:#182335;font:inherit;font-size:.9rem}
.filter-footer{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:16px}.filter-footer p{margin:0}
button{font:inherit;font-size:.85rem;padding:7px 12px;border:1px solid #bbc5d2;background:transparent;color:inherit;border-radius:6px;cursor:pointer}
input:focus-visible,select:focus-visible,button:focus-visible,summary:focus-visible{outline:3px solid #5a98e1;outline-offset:3px}
.review-flags{display:flex;flex-wrap:wrap;gap:5px;margin-top:8px}.flag{display:inline-block;padding:2px 6px;background:#fff0cf;color:#765000;border-radius:4px;font-size:.72rem}
.name-type{margin-top:5px}.record-metadata{display:flex;flex-wrap:wrap;gap:12px 28px;margin:0 0 16px;font-size:.85rem}
.record-metadata div{min-width:0}.record-metadata dt{font-weight:600;color:#576477}.record-metadata dd{margin:2px 0 0}.naming-basis{white-space:pre-wrap}
table{width:100%;border-collapse:collapse;background:white;table-layout:fixed}th{text-align:left;font-size:.82rem;text-transform:uppercase;letter-spacing:.04em;background:#e9eef4}
th,td{padding:14px 12px;vertical-align:top;overflow-wrap:anywhere}th:first-child{width:6%}th:nth-child(2){width:30%}th:nth-child(3){width:9%}th:nth-child(4){width:30%}th:nth-child(5){width:25%}
.number{color:#576477;white-space:nowrap}.detail-row{border-bottom:1px solid #dce1e8}.detail-row td{padding-top:0}
details{padding:4px 0 10px}summary{cursor:pointer;color:#155cab;font-size:.9rem;margin-bottom:12px}
.status{display:inline-block;border-radius:5px;padding:4px 8px;font-size:.8rem;font-weight:600;background:#edf0f4;color:#3d4655}
.verified{background:#def1e5;color:#195a35}.probable{background:#fff0cf;color:#765000}.unresolved{background:#f5e3e6;color:#8d2c3d}
.evidence{padding-left:20px}.evidence li{margin-bottom:14px}blockquote{margin:6px 0;padding:0 0 0 12px;border-left:3px solid #c5cfdc;font-style:italic}
.notes,.transcript{white-space:pre-wrap}.clips{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:16px}
.clip{background:#f4f6f9;border-radius:8px;padding:16px}audio{width:100%;height:40px;margin:0 0 12px}.warning{color:#8a4600}
footer{margin-top:24px;font-size:.85rem;color:#576477}
@media(prefers-color-scheme:dark){:root{background:#141a22;color:#e0e6ef}table{background:#1c2430}th,.notice{background:#263244}.muted,.number,footer,.record-metadata dt{color:#aab6c7}.detail-row{border-color:#354154}.clip{background:#242f3e}a,summary{color:#8abbff}.warning{color:#ffc17a}.filters input,.filters select{background:#1c2430;color:#e0e6ef;border-color:#536175}button{border-color:#536175}}
@media(max-width:1000px){.filters{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:700px){
main{padding:24px 16px 48px}h1{font-size:1.65rem}.table-wrap{overflow:visible}
table,tbody{display:block;width:100%}thead{display:none}
.record-row{display:grid;grid-template-columns:28px minmax(0,1fr);padding:14px 14px 0;gap:0 8px}
.record-row td{display:block;padding:5px 0;width:auto;min-width:0}
.record-row .number{grid-column:1;grid-row:1;font-size:.85rem}
.record-row td:nth-child(n+2){grid-column:2}
.record-row td:nth-child(3){font-size:.85rem;color:#576477}
.record-row td:nth-child(3)::before{content:"Length: ";font-weight:600}
.record-row td:nth-child(4){padding-top:10px}
.record-row td:nth-child(4)::before{content:"Proposed name";display:block;font-size:.75rem;text-transform:uppercase;letter-spacing:.04em;margin-bottom:3px}
.record-row td:nth-child(5){padding-bottom:12px}
.detail-row{display:block;padding:0 14px 8px 50px;margin-bottom:12px}
.detail-row td:first-child{display:none}.detail-row td:last-child{display:block;padding:0;width:100%}
.clips{grid-template-columns:minmax(0,1fr)}.clip{padding:12px}.status{max-width:100%}
.record-metadata{display:block}.record-metadata div+div{margin-top:10px}
}
@media(max-width:440px){.filters{grid-template-columns:minmax(0,1fr)}.filter-footer{align-items:flex-start}.detail-row{padding-left:14px}.record-row{grid-template-columns:20px minmax(0,1fr)}}
@media(max-width:700px) and (prefers-color-scheme:dark){.record-row td:nth-child(3){color:#aab6c7}}
@media print{body,table{background:#fff;color:#111}main{padding:0}audio,.filters,.filter-footer{display:none}details{break-inside:avoid}.table-wrap{overflow:visible}}
</style></head><body><main><header><h1>__TITLE__</h1>
<p>__SUBTITLE__</p>
<p class="notice">Names below are from scan time. This report proposes names for review; it does not rename recordings. Listen to the excerpts before approving a match.</p>
<p class="counts">__TOTAL__ recordings · __COUNTS__</p>
<p class="small"><strong>Names:</strong> __TYPE_COUNTS__</p>
<p class="small"><strong>Review flags:</strong> __FLAG_COUNTS__</p>
<p class="muted small">Song and descriptive identifications apply to analyzed excerpts. Metadata names use the stated recording information. Probable names need review; unresolved entries lack sufficient evidence. Spoken excerpts do not classify unsampled audio. Review flags can overlap.</p>
</header>__WARNINGS__
<div class="filters" role="search" aria-label="Filter recordings">
<label for="name-search">Search names, artists, dates or IDs<input id="name-search" type="search" autocomplete="off" placeholder="Search recordings…"></label>
<label for="name-type-filter">Name type<select id="name-type-filter"><option value="">All name types</option>__TYPE_OPTIONS__</select></label>
<label for="status-filter">Status<select id="status-filter"><option value="">All statuses</option>__STATUS_OPTIONS__</select></label>
<label for="flag-filter">Review flag<select id="flag-filter"><option value="">All recordings</option>__FLAG_OPTIONS__</select></label>
</div><div class="filter-footer"><p id="visible-count" class="muted small" role="status" aria-live="polite">Showing all __TOTAL__ recordings</p><button id="reset-filters" type="button">Reset filters</button></div>
<noscript><p class="muted">Enable JavaScript to use the filters. All recordings are shown below.</p></noscript>
<div class="table-wrap"><table><thead><tr><th>#</th><th>Current name</th><th>Length</th><th>Proposed name</th><th>Status / review</th></tr></thead><tbody>__ROWS__</tbody></table></div>
<p id="no-matches" class="notice" hidden>No recordings match these filters.</p>
<footer>Audio controls play saved excerpts. Keep the report and clips folder together. Automatic transcripts can contain errors; check the audio and naming basis before accepting a name. Filters and playback run locally in your browser.</footer>
</main>
<script>
(() => {
  const normalize = value => value.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase();
  const search = document.getElementById('name-search');
  const type = document.getElementById('name-type-filter');
  const status = document.getElementById('status-filter');
  const flag = document.getElementById('flag-filter');
  const rows = Array.from(document.querySelectorAll('.record-row'), row => ({
    row, detail: row.nextElementSibling, search: normalize(row.dataset.search),
    status: row.dataset.status, type: row.dataset.nameType || '__none__', flags: JSON.parse(row.dataset.flags)
  }));
  function filterRows() {
    const query = normalize(search.value.trim());
    let visible = 0;
    for (const item of rows) {
      const flagsMatch = !flag.value || (flag.value === '__any__' ? item.flags.length > 0 :
        flag.value === '__none__' ? item.flags.length === 0 : item.flags.includes(flag.value));
      const show = item.search.includes(query) && (!type.value || item.type === type.value) &&
        (!status.value || item.status === status.value) && flagsMatch;
      item.row.hidden = !show;
      item.detail.hidden = !show;
      if (!show) item.detail.querySelectorAll('audio').forEach(audio => audio.pause());
      if (show) visible++;
    }
    document.getElementById('visible-count').textContent = `Showing ${visible} of ${rows.length} recordings`;
    document.getElementById('no-matches').hidden = visible > 0 || rows.length === 0;
  }
  search.addEventListener('input', filterRows);
  [type, status, flag].forEach(control => control.addEventListener('change', filterRows));
  document.getElementById('reset-filters').addEventListener('click', () => {
    search.value = type.value = status.value = flag.value = '';
    filterRows();
    search.focus();
  });
  filterRows();
})();
</script>
</body></html>'''
    # Simultaneous substitution never reinterprets marker-like user content.
    replacements = {"TITLE": _escape(report_title), "TOTAL": str(len(rows)), "COUNTS": _escape(count_text),
                    "SUBTITLE": "Song titles, descriptive names and metadata-based suggestions, with their supporting evidence." if is_library else "Proposed song titles, with supporting excerpts for review.",
                    "TYPE_COUNTS": _escape(type_count_text), "FLAG_COUNTS": _escape(flag_count_text),
                    "TYPE_OPTIONS": type_options, "STATUS_OPTIONS": status_options, "FLAG_OPTIONS": flag_options,
                    "WARNINGS": warning_html, "ROWS": table_rows}
    document = re.sub(r"__([A-Z_]+)__", lambda match: replacements.get(match[1], match[0]), document)
    paths = {"html": run_dir / "report.html", "csv": run_dir / "results.csv", "summary": run_dir / "summary.md"}
    paths["html"].write_text(document, encoding="utf-8")
    fields = ["recording_id", "original_title", "recorded_at", "duration_seconds", "status",
              "proposed_title", "name_type", "review_flags", "naming_basis", "artist", "songs_json",
              "notes", "source_urls", "evidence_json", "transcript_text", "source_path"]
    with paths["csv"].open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            rec, identity = row["recording"], row["identification"]
            evidence = [item for item in identity.get("evidence", []) or [] if isinstance(item, dict)]
            writer.writerow({"recording_id": row["id"], "original_title": _text(rec.get("title")),
                "recorded_at": _text(rec.get("recorded_at")), "duration_seconds": rec.get("duration_seconds", ""),
                "status": row["status"], "proposed_title": _proposed_name(identity),
                "name_type": row["name_type"], "review_flags": json.dumps(row["review_flags"], ensure_ascii=False),
                "naming_basis": _text(identity.get("naming_basis")), "songs_json": json.dumps(identity.get("songs") or [], ensure_ascii=False),
                "artist": _text(identity.get("artist")), "notes": _text(identity.get("notes")),
                "source_urls": "\n".join(dict.fromkeys(_text(e.get("source_url")) for e in evidence if e.get("source_url"))),
                "evidence_json": json.dumps(evidence, ensure_ascii=False),
                "transcript_text": "\n\n".join(f"{_text(c.get('id'))}: {_text(c.get('text'))}" for c in _clips(rec, row["transcript"])),
                "source_path": _text(rec.get("path"))})
    summary = [f"# {report_title}", "", f"{len(rows)} recordings reviewed: {count_text}.", "",
               f"Names: {type_count_text}.", "", f"Review flags: {flag_count_text}. Flag counts can overlap.", "",
               "Proposed names only. Source files and Voice Memos names have not been changed. Song and descriptive identifications apply to analyzed excerpts; spoken excerpts do not classify unsampled audio. Metadata names use the stated recording information.", "",
               "Open [report.html](report.html) to play excerpts and review the evidence; [results.csv](results.csv) contains the full mapping.", "",
               "| Current name | Proposed name | Name type | Artist | Status | Review flags | Naming basis | Notes |",
               "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        rec, identity = row["recording"], row["identification"]
        summary.append("| " + " | ".join(_markdown(value) for value in (
            rec.get("title") or row["id"], _proposed_name(identity) or "—", NAME_TYPE_LABELS[row["name_type"]], identity.get("artist") or "—",
            _status_label(row["status"], row["name_type"]), "; ".join(_flag_label(flag) for flag in row["review_flags"]),
            identity.get("naming_basis") or "", identity.get("notes") or "")) + " |")
    if warnings:
        summary += ["", "Report warnings:", ""] + [f"- {_markdown(warning)}" for warning in warnings]
    summary += ["", "Automatic transcripts may contain errors. Unresolved recordings and flagged suggestions need review.", ""]
    paths["summary"].write_text("\n".join(summary), encoding="utf-8")
    return paths


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Run directory containing manifest.json")
    args = parser.parse_args()
    for kind, path in generate_report(args.run_dir).items():
        print(f"{kind}: {path}")
