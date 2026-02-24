# ac-exporter

Export recordings from an Adobe Connect account using the XML Web Services API.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/) installed
- Admin credentials on your Adobe Connect account

## Setup

```bash
# Clone / copy the project folder, then:
uv sync

# Copy and fill in credentials
cp .env.example .env
# Edit .env with your AC_URL, AC_LOGIN, AC_PASSWORD
```

## Workflow

### 1. Discover all recordings

Walks the full folder tree and populates the local database.
Safe to run repeatedly — existing download progress is never overwritten.

```bash
uv run ac-exporter discover
```

### 2. Check what you have

```bash
uv run ac-exporter report
```

Example output:
```
── Status summary ──────────────────────────────────
Status           Count    Total size    Downloaded
----------------------------------------------------
done                47       38.2 GB       38.2 GB
failed               2        1.8 GB        0.4 GB
idle               234      189.4 GB          0 B
queued              20       18.5 GB          0 B
----------------------------------------------------

── Format summary ──────────────────────────────────
  mp4          241 recording(s)
  native        50 recording(s)
```

### 3. Queue a batch

```bash
# Queue next 20 idle recordings (oldest first)
uv run ac-exporter queue next 20

# See what's queued
uv run ac-exporter queue list

# Queue specific recordings by SCO-ID
uv run ac-exporter queue add 12345 67890

# Clear the queue (return to idle)
uv run ac-exporter queue clear

# Recover orphaned downloads (process crashed mid-download)
uv run ac-exporter queue recover
```

### 4. Download

```bash
uv run ac-exporter download
```

- Only downloads queued items
- Resumes partial downloads automatically (except CAS/WebRTC — see below)
- Safe to interrupt with Ctrl+C and re-run

### 5. Retry failures

```bash
uv run ac-exporter queue retry
uv run ac-exporter download
```

### 6. Verify downloads

```bash
uv run ac-exporter check
```

Checks every completed download: missing files, corrupt or empty ZIPs, and whether
native archives contain audio and chat streams.

### 7. Export inventory to CSV

```bash
uv run ac-exporter export --output recordings.csv
```

## Typical session

```bash
uv run ac-exporter report          # check state
uv run ac-exporter queue next 30   # load a batch
uv run ac-exporter download        # run it
# ... come back later ...
uv run ac-exporter report          # see what happened
uv run ac-exporter queue retry     # requeue any failures
uv run ac-exporter queue next 30   # load next batch
uv run ac-exporter download
```

## Running tests

```bash
uv run pytest -v
```

Tests cover all queue and DB logic without requiring an AC account or network.

## Environment variables

| Variable          | Required | Default            | Description                    |
|-------------------|----------|--------------------|--------------------------------|
| `AC_URL`          | Yes      | —                  | Base URL of your AC account    |
| `AC_LOGIN`        | Yes      | —                  | Admin email address            |
| `AC_PASSWORD`     | Yes      | —                  | Admin password                 |
| `AC_DOWNLOAD_DIR` | No       | `./downloads`      | Where to save downloaded files |
| `AC_DB_PATH`      | No       | `./ac_exporter.db` | Path to the SQLite database    |

## Recording formats

Adobe Connect recordings come in two formats:

- **MP4 (CAS/WebRTC)** — modern recordings made with WebRTC. Downloaded directly
  as MP4 via signed CDN URLs. Signed URLs are short-lived, so interrupted downloads
  restart from scratch rather than resuming.

- **Native** — older Connect-internal recordings. Downloaded as a ZIP archive
  containing separate FLV video streams and MP3 audio files. The ZIP must be
  processed locally (e.g. with ffmpeg) to produce a single playable file.
  See the [Native recording format](#native-recording-format) section below.

> **Note:** Some older hosted AC instances may also expose an FLV format.
> These download the same way as native recordings.

## Native recording format

The downloaded ZIP contains per-stream files rather than a single playable file:

| File pattern | Contents |
|---|---|
| `cameraVoip_N_M.flv` | Webcam video (VP6F) + audio (Nellymoser 22kHz mono). Only one N value typically has video; others are audio-only. |
| `screenshare_N_M.flv` | Screen share video + audio |
| `mainstream.flv` | Main recording stream (not always present) |
| `*.mp3` | Extracted audio track(s) |
| `indexstream.flv`, `transcriptstream.flv` | Index/transcript — skip |
| `ftcontent*.flv`, `ftstage*.flv`, etc. | Slides/chat pods — skip |
| `sco_metadata.xml`, `telephony-files.xml` | Recording metadata |

In the filename `cameraVoip_N_M.flv`, **N** is the stream/participant index and
**M** is a segment ID within that stream.

### Reconstructing with ffmpeg

**If the ZIP contains `mainstream.flv` and an MP3:**
```bash
ffmpeg -y -an -i mainstream.flv -vn -i audio.mp3 \
  -c:v copy -c:a aac -shortest output.mp4
```

**If the ZIP contains only cameraVoip streams (no mainstream):**
```bash
# Extract audio from the largest cameraVoip stream
ffmpeg -y -i cameraVoip_N_M.flv -vn -acodec libmp3lame -q:a 4 output.mp3

# Or combine audio + webcam video into MP4
ffmpeg -y -i cameraVoip_N_M.flv -c:v copy -c:a aac output.mp4
```

**If the ZIP has separate screenshare + cameraVoip (audio from one, video from the other):**
```bash
ffmpeg -i cameraVoip_N_M.flv -i screenshare_N_M.flv \
  -c copy -map 0:a:0 -map 1:v:0 -shortest output.flv
```

> **Known issue:** FLV files from AC often contain invalid DTS timestamps, which
> can cause audio/video drift (up to ~15 seconds in a 1-hour recording).
> `-shortest` helps but doesn't fully solve this.

> **Note:** Many older native recordings may have been purged from AC's storage
> even though the metadata still exists. These download as empty or near-empty ZIPs.
