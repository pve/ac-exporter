"""
CLI entry point for ac-exporter.

Commands:
    discover    Walk AC folder tree, populate DB with all recordings
    report      Print status summary table
    queue       Manage the download queue
    download    Download all queued recordings
    check       Verify integrity of downloaded files
"""

import logging
import os
import sys
from pathlib import Path

import click
from dotenv import load_dotenv

load_dotenv()

# Configure logging before anything else
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def _get_client():
    """Build and authenticate an ACClient from environment variables."""
    from .ac_client import ACClient

    url = os.getenv("AC_URL")
    login = os.getenv("AC_LOGIN")
    password = os.getenv("AC_PASSWORD")

    if not all([url, login, password]):
        click.echo("Error: AC_URL, AC_LOGIN and AC_PASSWORD must be set in .env", err=True)
        sys.exit(1)

    client = ACClient(base_url=url)
    click.echo(f"Connecting to {url} ...")
    client.login(login, password)
    click.echo("Authenticated.")
    return client


def _get_db_conn():
    from .db import get_conn, get_db_path
    path = get_db_path()
    click.echo(f"Database: {path.resolve()}")
    return get_conn(path)


# ------------------------------------------------------------------
# CLI group
# ------------------------------------------------------------------

@click.group()
@click.option("--debug", is_flag=True, help="Enable debug logging.")
def cli(debug):
    """Adobe Connect recording exporter."""
    if debug:
        logging.getLogger().setLevel(logging.DEBUG)


# ------------------------------------------------------------------
# discover
# ------------------------------------------------------------------

@cli.command()
@click.option("--sco-id", default=None,
              help="Start traversal from a specific SCO-ID instead of account root.")
def discover(sco_id):
    """
    Walk the Adobe Connect folder tree and populate the database
    with all recordings found. Safe to run repeatedly.
    """
    from .discovery import run_discovery
    from .db import init_db, get_db_path

    db_path = get_db_path()
    conn = init_db(db_path)

    client = _get_client()
    try:
        total = run_discovery(client, conn, root_sco_id=sco_id)
        click.echo(f"\n✓ Discovery complete. {total} recording(s) in database.")
    finally:
        client.logout()
        conn.close()


# ------------------------------------------------------------------
# report
# ------------------------------------------------------------------

@cli.command()
def report():
    """Print a status and format summary of all recordings in the database."""
    from .db import init_db, get_db_path, status_summary, format_summary
    from .downloader import _human_size

    db_path = get_db_path()
    if not db_path.exists():
        click.echo("No database found. Run 'discover' first.")
        return

    conn = init_db(db_path)
    try:
        click.echo("\n── Status summary ──────────────────────────────────")
        click.echo(f"{'Status':<15} {'Count':>6}  {'Total size':>12}  {'Downloaded':>12}")
        click.echo("-" * 52)

        grand_total = grand_downloaded = 0
        for row in status_summary(conn):
            total_b = row["total_bytes"] or 0
            dl_b = row["downloaded_bytes"] or 0
            grand_total += total_b
            grand_downloaded += dl_b
            click.echo(
                f"{row['status']:<15} {row['count']:>6}  "
                f"{_human_size(total_b):>12}  {_human_size(dl_b):>12}"
            )

        click.echo("-" * 52)
        click.echo(f"{'TOTAL':<15} {'':>6}  {_human_size(grand_total):>12}  "
                   f"{_human_size(grand_downloaded):>12}")

        click.echo("\n── Format summary ──────────────────────────────────")
        for row in format_summary(conn):
            click.echo(f"  {row['format']:<12} {row['count']} recording(s)")

    finally:
        conn.close()


# ------------------------------------------------------------------
# queue
# ------------------------------------------------------------------

@cli.group()
def queue():
    """Manage the download queue."""


