"""Application configuration loaded from environment variables."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def _env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value is not None else default


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = _env_str(name)
    if not raw:
        return list(default)
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items or list(default)


def _env_json(name: str, default: dict[str, Any]) -> dict[str, Any]:
    raw = _env_str(name)
    if not raw:
        return dict(default)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else dict(default)
    except (ValueError, TypeError):
        return dict(default)


def _env_int_clamped(name: str, default: int, minimum: int, maximum: int) -> int:
    return min(_env_int(name, default, minimum=minimum), maximum)


@dataclass
class Settings:
    app_name: str = "VidGrab API"
    version: str = "1.4.25"
    data_dir: Path = field(default_factory=lambda: BACKEND_ROOT / "data")
    api_key: str = ""
    cors_origins: list[str] = field(default_factory=lambda: ["*"])
    job_ttl_seconds: int = 6 * 3600
    # Failed jobs that still hold resumable .part files are retained longer
    # than ordinary finished jobs so the app can resume after network outages
    # or backend restarts without losing downloaded progress.
    resumable_job_ttl_seconds: int = 48 * 3600
    analysis_ttl_seconds: int = 1800
    analysis_cache_seconds: int = 900
    analysis_cache_max_entries: int = 512
    max_concurrent_downloads: int = 3
    max_concurrent_analyses: int = 4
    # Parallel connections for segmented sources (HLS/DASH fragments) and the
    # backend Range downloader. 16 is a good mobile default; up to 32 allowed.
    fragment_downloads: int = 16
    # Backend-side direct HTTP(S) streams use the parallel Range downloader
    # (disable with VIDGRAB_PARALLEL_HTTP=0 to force yt-dlp's single stream).
    parallel_http_downloads: bool = True
    # Keep yt-dlp's inner retry budget short so a dead connection surfaces
    # quickly; JobManager owns the longer resume window with short, capped
    # backoff and an immediate wake-up when Android reports the network is back.
    download_retries: int = 3
    download_fragment_retries: int = 3
    download_socket_timeout: int = 15
    download_retry_window_seconds: int = 86400
    download_retry_base_delay: float = 1.0
    download_retry_max_delay: float = 4.0
    analyze_socket_timeout: int = 12
    analyze_retries: int = 1
    cookies_file: Path | None = None
    proxy: str | None = None
    ffmpeg_location: str | None = None
    # Android hardware H.264 encoder (h264_mediacodec) for fast 4K/8K
    # conversion; automatically falls back to libx264 when unavailable.
    hardware_encoder: str = ""
    # Lower CPU priority for FFmpeg so the app UI stays responsive while a
    # long conversion runs (values are Linux nice levels, 0 = disabled).
    ffmpeg_priority_nice: int = 10
    js_runtimes: dict[str, Any] = field(default_factory=dict)
    debug: bool = False

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    def ensure_directories(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def yt_dlp_common_options(self) -> dict[str, Any]:
        """Options shared by analyze and download yt-dlp calls."""
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "nocolor": True,
            "no_color": True,
            "noplaylist": True,
            "cachedir": False,
            "socket_timeout": self.analyze_socket_timeout,
            "retries": self.analyze_retries,
            "extractor_retries": 1,
            "nocheckcertificate": False,
            # Skip the duplicate DASH manifest and translated subtitles, but
            # keep the HLS manifest: YouTube exposes its enhanced-bitrate
            # 1080p "Premium" stream (format 616, VP9) only as HLS, and
            # skipping HLS would hide that quality from the catalog. Direct
            # HTTPS duplicates still win whenever quality/label matches.
            "extractor_args": {
                "youtube": {"skip": ["dash", "translated_subs"]},
            },
        }
        if self.cookies_file and self.cookies_file.is_file():
            options["cookiefile"] = str(self.cookies_file)
        if self.proxy:
            options["proxy"] = self.proxy
        if self.ffmpeg_location:
            options["ffmpeg_location"] = self.ffmpeg_location
        if self.js_runtimes:
            options["js_runtimes"] = self.js_runtimes
        return options

    @classmethod
    def from_env(cls) -> "Settings":
        data_raw = _env_str("VIDGRAB_DATA_DIR")
        data_dir = Path(data_raw).expanduser() if data_raw else BACKEND_ROOT / "data"
        if not data_dir.is_absolute():
            data_dir = (BACKEND_ROOT / data_dir).resolve()

        cookies_raw = _env_str("YTDLP_COOKIES_FILE") or _env_str("VIDGRAB_COOKIES_FILE")
        cookies_file: Path | None = None
        if cookies_raw:
            path = Path(cookies_raw).expanduser()
            cookies_file = path if path.is_absolute() else (BACKEND_ROOT / path).resolve()

        ffmpeg_location = _env_str("VIDGRAB_FFMPEG_LOCATION") or None
        proxy = _env_str("VIDGRAB_PROXY") or None

        # yt-dlp needs a JavaScript runtime (plus yt-dlp-ejs) to solve
        # YouTube's JS challenges for its public-video player clients. The
        # Android launcher bundles QuickJS-ng under jniLibs and enables it
        # automatically; on other setups a runtime can be configured or
        # auto-detected:
        #   VIDGRAB_JS_RUNTIMES=node        (or deno / quickjs / bun / auto)
        #   VIDGRAB_JS_RUNTIME_OPTIONS={"quickjs":{"path":"/path/to/qjs"}}
        #   VIDGRAB_QUICKJS_PATH=/path/to/qjs
        runtime_options = _env_json("VIDGRAB_JS_RUNTIME_OPTIONS", {})
        quickjs_env_path = _env_str("VIDGRAB_QUICKJS_PATH")
        if quickjs_env_path:
            quickjs_options = runtime_options.get("quickjs")
            quickjs_options = dict(quickjs_options) if isinstance(quickjs_options, dict) else {}
            quickjs_options.setdefault("path", quickjs_env_path)
            runtime_options = {**runtime_options, "quickjs": quickjs_options}
        explicit_runtimes = [name.lower() for name in _env_list("VIDGRAB_JS_RUNTIMES", [])]
        runtime_names: list[str] = []

        def executable_path(options: Any) -> bool:
            if not isinstance(options, dict):
                return False
            raw_path = options.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return False
            candidate = Path(raw_path).expanduser()
            return candidate.is_file() and os.access(candidate, os.X_OK)

        if "auto" in explicit_runtimes:
            for runtime_name, binary_name in (
                ("deno", "deno"),
                ("node", "node"),
                ("quickjs", "qjs"),
                ("bun", "bun"),
            ):
                if shutil.which(binary_name) or executable_path(runtime_options.get(runtime_name)):
                    runtime_names.append(runtime_name)
        for name in explicit_runtimes:
            if name in {"deno", "node", "quickjs", "bun"} and name not in runtime_names:
                runtime_names.append(name)
        js_runtimes: dict[str, Any] = {}
        for runtime in runtime_names:
            options = runtime_options.get(runtime, {})
            js_runtimes[runtime] = dict(options) if isinstance(options, dict) else {}

        return cls(
            data_dir=data_dir,
            api_key=_env_str("VIDGRAB_API_KEY"),
            cors_origins=_env_list("VIDGRAB_CORS_ORIGINS", ["*"]),
            job_ttl_seconds=_env_int("VIDGRAB_JOB_TTL_SECONDS", 6 * 3600, minimum=60),
            resumable_job_ttl_seconds=_env_int("VIDGRAB_RESUMABLE_JOB_TTL_SECONDS", 48 * 3600, minimum=60),
            analysis_ttl_seconds=_env_int("VIDGRAB_ANALYSIS_TTL_SECONDS", 1800, minimum=60),
            analysis_cache_seconds=min(_env_int("VIDGRAB_ANALYSIS_CACHE_SECONDS", 900, minimum=0), 3600),
            analysis_cache_max_entries=_env_int_clamped("VIDGRAB_ANALYSIS_CACHE_MAX_ENTRIES", 512, 8, 2048),
            max_concurrent_downloads=_env_int_clamped("VIDGRAB_MAX_CONCURRENT_DOWNLOADS", 3, 1, 16),
            max_concurrent_analyses=_env_int_clamped("VIDGRAB_MAX_CONCURRENT_ANALYSES", 4, 1, 16),
            fragment_downloads=_env_int_clamped("VIDGRAB_FRAGMENT_DOWNLOADS", 16, 1, 32),
            parallel_http_downloads=(
                _env_str("VIDGRAB_PARALLEL_HTTP", "1").lower()
                not in {"0", "false", "no", "off"}
            ),
            download_retries=_env_int_clamped("VIDGRAB_DOWNLOAD_RETRIES", 3, 0, 20),
            download_fragment_retries=_env_int_clamped("VIDGRAB_DOWNLOAD_FRAGMENT_RETRIES", 3, 0, 20),
            download_socket_timeout=_env_int_clamped("VIDGRAB_DOWNLOAD_SOCKET_TIMEOUT", 15, 5, 300),
            download_retry_window_seconds=_env_int_clamped("VIDGRAB_DOWNLOAD_RETRY_WINDOW", 86400, 0, 172800),
            download_retry_base_delay=float(_env_int_clamped("VIDGRAB_DOWNLOAD_RETRY_BASE_MS", 1000, 1, 60000)) / 1000.0,
            download_retry_max_delay=float(_env_int_clamped("VIDGRAB_DOWNLOAD_RETRY_MAX_MS", 4000, 1, 300000)) / 1000.0,
            analyze_socket_timeout=_env_int_clamped("VIDGRAB_ANALYZE_SOCKET_TIMEOUT", 12, 5, 300),
            analyze_retries=_env_int_clamped("VIDGRAB_ANALYZE_RETRIES", 1, 0, 10),
            cookies_file=cookies_file,
            proxy=proxy,
            ffmpeg_location=ffmpeg_location,
            hardware_encoder=_env_str("VIDGRAB_HARDWARE_ENCODER"),
            ffmpeg_priority_nice=_env_int_clamped("VIDGRAB_FFMPEG_NICE", 10, 0, 19),
            js_runtimes=js_runtimes,
            debug=_env_str("VIDGRAB_DEBUG").lower() in {"1", "true", "yes", "on"},
        )
