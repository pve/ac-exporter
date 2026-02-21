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
  flv           12 recording(s)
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
```

### 4. Handle non-MP4 recordings (optional)

Native and FLV recordings can be converted to MP4 server-side before downloading,
if the AC instance supports the `recording-job-submit` API:

```bash
uv run ac-exporter convert
```

This submits conversion jobs to AC and polls until complete.
Converted recordings are automatically re-queued as MP4.

> **Note:** Some hosted AC instances (e.g. AC 12.x) do not expose conversion
> APIs. In that case, native recordings must be converted through the AC web UI.

### 5. Download

```bash
uv run ac-exporter download
```

- Only downloads queued items
- Resumes partial downloads automatically
- Safe to interrupt with Ctrl+C and re-run

### 6. Retry failures

```bash
uv run ac-exporter queue retry
uv run ac-exporter download
```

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

| Variable        | Required | Default           | Description                        |
|----------------|----------|-------------------|------------------------------------|
| `AC_URL`        | Yes      | —                 | Base URL of your AC account        |
| `AC_LOGIN`      | Yes      | —                 | Admin email address                |
| `AC_PASSWORD`   | Yes      | —                 | Admin password                     |
| `AC_DOWNLOAD_DIR` | No     | `./downloads`     | Where to save downloaded files     |
| `AC_DB_PATH`    | No       | `./ac_exporter.db`| Path to the SQLite database        |

## Notes on recording formats

Adobe Connect recordings come in three formats:

- **MP4 (CAS/WebRTC)** — newer recordings made with WebRTC. Detected automatically
  during discovery and downloaded directly as MP4 via signed CAS CDN URLs.
- **FLV** — older format, downloadable as-is; use `convert` to get MP4 first
- **Native** — Connect-internal format (SWF/XML archive). Use `convert` to request
  server-side MP4 conversion, or download the raw archive for archival purposes.
  Native recordings converted to MP4 may lose some interactive elements.
