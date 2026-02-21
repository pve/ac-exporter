"""
Discovery — walks the Adobe Connect folder tree and populates the DB.

Safe to run repeatedly: uses upsert so existing records are updated
with fresh metadata without touching download progress or status.
"""

import logging
from typing import Optional

from .ac_client import ACClient
from .db import upsert_recording

logger = logging.getLogger(__name__)


def run_discovery(client: ACClient, conn, root_sco_id: Optional[str] = None) -> int:
    """
    Walk all meetings in the AC account, list their recordings,
    and upsert everything into the DB.

    If root_sco_id is None, starts from 'shared-meetings' and 'my-meetings'
    shortcuts automatically.

    Returns total number of recordings found.
    """
    if root_sco_id:
        roots = [("custom", root_sco_id, "/")]
    else:
        shortcuts = client.get_shortcuts()
        logger.debug("Account shortcuts: %s", shortcuts)
        roots = []
        for key in ("meetings", "my-meetings", "shared-meetings", "my-content"):
            if key in shortcuts:
                roots.append((key, shortcuts[key], f"/{key}/"))
                logger.info("Found shortcut: %s → SCO %s", key, shortcuts[key])

    if not roots:
        logger.error("No root folders found. Check credentials and account.")
        return 0

    total = 0
    for root_name, root_sco, path_prefix in roots:
        logger.info("Scanning %s ...", root_name)
        count = _scan_folder(client, conn, root_sco, path_prefix)
        logger.info("  Found %d recordings under %s", count, root_name)
        total += count

    conn.commit()
    logger.info("Discovery complete. Total recordings: %d", total)
    return total


def _scan_folder(client: ACClient, conn, folder_sco_id: str,
                 folder_path: str = "/") -> int:
    """
    Recursively scan a folder. Returns count of recordings upserted.
    """
    count = 0

    # First check if this folder itself has recordings (it might be a meeting)
    try:
        recordings = client.list_recordings(folder_sco_id)
        for rec in recordings:
            rec["folder_path"] = folder_path
            upsert_recording(conn, rec)
            count += 1
            logger.debug("  Recording: [%s] %s (%s)", rec["format"], rec["name"], rec["sco_id"])
    except Exception as e:
        logger.debug("No recordings at folder level for SCO %s: %s", folder_sco_id, e)

    # Then recurse into sub-folders and meetings
    try:
        contents = client.get_contents(folder_sco_id)
    except Exception as e:
        logger.warning("Could not list contents of SCO %s: %s", folder_sco_id, e)
        return count

    for item in contents:
        item_path = f"{folder_path}{item['name']}/"
        if item["type"] == "folder":
            count += _scan_folder(client, conn, item["sco_id"], item_path)
        elif item["type"] == "meeting":
            # Get recordings for this meeting
            try:
                recs = client.list_recordings(item["sco_id"])
                for rec in recs:
                    rec["folder_path"] = item_path
                    upsert_recording(conn, rec)
                    count += 1
                    logger.debug("  Recording: [%s] %s (%s)",
                                 rec["format"], rec["name"], rec["sco_id"])
                if recs:
                    logger.info("  %s: %d recording(s)", item["name"], len(recs))
            except Exception as e:
                logger.warning("Could not list recordings for meeting %s (%s): %s",
                               item["name"], item["sco_id"], e)

    return count
