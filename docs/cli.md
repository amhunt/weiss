# CLI notes

Put `--run PATH` before the subcommand. Each run is a snapshot; use a fresh directory for a new inventory. A process lock prevents two commands from writing the same run at once.

| Command | What it does |
| --- | --- |
| `doctor` | Checks platform and tools without opening your library. |
| `scan --voice-memos` | Reads the Mac database and hashes locally available audio. |
| `scan --source DIR` | Scans exported audio recursively; skips symlinks. |
| `scan ... --limit 20` | Takes the first 20 recordings by date; a workflow trial, not an accuracy benchmark. |
| `scan ... --reuse RUN` | Reuses matching source identities, transcripts, and proposals. |
| `transcribe` | Saves local Whisper excerpts one at a time; retries failed clips. |
| `identify --provider codex --allow-cloud` | Researches transcript text with web search and structured output. |
| `identify --catalog FILE` | Matches your local reference catalog without network calls. |
| `report` | Writes `report.html`, `results.csv`, and `summary.md`. |
| `approve --ids 1 2` | Records your review of specific proposals. |
| `approve --ids 1 --title NAME` | Approves a corrected song title or descriptive name. |
| `approve --all-supported` | Approves supported single-song matches after you've reviewed them. |
| `plan` | Writes an immutable `rename-plan.json` and readable CSV. |
| `apply` | Checks every planned change without changing recordings. |
| `apply --yes` | Applies exported-file renames and verifies byte hashes. |
| `apply --yes --native-ui` | Experimental native app title changes; see the native guide. |
| `catalog --output FILE` | Adds evidence from approved song proposals to your catalog. |
| `status` | Shows transcription and proposal counts. |

Use `--help` on any command for its options. Research supports `--limit N` to cap new requests and `--model MODEL` to select a Codex model. Completed research is cached against the transcript, model, catalog, and prompt version.

## Evidence and privacy

Analysis doesn't change the source recordings. Titles and recording dates appear in local reports; exported-file dates are modification times, not claims about when the recording was made. These artifacts are private data even though the report is a static HTML file.

Whisper gets the audio excerpt without candidate titles or reference lyrics. A supported researched song needs two grounded passages in separate, nonoverlapping excerpts with source links, no competing song, and no ASR warning. A one-excerpt recording can still be identified, but requires an explicit individual review. Model claims and URLs can be wrong; listen to the evidence.

Catalog matches are always suggestions, even with strong similarity. Multi-song and unreliable-transcript flags block renaming. `--all-supported` excludes descriptive and metadata proposals. Individual approval allows a person to accept a probable song after listening, but cannot bypass multi-song flags.

The Codex adapter uses an empty temporary working directory, a read-only sandbox, structured output, and no inherited user config. It sends excerpt text, timing, and coverage; not audio, source paths, or the original title. It instructs research to search only song-like phrases and never private conversation. This is a model instruction, not a guarantee about every query. An account or managed configuration can also impose restrictions.

The report's “current name” is the name at scan time. It isn't a live view after renaming. `rename-journal.json` records each applied operation and resulting hash. Rerunning `apply --yes` checks completed entries and resumes unfinished ones; it will not add the song prefix twice. Don't edit the manifest, plan, or journal to get around a conflict.

## Development

The core, reports, catalog, and tests use Python's standard library. MLX is an optional dependency, imported only for transcription. Core tests run on macOS and Linux; transcription is Apple Silicon only.

```sh
uv sync
uv run python -m unittest discover -s tests -v
uv build
```

Tests use generated audio, fictional lyric phrases, temporary databases, and fake model/native adapters. They don't read personal recordings, call a model, or change Voice Memos. Integration tests require FFmpeg. CI tests a clean package install and the exported-file workflow; native UI behavior needs a separate manual test on the target macOS version.

The package includes no recordings, real transcripts, source databases, or personal catalog. Keep new fixtures synthetic.
