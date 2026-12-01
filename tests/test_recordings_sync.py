"""Tests for archiving recordings to the primary node and proxying its library."""
import hashlib
import http.client
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import host_config
import recorder
import recordings_sync
import server


@pytest.fixture
def primary_server(monkeypatch, tmp_path):
    """A real HTTP server acting as the primary node's recordings archive."""
    library = tmp_path / "primary-library"
    library.mkdir()
    monkeypatch.setattr(server, "RECORDINGS_DIR", library)
    monkeypatch.setattr(server, "RECORDINGS_FILE", tmp_path / "primary-recordings.json")
    monkeypatch.setattr(server, "recording_schedule", None)
    monkeypatch.setattr(server, "primary_library", None)
    monkeypatch.setattr(server, "file_size_limit", lambda: None)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.TVHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_port}"
    yield base_url, library
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


def _http_json(url, *, method="GET", body=None, headers=None):
    data = None
    hdrs = dict(headers or {})
    if isinstance(body, dict):
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, (bytes, bytearray)):
        data = bytes(body)
        hdrs.setdefault("Content-Type", "application/octet-stream")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        resp = urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        return resp.status, json.loads(resp.read() or b"{}")


def test_chunked_upload_resumes_verifies_sha256_and_archives_atomically(primary_server, tmp_path):
    base_url, primary_dir = primary_server
    staging_dir = tmp_path / "second-staging"
    staging_dir.mkdir()

    # Create a finished tape in the second node's local staging directory.
    payload = (b"MPEG4-DATA-" + bytes(range(256))) * 200  # ~53 KB
    local_tape = staging_dir / "Jeopardy! - 29.1 WILX-DT - 2026-11-30 1630.mp4"
    local_tape.write_bytes(payload)
    orig_mtime = 1796076121
    os.utime(local_tape, (orig_mtime, orig_mtime))

    # Pre-seed an interrupted partial upload on the primary to verify resume.
    partial_len = 12_000
    part = recorder.upload_part(primary_dir, local_tape.name)
    part.write_bytes(payload[:partial_len])
    assert recorder.list_library(primary_dir) == []  # hidden while staging

    sync = recordings_sync.PrimaryLibrary(
        base_url, staging_dir, chunk_bytes=16_000,
    )
    uploaded = sync.upload_pending()
    assert uploaded == 1

    # Local copy is removed once confirmed on primary; primary has exact bytes & mtime.
    assert not local_tape.exists()
    archived = primary_dir / local_tape.name
    assert archived.is_file()
    assert archived.read_bytes() == payload
    assert int(archived.stat().st_mtime) == orig_mtime
    assert not part.exists()
    assert [e["name"] for e in recorder.list_library(primary_dir)] == [local_tape.name]


def test_upload_idempotent_duplicate_and_collision_rename(primary_server, tmp_path):
    base_url, primary_dir = primary_server
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    name = "Jeopardy! - 29.1 WILX-DT - 2026-11-30 1930.mp4"
    first_data = b"first-recording-bytes" * 100
    second_data = b"different-recording-bytes" * 100

    # First upload lands as `name`.
    (staging_dir / name).write_bytes(first_data)
    renamed = []
    sync = recordings_sync.PrimaryLibrary(
        base_url, staging_dir, chunk_bytes=512,
        on_uploaded=lambda local, stored, size: renamed.append((local, stored, size)),
    )
    assert sync.upload_pending() == 1
    assert (primary_dir / name).read_bytes() == first_data
    assert renamed == [(name, name, len(first_data))]

    # Exact same file retried (e.g. previous HTTP response dropped): idempotent, no (2) file.
    (staging_dir / name).write_bytes(first_data)
    assert sync.upload_pending() == 1
    assert sorted(p.name for p in primary_dir.iterdir()) == [name]

    # Different content with same name: renamed to (2), never overwrites original.
    (staging_dir / name).write_bytes(second_data)
    assert sync.upload_pending() == 1
    assert (primary_dir / name).read_bytes() == first_data
    copy_name = "Jeopardy! - 29.1 WILX-DT - 2026-11-30 1930 (2).mp4"
    assert (primary_dir / copy_name).read_bytes() == second_data
    assert renamed[-1] == (name, copy_name, len(second_data))


