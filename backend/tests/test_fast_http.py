from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app import fast_http


class _ServerState:
    def __init__(self, payload: bytes, *, ignore_range: bool = False, delay: float = 0.0):
        self.payload = payload
        self.ignore_range = ignore_range
        self.delay = delay
        self.lock = threading.Lock()
        self.ranges: list[tuple[int, int]] = []
        self.active = 0
        self.max_active = 0


class _FakeResponse:
    """Minimal urllib-like response object matching what yt-dlp's HttpFD uses."""

    def __init__(self, raw, status: int, headers: dict[str, str]):
        self._raw = raw
        self.status = status
        self.headers = _CaseInsensitive(headers)
        self._closed = False

    def read(self, size: int = -1) -> bytes:
        if self._closed:
            return b""
        return self._raw.read(size)

    def close(self) -> None:
        self._closed = True
        try:
            self._raw.close()
        except Exception:
            pass


class _CaseInsensitive(dict):
    def __init__(self, data: dict[str, str]):
        super().__init__({str(k).lower(): v for k, v in data.items()})

    def get(self, key, default=None):
        return super().get(str(key).lower(), default)

    def __getitem__(self, key):
        return super().__getitem__(str(key).lower())


def _make_handler(state: _ServerState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # noqa: D401
            return

        def _serve(self, *, head_only: bool = False):
            payload = state.payload
            total = len(payload)
            range_header = self.headers.get("Range")
            start, end = 0, total - 1
            partial = False
            if range_header and not state.ignore_range:
                spec = range_header.split("=", 1)[1]
                start_s, end_s = spec.split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else total - 1
                end = min(end, total - 1)
                partial = True
            with state.lock:
                state.ranges.append((start, end))
                state.active += 1
                state.max_active = max(state.max_active, state.active)
            try:
                if state.delay:
                    time.sleep(state.delay)
                chunk = payload[start : end + 1]
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes" if not state.ignore_range else "none")
                self.send_header("Content-Length", str(len(chunk)))
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.end_headers()
                if not head_only:
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with state.lock:
                    state.active -= 1

        def do_GET(self):
            self._serve()

        def do_HEAD(self):
            self._serve(head_only=True)

    return Handler


class _HTTPTestServer:
    def __init__(self, state: _ServerState):
        self.state = state
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
        self.httpd.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        return False


class _FakeYDL:
    def __init__(self):
        self.timeout = 5.0

    def _parse_impersonate_targets(self, _impersonate):
        return None, []

    def urlopen(self, request):
        headers = dict(getattr(request, "headers", {}) or {})
        req = urllib.request.Request(request.url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = resp.read()
                return _FakeResponse(_BytesIO(data), resp.status, dict(resp.headers.items()))
        except urllib.error.HTTPError as exc:
            body = exc.read()
            return _FakeResponse(_BytesIO(body), exc.code, dict(exc.headers.items()))

    # FileDownloader methods delegate some calls to self.ydl.
    def to_screen(self, *args, **kwargs):
        return None

    def to_stderr(self, *args, **kwargs):
        return None

    def report_error(self, *args, **kwargs):
        raise RuntimeError(args[0] if args else "error")

    def report_warning(self, *args, **kwargs):
        return None

    def report_file_already_downloaded(self, *args, **kwargs):
        return None

    def deprecation_warning(self, *args, **kwargs):
        return None

    def deprecated_feature(self, *args, **kwargs):
        return None

    def to_console_title(self, *args, **kwargs):
        return None

    def trouble(self, *args, **kwargs):
        return None

    def write_debug(self, *args, **kwargs):
        return None


class _BytesIO:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            result = self._data[self._pos :]
            self._pos = len(self._data)
            return result
        result = self._data[self._pos : self._pos + size]
        self._pos += len(result)
        return result

    def close(self):
        return None


def _make_downloader(hook=None, **params):
    fd = fast_http.HttpFD.__new__(fast_http.HttpFD)
    fd.ydl = _FakeYDL()
    fd.params = {
        "vidgrab_parallel_http": True,
        "vidgrab_parallel_connections": 4,
        "retries": 2,
        "fragment_retries": 2,
        "nopart": False,
        "quiet": True,
        "noprogress": True,
    }
    fd.params.update(params)
    fd._progress_hooks = [hook] if hook is not None else []
    return fd


def _payload(size: int) -> bytes:
    block = bytes(range(256))
    return (block * (size // len(block) + 1))[:size]


def test_parallel_http_downloads_ranges_concurrently_and_reports_progress(tmp_path):
    payload = _payload(5 * 1024 * 1024 + 123)
    state = _ServerState(payload, delay=0.15)
    events: list[dict] = []
    target = tmp_path / "media.f137.mp4"
    with _HTTPTestServer(state) as server:
        fd = _make_downloader(hook=events.append)
        info = {
            "url": f"{server.base_url}/video",
            "filesize": len(payload),
            "http_headers": {"User-Agent": "vidgrab-test"},
            "id": "x",
            "ext": "mp4",
        }
        assert fd.real_download(str(target), info) is True

    assert target.read_bytes() == payload
    assert not (tmp_path / "media.f137.mp4.part").exists()
    assert not (tmp_path / "media.f137.mp4.part.segments").exists()
    # 5 MiB splits into multiple ranges fetched on parallel connections.
    assert len(state.ranges) >= 4
    assert state.max_active >= 2
    assert all(start <= end for start, end in state.ranges)
    downloading = [e for e in events if e.get("status") == "downloading"]
    finished = [e for e in events if e.get("status") == "finished"]
    assert downloading and downloading[-1]["total_bytes"] == len(payload)
    assert finished and finished[-1]["downloaded_bytes"] == len(payload)


def test_parallel_http_resumes_from_partial_sidecar(tmp_path):
    total = 5 * 1024 * 1024
    payload = _payload(total)
    chunks = fast_http._build_chunks(total)
    assert len(chunks) >= 4
    target = tmp_path / "media.f140.m4a"
    part = Path(str(target) + ".part")
    sidecar = Path(str(part) + ".segments")

    # Complete the first chunk, half of the second; leave the rest untouched.
    first_len = chunks[0]["end"] - chunks[0]["start"] + 1
    second_len = chunks[1]["end"] - chunks[1]["start"] + 1
    second_done = second_len // 2
    chunks[0]["done"] = first_len
    chunks[1]["done"] = second_done
    blob = bytearray(total)
    blob[chunks[0]["start"] : chunks[0]["end"] + 1] = payload[chunks[0]["start"] : chunks[0]["end"] + 1]
    blob[chunks[1]["start"] : chunks[1]["start"] + second_done] = payload[
        chunks[1]["start"] : chunks[1]["start"] + second_done
    ]
    part.write_bytes(bytes(blob))
    sidecar.write_text(
        json.dumps({"version": 1, "total": total, "segments": chunks}),
        encoding="utf-8",
    )

    state = _ServerState(payload)
    with _HTTPTestServer(state) as server:
        fd = _make_downloader()
        info = {
            "url": f"{server.base_url}/audio",
            "filesize": total,
            "http_headers": {},
        }
        assert fd.real_download(str(target), info) is True

    assert target.read_bytes() == payload
    assert not sidecar.exists()
    # Completed first chunk is not re-requested; the half chunk resumes from
    # its saved offset instead of restarting.
    assert (chunks[1]["start"] + second_done, chunks[1]["end"]) in state.ranges
    assert all(not (start == chunks[0]["start"]) for start, _ in state.ranges)
    assert len(state.ranges) == len(chunks) - 1


def test_parallel_http_falls_back_when_server_ignores_range(tmp_path):
    payload = _payload(3 * 1024 * 1024)
    state = _ServerState(payload, ignore_range=True)
    target = tmp_path / "media.f18.mp4"
    with _HTTPTestServer(state) as server:
        fd = _make_downloader()
        info = {
            "url": f"{server.base_url}/progressive",
            "filesize": len(payload),
            "http_headers": {},
        }
        assert fd.real_download(str(target), info) is True

    assert target.read_bytes() == payload
    assert not Path(str(target) + ".part").exists()
    assert not Path(str(target) + ".part.segments").exists()


class _PauseSignal(Exception):
    pass


def test_parallel_http_pause_persists_sidecar_and_resumes(tmp_path):
    payload = _payload(4 * 1024 * 1024)
    state = _ServerState(payload, delay=0.5)
    target = tmp_path / "media.f137.mp4"
    info = {"filesize": len(payload), "http_headers": {}}

    def stopping_hook(event):
        if event.get("status") == "downloading":
            raise _PauseSignal()

    with _HTTPTestServer(state) as server:
        info["url"] = f"{server.base_url}/video"
        fd = _make_downloader(hook=stopping_hook)
        with pytest.raises(_PauseSignal):
            fd.real_download(str(target), info)
        part = Path(str(target) + ".part")
        sidecar = Path(str(part) + ".segments")
        assert part.is_file() and sidecar.is_file()
        assert not target.exists()

        # A fresh downloader resumes from the persisted sidecar.
        resumed = _make_downloader()
        assert resumed.real_download(str(target), info) is True

    assert target.read_bytes() == payload
    assert not part.exists() and not sidecar.exists()


def test_parallel_http_probes_missing_filesize_with_range_request(tmp_path):
    payload = _payload(3 * 1024 * 1024 + 17)
    state = _ServerState(payload, delay=0.05)
    target = tmp_path / "media.f137.mp4"
    with _HTTPTestServer(state) as server:
        fd = _make_downloader()
        info = {
            "url": f"{server.base_url}/video",
            "http_headers": {"User-Agent": "vidgrab-test"},
        }
        assert fd.real_download(str(target), info) is True

    assert target.read_bytes() == payload
    assert not Path(str(target) + ".part").exists()
    # First ranged request is the one-byte size probe (0-0), followed by
    # parallel chunk fetches.
    assert state.ranges[0] == (0, 0)
    assert len(state.ranges) > 4
    assert state.max_active >= 2


def test_parallel_http_missing_filesize_falls_back_when_range_ignored(tmp_path):
    payload = _payload(3 * 1024 * 1024)
    state = _ServerState(payload, ignore_range=True)
    target = tmp_path / "media.f18.mp4"
    with _HTTPTestServer(state) as server:
        fd = _make_downloader()
        info = {"url": f"{server.base_url}/progressive", "http_headers": {}}
        assert fd.real_download(str(target), info) is True

    assert target.read_bytes() == payload
    assert not Path(str(target) + ".part").exists()
    assert not Path(str(target) + ".part.segments").exists()


def test_build_chunks_supports_large_files_with_more_parallel_parts():
    total = 5 * 1024 * 1024 * 1024
    chunks = fast_http._build_chunks(total)
    assert len(chunks) == 128
    assert chunks[0]["start"] == 0
    assert chunks[-1]["end"] == total - 1
    assert sum(chunk["end"] - chunk["start"] + 1 for chunk in chunks) == total
    assert fast_http._MAX_CONNECTIONS == 32


def test_fast_http_install_wraps_only_when_param_enabled():
    fast_http.install()
    module = sys.modules["yt_dlp.YoutubeDL"]
    selector = module.get_suitable_downloader
    info = {"protocol": "https", "url": "https://example.com/video.mp4"}
    assert selector(info, {fast_http.PARALLEL_HTTP_PARAM: True}) is fast_http.HttpFD
    assert selector(info, {}) is not fast_http.HttpFD
    # Idempotent install keeps the same wrapper.
    fast_http.install()
    assert module.get_suitable_downloader is selector