@queue.command("next")
@click.argument("n", type=int)
def queue_next(n):
    """Mark the next N idle recordings as queued (oldest first)."""
    from .db import init_db, get_db_path, queue_next as db_queue_next

    with _get_db_conn() as conn:
        queued = db_queue_next(conn, n)
        click.echo(f"✓ Queued {queued} recording(s).")


@queue.command("retry")
def queue_retry():
    """Requeue all failed recordings."""
    from .db import init_db, get_db_path, queue_retry as db_queue_retry

    with _get_db_conn() as conn:
        count = db_queue_retry(conn)
        click.echo(f"✓ Requeued {count} failed recording(s).")


@queue.command("add")
@click.argument("sco_ids", nargs=-1, required=True)
def queue_add(sco_ids):
    """Manually queue specific recordings by SCO-ID."""
    from .db import queue_by_sco_ids

    with _get_db_conn() as conn:
        count = queue_by_sco_ids(conn, list(sco_ids))
        click.echo(f"✓ Queued {count} recording(s).")


@queue.command("recover")
def queue_recover():
    """Requeue any recordings stuck in 'downloading' state (e.g. after a crash)."""
    with _get_db_conn() as conn:
        cursor = conn.execute(
            "UPDATE recordings SET status = 'queued' WHERE status = 'downloading'"
        )
        click.echo(f"✓ Recovered {cursor.rowcount} stuck download(s).")


@queue.command("clear")
@click.confirmation_option(prompt="Reset all queued items back to idle?")
def queue_clear():
    """Return all queued (not downloading/done) items back to idle."""
    from .db import init_db, get_db_path

    with _get_db_conn() as conn:
        cursor = conn.execute(
            "UPDATE recordings SET status = 'idle' WHERE status = 'queued'"
        )
        click.echo(f"✓ Cleared {cursor.rowcount} item(s) from queue.")


@queue.command("list")
def queue_list():
    """Show what is currently queued."""
    from .db import get_queued

    with _get_db_conn() as conn:
        rows = get_queued(conn)
        if not rows:
            click.echo("Queue is empty.")
            return
        click.echo(f"\n{'SCO-ID':<12} {'Format':<8} {'Duration':<12} {'Name'}")
        click.echo("-" * 70)
        for r in rows:
            click.echo(
                f"{r['sco_id']:<12} {r['format']:<8} "
                f"{(r['duration'] or '?'):<12} {r['name']}"
            )
        click.echo(f"\nTotal queued: {len(rows)}")


# ------------------------------------------------------------------
# download
# ------------------------------------------------------------------

@cli.command()
@click.option("--dry-run", is_flag=True,
              help="Show what would be downloaded without actually downloading.")
@click.option("--download-dir", default=None,
              help="Override download directory (default: AC_DOWNLOAD_DIR or ./downloads).")
def download(dry_run, download_dir):
    """
    Download all queued recordings.
    Run 'queue next N' first to populate the queue.
    Safe to interrupt and resume — partial files are picked up automatically.
    """
    from .db import get_queued, init_db, get_db_path
    from .downloader import run_downloads

    dest = Path(download_dir or os.getenv("AC_DOWNLOAD_DIR", "./downloads"))
    db_path = get_db_path()
    conn = init_db(db_path)

    queued = get_queued(conn)
    if not queued:
        click.echo("Queue is empty. Use 'queue next N' to add recordings.")
        conn.close()
        return

    click.echo(f"\n{len(queued)} recording(s) queued. Destination: {dest.resolve()}")
    if dry_run:
        click.echo("[DRY RUN mode — no files will be downloaded]")

    client = _get_client()
    try:
        success, failure = run_downloads(client, queued, dest, conn, dry_run=dry_run)
        click.echo(f"\n✓ Done: {success} succeeded, {failure} failed.")
        if failure:
            click.echo("  Run 'queue retry' then 'download' to retry failed items.")
    finally:
        client.logout()
        conn.close()


# ------------------------------------------------------------------
# check
# ------------------------------------------------------------------

