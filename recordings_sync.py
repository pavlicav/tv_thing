"""Archive recordings to the primary node and read its library from a second node.

A second node (viviserv2) records and finalizes locally so WAN packet loss or a primary
restart never interrupts or corrupts a tape. Once finalized, ``PrimaryLibrary`` streams
each finished file in resumable, SHA-256-verified chunks to the primary's
``POST /api/v1/recordings/upload`` endpoint and deletes the local copy only after the
primary confirms it is safely filed on its disk.

Meanwhile, a background poller reads ``GET /api/v1/recordings?local=1`` from the primary
so the second node's VCR page never blocks on the WAN (INVARIANTS.md), yet shows the full
shared library (plus any local tape still uploading). Playback and erase forward to the
primary over its public ``:8080`` front door.
"""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

import recorder

# 4 MiB chunks stay well below Apache's 1 GiB LimitRequestBody and recover quickly on a
# lossy residential link without adding significant per-request overhead.
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024
PROXY_CHUNK_BYTES = 256 * 1024
PROXY_RESPONSE_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Accept-Ranges",
    "Content-Range",
    "Content-Disposition",
    "Cache-Control",
)


class PrimaryUnavailable(OSError):
    """The primary node did not answer."""


def file_sha256(path, chunk_size=1 << 20):
    """Streaming SHA-256 hex digest of ``path``."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class PrimaryLibrary:
    """Client for the primary node's recordings archive and library.

    ``base_url``: the primary's front door (e.g. ``http://100.68.34.34:8080``).
    ``recordings_dir``: callable returning this node's local staging Path (or a Path).
    """

    def __init__(self, base_url, recordings_dir, *,
                 chunk_bytes=DEFAULT_CHUNK_BYTES,
                 library_interval=20.0,
                 library_retry=10.0,
                 library_max_age=90.0,
                 upload_interval=30.0,
                 upload_retry=20.0,
                 timeout=6.0,
                 upload_timeout=60.0,
                 proxy_timeout=15.0,
                 on_uploaded=None,
                 clock=time.monotonic,
                 opener=urlopen):
        self.base_url = base_url.rstrip("/")
        self._recordings_dir = recordings_dir if callable(recordings_dir) else (lambda: Path(recordings_dir))
        self.chunk_bytes = chunk_bytes
        self.library_interval = library_interval
        self.library_retry = library_retry
        self.library_max_age = library_max_age
        self.upload_interval = upload_interval
        self.upload_retry = upload_retry
        self.timeout = timeout
        self.upload_timeout = upload_timeout
        self.proxy_timeout = proxy_timeout
        self.on_uploaded = on_uploaded
        self.clock = clock
        self.opener = opener

        self._lock = threading.Lock()
        self._library = []
        self._storage = None
        self._at = None
        self.last_error = None

        self._uploading = None      # {"name": str, "sent": int, "total": int}
        self._upload_error = None
        self._cancelled = set()     # local filenames erased while uploading

        self._library_wakeup = threading.Event()
        self._upload_wakeup = threading.Event()
        self._stopping = threading.Event()

    def _dir(self):
        return Path(self._recordings_dir())

    # -- JSON transport -----------------------------------------------------------------------
    def _request_json(self, method, path, body=None, timeout=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with self.opener(request, timeout=timeout or self.timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            if exc.code in (502, 503, 504) and not isinstance(payload.get("error"), dict):
                raise PrimaryUnavailable(f"the primary answered {exc.code}") from None
            return exc.code, payload
        except (URLError, TimeoutError, ConnectionError, http.client.HTTPException,
                OSError, ValueError) as exc:
            raise PrimaryUnavailable(f"the primary did not answer: {exc}") from None

    def _post_bytes(self, path, data, timeout=None):
        request = Request(
            self.base_url + path,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
            },
        )
        try:
            with self.opener(request, timeout=timeout or self.upload_timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            if exc.code in (502, 503, 504) and not isinstance(payload.get("error"), dict):
                raise PrimaryUnavailable(f"the primary answered {exc.code}") from None
            return exc.code, payload
        except (URLError, TimeoutError, ConnectionError, http.client.HTTPException,
                OSError, ValueError) as exc:
            raise PrimaryUnavailable(f"the primary did not answer: {exc}") from None

    # -- library cache ------------------------------------------------------------------------
    def refresh_library(self):
        """Read the primary's own recordings library once. Returns whether it answered."""
        try:
            status, payload = self._request_json("GET", "/api/v1/recordings?local=1")
            if status != 200 or not isinstance(payload.get("library"), list):
                raise PrimaryUnavailable(f"the primary answered {status} without its library")
        except PrimaryUnavailable as exc:
            with self._lock:
                self.last_error = str(exc)
            return False
        with self._lock:
            self._library = payload["library"]
            self._storage = payload.get("storage") if isinstance(payload.get("storage"), dict) else None
            self._at = self.clock()
            self.last_error = None
        return True

    @property
    def reachable(self):
        with self._lock:
            return self._at is not None and self.clock() - self._at < self.library_max_age

    def merged_library(self, local_entries):
        """Primary's library plus any local finished recordings still waiting to upload."""
        with self._lock:
            remote = copy.deepcopy(self._library)
            uploading = dict(self._uploading) if self._uploading else None
        remote_names = {entry.get("name") for entry in remote if isinstance(entry, dict)}
        combined = list(remote)
        for entry in local_entries:
            if entry["name"] in remote_names:
                continue
            item = dict(entry, uploading=True)
            if uploading and uploading["name"] == entry["name"] and uploading["total"] > 0:
                item["upload_progress"] = round(
                    min(1.0, uploading["sent"] / uploading["total"]), 3
                )
            combined.append(item)
        combined.sort(key=lambda entry: entry.get("modified") or 0, reverse=True)
        return combined

    def merged_storage(self, local_storage, pending_count=0):
        """Combine local staging readiness with the primary archive's free space and folder."""
        with self._lock:
            remote = copy.deepcopy(self._storage)
            at = self._at
            last_error = self.last_error
            upload_error = self._upload_error
        fresh = at is not None and self.clock() - at < self.library_max_age
        result = dict(local_storage)
        result["local_directory"] = local_storage["directory"]
        result["local_free_bytes"] = local_storage["free_bytes"]
        result["remote"] = True
        result["primary_url"] = self.base_url
        result["primary_reachable"] = fresh
        result["pending_uploads"] = pending_count
        if last_error and not fresh:
            result["primary_error"] = last_error
        if upload_error:
            result["upload_error"] = upload_error
        if remote:
            if remote.get("directory"):
                result["directory"] = remote["directory"]
            if remote.get("free_bytes") is not None:
                result["free_bytes"] = remote["free_bytes"]
        return result

    # -- upload -------------------------------------------------------------------------------
    def cancel_upload(self, name):
        """Mark a local recording as erased so an in-flight upload stops and cleans up."""
        with self._lock:
            self._cancelled.add(name)
        try:
            self._request_json("POST", "/api/v1/recordings/upload/abort", {"name": name},
                               timeout=self.timeout)
        except PrimaryUnavailable:
            pass

    def _is_cancelled(self, name, path):
        with self._lock:
            if name in self._cancelled:
                return True
        return not path.is_file()

    def upload_file(self, path):
        """Stream one local finished recording to the primary in resumable chunks.

        Returns the stored remote filename on success, ``None`` if cancelled/missing, or
        raises ``PrimaryUnavailable`` / ``OSError`` on failure so the caller retries later.
        """
        path = Path(path)
        name = path.name
        if not recorder.valid_library_name(name) or not path.is_file():
            return None
        with self._lock:
            self._cancelled.discard(name)
        try:
            stat = path.stat()
        except OSError:
            return None
        total = stat.st_size
        mtime = int(stat.st_mtime)
        if total <= 0:
            return None

        digest = file_sha256(path)
        if self._is_cancelled(name, path):
            return None

        # Ask where to resume (or whether the exact file is already archived).
        query = urlencode({"name": name, "sha256": digest, "total": total})
        status, info = self._request_json("GET", f"/api/v1/recordings/upload?{query}")
        if status != 200 or not info.get("ok"):
            raise PrimaryUnavailable(f"upload probe answered {status}: {info}")
        if info.get("complete"):
            stored = info.get("name") or name
            self._finish_local_upload(path, name, stored, total)
            return stored

        offset = int(info.get("offset") or 0)
        if offset < 0 or offset > total:
            offset = 0

        with self._lock:
            self._uploading = {"name": name, "sent": offset, "total": total}
        try:
            with open(path, "rb") as handle:
                while True:
                    if self._is_cancelled(name, path):
                        try:
                            self._request_json("POST", "/api/v1/recordings/upload/abort",
                                               {"name": name}, timeout=self.timeout)
                        except PrimaryUnavailable:
                            pass
                        return None
                    handle.seek(offset)
                    chunk = handle.read(self.chunk_bytes)
                    is_final = (offset + len(chunk)) >= total
                    params = {
                        "name": name,
                        "offset": offset,
                        "total": total,
                        "mtime": mtime,
                        "final": "1" if is_final else "0",
                    }
                    if is_final:
                        params["sha256"] = digest
                    url_path = "/api/v1/recordings/upload?" + urlencode(params)
                    code, reply = self._post_bytes(url_path, chunk)
                    if code == 409 and isinstance(reply.get("offset"), int):
                        # Server's partial file is at a different offset (e.g. reset or
                        # earlier chunk already landed); align and keep going.
                        new_offset = reply["offset"]
                        if 0 <= new_offset <= total and new_offset != offset:
                            offset = new_offset
                            with self._lock:
                                self._uploading = {"name": name, "sent": offset, "total": total}
                            continue
                    if code in (200, 201) and reply.get("ok"):
                        offset += len(chunk)
                        with self._lock:
                            self._uploading = {"name": name, "sent": offset, "total": total}
                        if reply.get("complete"):
                            stored = reply.get("name") or name
                            self._finish_local_upload(path, name, stored, total)
                            return stored
                        if is_final:
                            raise PrimaryUnavailable("upload ended without completion confirmation")
                        continue
                    message = (reply.get("error") or {}).get("message") if isinstance(reply, dict) else None
                    raise PrimaryUnavailable(f"upload answered {code}: {message or reply}")
        finally:
            with self._lock:
                if self._uploading and self._uploading["name"] == name:
                    self._uploading = None

    def _finish_local_upload(self, path, local_name, stored_name, size):
        if self.on_uploaded:
            try:
                self.on_uploaded(local_name, stored_name, size)
            except Exception:
                pass
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        with self._lock:
            self._upload_error = None
        self.poke()

    def upload_pending(self):
        """Upload every finished local recording in ``recordings_dir`` (oldest first).

        Returns the number of files archived on this pass.
        """
        directory = self._dir()
        entries = recorder.list_library(directory)
        # Oldest first so a backlog drains in recording order.
        entries.reverse()
        uploaded = 0
        for entry in entries:
            if self._stopping.is_set():
                break
            path = directory / entry["name"]
            try:
                stored = self.upload_file(path)
                if stored:
                    uploaded += 1
                    print(f"VCR: archived {entry['name']} to primary"
                          + (f" as {stored}" if stored != entry["name"] else ""))
            except (PrimaryUnavailable, OSError) as exc:
                with self._lock:
                    self._upload_error = str(exc)
                print(f"VCR: could not archive {entry['name']} to primary ({exc}); will retry")
                break
        return uploaded

    # -- erase & playback proxy ---------------------------------------------------------------
    def erase_remote(self, name):
        """Ask the primary to erase one library file. Returns ``(payload, status)``."""
        try:
            status, payload = self._request_json(
                "POST", "/api/v1/recordings/erase",
                {"name": name, "local_only": True},
                timeout=self.timeout,
            )
        except PrimaryUnavailable as exc:
            return {"api_version": "v1", "ok": False,
                    "error": {"code": "primary_unavailable", "message": str(exc)}}, 503
        if status == 200:
            self.poke()
        return payload, status

    def proxy_file(self, handler, name, *, download=False, range_header=None):
        """Stream a library file from the primary to ``handler`` (preserving Range seeking)."""
        parsed = urlsplit(self.base_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        query = urlencode({"name": name, "local": "1", **({"download": "1"} if download else {})})
        path = f"{parsed.path.rstrip('/')}/api/v1/recordings/file?{query}"
        headers = {}
        if range_header:
            headers["Range"] = range_header
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(host, port, timeout=self.proxy_timeout)
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            handler.send_response(resp.status)
            for header in PROXY_RESPONSE_HEADERS:
                value = resp.getheader(header)
                if value is not None:
                    handler.send_header(header, value)
            handler.end_headers()
            try:
                while True:
                    chunk = resp.read(PROXY_CHUNK_BYTES)
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return True
        except (OSError, http.client.HTTPException) as exc:
            return str(exc)
        finally:
            conn.close()

    # -- background loops ---------------------------------------------------------------------
    def run_library(self):
        while not self._stopping.is_set():
            ok = self.refresh_library()
            self._library_wakeup.wait(self.library_interval if ok else self.library_retry)
            self._library_wakeup.clear()

    def run_upload(self):
        while not self._stopping.is_set():
            self.upload_pending()
            has_pending = bool(recorder.list_library(self._dir()))
            self._upload_wakeup.wait(self.upload_retry if has_pending else self.upload_interval)
            self._upload_wakeup.clear()

    def start(self):
        threading.Thread(target=self.run_library, name="primary-library", daemon=True).start()
        threading.Thread(target=self.run_upload, name="recording-uploader", daemon=True).start()
        return self

    def stop(self):
        self._stopping.set()
        self._library_wakeup.set()
        self._upload_wakeup.set()

    def poke(self):
        """Refresh the primary library cache right away."""
        self._library_wakeup.set()

    def notify_upload(self):
        """Wake the uploader right away (a recording just finished)."""
        self._upload_wakeup.set()
