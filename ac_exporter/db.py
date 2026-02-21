"""
Database layer — all SQLite interactions live here.
Uses a single 'recordings' table to track discovery and download state.
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Optional


# Status values for the recordings table
class Status:
    IDLE = "idle"           # discovered, not yet queued
    QUEUED = "queued"       # marked for download in next run
    CONVERTING = "converting"  # conversion job submitted to AC
    READY = "ready"         # MP4 available on AC, ready to download
    DOWNLOADING = "downloading"  # currently being downloaded (or interrupted mid-download)
    DONE = "done"           # successfully downloaded
    FAILED = "failed"       # last attempt failed, can be requeued


# Recording format types
class Format:
    MP4 = "mp4"
    FLV = "flv"
    NATIVE = "native"   # Connect-native archive (.zip with SWF/XML)
    UNKNOWN = "unknown"


SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    sco_id          TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    folder_id       TEXT,
    folder_path     TEXT,
    url_path        TEXT,
    date_begin      TEXT,
    date_end        TEXT,
    duration        TEXT,
    format          TEXT NOT NULL DEFAULT 'unknown',
    is_cas          INTEGER NOT NULL DEFAULT 0,
    conversion_job_id   TEXT,
    conversion_status   TEXT,
    status          TEXT NOT NULL DEFAULT 'idle',
    local_path      TEXT,
    bytes_total     INTEGER,
    bytes_downloaded INTEGER DEFAULT 0,
    last_attempt    TEXT,
    error_message   TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_status ON recordings(status);
CREATE INDEX IF NOT EXISTS idx_format ON recordings(format);
CREATE INDEX IF NOT EXISTS idx_folder ON recordings(folder_id);
"""

UPDATE_TIMESTAMP_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS recordings_updated_at
AFTER UPDATE ON recordings
BEGIN
    UPDATE recordings SET updated_at = datetime('now') WHERE sco_id = NEW.sco_id;
