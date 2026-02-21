"""
CLI entry point for ac-exporter.

Commands:
    discover    Walk AC folder tree, populate DB with all recordings
    report      Print status summary table
    queue       Manage the download queue
    convert     Submit conversion jobs for native/FLV recordings
    download    Download all queued recordings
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
# convert
# ------------------------------------------------------------------

@cli.command()
@click.option("--poll-interval", default=30, show_default=True,
              help="Seconds between job status polls.")
@click.option("--formats", default="native,flv",
              help="Comma-separated list of formats to convert (default: native,flv).")
def convert(poll_interval, formats):
    """
    Submit conversion jobs for queued non-MP4 recordings,
    then poll until complete. Marks converted recordings as 'ready'.
    """
    import time
    from .db import get_queued, get_converting, update_status, Status, init_db, get_db_path

    target_formats = [f.strip() for f in formats.split(",")]
    db_path = get_db_path()
    conn = init_db(db_path)
    client = _get_client()

    try:
        # Submit jobs for queued non-MP4 items
        queued = get_queued(conn)
        to_convert = [r for r in queued if r["format"] in target_formats]

        if not to_convert:
            click.echo("No queued recordings need conversion.")
        else:
            click.echo(f"Submitting {len(to_convert)} conversion job(s)...")
            for rec in to_convert:
                job_id = client.submit_conversion_job(rec["sco_id"])
                if job_id:
                    update_status(conn, rec["sco_id"], Status.CONVERTING,
                                  conversion_job_id=job_id,
                                  conversion_status="pending")
                    click.echo(f"  Submitted job {job_id} for: {rec['name']}")
                else:
                    update_status(conn, rec["sco_id"], Status.FAILED,
                                  error_message="Could not submit conversion job")
                    click.echo(f"  ✗ Could not submit job for: {rec['name']}")
            conn.commit()

        # Poll until all converting jobs are done
        while True:
            converting = get_converting(conn)
            if not converting:
                break

            click.echo(f"\nPolling {len(converting)} job(s)...")
            all_done = True
            for rec in converting:
                job_id = rec["conversion_job_id"]
                status = client.get_conversion_status(job_id)
                click.echo(f"  Job {job_id} ({rec['name']}): {status}")

                if status == "done":
                    update_status(conn, rec["sco_id"], Status.QUEUED,
                                  conversion_status="done",
                                  format="mp4")  # now downloadable as MP4
                elif status == "failed":
                    update_status(conn, rec["sco_id"], Status.FAILED,
                                  conversion_status="failed",
                                  error_message="Conversion job failed on AC server")
                else:
                    all_done = False  # still pending/processing

            conn.commit()
            if all_done:
                break
            click.echo(f"Waiting {poll_interval}s...")
            time.sleep(poll_interval)

        click.echo("\n✓ Conversion phase complete.")

    finally:
        client.logout()
        conn.close()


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
