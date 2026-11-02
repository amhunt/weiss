# weiss

I had hundreds of recordings of myself singing at the piano. Most were named after wherever I recorded them, which wasn't especially useful for finding a song.

Weiss transcribes recordings, suggests song titles, and gives you a report to review before renaming anything. It keeps the old title:

```text
New Recording 12 → Song Title - New Recording 12
```

It also suggests plain names for spoken recordings, flags possible multi-song sessions, and leaves uncertain matches for review.

## Setup

Local transcription needs an **Apple Silicon Mac**, **Python 3.11–3.13**, [uv](https://docs.astral.sh/uv/getting-started/installation/), and FFmpeg. Song research uses an installed, signed-in [Codex CLI](https://learn.chatgpt.com/docs/non-interactive-mode). You can use a local catalog instead.

```sh
brew install ffmpeg
git clone https://github.com/amhunt/weiss.git
cd weiss
uv sync --extra transcribe
uv run weiss doctor
```

The first transcription downloads a Whisper model. After that, transcription runs locally. Run `codex login` if you haven't already signed in.

## Start small

```sh
# Read your Voice Memos library. Nothing is changed.
uv run weiss scan --voice-memos --limit 20

# Or work with a folder of exported recordings:
# uv run weiss scan --source ~/Music/recordings --limit 20

uv run weiss transcribe
uv run weiss identify --provider codex --allow-cloud
uv run weiss report
open .weiss/run/report.html
```

`--allow-cloud` sends the sampled **transcript text** to Codex's model provider. Research can send short lyric queries to web search. Audio stays local. Spoken transcripts can contain personal information; review them before opting in. Codex uses your account and its usage limits.

The report includes excerpts, supporting links, and uncertainty flags. A supported match still needs your review. Short recordings are transcribed in full; longer ones are sampled, so a song between excerpts can be missed.

## Rename after reviewing

```sh
uv run weiss approve --ids 1 4 7
# Or, after reviewing the whole report:
# uv run weiss approve --all-supported

uv run weiss plan
uv run weiss apply            # dry run
uv run weiss apply --yes      # rename exported files
```

For a descriptive name or a correction: `uv run weiss approve --ids 3 --title "Vet visit"`.

**Native Voice Memos renaming is experimental.** Use `uv run weiss apply --yes --native-ui` with Voice Memos open to All Recordings. This uses macOS accessibility controls and requires permission for your terminal. It checks the saved title and encoded audio after each change, stops on ambiguity, and never writes Apple's database directly. Duplicate titles need manual handling. The checks are tested with fixtures; the UI adapter hasn't been tested end to end on a live library. Local success does **not** confirm iCloud sync. [Details](docs/native-voice-memos.md).

Weiss saves the plan and rename journal. Changed sources, name collisions, and multi-song proposals stop or stay out of the rename flow.

## Reuse the work

```sh
uv run weiss catalog --output .weiss/catalog.json
uv run weiss --run .weiss/full scan --voice-memos --reuse .weiss/run
uv run weiss --run .weiss/full transcribe
uv run weiss --run .weiss/full identify --catalog .weiss/catalog.json
uv run weiss --run .weiss/full report
```

Catalog matching is offline and produces suggestions. There is no bundled song database. `catalog` learns from your approved, transcript-backed song matches. Unknown songs can go through Codex research or stay unresolved.

Rerun `transcribe` or `identify` to resume. Reuse requires matching source hashes and excerpt plans; renamed or edited files may need fresh analysis. Approvals aren't copied between runs. Use `--language auto` for language detection and `weiss status` for progress.

Recordings, transcripts, reports, models, and your catalog stay out of Git. The default output directory is `.weiss/`. [Command reference and development](docs/cli.md).