@cli.command()
def check():
    """
    Verify integrity of all downloaded recordings.

    For native ZIPs: checks the archive is valid and reports whether it
    contains audio streams (cameraVoip_*.flv, *.mp3) and chat files (ftchat*.flv).
    For MP4s: checks the file exists and is non-empty.
    """
    import zipfile
    from .db import init_db, get_db_path, all_recordings

    db_path = get_db_path()
    if not db_path.exists():
        click.echo("No database found. Run 'discover' first.")
        return

    conn = init_db(db_path)
    rows = [r for r in all_recordings(conn) if r["status"] == "done"]
    conn.close()

    if not rows:
        click.echo("No completed downloads to check.")
        return

    counts = {"ok": 0, "missing": 0, "corrupt": 0, "empty_zip": 0}
    issues = []

    for rec in rows:
        name = rec["name"]
        path = rec["local_path"]
        fmt = rec["format"]

        if not path or not Path(path).exists():
            counts["missing"] += 1
            issues.append(("MISSING", fmt, name, "file not found on disk"))
            continue

        p = Path(path)

        if fmt == "mp4":
            if p.stat().st_size == 0:
                counts["corrupt"] += 1
                issues.append(("EMPTY", fmt, name, "0-byte file"))
            else:
                counts["ok"] += 1

        elif fmt in ("native", "flv"):
            try:
                with zipfile.ZipFile(p) as zf:
                    bad = zf.testzip()
                    if bad:
                        counts["corrupt"] += 1
                        issues.append(("CORRUPT", fmt, name, f"bad CRC on {bad}"))
                        continue

                    names = zf.namelist()
                    audio = [n for n in names if
                             (n.startswith("cameraVoip") and n.endswith(".flv"))
                             or n.endswith(".mp3")]
                    chat  = [n for n in names if n.startswith("ftchat")]

                    if not names:
                        counts["empty_zip"] += 1
                        issues.append(("EMPTY", fmt, name,
                                       "ZIP is empty (recording purged from AC)"))
                    else:
                        counts["ok"] += 1
                        if not audio:
                            issues.append(("NO-AUDIO", fmt, name,
                                           f"{len(names)} files but no audio streams"))
            except zipfile.BadZipFile:
                counts["corrupt"] += 1
                issues.append(("CORRUPT", fmt, name, "not a valid ZIP"))

    total = len(rows)
    click.echo(f"\n── Check results ({total} done recordings) ─────────────")
    click.echo(f"  OK          {counts['ok']}")
    click.echo(f"  Missing     {counts['missing']}")
    click.echo(f"  Corrupt     {counts['corrupt']}")
    click.echo(f"  Empty ZIP   {counts['empty_zip']}")

    if issues:
        click.echo(f"\n── Issues ──────────────────────────────────────────")
        click.echo(f"{'Status':<10} {'Fmt':<8} {'Note':<30} Name")
        click.echo("-" * 80)
        for status, fmt, name, note in issues:
            click.echo(f"{status:<10} {fmt:<8} {note:<30} {name[:60]}")


# ------------------------------------------------------------------
# export
# ------------------------------------------------------------------

@cli.command()
@click.option("--output", default="recordings.csv", show_default=True,
              help="Output CSV filename.")
def export(output):
    """Export full recording inventory to a CSV file."""
    import csv
    from .db import init_db, get_db_path, all_recordings

    db_path = get_db_path()
    if not db_path.exists():
        click.echo("No database found. Run 'discover' first.")
        return

    conn = init_db(db_path)
    rows = all_recordings(conn)
    conn.close()

    if not rows:
        click.echo("No recordings in database.")
        return

    fields = ["sco_id", "name", "folder_path", "format", "duration",
              "date_begin", "status", "local_path", "bytes_total", "error_message"]

    with open(output, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows([dict(r) for r in rows])

    click.echo(f"✓ Exported {len(rows)} recording(s) to {output}")


if __name__ == "__main__":
    cli()