def test_upload_rejects_bad_name_offset_mismatch_and_bad_checksum(primary_server):
    base_url, primary_dir = primary_server
    # Invalid filename
    code, body = _http_json(
        f"{base_url}/api/v1/recordings/upload?name=../escape.mp4&offset=0&total=5&final=1",
        method="POST", body=b"12345",
    )
    assert code == 400 and body["error"]["code"] == "invalid_name"

    # Offset mismatch returns 409 with server's actual offset
    code, body = _http_json(
        f"{base_url}/api/v1/recordings/upload?name=Show.mp4&offset=10&total=20&final=0",
        method="POST", body=b"0123456789",
    )
    assert code == 409 and body["error"]["code"] == "offset_mismatch" and body["offset"] == 0

    # Checksum mismatch rejects and discards the partial file
    bad_hash = "0" * 64
    code, body = _http_json(
        f"{base_url}/api/v1/recordings/upload?name=Show.mp4&offset=0&total=5&final=1&sha256={bad_hash}",
        method="POST", body=b"hello",
    )
    assert code == 400 and body["error"]["code"] == "checksum_mismatch"
    assert not (primary_dir / "Show.mp4").exists()
    assert not recorder.upload_part(primary_dir, "Show.mp4").exists()


def test_write_upload_chunk_subprocess_path_under_soft_fsize(monkeypatch, tmp_path):
    """When offset+len exceeds soft RLIMIT_FSIZE, the chunk writer uses _recorder_preexec."""
    part = tmp_path / ".Show.mp4.upload.part"
    # Pretend the parent process has a tiny 1 KB soft limit and 16 GB hard limit.
    monkeypatch.setattr(server.resource, "getrlimit", lambda _which: (1024, 16 * 1024 ** 3))
    chunk1 = b"A" * 2048
    chunk2 = b"B" * 2048
    server._write_upload_chunk(part, 0, chunk1)
    server._write_upload_chunk(part, len(chunk1), chunk2)
    assert part.read_bytes() == chunk1 + chunk2