END;
"""


def get_db_path() -> Path:
    """Resolve DB path from env or default."""
    import os
    return Path(os.getenv("AC_DB_PATH", "./ac_exporter.db"))


def init_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Create the DB and schema if not already present. Returns a connection."""
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # safe for concurrent reads
    conn.executescript(SCHEMA)
    conn.executescript(UPDATE_TIMESTAMP_TRIGGER)
    # Migration: add is_cas column if missing (for existing databases)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(recordings)").fetchall()}
    if "is_cas" not in cols:
        conn.execute("ALTER TABLE recordings ADD COLUMN is_cas INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    return conn


@contextmanager
def get_conn(db_path: Optional[Path] = None):
    """Context manager yielding a connection. Commits on success, rolls back on error."""
    conn = init_db(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Upsert / insert
# ---------------------------------------------------------------------------

def upsert_recording(conn: sqlite3.Connection, recording: dict) -> None:
    """
    Insert a recording or update its metadata if already known.
    Only updates status/download fields if they are explicitly provided.
    Safe to call repeatedly during discovery without overwriting download progress.
    """
    params = dict(recording)
    params["is_cas"] = 1 if params.get("is_cas") else 0
    conn.execute("""
        INSERT INTO recordings (
            sco_id, name, folder_id, folder_path, url_path,
            date_begin, date_end, duration, format, is_cas
        ) VALUES (
            :sco_id, :name, :folder_id, :folder_path, :url_path,
            :date_begin, :date_end, :duration, :format, :is_cas
        )
        ON CONFLICT(sco_id) DO UPDATE SET
            name        = excluded.name,
            folder_id   = excluded.folder_id,
            folder_path = excluded.folder_path,
            url_path    = excluded.url_path,
            date_begin  = excluded.date_begin,
            date_end    = excluded.date_end,
            duration    = excluded.duration,
            format      = excluded.format,
            is_cas      = excluded.is_cas
    """, params)


def update_status(conn: sqlite3.Connection, sco_id: str, status: str,
                  error_message: Optional[str] = None,
                  local_path: Optional[str] = None,
                  bytes_total: Optional[int] = None,
                  bytes_downloaded: Optional[int] = None,
                  conversion_job_id: Optional[str] = None,
                  conversion_status: Optional[str] = None) -> None:
    """Update the status (and optional fields) for a single recording."""
    fields = {"status": status, "sco_id": sco_id}
    set_clauses = ["status = :status", "last_attempt = datetime('now')"]

    if error_message is not None:
        set_clauses.append("error_message = :error_message")
        fields["error_message"] = error_message
    if local_path is not None:
        set_clauses.append("local_path = :local_path")
        fields["local_path"] = local_path
    if bytes_total is not None:
        set_clauses.append("bytes_total = :bytes_total")
        fields["bytes_total"] = bytes_total
    if bytes_downloaded is not None:
        set_clauses.append("bytes_downloaded = :bytes_downloaded")
        fields["bytes_downloaded"] = bytes_downloaded
    if conversion_job_id is not None:
        set_clauses.append("conversion_job_id = :conversion_job_id")
        fields["conversion_job_id"] = conversion_job_id
    if conversion_status is not None:
        set_clauses.append("conversion_status = :conversion_status")
        fields["conversion_status"] = conversion_status

    conn.execute(
        f"UPDATE recordings SET {', '.join(set_clauses)} WHERE sco_id = :sco_id",
        fields
    )


# ---------------------------------------------------------------------------
# Queue management
# ---------------------------------------------------------------------------

def queue_next(conn: sqlite3.Connection, n: int) -> int:
    """
    Mark the next N idle recordings as queued, oldest first (by date_begin).
    Returns the number actually queued.
    """
    rows = conn.execute("""
        SELECT sco_id FROM recordings
        WHERE status = 'idle'
        ORDER BY date_begin ASC NULLS LAST
        LIMIT ?
    """, (n,)).fetchall()

    if not rows:
        return 0

    sco_ids = [r["sco_id"] for r in rows]
    conn.executemany(
        "UPDATE recordings SET status = 'queued' WHERE sco_id = ?",
        [(sid,) for sid in sco_ids]
    )
    return len(sco_ids)


def queue_retry(conn: sqlite3.Connection) -> int:
    """Requeue all failed recordings. Returns count requeued."""
    cursor = conn.execute(
        "UPDATE recordings SET status = 'queued', error_message = NULL WHERE status = 'failed'"
    )
    return cursor.rowcount


def queue_by_sco_ids(conn: sqlite3.Connection, sco_ids: list[str]) -> int:
    """Manually queue specific recordings by SCO-ID. Returns count queued."""
    cursor = conn.executemany(
        "UPDATE recordings SET status = 'queued' WHERE sco_id = ? AND status != 'done'",
        [(sid,) for sid in sco_ids]
    )
    return cursor.rowcount


def dequeue(conn: sqlite3.Connection, sco_id: str) -> None:
    """Return a queued item back to idle (undo queue)."""
    conn.execute(
        "UPDATE recordings SET status = 'idle' WHERE sco_id = ? AND status = 'queued'",
        (sco_id,)
    )


def get_queued(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return all queued recordings ordered by date_begin."""
    return conn.execute("""
        SELECT * FROM recordings
        WHERE status = 'queued'
        ORDER BY date_begin ASC NULLS LAST
    """).fetchall()


def get_converting(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return all recordings currently being converted."""
    return conn.execute(
        "SELECT * FROM recordings WHERE status = 'converting'"
    ).fetchall()


# ---------------------------------------------------------------------------
# Reporting queries
# ---------------------------------------------------------------------------

def status_summary(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return count and total size per status."""
    return conn.execute("""
        SELECT
            status,
            COUNT(*) as count,
            SUM(bytes_total) as total_bytes,
            SUM(bytes_downloaded) as downloaded_bytes
        FROM recordings
        GROUP BY status
        ORDER BY status
    """).fetchall()


def format_summary(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return count per format."""
    return conn.execute("""
        SELECT format, COUNT(*) as count
        FROM recordings
        GROUP BY format
        ORDER BY format
    """).fetchall()


def get_recording(conn: sqlite3.Connection, sco_id: str) -> Optional[sqlite3.Row]:
    """Fetch a single recording by SCO-ID."""
    return conn.execute(
        "SELECT * FROM recordings WHERE sco_id = ?", (sco_id,)
    ).fetchone()


def all_recordings(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return all recordings ordered by date_begin."""
    return conn.execute(
        "SELECT * FROM recordings ORDER BY date_begin ASC NULLS LAST"
    ).fetchall()
