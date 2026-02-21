"""
Adobe Connect XML Web Services API client.

All HTTP calls to AC live here. The rest of the codebase never touches
requests or lxml directly — making this easy to swap for a mock in tests.

AC uses a session cookie (BREEZESESSION) for auth. We manage it explicitly
via the session parameter in every call rather than relying on cookie jars,
which is more reliable across environments.
"""

import logging
import time
from typing import Optional
from urllib.parse import urljoin

import requests
from lxml import etree

logger = logging.getLogger(__name__)

# How long to wait between retries on transient HTTP errors
RETRY_DELAYS = [5, 15, 30]  # seconds

# Recording format detection — based on icon/type fields AC returns
FORMAT_MAP = {
    "archive": "native",   # Connect-native recording
    "mp4":     "mp4",
    "flv":     "flv",
}


class ACError(Exception):
    """Raised when Adobe Connect returns a non-ok status code."""
    def __init__(self, code: str, subcode: Optional[str] = None):
        self.code = code
        self.subcode = subcode
        super().__init__(f"AC API error: code={code} subcode={subcode}")


class ACClient:
    """
    Thin wrapper around the Adobe Connect XML Web Services API.

    Usage:
        client = ACClient(base_url="https://myorg.adobeconnect.com")
        client.login("admin@org.com", "password")
        shortcuts = client.get_shortcuts()
        ...
        client.logout()
    """

    def __init__(self, base_url: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self._http = requests.Session()
        self._http.headers.update({"User-Agent": "ac-exporter/0.1"})

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def login(self, login: str, password: str) -> str:
        """Authenticate and store session. Returns BREEZESESSION token."""
        root = self._call("login", login=login, password=password, _auth=False)
        # Session comes back as a cookie; also grab it from the response header
        # so we can pass it explicitly in subsequent calls (more reliable)
        session = self._http.cookies.get("BREEZESESSION")
        if not session:
            raise ACError("no-session", "BREEZESESSION cookie missing after login")
        self.session_id = session
        logger.info("Logged in to Adobe Connect (session: %s...)", session[:8])
        return session

    def logout(self) -> None:
        """Invalidate the session."""
        if self.session_id:
            try:
                self._call("logout")
            except Exception:
                pass
            self.session_id = None

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def get_shortcuts(self) -> dict:
        """
        Return the SCO-IDs for the main content folders.
        We need 'my-meetings' and 'shared-meetings' to start traversal.
        Returns dict of {type: sco_id}.
        """
        root = self._call("sco-shortcuts")
        shortcuts = {}
        for sco in root.findall(".//sco"):
            t = sco.get("type")
            sco_id = sco.get("sco-id")
            if t and sco_id:
                shortcuts[t] = sco_id
        return shortcuts

    def get_contents(self, folder_sco_id: str) -> list[dict]:
        """
        List immediate children of a folder SCO.
        Returns list of dicts with sco_id, type, name, icon.
        """
        root = self._call("sco-contents", sco_id=folder_sco_id)
        items = []
        for sco in root.findall(".//sco"):
            sco_type = sco.get("type")
            if sco_type not in ("folder", "meeting"):
                continue
            items.append({
                "sco_id":    sco.get("sco-id"),
                "type":      sco_type,
                "icon":      sco.get("icon"),
                "name":      self._text(sco, "name") or self._text(sco, "n") or "",
                "url_path":  self._text(sco, "url-path") or "",
            })
        return items

    def list_recordings(self, sco_id: str) -> list[dict]:
        """
        List all recordings for a given meeting or folder SCO.
        Returns list of recording dicts ready for db.upsert_recording().
        """
        root = self._call("list-recordings", folder_id=sco_id)
        recordings = []
        for sco in root.findall(".//sco"):
            icon = sco.get("icon", "")
            is_cas = self._text(sco, "cas-delivered-recording") == "true"

            if is_cas:
                fmt = "mp4"  # WebRTC/CAS recordings are already MP4
            else:
                fmt = FORMAT_MAP.get(icon, "unknown")
                # If no icon match, try to detect from filename
                filename = self._text(sco, "filename") or ""
                if fmt == "unknown":
                    if filename.endswith(".mp4"):
                        fmt = "mp4"
                    elif filename.endswith(".flv"):
                        fmt = "flv"

            recordings.append({
                "sco_id":      sco.get("sco-id"),
                "name":        self._text(sco, "n") or self._text(sco, "name") or "",
                "folder_id":   sco.get("folder-id"),
                "folder_path": None,   # filled in by caller during traversal
                "url_path":    self._text(sco, "url-path") or "",
                "date_begin":  self._text(sco, "date-begin"),
                "date_end":    self._text(sco, "date-end"),
                "duration":    self._text(sco, "duration"),
                "format":      fmt,
                "is_cas":      is_cas,
            })
        return recordings

    def walk_folders(self, root_sco_id: str, path_prefix: str = "/") -> list[dict]:
        """
        Recursively walk the folder tree from root_sco_id.
        Returns a flat list of all meeting SCOs found, each with folder_path set.
        """
        meetings = []
        contents = self.get_contents(root_sco_id)
        for item in contents:
            item_path = f"{path_prefix}{item['name']}/"
            if item["type"] == "folder":
                meetings.extend(self.walk_folders(item["sco_id"], item_path))
            elif item["type"] in ("meeting",):
                item["folder_path"] = path_prefix
                meetings.append(item)
        return meetings

    # ------------------------------------------------------------------
    # Recording conversion (native → MP4)
    # ------------------------------------------------------------------

    def submit_conversion_job(self, recording_sco_id: str) -> Optional[str]:
        """
        Ask AC to convert a native recording to MP4.
        Returns the job ID, or None if AC doesn't support it for this recording.
        """
        try:
            root = self._call("recording-job-submit",
                              sco_id=recording_sco_id,
                              job_type="mp4")
            job = root.find(".//job")
            return job.get("job-id") if job is not None else None
        except ACError as e:
            logger.warning("Conversion job failed for %s: %s", recording_sco_id, e)
            return None

    def get_conversion_status(self, job_id: str) -> str:
        """
        Poll conversion job status.
        Returns one of: 'pending', 'processing', 'done', 'failed'
        """
        root = self._call("recording-job-status", job_id=job_id)
        job = root.find(".//job")
        if job is None:
            return "failed"
        return job.get("status", "failed").lower()

    # ------------------------------------------------------------------
    # Download helpers
    # ------------------------------------------------------------------

    def get_recording_download_url(self, recording: dict) -> str:
        """
        Construct the download URL for a recording.

        CAS/WebRTC recordings require a signed URL obtained from the player
        page, so they are handled separately via get_cas_download_url().
        Classic recordings use the standard AC download paths.
        """
        if recording.get("is_cas"):
            return self.get_cas_download_url(recording)

        url_path = recording["url_path"].strip("/")
        name = recording["name"]
        fmt = recording["format"]

        if fmt == "mp4":
            return f"{self.base_url}/{url_path}output/{name}.mp4"
        elif fmt == "flv":
            return f"{self.base_url}/{url_path}output/{name}.flv"
        else:
            # Native recordings: download the archive zip
            return f"{self.base_url}/{url_path}?download=zip"

    def get_cas_download_url(self, recording: dict) -> str:
        """
        Get the signed CAS download URL for a WebRTC recording.

        CAS recordings are served from a CDN with time-limited signed URLs.
        The URL is embedded in the recording player page HTML.
        """
        import re
        url_path = recording["url_path"].strip("/")
        player_url = f"{self.base_url}/{url_path}/"

        resp = self._http.get(
            player_url,
            cookies={"BREEZESESSION": self.session_id},
            timeout=self.timeout,
        )
        resp.raise_for_status()

        match = re.search(
            r'(https://[^"\'\s]+/static/recordings/[^"\'\s]+)',
            resp.text,
        )
        if not match:
            raise ACError("no-cas-url", "Could not find CAS download URL in player page")
        return match.group(1)

    def stream_download(self, url: str, dest_path, resume_from: int = 0,
                        chunk_size: int = 1024 * 1024,
                        progress_callback=None) -> int:
        """
        Stream a file download to dest_path (a Path object or file-like).
        Supports resume via Range header.

        progress_callback(bytes_so_far, total_or_none) is called after each chunk.
        Returns total bytes written in this call.
        """
        headers = {}
        if resume_from > 0:
            headers["Range"] = f"bytes={resume_from}-"
            logger.debug("Resuming download from byte %d", resume_from)

        # Append session to URL for auth (skip for external CAS URLs
        # which carry their own signed authentication)
        if url.startswith(self.base_url):
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}session={self.session_id}"

        resp = self._http.get(url, headers=headers, stream=True,
                              timeout=self.timeout)
        resp.raise_for_status()

        total = None
        content_range = resp.headers.get("Content-Range")
        content_length = resp.headers.get("Content-Length")
        if content_length:
            total = int(content_length) + resume_from
        elif content_range:
            # e.g. "bytes 500-999/1000"
            try:
                total = int(content_range.split("/")[-1])
            except ValueError:
                pass

        written = 0
        mode = "ab" if resume_from > 0 else "wb"

        with open(dest_path, mode) as f:
            for chunk in resp.iter_content(chunk_size=chunk_size):
                if chunk:
                    f.write(chunk)
                    written += len(chunk)
                    if progress_callback:
                        progress_callback(resume_from + written, total)

        return written

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _call(self, action: str, _auth: bool = True, **params) -> etree._Element:
        """
        Make an API call, parse XML response, check status.
        Retries on transient HTTP errors.
        """
        url = f"{self.base_url}/api/xml"
        query = {"action": action}
        if _auth and self.session_id:
            query["session"] = self.session_id
        query.update({k.replace("_", "-"): v for k, v in params.items()})

        last_exc = None
        for attempt, delay in enumerate([0] + RETRY_DELAYS):
            if delay:
                logger.debug("Retrying %s in %ds (attempt %d)", action, delay, attempt)
                time.sleep(delay)
            try:
                resp = self._http.get(url, params=query, timeout=self.timeout)
                resp.raise_for_status()
                return self._parse(resp.content)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code < 500:
                    raise   # don't retry 4xx
                last_exc = e
            except requests.RequestException as e:
                last_exc = e
                logger.warning("Request error on %s: %s", action, e)

        raise last_exc

    def _parse(self, xml_bytes: bytes) -> etree._Element:
        """Parse XML response and raise ACError if status != ok."""
        root = etree.fromstring(xml_bytes)
        status = root.find("status")
        if status is None:
            raise ACError("no-status", "Response contained no <status> element")
        code = status.get("code", "")
        if code != "ok":
            subcode = status.get("subcode")
            raise ACError(code, subcode)
        return root

    @staticmethod
    def _text(element, tag: str) -> Optional[str]:
        """Safely get text content of a child element."""
        child = element.find(tag)
        return child.text if child is not None else None
