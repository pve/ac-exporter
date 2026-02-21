"""
Unit tests for queue management and DB state transitions.
Uses an in-memory SQLite DB — no AC account or network needed.
"""

import sqlite3
import pytest
from pathlib import Path

from ac_exporter.db import (
    init_db,
    upsert_recording,
    update_status,
    queue_next,
    queue_retry,
    queue_by_sco_ids,
    status_summary,
    get_queued,
    Status,
)


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------

@pytest.fixture
def conn():
    """Fresh in-memory DB for each test."""
    c = init_db(Path(":memory:"))
    yield c
    c.close()


def _make_recording(sco_id: str, name: str = None, fmt: str = "mp4",
                    date_begin: str = "2024-01-01T10:00:00") -> dict:
    return {
        "sco_id":      sco_id,
        "name":        name or f"Recording {sco_id}",
        "folder_id":   "100",
        "folder_path": "/my-meetings/",
        "url_path":    f"/p{sco_id}/",
        "date_begin":  date_begin,
        "date_end":    None,
        "duration":    "00:30:00",
        "format":      fmt,
    }


def _populate(conn, n: int = 5) -> list[str]:
    """Insert n idle recordings, return their sco_ids."""
    sco_ids = [str(1000 + i) for i in range(n)]
    for i, sco_id in enumerate(sco_ids):
        rec = _make_recording(sco_id, date_begin=f"2024-01-{i+1:02d}T10:00:00")
        upsert_recording(conn, rec)
    conn.commit()
    return sco_ids


# ------------------------------------------------------------------
# Upsert tests
# ------------------------------------------------------------------

class TestUpsert:
    def test_insert_new_recording(self, conn):
        upsert_recording(conn, _make_recording("999"))
        conn.commit()
        row = conn.execute("SELECT * FROM recordings WHERE sco_id='999'").fetchone()
        assert row is not None
        assert row["name"] == "Recording 999"
        assert row["status"] == Status.IDLE

    def test_upsert_does_not_overwrite_status(self, conn):
        upsert_recording(conn, _make_recording("999"))
        update_status(conn, "999", Status.DONE)
        conn.commit()
        # Re-upsert (as discovery would do)
        upsert_recording(conn, _make_recording("999", name="Updated Name"))
        conn.commit()
        row = conn.execute("SELECT * FROM recordings WHERE sco_id='999'").fetchone()
        assert row["status"] == Status.DONE   # not overwritten
        assert row["name"] == "Updated Name"  # metadata updated

    def test_upsert_updates_metadata(self, conn):
        upsert_recording(conn, _make_recording("999", fmt="native"))
        upsert_recording(conn, _make_recording("999", fmt="mp4"))
        conn.commit()
        row = conn.execute("SELECT * FROM recordings WHERE sco_id='999'").fetchone()
        assert row["format"] == "mp4"


# ------------------------------------------------------------------
# Queue tests
# ------------------------------------------------------------------

class TestQueueNext:
    def test_queues_correct_number(self, conn):
        _populate(conn, 10)
        queued = queue_next(conn, 3)
        assert queued == 3
        rows = get_queued(conn)
        assert len(rows) == 3

    def test_queues_oldest_first(self, conn):
        _populate(conn, 5)
        queue_next(conn, 2)
        rows = get_queued(conn)
        # Should be 1000 and 1001 (oldest dates)
        assert rows[0]["sco_id"] == "1000"
        assert rows[1]["sco_id"] == "1001"

    def test_queue_next_skips_non_idle(self, conn):
        sco_ids = _populate(conn, 3)
        update_status(conn, sco_ids[0], Status.DONE)
        conn.commit()
        queued = queue_next(conn, 3)
        assert queued == 2   # only 2 idle remain

    def test_queue_next_returns_zero_when_empty(self, conn):
        count = queue_next(conn, 5)
        assert count == 0

    def test_queue_next_does_not_exceed_available(self, conn):
        _populate(conn, 2)
        queued = queue_next(conn, 100)
        assert queued == 2


