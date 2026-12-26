"""Embedded VidGrab backend launcher (Chaquopy / Android).

This module is the Android-side entry point for the Python backend that used
to run under Termux in older releases. It prepares the app-private environment,
extracts the bundled FFmpeg payload, and runs the existing Starlette API on
127.0.0.1 using uvicorn.

Chaquopy starts Python on whichever Java thread calls ``Python.start()`` and
treats that thread as Python's main thread. Kotlin calls :func:`run_server`
from a dedicated background thread so the Android UI thread is never blocked.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("vidgrab.embedded")

_server = None
_server_error = ""
_server_lock = threading.Lock()
_runtime_ready = False
_ffmpeg_thread: threading.Thread | None = None
_ffmpeg_failure: BaseException | None = None
_ffmpeg_root: Path | None = None
_ffmpeg_version_path: Path | None = None
_ffmpeg_worker_args: tuple[Path, Path, str] | None = None
_ffmpeg_worker_lock = threading.Lock()
_ffmpeg_binary: str = ""
# Matches the bundled FFmpeg 7.1.1 payload. Used only to answer /health before
# the first real probe; downloads that need FFmpeg wait for extraction and then
# probe the actual binary.
_BUNDLED_FFMPEG_VERSION = (
    "ffmpeg version 7.1.1 Copyright (c) 2000-2025 the FFmpeg developers"
)


# Bundled Termux wrapper/system-compat libraries must not shadow Android's
# own libraries in LD_LIBRARY_PATH. The wrapper libmediandk/libandroid try to
# dlopen system libraries while bundled unversioned libz/liblzma aliases
# shadow the system copies those libraries depend on, which breaks FFmpeg's
# MediaCodec backend ("Failed to create encoder"). Versioned sonames
# (libz.so.1, liblzma.so.5, libxml2.so.16, ...) stay extracted for FFmpeg;
# only conflicting names are skipped/pruned.
_SHADOWED_SYSTEM_LIBS = frozenset(
    {
        "libOpenSLES.so",
        "libandroid.so",
        "liblzma.so",
        "libmediandk.so",
        "libpng.so",
        "libxml2.so",
        "libz.so",
    }
)


def _prune_shadowed_ffmpeg_libs(target: Path) -> None:
    """Remove bundled libraries that shadow Android system libraries."""
    lib_dir = Path(target) / "usr" / "lib"
    if not lib_dir.is_dir():
        return
    removed = 0
    try:
        entries = list(lib_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name not in _SHADOWED_SYSTEM_LIBS:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                continue
            entry.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info("Removed %d shadowed system library entries from FFmpeg payload", removed)


def _zip_fingerprint(zip_path: Path) -> str:
    """Content-derived stamp stable across APK reinstalls/updates.

    Uses zip central-directory metadata (name, sizes, CRC) instead of file
    mtime, so an APK update that ships the same FFmpeg payload does not force
    another 84 MB extraction on the phone. The Gradle build passes a SHA-256
    payload id on Android; this fallback is used by host benchmarks/tests.
    """
    import hashlib
    import zipfile

    digest = hashlib.sha256()
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for info in archive.infolist():
                digest.update(
                    f"{info.filename}|{info.file_size}|{info.compress_size}|{info.CRC}\n".encode(
                        "utf-8", "replace"
                    )
                )
    except (OSError, zipfile.BadZipFile):
        stat = zip_path.stat()
        digest.update(f"{stat.st_size}|{stat.st_mtime_ns}".encode("ascii"))
    return digest.hexdigest()[:40]


def _legacy_extraction_complete(marker_text: str, zip_path: Path, target: Path) -> bool:
    """Best-effort check that an older v1.4.2 extraction is complete.

    Only trusts the old ``<size>:<mtime>`` marker format and verifies every
    payload entry still exists with the expected size/symlink. This avoids a
    costly re-extraction on update without risking half-extracted FFmpeg.
    """
    if not marker_text or ":" not in marker_text:
        return False
    left, right = marker_text.split(":", 1)
    if not (left.replace(".", "", 1).isdigit() and right.replace(".", "", 1).isdigit()):
        return False
    try:
        import zipfile

        if not target.is_dir():
            return False
        with zipfile.ZipFile(zip_path) as archive:
            entries = archive.infolist()
            # Only trust near-complete payloads; 191 entries in bundled zip.
            if len(entries) < 20:
                return False
            for info in entries:
                name = info.filename
                if not name or name.startswith("/"):
                    return False
                parts = Path(name).parts
                if ".." in parts:
                    return False
                dest = target.joinpath(*parts)
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if info.is_dir():
                    if not dest.is_dir():
                        return False
                elif (unix_mode & 0o170000) == 0o120000:
                    if not dest.is_symlink():
                        return False
                else:
                    try:
                        if not dest.is_file() or dest.stat().st_size != info.file_size:
                            return False
                    except OSError:
                        return False
        return True
    except (OSError, zipfile.BadZipFile):
        return False


def _extract_ffmpeg(zip_path: Path, target: Path, payload_id: str = "") -> None:
    """Extract the bundled FFmpeg CLI + shared libraries, preserving symlinks."""
    import shutil
    import zipfile

    stamp = (payload_id or "").strip() or _zip_fingerprint(zip_path)
    marker = target / ".ready"
    marker_text = ""
    try:
        marker_text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        marker_text = ""
    if marker_text == stamp:
        _prune_shadowed_ffmpeg_libs(target)
        return
    if _legacy_extraction_complete(marker_text, zip_path, target):
        # v1.4.2 wrote a "zip_size:zip_mtime" marker. The extracted payload
        # matches this APK byte-for-byte, so upgrade the stamp in place
        # instead of re-extracting ~84 MB after an app update.
        _prune_shadowed_ffmpeg_libs(target)
        try:
            marker.write_text(stamp + "\n", encoding="utf-8")
            logger.info("Reused existing FFmpeg extraction (upgraded stamp)")
            return
        except OSError:
            pass

    tmp = target.with_name(target.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    logger.info("Extracting bundled FFmpeg to %s", target)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for info in archive.infolist():
                name = info.filename
                if not name or name.startswith("/"):
                    continue
                parts = Path(name).parts
                if ".." in parts:
                    continue
                dest = tmp.joinpath(*parts)
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if info.is_dir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                if Path(name).name in _SHADOWED_SYSTEM_LIBS:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if (unix_mode & 0o170000) == 0o120000:
                    link_target = archive.read(info).decode("utf-8", "replace").strip()
                    if link_target:
                        if dest.exists() or dest.is_symlink():
                            dest.unlink()
                        os.symlink(link_target, dest)
                    continue
                with archive.open(info) as source, open(dest, "wb") as output:
                    shutil.copyfileobj(source, output, 256 * 1024)
                permissions = unix_mode & 0o777
                if permissions:
                    os.chmod(dest, permissions | 0o600)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    (tmp / ".ready").write_text(stamp + "\n", encoding="utf-8")
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    os.replace(tmp, target)
    logger.info("FFmpeg payload ready")


def _ffmpeg_worker(zip_path: Path, target: Path, payload_id: str) -> None:
    global _ffmpeg_failure
    try:
        _extract_ffmpeg(zip_path, target, payload_id)
    except BaseException as exc:  # noqa: BLE001 - surfaced by _wait_ffmpeg
        _ffmpeg_failure = exc
        logger.exception("Bundled FFmpeg extraction failed")


def _start_ffmpeg_worker() -> None:
    """Start extracting the payload once, off the server-start critical path."""
    global _ffmpeg_thread
    with _ffmpeg_worker_lock:
        if _ffmpeg_thread is not None or _ffmpeg_worker_args is None:
            return
        zip_path, target, payload_id = _ffmpeg_worker_args
        thread = threading.Thread(
            target=_ffmpeg_worker,
            args=(zip_path, target, payload_id),
            name="vidgrab-ffmpeg-extract",
            daemon=True,
        )
        _ffmpeg_thread = thread
        thread.start()


def _probe_ffmpeg_version() -> str | None:
    ffmpeg = _ffmpeg_binary or os.environ.get("VIDGRAB_FFMPEG_LOCATION", "")
    if not ffmpeg:
        return None
    try:
        import subprocess

        result = subprocess.run(
            [ffmpeg, "-version"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    lines = (result.stdout or result.stderr or "").splitlines()
    if not lines:
        return None
    version = lines[0].strip()[:120]
    if version:
        os.environ["VIDGRAB_FFMPEG_VERSION_HINT"] = version
        _save_ffmpeg_version(version)
    return version or None


def _wait_ffmpeg() -> None:
    """Make sure FFmpeg is extracted and usable (called only when needed)."""
    _start_ffmpeg_worker()
    thread = _ffmpeg_thread
    if thread is not None:
        thread.join()
    failure = _ffmpeg_failure
    if failure is not None:
        raise RuntimeError(
            f"Bundled FFmpeg extraction failed: {type(failure).__name__}: {failure}"
        ) from failure
    version_path = _ffmpeg_version_path
    cached = ""
    if version_path is not None:
        try:
            cached = version_path.read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError):
            cached = ""
    if cached:
        os.environ["VIDGRAB_FFMPEG_VERSION_HINT"] = cached[:120]
        return
    probed = _probe_ffmpeg_version()
    if not probed:
        raise RuntimeError("Bundled FFmpeg could not be started on this device.")
    os.environ["VIDGRAB_FFMPEG_VERSION_HINT"] = probed[:120]


def _save_ffmpeg_version(version: str | None) -> None:
    version_path = _ffmpeg_version_path
    if version_path is None or not version:
        return
    try:
        version_path.write_text(str(version).strip()[:120] + "\n", encoding="utf-8")
    except OSError:
        logger.debug("Could not cache FFmpeg version", exc_info=True)


def _configure_hardware_encoder() -> bool:
    """Prefer Android's MediaCodec H.264 encoder for 4K conversions.

    ``tvcompat`` falls back to software libx264 automatically when the device
    has no usable encoder, so enabling this by default is safe. An explicit
    ``VIDGRAB_HARDWARE_ENCODER`` (including an empty value) is respected.
    """
    if "VIDGRAB_HARDWARE_ENCODER" in os.environ:
        return bool(os.environ.get("VIDGRAB_HARDWARE_ENCODER", "").strip())
    os.environ["VIDGRAB_HARDWARE_ENCODER"] = "h264_mediacodec"
    logger.info("Hardware H.264 encoder enabled (h264_mediacodec, software fallback available)")
    return True


def _configure_quickjs_runtime(native: Path) -> bool:
    """Enable the bundled QuickJS-ng binary for yt-dlp's JS challenge solver.

    yt-dlp 2026.12.x only uses its ``tv_samsung`` YouTube client (needed to
    avoid the sign-in/bot check on many public videos) when a supported JS
    runtime is available. The APK ships QuickJS-ng as an executable native
    library (``libqjs-bin.so``) plus its shared library (``libqjs.so``), which
    Android extracts into ``nativeLibraryDir``. Point yt-dlp at it unless the
    user explicitly configured another runtime.
    """
    qjs_bin = native / "libqjs-bin.so"
    qjs_lib = native / "libqjs.so"
    if not (qjs_bin.is_file() and qjs_lib.is_file()):
        logger.warning(
            "Bundled QuickJS runtime not found (bin=%s, lib=%s)",
            qjs_bin.is_file(),
            qjs_lib.is_file(),
        )
        return False

    # qjs is dynamically linked against libqjs.so and has a Termux RUNPATH;
    # the app's nativeLibraryDir must be searchable by the linker.
    ld_parts = [part for part in os.environ.get("LD_LIBRARY_PATH", "").split(":") if part]
    native_str = str(native)
    if native_str not in ld_parts:
        ld_parts.insert(0, native_str)
        os.environ["LD_LIBRARY_PATH"] = ":".join(ld_parts)

    if not os.environ.get("VIDGRAB_JS_RUNTIMES", "").strip():
        os.environ["VIDGRAB_JS_RUNTIMES"] = "quickjs"
    selected = [
        part.strip().lower()
        for part in os.environ.get("VIDGRAB_JS_RUNTIMES", "").split(",")
        if part.strip()
    ]
    if "quickjs" in selected or "auto" in selected:
        runtime_options: dict[str, object] = {}
        raw_options = os.environ.get("VIDGRAB_JS_RUNTIME_OPTIONS", "").strip()
        if raw_options:
            try:
                parsed = json.loads(raw_options)
                if isinstance(parsed, dict):
                    runtime_options = parsed
            except (TypeError, ValueError):
                runtime_options = {}
        quickjs_options = runtime_options.get("quickjs")
        quickjs_options = dict(quickjs_options) if isinstance(quickjs_options, dict) else {}
        quickjs_options.setdefault("path", str(qjs_bin))
        runtime_options["quickjs"] = quickjs_options
        os.environ["VIDGRAB_JS_RUNTIME_OPTIONS"] = json.dumps(runtime_options)
    os.environ["VIDGRAB_QUICKJS_PATH"] = str(qjs_bin)
    logger.info("Bundled QuickJS runtime enabled (%s)", qjs_bin)
    return True


def _configure_runtime(
    native_lib_dir: str,
    data_dir: str,
    cache_dir: str,
    no_backup_dir: str,
    external_files_dir: str,
    payload_id: str = "",
) -> None:
    """Prepare os.environ for Settings.from_env() and yt-dlp subprocesses."""
    global _runtime_ready, _ffmpeg_thread, _ffmpeg_failure
    global _ffmpeg_root, _ffmpeg_version_path, _ffmpeg_worker_args
    global _ffmpeg_binary
    native = Path(native_lib_dir)
    data = Path(data_dir)
    cache = Path(cache_dir)
    no_backup = Path(no_backup_dir)
    data.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    no_backup.mkdir(parents=True, exist_ok=True)

    temp_dir = cache / "vidgrab-tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(temp_dir)
    os.environ["TEMP"] = str(temp_dir)
    os.environ["TMP"] = str(temp_dir)
    os.environ["VIDGRAB_DATA_DIR"] = str(data)
    os.environ["VIDGRAB_EMBEDDED"] = "1"
    os.environ["VIDGRAB_SUPERVISED"] = "0"

    ffmpeg_zip = native / "libffmpeg.zip.so"
    ffmpeg_bin = native / "libffmpeg.so"
    ffprobe_bin = native / "libffprobe.so"
    if ffmpeg_zip.is_file() and ffmpeg_bin.is_file():
        ffmpeg_root = no_backup / "ffmpeg"
        _ffmpeg_root = ffmpeg_root
        # Keep the cached version next to (not inside) the extracted folder so
        # it survives payload replacement and can be read synchronously.
        _ffmpeg_version_path = no_backup / "ffmpeg.version"
        _ffmpeg_binary = str(ffmpeg_bin)
        # Migrate the v1.4.2 version cache stored inside the extraction folder
        # so the first post-update launch also skips spawning ffmpeg -version.
        if not _ffmpeg_version_path.is_file():
            for legacy_version in (ffmpeg_root / ".version", ffmpeg_root / "usr" / ".version"):
                try:
                    if legacy_version.is_file():
                        line = legacy_version.read_text(encoding="utf-8").splitlines()[0].strip()
                        if line.lower().startswith("ffmpeg version"):
                            _ffmpeg_version_path.write_text(line[:120] + "\n", encoding="utf-8")
                        break
                except (OSError, IndexError):
                    continue
        # Do NOT extract synchronously here. The server binds and answers
        # /health with the bundled version hint immediately; extraction runs
        # on a background thread after startup (and is joined only by jobs
        # that actually invoke FFmpeg).
        _ffmpeg_failure = None
        _ffmpeg_thread = None
        _ffmpeg_worker_args = (ffmpeg_zip, ffmpeg_root, (payload_id or "").strip())
        # Re-arm the process-wide runtime waiter for this server instance.
        try:
            from app import runtime as backend_runtime

            backend_runtime.register_ffmpeg_waiter(_wait_ffmpeg)
        except Exception:  # pragma: no cover - defensive
            logger.debug("Could not register FFmpeg waiter", exc_info=True)
        try:
            cached_hint = _ffmpeg_version_path.read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError):
            cached_hint = ""
        os.environ["VIDGRAB_FFMPEG_VERSION_HINT"] = (cached_hint or _BUNDLED_FFMPEG_VERSION)[:120]
        lib_dir = ffmpeg_root / "usr" / "lib"
        # The extracted directory holds the FFmpeg shared libraries (including
        # the Termux base libraries they depend on). The native library
        # directory holds the executable libffmpeg.so / libffprobe.so binaries
        # and is executable under Android 10+ W^X rules; app data is used only
        # for dlopen-able shared libraries.
        ld_parts = [str(lib_dir), str(native)]
        existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
        if existing_ld:
            ld_parts.extend(part for part in existing_ld.split(":") if part)
        seen_parts: list[str] = []
        for part in ld_parts:
            if part and part not in seen_parts:
                seen_parts.append(part)
        os.environ["LD_LIBRARY_PATH"] = ":".join(seen_parts)
        os.environ["VIDGRAB_FFMPEG_LOCATION"] = str(ffmpeg_bin)
        logger.info("Bundled FFmpeg binaries enabled (ffprobe=%s)", ffprobe_bin.is_file())
    else:
        logger.warning(
            "Bundled FFmpeg payload not found (zip=%s, ffmpeg=%s)",
            ffmpeg_zip.is_file(),
            ffmpeg_bin.is_file(),
        )

    _configure_hardware_encoder()
    _configure_quickjs_runtime(native)

    if not os.environ.get("YTDLP_COOKIES_FILE"):
        candidates = [
            data.parent / "cookies.txt",
            data / "cookies.txt",
        ]
        if external_files_dir:
            candidates.append(Path(external_files_dir) / "cookies.txt")
        for candidate in candidates:
            try:
                if candidate.is_file():
                    os.environ["YTDLP_COOKIES_FILE"] = str(candidate)
                    logger.info("Using cookies file %s", candidate)
                    break
            except OSError:
                continue

    _runtime_ready = True


def _build_server(port: int):
    import uvicorn

    # FFmpeg extraction is deliberately NOT awaited here: /health can answer
    # immediately using the bundled capability/version hint, while extraction
    # proceeds in the background after uvicorn binds its listener.
    # Importing app.main creates the Starlette app from the environment that
    # _configure_runtime() just prepared. Do not call create_app() a second
    # time: that would create a duplicate JobManager / thread pool.
    from app import main as backend_main

    settings = backend_main.app.state.settings
    logger.info(
        "Starting embedded VidGrab backend on 127.0.0.1:%s (version=%s, data=%s)",
        port,
        settings.version,
        settings.data_dir,
    )
    config = uvicorn.Config(
        backend_main.app,
        host="127.0.0.1",
        port=int(port),
        loop="asyncio",
        http="h11",
        ws="none",
        lifespan="on",
        access_log=False,
        log_level="info",
        timeout_keep_alive=30,
        backlog=512,
        limit_concurrency=256,
        timeout_graceful_shutdown=10,
    )
    return uvicorn.Server(config)


def _serve(server) -> None:
    server.run()


def run_server(
    port: int,
    native_lib_dir: str,
    data_dir: str,
    cache_dir: str,
    no_backup_dir: str,
    external_files_dir: str = "",
    payload_id: str = "",
) -> None:
    """Blocking entry point called from Kotlin's dedicated server thread."""
    global _server, _server_error
    try:
        _configure_runtime(
            native_lib_dir,
            data_dir,
            cache_dir,
            no_backup_dir,
            external_files_dir,
            payload_id,
        )
        server = _build_server(int(port))
        with _server_lock:
            _server = server
            _server_error = ""
        failures: list[BaseException] = []

        # Run uvicorn on a non-main Python thread so its signal handling is a
        # no-op (uvicorn skips signal.signal when threading.current_thread()
        # isn't the main thread). asyncio works normally off the main thread.
        def _runner() -> None:
            try:
                _serve(server)
            except BaseException as exc:  # noqa: BLE001
                failures.append(exc)
                logger.exception("Embedded server stopped with an error")

        worker = threading.Thread(target=_runner, name="vidgrab-uvicorn", daemon=False)
        worker.start()

        # Warm yt-dlp only after uvicorn has bound its listener (plus a short
        # beat for the first health probe), so heavy imports never compete with
        # server startup or the Online transition.
        def _warm_when_ready() -> None:
            deadline = time.monotonic() + 20.0
            while (
                not getattr(server, "started", False)
                and not getattr(server, "should_exit", False)
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            if not getattr(server, "started", False):
                return
            # Start FFmpeg extraction off the startup path, then warm yt-dlp.
            # Both run in the background while /health is already reachable.
            _start_ffmpeg_worker()
            time.sleep(0.12)
            if getattr(server, "should_exit", False):
                return
            try:
                from app import main as backend_main

                backend_main.warm_up()
            except Exception:  # pragma: no cover - warm-up is best-effort
                logger.debug("yt-dlp background warm-up failed", exc_info=True)

        threading.Thread(
            target=_warm_when_ready,
            name="vidgrab-ytdlp-warmup",
            daemon=True,
        ).start()
        worker.join()
        # If extraction never got started (e.g. server exited before the
        # listener came up) make sure no background task is left dangling.
        if failures:
            exc = failures[0]
            message = f"{type(exc).__name__}: {exc}"
            with _server_lock:
                _server_error = message
            raise RuntimeError(message) from exc
    except BaseException as exc:  # noqa: BLE001 - propagate a readable error to Kotlin
        with _server_lock:
            if not _server_error:
                _server_error = f"{type(exc).__name__}: {exc}"
        raise


def stop_server() -> None:
    """Ask the running uvicorn server to exit gracefully."""
    with _server_lock:
        server = _server
    if server is not None:
        try:
            server.should_exit = True
        except Exception:  # pragma: no cover - defensive
            pass


def last_error() -> str:
    with _server_lock:
        return _server_error
