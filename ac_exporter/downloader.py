"""
Downloader — handles the actual file retrieval.

Supports:
- Chunked streaming downloads
- Resume from partial files
- Per-file progress tracking written back to DB
- Graceful handling of interruptions (status stays 'downloading', resumes next run)
"""

import logging
import time
from pathlib import Path
from typing import Optional

from .ac_client import ACClient
from .db import Status, update_status

logger = logging.getLogger(__name__)

# How often to flush progress to DB during a download (in bytes)
PROGRESS_FLUSH_INTERVAL = 10 * 1024 * 1024  # 10 MB


def download_recording(
    client: ACClient,
    recording: dict,
    download_dir: Path,
    conn,
    dry_run: bool = False,
) -> bool:
    """
    Download a single recording to download_dir.

    recording: a sqlite3.Row or dict with sco_id, name, format, url_path, local_path, bytes_downloaded
    conn: open DB connection
    Returns True on success, False on failure.
    """
    sco_id = recording["sco_id"]
    name = sanitize_filename(recording["name"])
    fmt = recording["format"]
    ext = _ext_for_format(fmt)
    dest = download_dir / f"{name}_{sco_id}{ext}"

    # How many bytes do we already have on disk?
    # CAS recordings use short-lived signed URLs that don't support Range,
    # so we always start fresh for those.
    is_cas = recording["is_cas"] if "is_cas" in recording.keys() else False
    resume_from = 0
    if dest.exists():
        if is_cas:
            dest.unlink()
            logger.info("Removing partial CAS file %s (resume not supported)", name)
        else:
            resume_from = dest.stat().st_size
            if resume_from > 0:
                logger.info("Resuming %s from byte %d", name, resume_from)

    try:
        url = client.get_recording_download_url(dict(recording))
    except Exception as e:
        logger.error("✗ Failed to get download URL: %s — %s", name, e)
        update_status(conn, sco_id, Status.FAILED, error_message=str(e))
        conn.commit()
        return False

    logger.info("Downloading [%s] %s → %s", fmt.upper(), name, dest.name)

    if dry_run:
        logger.info("[DRY RUN] would download %s", url)
        return True

    # Mark as downloading
    update_status(conn, sco_id, Status.DOWNLOADING,
                  local_path=str(dest),
                  bytes_downloaded=resume_from)
    conn.commit()

    _last_flush = [resume_from]  # mutable for closure

    def on_progress(bytes_so_far: int, total: Optional[int]) -> None:
        if bytes_so_far - _last_flush[0] >= PROGRESS_FLUSH_INTERVAL:
            update_status(conn, sco_id, Status.DOWNLOADING,
                          bytes_total=total,
                          bytes_downloaded=bytes_so_far)
            conn.commit()
            _last_flush[0] = bytes_so_far
            pct = f"{bytes_so_far/total*100:.1f}%" if total else f"{bytes_so_far//1024//1024}MB"
            logger.info("  %s: %s", name, pct)

    try:
        download_dir.mkdir(parents=True, exist_ok=True)
        written = client.stream_download(
            url=url,
            dest_path=dest,
            resume_from=resume_from,
            progress_callback=on_progress,
        )
        final_size = resume_from + written
        update_status(conn, sco_id, Status.DONE,
                      local_path=str(dest),
                      bytes_total=final_size,
                      bytes_downloaded=final_size)
        conn.commit()
        logger.info("✓ Done: %s (%s)", name, _human_size(final_size))
        return True

    except Exception as e:
        logger.error("✗ Failed: %s — %s", name, e)
        # Leave partial file on disk for resume
        partial_size = dest.stat().st_size if dest.exists() else resume_from
        update_status(conn, sco_id, Status.FAILED,
                      error_message=str(e),
                      bytes_downloaded=partial_size)
        conn.commit()
        return False


def run_downloads(client: ACClient, queued: list, download_dir: Path,
                  conn, dry_run: bool = False) -> tuple[int, int]:
    """
    Download all queued recordings.
    Returns (success_count, failure_count).
    """
    success = failure = 0
    total = len(queued)

    for i, recording in enumerate(queued, 1):
        logger.info("[%d/%d] %s", i, total, recording["name"])
        ok = download_recording(client, recording, download_dir, conn, dry_run)
        if ok:
            success += 1
        else:
            failure += 1
        # Brief pause between files to be kind to the server
        if i < total:
            time.sleep(1)

    return success, failure


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def sanitize_filename(name: str) -> str:
    """Remove characters that are unsafe in filenames."""
    unsafe = r'\/:*?"<>|'
    for ch in unsafe:
        name = name.replace(ch, "_")
    return name.strip().strip(".")[:200]  # max 200 chars


def _ext_for_format(fmt: str) -> str:
    return {
        "mp4":    ".mp4",
        "flv":    ".flv",
        "native": ".zip",
    }.get(fmt, ".bin")


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"
