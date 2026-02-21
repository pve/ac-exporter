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
- **Idempotent operations**: Discovery, reporting, and status queries are safe to run repeatedly
- **Partial download recovery**: Failed downloads preserve partial files; next attempt resumes via HTTP Range header

## Configuration

Environment variables loaded from `.env` via python-dotenv: `AC_URL`, `AC_LOGIN`, `AC_PASSWORD` (required); `AC_DOWNLOAD_DIR`, `AC_DB_PATH` (optional, default `./downloads` and `./ac_exporter.db`).

## Testing

Tests use in-memory SQLite (`:memory:`) — no network or AC account needed. Tests cover upsert semantics, queue state transitions, status summaries, and retry logic.