class TestQueueRetry:
    def test_requeues_failed(self, conn):
        sco_ids = _populate(conn, 3)
        update_status(conn, sco_ids[0], Status.FAILED, error_message="timeout")
        update_status(conn, sco_ids[1], Status.FAILED, error_message="404")
        conn.commit()
        count = queue_retry(conn)
        assert count == 2
        rows = get_queued(conn)
        assert len(rows) == 2

    def test_retry_clears_error_message(self, conn):
        sco_ids = _populate(conn, 1)
        update_status(conn, sco_ids[0], Status.FAILED, error_message="some error")
        conn.commit()
        queue_retry(conn)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM recordings WHERE sco_id=?", (sco_ids[0],)
        ).fetchone()
        assert row["error_message"] is None

    def test_retry_does_not_requeue_done(self, conn):
        sco_ids = _populate(conn, 2)
        update_status(conn, sco_ids[0], Status.DONE)
        update_status(conn, sco_ids[1], Status.FAILED)
        conn.commit()
        count = queue_retry(conn)
        assert count == 1


class TestQueueByIds:
    def test_queues_specific_ids(self, conn):
        sco_ids = _populate(conn, 5)
        count = queue_by_sco_ids(conn, [sco_ids[2], sco_ids[4]])
        assert count == 2
        queued = get_queued(conn)
        queued_ids = {r["sco_id"] for r in queued}
        assert sco_ids[2] in queued_ids
        assert sco_ids[4] in queued_ids

    def test_does_not_requeue_done(self, conn):
        sco_ids = _populate(conn, 2)
        update_status(conn, sco_ids[0], Status.DONE)
        conn.commit()
        count = queue_by_sco_ids(conn, [sco_ids[0]])
        assert count == 0


# ------------------------------------------------------------------
# Status update tests
# ------------------------------------------------------------------

class TestUpdateStatus:
    def test_update_to_downloading_sets_local_path(self, conn):
        _populate(conn, 1)
        update_status(conn, "1000", Status.DOWNLOADING,
                      local_path="/downloads/test.mp4",
                      bytes_downloaded=0)
        conn.commit()
        row = conn.execute("SELECT * FROM recordings WHERE sco_id='1000'").fetchone()
        assert row["status"] == Status.DOWNLOADING
        assert row["local_path"] == "/downloads/test.mp4"

    def test_update_progress(self, conn):
        _populate(conn, 1)
        update_status(conn, "1000", Status.DOWNLOADING,
                      bytes_total=100_000_000,
                      bytes_downloaded=50_000_000)
        conn.commit()
        row = conn.execute("SELECT * FROM recordings WHERE sco_id='1000'").fetchone()
        assert row["bytes_total"] == 100_000_000
        assert row["bytes_downloaded"] == 50_000_000

    def test_failed_preserves_partial_bytes(self, conn):
        _populate(conn, 1)
        update_status(conn, "1000", Status.DOWNLOADING,
                      bytes_downloaded=25_000_000, bytes_total=100_000_000)
        update_status(conn, "1000", Status.FAILED,
                      error_message="connection reset",
                      bytes_downloaded=25_000_000)
        conn.commit()
        row = conn.execute("SELECT * FROM recordings WHERE sco_id='1000'").fetchone()
        assert row["status"] == Status.FAILED
        assert row["bytes_downloaded"] == 25_000_000
        assert row["error_message"] == "connection reset"


# ------------------------------------------------------------------
# Summary tests
# ------------------------------------------------------------------

class TestStatusSummary:
    def test_summary_groups_correctly(self, conn):
        sco_ids = _populate(conn, 4)
        update_status(conn, sco_ids[0], Status.DONE,
                      bytes_total=100, bytes_downloaded=100)
        update_status(conn, sco_ids[1], Status.DONE,
                      bytes_total=200, bytes_downloaded=200)
        update_status(conn, sco_ids[2], Status.FAILED)
        # sco_ids[3] stays idle
        conn.commit()

        summary = {row["status"]: row for row in status_summary(conn)}
        assert summary[Status.DONE]["count"] == 2
        assert summary[Status.DONE]["total_bytes"] == 300
        assert summary[Status.FAILED]["count"] == 1
        assert summary[Status.IDLE]["count"] == 1