def test_second_node_merges_library_proxies_range_and_forwards_erase(monkeypatch, tmp_path):
    """End-to-end test of a second node reading, playing (with Range) and erasing primary tapes."""
    primary_dir = tmp_path / "primary"
    second_dir = tmp_path / "second"
    primary_dir.mkdir()
    second_dir.mkdir()

    archived_name = "Jeopardy! - 7.1 WJLA - 2026-11-30 1930.mp4"
    archived_bytes = bytes(range(256)) * 100
    (primary_dir / archived_name).write_bytes(archived_bytes)

    local_pending = "Jeopardy! - 29.1 WILX-DT - 2026-11-30 1630.mp4"
    (second_dir / local_pending).write_bytes(b"local-pending-video")

    # Spin up a tiny primary HTTP server serving primary_dir via TVHandler-compatible logic,
    # using a lightweight handler that delegates directly to recorder helpers (since server.py
    # globals are single-process).
    from http.server import BaseHTTPRequestHandler

    class PrimaryMockHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/v1/recordings":
                body = json.dumps({
                    "api_version": "v1",
                    "library": recorder.list_library(primary_dir),
                    "storage": {
                        "directory": "/mnt/sda1/media/TV Recordings",
                        "ready": True,
                        "free_bytes": 400 * 1024 ** 3,
                        "problems": [],
                    },
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/v1/recordings/file":
                name = qs.get("name", [""])[0]
                download = qs.get("download", ["0"])[0] == "1"
                path = recorder.library_file(primary_dir, name)
                if path is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = path.read_bytes()
                span = recorder.byte_range(self.headers.get("Range"), len(data))
                start, end = span if span else (0, len(data) - 1)
                slice_bytes = data[start:end + 1]
                self.send_response(206 if span else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(slice_bytes)))
                self.send_header("Accept-Ranges", "bytes")
                if span:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Disposition", recorder.content_disposition(name, download))
                self.end_headers()
                self.wfile.write(slice_bytes)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if parsed.path == "/api/v1/recordings/erase":
                path = recorder.library_file(primary_dir, body.get("name"))
                if path is None:
                    resp = json.dumps({"ok": False, "error": {"code": "unknown_recording", "message": "missing"}}).encode()
                    self.send_response(404)
                else:
                    path.unlink()
                    resp = json.dumps({"api_version": "v1", "ok": True, "erased": path.name}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            if parsed.path == "/api/v1/recordings/upload/abort":
                resp = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            self.send_response(404)
            self.end_headers()

    primary_httpd = ThreadingHTTPServer(("127.0.0.1", 0), PrimaryMockHandler)
    primary_thread = threading.Thread(target=primary_httpd.serve_forever, daemon=True)
    primary_thread.start()
    primary_url = f"http://127.0.0.1:{primary_httpd.server_port}"

    sync = recordings_sync.PrimaryLibrary(primary_url, lambda: server.RECORDINGS_DIR)
    assert sync.refresh_library() is True

    monkeypatch.setattr(server, "RECORDINGS_DIR", second_dir)
    monkeypatch.setattr(server, "RECORDINGS_FILE", tmp_path / "second-recordings.json")
    monkeypatch.setattr(server, "recording_schedule", None)
    monkeypatch.setattr(server, "primary_library", sync)
    monkeypatch.setattr(server, "file_size_limit", lambda: None)

    second_httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.TVHandler)
    second_thread = threading.Thread(target=second_httpd.serve_forever, daemon=True)
    second_thread.start()
    second_url = f"http://127.0.0.1:{second_httpd.server_port}"

    try:
        # 1. GET /api/v1/recordings merges primary library + local pending tape, and shows primary storage.
        code, payload = _http_json(f"{second_url}/api/v1/recordings")
        assert code == 200
        by_name = {entry["name"]: entry for entry in payload["library"]}
        assert archived_name in by_name and not by_name[archived_name].get("uploading")
        assert local_pending in by_name and by_name[local_pending]["uploading"] is True
        assert payload["storage"]["remote"] is True
        assert payload["storage"]["primary_reachable"] is True
        assert payload["storage"]["directory"] == "/mnt/sda1/media/TV Recordings"
        assert payload["storage"]["free_bytes"] == 400 * 1024 ** 3
        assert payload["storage"]["pending_uploads"] == 1

        # 2. ?local=1 returns only local staging files.
        code, local_only = _http_json(f"{second_url}/api/v1/recordings?local=1")
        assert code == 200
        assert [entry["name"] for entry in local_only["library"]] == [local_pending]
        assert not local_only["storage"].get("remote")

        # 3. GET /api/v1/recordings/file proxies Range requests to primary.
        conn = http.client.HTTPConnection("127.0.0.1", second_httpd.server_port, timeout=5)
        q = urllib.parse.urlencode({"name": archived_name})
        conn.request("GET", f"/api/v1/recordings/file?{q}", headers={"Range": "bytes=100-199"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        assert resp.status == 206
        assert resp.getheader("Content-Range") == f"bytes 100-199/{len(archived_bytes)}"
        assert body == archived_bytes[100:200]

        # 4. GET /api/v1/recordings/file still serves local pending files directly.
        conn = http.client.HTTPConnection("127.0.0.1", second_httpd.server_port, timeout=5)
        q = urllib.parse.urlencode({"name": local_pending})
        conn.request("GET", f"/api/v1/recordings/file?{q}")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        assert resp.status == 200
        assert body == b"local-pending-video"

        # 5. POST /api/v1/recordings/erase forwards remote erases to primary.
        code, erased = _http_json(
            f"{second_url}/api/v1/recordings/erase",
            method="POST", body={"name": archived_name},
        )
        assert code == 200 and erased["ok"] is True
        assert not (primary_dir / archived_name).exists()

        # 6. POST /api/v1/recordings/erase removes local pending file too.
        code, erased = _http_json(
            f"{second_url}/api/v1/recordings/erase",
            method="POST", body={"name": local_pending},
        )
        assert code == 200 and erased["ok"] is True
        assert not (second_dir / local_pending).exists()
    finally:
        second_httpd.shutdown()
        second_httpd.server_close()
        second_thread.join(timeout=3)
        primary_httpd.shutdown()
        primary_httpd.server_close()
        primary_thread.join(timeout=3)


def test_primary_recordings_url_gating(monkeypatch):
    # Primary node never archives to itself.
    h_primary = host_config.Host(environ={"TV_THING_NODE_ROLE": "primary"}, saved={"primary_host": "100.68.34.34"})
    monkeypatch.setattr(server, "HOST", h_primary)
    assert server._primary_recordings_url() is None

    # Second node with primary_host set uses primary's :8080 front door.
    h_second = host_config.Host(environ={"TV_THING_NODE_ROLE": "second"}, saved={"primary_host": "100.68.34.34"})
    monkeypatch.setattr(server, "HOST", h_second)
    assert server._primary_recordings_url() == "http://100.68.34.34:8080"

    # Staged run with TV_THING_PEER_HOST=off never sends recordings to production primary.
    h_staged_peer = host_config.Host(
        environ={"TV_THING_NODE_ROLE": "second", "TV_THING_PEER_HOST": "off"},
        saved={"primary_host": "100.68.34.34"},
    )
    monkeypatch.setattr(server, "HOST", h_staged_peer)
    assert server._primary_recordings_url() is None

    # Staged run with TV_THING_RECORDINGS_DIR pinned in env never archives to primary.
    h_staged_dir = host_config.Host(
        environ={"TV_THING_NODE_ROLE": "second", "TV_THING_RECORDINGS_DIR": "/tmp/scratch-rec"},
        saved={"primary_host": "100.68.34.34"},
    )
    monkeypatch.setattr(server, "HOST", h_staged_dir)
    assert server._primary_recordings_url() is None
