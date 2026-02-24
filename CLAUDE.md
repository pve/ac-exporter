# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

ac-exporter is a Python CLI tool that bulk-exports Adobe Connect video recordings to local storage. It implements a multi-stage workflow: discover recordings via AC's XML API → queue → convert non-MP4 formats server-side → download with resume support. All state is tracked in a local SQLite database.

## Commands

```bash
uv sync                          # Install/sync dependencies
uv run ac-exporter <command>     # Run CLI commands (discover, report, queue, convert, download, export)
uv run pytest -v                 # Run tests
uv run pytest tests/test_queue.py::test_name -v  # Run a single test
```

## Architecture

**Layered design** — each module has a single responsibility:

- `cli.py` — Click-based CLI entry point, orchestrates all commands, loads `.env` config
- `ac_client.py` — Adobe Connect XML API client with session management and automatic retry (exponential backoff on 5xx)
- `db.py` — SQLite layer with context-managed connections (WAL mode), upsert logic that never overwrites download progress
- `discovery.py` — Recursive folder-tree traversal via AC API
- `downloader.py` — Streaming downloads with Range-header resume, progress flushed to DB every 10 MB

**Recording state machine**: `idle → queued → converting → ready → downloading → done` (with `failed` reachable from most states, retryable back to `queued`)

## Key Design Decisions

- **Upsert preserves progress**: `db.upsert_recording()` uses `ON CONFLICT DO UPDATE` on metadata fields only — status and download fields are never overwritten by re-discovery
- **Explicit session management**: `ACClient` stores `session_id` and passes it in every API call rather than relying on a cookie jar
- **Cookie jar auth for downloads**: File/content downloads require the `BREEZESESSION` cookie in the `requests.Session` cookie jar. The `?session=` URL param does NOT work for content downloads (only for API calls).
- **Idempotent operations**: Discovery, reporting, and status queries are safe to run repeatedly
- **Partial download recovery**: Failed downloads preserve partial files; next attempt resumes via HTTP Range header
- **CAS recordings cannot resume**: CAS signed URLs don't support HTTP Range headers. Partial CAS files are deleted and re-downloaded from scratch on retry.

## Configuration

Environment variables loaded from `.env` via python-dotenv: `AC_URL`, `AC_LOGIN`, `AC_PASSWORD` (required); `AC_DOWNLOAD_DIR`, `AC_DB_PATH` (optional, default `./downloads` and `./ac_exporter.db`).

## Testing

Tests use in-memory SQLite (`:memory:`) — no network or AC account needed. Tests cover upsert semantics, queue state transitions, status summaries, and retry logic.

## Recording Types

**397 total recordings on this AC instance (AC 12.11.0 hosted):**
- **131 CAS/WebRTC (MP4)** — modern recordings, served from Adobe CDN as signed MP4s. Detected via `cas-delivered-recording=true` in `list-recordings` API. Download URL scraped from player page HTML (`https://cdnemea.webrtc.adobeconnect.com/recordings/mp4/...`). No server-side conversion needed.
- **266 native (Flash/FLV)** — older recordings stored as zip archives. No server-side conversion available on this instance.

**No server-side conversion**: AC 12.11.0 hosted does not expose any conversion APIs (`recording-job-submit` etc.). Native recordings must be converted locally with ffmpeg.

## CAS/WebRTC Recording Downloads

- URL is scraped from the player page HTML using regex for `https://...static/recordings/...` or `cdnemea.webrtc.adobeconnect.com/...`
- Signed JWT tokens are short-lived — resume via HTTP Range is not supported; partial files are deleted and re-downloaded from scratch
- CAS URLs carry their own auth; no session cookie needed for the CDN request itself

## Native Recording ZIP Format

Download URL pattern: `/{url_path}/output/{url_path}.zip?download=zip`

**~20 of 25 zips downloaded so far are empty** — recordings that old may have been purged from AC's storage even though the metadata still exists in the DB.

The zip contains separate per-stream files (no single playable file):

| File pattern | Contains |
|---|---|
| `cameraVoip_N_M.flv` + `.xml` | audio (Nellymoser, 22kHz mono) + sometimes webcam video (VP6F 320x240) |
| `screenshare_N_M.flv` + `.xml` | screen share video |
| `mainstream.flv` + `.xml` | main recording stream (not always present) |
| `indexstream.flv`, `transcriptstream.flv` | index/transcript (skip) |
| `ftcontent*.flv`, `ftstage*.flv`, `fttitle*.flv`, `ftchat*.flv` | slides/chat pods (skip) |
| `telephony-files.xml`, `sco_metadata.xml`, `document-metadata.xml` | metadata |

### cameraVoip stream naming: `cameraVoip_N_M.flv`

- **N** = stream/participant index. Different N values = different participants running **in parallel** (not sequential).
- **M** = segment ID within that stream. Same N, different M = same participant at different times (e.g. pre-break / post-break).
- Only one N typically has webcam video (VP6F); the rest are audio-only (Nellymoser).
- The longest segment is typically the main presenter/content.

**Observed layout — `ccsk-day1` (5 cameraVoip FLVs, no screenshare, no mainstream):**
- `cameraVoip_3_4.flv` — 1:19:14, has webcam video, **pre-break session** (main presenter, stream index 3)
- `cameraVoip_8_30.flv` — 35:55, audio-only, **post-break session** (stream index 8)
- `cameraVoip_4_8.flv`, `cameraVoip_4_39.flv`, `cameraVoip_5_9.flv` — brief participant utterances (<2 min each, negligible)

**Observed layout — `practical` (4 cameraVoip FLVs + mainstream.flv):**
- `cameraVoip_0_4.flv` — 40:32, has webcam video (main presenter, stream index 0)
- `cameraVoip_1_5.flv`, `cameraVoip_1_6.flv`, `cameraVoip_2_7.flv` — shorter parallel participant streams

### FFmpeg audio extraction

```bash
# Extract audio from a single FLV to MP3
ffmpeg -y -i cameraVoip_3_4.flv -vn -acodec libmp3lame -q:a 4 output.mp3
# Converts at ~500x speed. Nellymoser → MP3 works cleanly.
```

**For sessions with a break**: extract each major stream separately (pre-break and post-break are different stream indices), then concatenate or keep separate.

**For multi-participant sessions**: each stream index is a separate participant's audio. Mix with `amix` filter or keep separate. The stream with webcam video is usually the main presenter.

**Stream matching**: XML timestamps (e.g. `<String><![CDATA[Thu Oct 20 07:06:33 2016]]></String>`) can be used to correlate cameraVoip with screenshare segments if needed.

**Known issue**: FLVs often have invalid DTS timestamps, causing potential audio/video drift if concatenating or merging. `-shortest` helps but doesn't fully solve drift.
