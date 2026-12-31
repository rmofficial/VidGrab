"""Multi-connection HTTP downloader for the backend fetch stage.

yt-dlp's built-in ``HttpFD`` downloads a direct media URL over a single TCP
connection (even when ``http_chunk_size`` is set, chunks are fetched one after
another).  Many CDNs throttle or slow individual connections, so the
server-side fetch was the slowest stage of a VidGrab download while the
device-side save already used parallel Range requests.

This module provides a drop-in ``HttpFD`` subclass that:

* splits files into small byte ranges (4 MiB target, at most 128 chunks) and
  downloads them with up to ``vidgrab_parallel_connections`` workers (capped
  at 32),
* writes each range straight to its offset in the ``.part`` file with
  ``os.pwrite`` (no concatenation pass and no large RAM buffers),
* persists per-chunk progress in a ``.part.segments`` sidecar so pause,
  cancel, network drops and backend restarts resume exactly where they left
  off,
* reports standard yt-dlp progress hooks (speed/ETA/bytes) from a single
  reporting thread so the existing UI stays unchanged,
* probes the total size with a one-byte ranged request when the extractor
  did not report ``filesize`` (common for some sites), and
* falls back to yt-dlp's original ``HttpFD`` whenever the range layout is
  unknown or the server ignores/does not honour HTTP Range.

The patch is installed lazily when the real yt-dlp downloader class is first
imported.  It only wraps downloader selection; extraction is untouched.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from yt_dlp.downloader.http import HttpFD as _OriginalHttpFD
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import int_or_none, parse_http_range
from yt_dlp.utils.networking import HTTPHeaderDict

PARALLEL_HTTP_PARAM = "vidgrab_parallel_http"
PARALLEL_CONNECTIONS_PARAM = "vidgrab_parallel_connections"
PARALLEL_MIN_BYTES = 2 * 1024 * 1024
_TARGET_CHUNK_BYTES = 4 * 1024 * 1024
_MIN_CHUNK_BYTES = 512 * 1024
_MAX_CHUNKS = 128
_MAX_CONNECTIONS = 32
_READ_BLOCK_BYTES = 256 * 1024
_PROGRESS_INTERVAL_SECONDS = 0.2
# Sidecar rewrites are tiny atomic file writes but doing them 2.5x/second per
# download adds up on a phone; 1s keeps resume accurate while cutting disk I/O.
_PERSIST_INTERVAL_SECONDS = 1.0
_LOOP_SLEEP_SECONDS = 0.1
_SIDECAR_SUFFIX = ".segments"


class _RangeUnsupported(Exception):
    """The server did not answer a ranged request with the expected 206."""


def _build_chunks(total: int) -> list[dict[str, int]]:
    target = (total + _TARGET_CHUNK_BYTES - 1) // _TARGET_CHUNK_BYTES
    small_floor = max(1, min(4, total // _MIN_CHUNK_BYTES))
    count = min(_MAX_CHUNKS, max(small_floor, target, 1))
    chunk_size = (total + count - 1) // count
    chunks: list[dict[str, int]] = []
    position = 0
    while position < total:
        end = min(total - 1, position + chunk_size - 1)
        chunks.append({"start": position, "end": end, "done": 0})
        position = end + 1
    return chunks


def _valid_chunks(raw: Any, total: int) -> list[dict[str, int]] | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("total") != total:
        return None
    items = raw.get("segments")
    if not isinstance(items, list) or not items:
        return None
    chunks: list[dict[str, int]] = []
    expected_start = 0
    for item in items:
        if not isinstance(item, dict):
            return None
        try:
            start = int(item["start"])
            end = int(item["end"])
            done = int(item.get("done") or 0)
        except (KeyError, TypeError, ValueError):
            return None
        if start != expected_start or end < start or end >= total:
            return None
        length = end - start + 1
        if done < 0 or done > length:
            return None
        chunks.append({"start": start, "end": end, "done": done})
        expected_start = end + 1
    if expected_start != total:
        return None
    return chunks


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class HttpFD(_OriginalHttpFD):
    """Parallel Range downloader used for direct HTTP(S) media streams."""

    # ------------------------------------------------------------------ helpers
    def _fallback(
        self,
        filename: str,
        info_dict: dict[str, Any],
        *,
        cleanup: tuple[Path, ...] = (),
    ) -> Any:
        for path in cleanup:
            _unlink(path)
        return super().real_download(filename, info_dict)

    def _eligible(self, filename: str, info_dict: dict[str, Any]) -> tuple[int, bool]:
        if filename == "-" or self.params.get("test"):
            return 0, False
        if not self.params.get(PARALLEL_HTTP_PARAM, False):
            return 0, False
        if self.params.get("nopart"):
            return 0, False
        url = info_dict.get("url")
        if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
            return 0, False
        if info_dict.get("request_data") not in (None, b"", ""):
            return 0, False
        if info_dict.get("section_start") or info_dict.get("section_end"):
            return 0, False
        headers = info_dict.get("http_headers") or {}
        for key in headers:
            if str(key).lower() == "range":
                return 0, False
        total = int_or_none(info_dict.get("filesize"))
        if total is not None and total < PARALLEL_MIN_BYTES:
            return 0, False
        if self.params.get("external_downloader"):
            return 0, False
        # A missing filesize is probed later with a one-byte Range request.
        return (total or 0), True

    def _probe_total_size(
        self,
        url: str,
        base_headers: HTTPHeaderDict,
        request_extensions: dict[str, Any],
    ) -> int | None:
        """Ask for one byte and read the total size from ``Content-Range``."""
        headers = HTTPHeaderDict(base_headers)
        headers["Range"] = "bytes=0-0"
        request = Request(url, headers=headers, extensions=request_extensions)
        resp = None
        try:
            resp = self.ydl.urlopen(request)
            status = getattr(resp, "status", None)
            if status is not None and int(status) != 206:
                return None
            content_range = (resp.headers or {}).get("Content-Range")
            start, end, total = parse_http_range(content_range)
            if start != 0 or end != 0 or not total or int(total) <= 0:
                return None
            return int(total)
        except Exception:  # noqa: BLE001 - any probe failure means fall back
            return None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass

    def _persist_sidecar(self, sidecar: Path, total: int, chunks: list[dict[str, int]]) -> None:
        with self._vg_lock:
            snapshot = [dict(chunk) for chunk in chunks]
        _atomic_write_json(sidecar, {"version": 1, "total": total, "segments": snapshot})

    # -------------------------------------------------------------- main worker
    def real_download(self, filename, info_dict):
        total, eligible = self._eligible(filename, info_dict)
        if not eligible:
            return super().real_download(filename, info_dict)

        url = str(info_dict["url"])
        base_headers = HTTPHeaderDict(
            {"Accept-Encoding": "identity"}, info_dict.get("http_headers")
        )
        request_extensions: dict[str, Any] = {}
        impersonate_target = self._get_impersonate_target(info_dict)
        if impersonate_target is not None:
            request_extensions["impersonate"] = impersonate_target

        if total <= 0:
            probed = self._probe_total_size(url, base_headers, request_extensions)
            if probed is None or probed < PARALLEL_MIN_BYTES:
                return super().real_download(filename, info_dict)
            total = int(probed)

        tmp_path = Path(self.temp_name(str(filename)))
        sidecar = Path(str(tmp_path) + _SIDECAR_SUFFIX)
        if tmp_path.parent and not tmp_path.parent.is_dir():
            # Parent is created by yt-dlp before calling the downloader.
            return self._fallback(filename, info_dict)

        # Resume from a previous parallel attempt when the sidecar and file
        # layout still describe exactly the same byte range.
        chunks: list[dict[str, int]] | None = None
        if tmp_path.is_file() and sidecar.is_file():
            try:
                raw = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            candidate = _valid_chunks(raw, total)
            if candidate is not None and tmp_path.stat().st_size == total:
                chunks = candidate
        if chunks is None:
            _unlink(sidecar)
            try:
                with open(tmp_path, "wb") as handle:
                    handle.truncate(total)
            except OSError as exc:
                raise RuntimeError(f"Unable to prepare download file: {exc}") from exc
            chunks = _build_chunks(total)

        self._vg_lock = threading.Lock()
        stop_event = threading.Event()
        downloaded = {
            "bytes": sum(int(chunk["done"]) for chunk in chunks),
            "unsupported": False,
            "error": None,
        }
        active_responses: set[Any] = set()
        next_index = 0

        max_workers = int_or_none(self.params.get(PARALLEL_CONNECTIONS_PARAM)) or _MAX_CONNECTIONS
        max_workers = max(1, min(_MAX_CONNECTIONS, max_workers))
        worker_count = min(max_workers, len([c for c in chunks if c["done"] < c["end"] - c["start"] + 1]))
        if worker_count <= 0:
            worker_count = 1

        retries = int_or_none(self.params.get("retries"))
        if retries is None:
            retries = int_or_none(self.params.get("fragment_retries")) or 0
        max_attempts = max(1, min(8, retries + 1))

        def should_stop() -> bool:
            return stop_event.is_set() or bool(downloaded["unsupported"]) or downloaded["error"] is not None

        def record_done(chunk: dict[str, int], amount: int) -> None:
            with self._vg_lock:
                chunk["done"] += amount
                downloaded["bytes"] += amount

        def request_headers(start: int, end: int) -> HTTPHeaderDict:
            headers = HTTPHeaderDict(base_headers)
            headers["Range"] = f"bytes={start}-{end}"
            return headers

        def validate_response(resp: Any, start: int, end: int) -> None:
            status = getattr(resp, "status", None)
            if status is not None and int(status) != 206:
                raise _RangeUnsupported()
            content_range = (resp.headers or {}).get("Content-Range")
            cr_start, cr_end, cr_total = parse_http_range(content_range)
            if cr_start != start or cr_end != end or cr_total != total:
                raise _RangeUnsupported()

        def worker() -> None:
            nonlocal next_index
            fd: int | None = None
            try:
                fd = os.open(tmp_path, os.O_RDWR)
                while not should_stop():
                    with self._vg_lock:
                        if next_index >= len(chunks):
                            chunk = None
                        else:
                            chunk = chunks[next_index]
                            next_index += 1
                    if chunk is None:
                        return
                    length = chunk["end"] - chunk["start"] + 1
                    if chunk["done"] >= length:
                        continue
                    attempts = 0
                    while chunk["done"] < length and not should_stop():
                        offset = chunk["start"] + chunk["done"]
                        request = Request(
                            url,
                            headers=request_headers(offset, chunk["end"]),
                            extensions=request_extensions,
                        )
                        resp = None
                        try:
                            resp = self.ydl.urlopen(request)
                            with self._vg_lock:
                                active_responses.add(resp)
                            validate_response(resp, offset, chunk["end"])
                            while offset <= chunk["end"] and not should_stop():
                                want = min(_READ_BLOCK_BYTES, chunk["end"] - offset + 1)
                                data = resp.read(want)
                                if not data:
                                    break
                                if len(data) > want:
                                    data = data[:want]
                                view = memoryview(data)
                                written = 0
                                while written < len(data):
                                    count = os.pwrite(fd, view[written:], offset + written)
                                    if count <= 0:
                                        raise OSError("Short write while saving download")
                                    written += count
                                offset += len(data)
                                record_done(chunk, len(data))
                            if offset <= chunk["end"] and not should_stop():
                                raise TransportError(
                                    f"Connection closed early ({offset - chunk['start']} of {length} bytes)"
                                )
                        except _RangeUnsupported:
                            with self._vg_lock:
                                downloaded["unsupported"] = True
                            stop_event.set()
                            return
                        except Exception as exc:  # noqa: BLE001 - classified below
                            if should_stop():
                                return
                            attempts += 1
                            retryable = isinstance(exc, (TransportError, OSError)) or (
                                isinstance(exc, HTTPError)
                                and (getattr(exc, "status", 0) or 0) in {408, 425, 429}
                            ) or (
                                isinstance(exc, HTTPError)
                                and int(getattr(exc, "status", 0) or 0) >= 500
                            )
                            if not retryable or attempts >= max_attempts:
                                with self._vg_lock:
                                    if downloaded["error"] is None:
                                        downloaded["error"] = exc
                                stop_event.set()
                                return
                            stop_event.wait(min(2.0, 0.35 * (2 ** (attempts - 1))))
                        finally:
                            if resp is not None:
                                with self._vg_lock:
                                    active_responses.discard(resp)
                                try:
                                    resp.close()
                                except Exception:  # noqa: BLE001
                                    pass
            except Exception as exc:  # noqa: BLE001 - surfaced on the caller thread
                with self._vg_lock:
                    if downloaded["error"] is None:
                        downloaded["error"] = exc
                stop_event.set()
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        def close_active() -> None:
            with self._vg_lock:
                snapshot = list(active_responses)
            for resp in snapshot:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass

        threads = [
            threading.Thread(target=worker, name=f"vidgrab-http-{i}", daemon=True)
            for i in range(worker_count)
        ]
        started = time.time()
        start_bytes = int(downloaded["bytes"])
        last_bytes = start_bytes
        last_time = started
        speed_ema: float | None = None
        last_hook = 0.0
        last_persist = 0.0
        hook_exc: BaseException | None = None
        try:
            self._persist_sidecar(sidecar, total, chunks)
            for thread in threads:
                thread.start()

            while any(thread.is_alive() for thread in threads):
                now = time.time()
                if downloaded["unsupported"] or downloaded["error"] is not None:
                    stop_event.set()
                if now - last_hook >= _PROGRESS_INTERVAL_SECONDS:
                    elapsed = max(1e-6, now - last_time)
                    delta = downloaded["bytes"] - last_bytes
                    instant = max(0.0, delta / elapsed)
                    speed_ema = instant if speed_ema is None else (speed_ema * 0.7 + instant * 0.3)
                    speed = round(speed_ema, 1) if speed_ema and speed_ema > 0 else None
                    current = int(downloaded["bytes"])
                    remaining = max(0, total - current)
                    eta = int(round(remaining / speed_ema)) if (speed_ema and remaining > 0) else (0 if remaining <= 0 else None)
                    last_bytes = current
                    last_time = now
                    last_hook = now
                    self._hook_progress(
                        {
                            "status": "downloading",
                            "downloaded_bytes": current,
                            "total_bytes": total,
                            "tmpfilename": str(tmp_path),
                            "filename": str(filename),
                            "eta": eta,
                            "speed": speed,
                            "elapsed": now - started,
                            "ctx_id": info_dict.get("ctx_id"),
                        },
                        info_dict,
                    )
                if now - last_persist >= _PERSIST_INTERVAL_SECONDS:
                    self._persist_sidecar(sidecar, total, chunks)
                    last_persist = now
                time.sleep(_LOOP_SLEEP_SECONDS)
        except BaseException as exc:  # pause/cancel hooks raise from the loop above
            hook_exc = exc
            stop_event.set()
        finally:
            if hook_exc is not None or downloaded["unsupported"] or downloaded["error"] is not None:
                stop_event.set()
                close_active()
            for thread in threads:
                thread.join()
            self._persist_sidecar(sidecar, total, chunks)

        if hook_exc is not None:
            raise hook_exc

        if downloaded["unsupported"]:
            # Server ignored Range or reported a different layout: start over
            # with yt-dlp's original single-stream downloader.
            return self._fallback(filename, info_dict, cleanup=(tmp_path, sidecar, Path(str(sidecar) + ".tmp")))

        if downloaded["error"] is not None:
            raise downloaded["error"]

        if any(chunk["done"] < chunk["end"] - chunk["start"] + 1 for chunk in chunks):
            raise TransportError("Download ended before all bytes were received")

        _unlink(sidecar)
        try:
            self.try_rename(str(tmp_path), str(filename))
        except OSError as exc:
            raise RuntimeError(f"Unable to finalize downloaded file: {exc}") from exc

        elapsed = max(1e-6, time.time() - started)
        self._hook_progress(
            {
                "status": "finished",
                "downloaded_bytes": total,
                "total_bytes": total,
                "filename": str(filename),
                "elapsed": elapsed,
                "ctx_id": info_dict.get("ctx_id"),
                "speed": total / elapsed,
            },
            info_dict,
        )
        return True


_installed_lock = threading.Lock()
_installed = False


def install() -> None:
    """Wrap yt-dlp's downloader selection once, keeping other downloaders intact."""
    global _installed
    with _installed_lock:
        if _installed:
            return
        import sys

        ydl_module = sys.modules.get("yt_dlp.YoutubeDL")
        if ydl_module is None:
            import yt_dlp.YoutubeDL  # noqa: F401 - populate sys.modules

            ydl_module = sys.modules["yt_dlp.YoutubeDL"]

        original = getattr(ydl_module, "get_suitable_downloader", None)
        if original is None:
            return
        if getattr(original, "_vidgrab_wrapped", False):
            _installed = True
            return

        def get_suitable_downloader(info_dict, params=None, *args, **kwargs):
            selected = original(info_dict, params or {}, *args, **kwargs)
            if (
                selected is _OriginalHttpFD
                and isinstance(params, dict)
                and params.get(PARALLEL_HTTP_PARAM)
            ):
                return HttpFD
            return selected

        get_suitable_downloader._vidgrab_wrapped = True  # type: ignore[attr-defined]
        get_suitable_downloader._vidgrab_original = original  # type: ignore[attr-defined]
        ydl_module.get_suitable_downloader = get_suitable_downloader
        _installed = True


__all__ = [
    "HttpFD",
    "PARALLEL_CONNECTIONS_PARAM",
    "PARALLEL_HTTP_PARAM",
    "install",
]
