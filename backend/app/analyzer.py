"""Video metadata analysis, format catalog caching, and runtime diagnostics."""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import instagram as instagram_fast
from . import pornhub as pornhub_fast
from . import youtube
from .config import Settings
from .errors import (
    INSTAGRAM_FETCH_FAILED_MESSAGE,
    INSTAGRAM_RATE_LIMITED_MESSAGE,
    AppError,
    describe_exception_for_log,
    friendly_ytdlp_error,
)
from .formatting import (
    clean_text,
    format_duration,
    format_upload_date,
    format_views,
    friendly_platform,
)
from .formats import FormatCatalog, NoFormatsError, OptionSpec, build_format_catalog
from .security import UrlValidationError, validate_media_url

logger = logging.getLogger("vidgrab.analyzer")

# When the embed fast path already identified a transient Instagram failure
# (rate limit/missing context), prefer its specific user-facing reason over
# yt-dlp's generic extraction failures.
_INSTAGRAM_FALLBACK_CODES = frozenset(
    {
        "analyze_failed",
        "extract_failed",
        "format_unavailable",
        "no_formats",
        "unsupported_url",
        "video_unavailable",
        "instagram_fetch_failed",
    }
)


def _prefer_instagram_fast_failure(
    fast_failure: instagram_fast.InstagramFastError | None,
    fallback_code: str,
) -> bool:
    """Decide whether the fast-path failure reason should replace yt-dlp's.

    Rate-limit/fetch failures from the lightweight public path are more
    actionable than yt-dlp's generic extraction/login errors. A soft
    "unavailable" verdict must not override yt-dlp's failure unless yt-dlp
    itself reported the video unavailable: public posts can transiently get a
    login/empty shell from one layer and should never be mislabeled removed.
    """
    if fast_failure is None or fallback_code not in _INSTAGRAM_FALLBACK_CODES:
        return False
    if fast_failure.code == "instagram_unavailable":
        return fallback_code == "video_unavailable"
    return True
# When the regional-host PornHub fast path failed transiently and yt-dlp's
# own extractor (which forces www.*) also failed, keep the fast path's
# clearer reason instead of a generic extraction error.
_PORNHUB_FALLBACK_CODES = frozenset(
    {
        "analyze_failed",
        "extract_failed",
        "format_unavailable",
        "video_unavailable",
        "download_failed",
        "geo_restricted",
        "pornhub_unavailable",
        "pornhub_blocked",
        "pornhub_fetch_failed",
        "network_error",
        "timeout",
        "unsupported_url",
    }
)


@dataclass
class AnalysisRecord:
    id: str
    url: str
    title: str
    platform: str
    uploader: str
    base_filename: str
    created_at: float
    expires_at: float
    groups: list[dict[str, Any]]
    specs: dict[str, OptionSpec]
    default_format: str
    default_option_id: str
    duration_seconds: int | None = None


class AnalysisStore:
    """In-memory, thread-safe cache of analysis results and their option specs."""

    def __init__(self, ttl_seconds: int):
        self.ttl_seconds = ttl_seconds
        self._items: dict[str, AnalysisRecord] = {}
        self._lock = threading.Lock()

    def put(self, record: AnalysisRecord) -> None:
        with self._lock:
            self._items[record.id] = record

    def get(self, analysis_id: str, *, now: float | None = None) -> AnalysisRecord | None:
        current = now if now is not None else time.time()
        with self._lock:
            record = self._items.get(analysis_id)
            if record is None:
                return None
            if record.expires_at <= current:
                self._items.pop(analysis_id, None)
                return None
            return record

    def purge_expired(self, *, now: float | None = None) -> int:
        current = now if now is not None else time.time()
        with self._lock:
            expired = [key for key, rec in self._items.items() if rec.expires_at <= current]
            for key in expired:
                self._items.pop(key, None)
            return len(expired)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# yt-dlp pulls in a large extractor tree. Import it on first use (or from the
# embedded server's background warm-up thread) so the local HTTP server can bind
# and answer /health as soon as the app opens. Tests still monkeypatch the
# module-level attribute before calling into the analyzer.
YoutubeDL = None
_YT_DLP_VERSION_FALLBACK = "2026.12.12"
# Keep /health fast without touching package metadata on the event loop; the
# background warm-up refreshes this from the installed distribution.
_yt_dlp_version_cache: str | None = _YT_DLP_VERSION_FALLBACK


def _youtube_dl_class():
    global YoutubeDL
    cls = YoutubeDL
    if cls is None:
        from yt_dlp import YoutubeDL as real_youtube_dl

        cls = real_youtube_dl
        YoutubeDL = cls
    return cls


def refresh_yt_dlp_version() -> str:
    global _yt_dlp_version_cache
    try:
        from importlib.metadata import version as package_version

        _yt_dlp_version_cache = package_version("yt-dlp")
    except Exception:
        _yt_dlp_version_cache = _YT_DLP_VERSION_FALLBACK
    return str(_yt_dlp_version_cache)


def yt_dlp_version() -> str:
    return str(_yt_dlp_version_cache or _YT_DLP_VERSION_FALLBACK)


def _find_binary(settings: Settings, name: str) -> str | None:
    location = settings.ffmpeg_location
    if location:
        candidate = Path(location).expanduser()
        if candidate.is_dir():
            for candidate_name in (name, f"lib{name}.so"):
                direct = candidate / candidate_name
                if direct.is_file():
                    return str(direct)
        elif candidate.is_file():
            # Mirrors yt-dlp's ffmpeg_location logic: a path to libffmpeg.so
            # (as bundled in the Android APK) also finds libffprobe.so next to it.
            if name == "ffmpeg":
                return str(candidate)
            if "ffmpeg" in candidate.name:
                sibling = candidate.with_name(candidate.name.replace("ffmpeg", name))
                if sibling.is_file():
                    return str(sibling)
            for sibling_name in (name, f"lib{name}.so"):
                sibling = candidate.with_name(sibling_name)
                if sibling.is_file():
                    return str(sibling)
        found = shutil.which(location)
        if found:
            return found
    return shutil.which(name)


def detect_ffmpeg(settings: Settings) -> tuple[bool, str | None]:
    """Return (available, version line). Both ffmpeg and ffprobe are required."""
    ffmpeg = _find_binary(settings, "ffmpeg")
    ffprobe = _find_binary(settings, "ffprobe")
    if not ffmpeg or not ffprobe:
        return False, None
    # The embedded server caches the first detection alongside the extracted
    # payload so later launches can answer /health without spawning FFmpeg.
    hint = os.getenv("VIDGRAB_FFMPEG_VERSION_HINT", "").strip()
    if hint:
        return True, hint[:120]
    try:
        result = subprocess.run(
            [ffmpeg, "-version"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False, None
    if result.returncode != 0:
        return False, None
    first_line = (result.stdout or result.stderr or "").splitlines()[0:1]
    version = first_line[0].strip()[:120] if first_line else None
    return True, version


def _pick_thumbnail(info: dict[str, Any]) -> str | None:
    def valid(url: Any) -> str | None:
        if isinstance(url, str) and url.lower().startswith(("http://", "https://")):
            return url
        return None

    primary = valid(info.get("thumbnail"))
    if primary:
        return primary
    thumbnails = info.get("thumbnails")
    if isinstance(thumbnails, list):
        candidates: list[tuple[int, str]] = []
        for thumb in thumbnails:
            if not isinstance(thumb, dict):
                continue
            url = valid(thumb.get("url"))
            if not url:
                continue
            width = thumb.get("width")
            try:
                width_int = int(width) if width else 0
            except (TypeError, ValueError):
                width_int = 0
            # Prefer a reasonably sized 16:9-ish preview, capped at 1280.
            score = width_int if 0 < width_int <= 1280 else (640 if width_int == 0 else 1280 - min(width_int - 1280, 500))
            candidates.append((score, url))
        if candidates:
            candidates.sort(key=lambda pair: pair[0], reverse=True)
            return candidates[0][1]
    return None


def _is_playlist_like(info: dict[str, Any]) -> bool:
    if info.get("_type") in {"playlist", "multi_video"}:
        return True
    entries = info.get("entries")
    if entries and not info.get("formats"):
        return True
    return False


@dataclass
class _AnalyzedVideo:
    """Immutable analysis result that can be cached and re-issued."""

    title: str
    description: str
    thumbnail: str | None
    duration_seconds: int | None
    uploader: str
    platform: str
    extractor: str
    extractor_key: str
    webpage_url: str
    view_count: int | None
    upload_date: str
    groups: list[dict[str, Any]]
    specs: dict[str, OptionSpec]
    default_format: str
    default_option_id: str


@dataclass
class _CacheEntry:
    expires_at: float
    video: _AnalyzedVideo


@dataclass
class _Flight:
    """Coordinates concurrent analyses of the same URL (single-flight)."""

    event: threading.Event = field(default_factory=threading.Event)
    error: AppError | None = None


class Analyzer:
    def __init__(self, settings: Settings, store: AnalysisStore, ffmpeg_available: bool):
        self.settings = settings
        self.store = store
        self.ffmpeg_available = ffmpeg_available
        self._cache_lock = threading.Lock()
        self._cache: "OrderedDict[str, _CacheEntry]" = OrderedDict()
        self._inflight: dict[str, _Flight] = {}
        self._max_cache_entries = max(1, settings.analysis_cache_max_entries)
        # Limit simultaneous yt-dlp metadata extractions so a burst of links
        # cannot exhaust memory/CPU on a phone. Requests beyond the limit wait
        # briefly for a slot (and identical URLs are already de-duplicated).
        self._analysis_slots = threading.BoundedSemaphore(max(1, settings.max_concurrent_analyses))

    # ------------------------------------------------------------- url cache
    def _cache_get(self, url: str, now: float) -> _AnalyzedVideo | None:
        with self._cache_lock:
            entry = self._cache.get(url)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._cache.pop(url, None)
                return None
            self._cache.move_to_end(url)
            return entry.video

    def _cache_put(self, url: str, video: _AnalyzedVideo) -> None:
        ttl = self.settings.analysis_cache_seconds
        if ttl <= 0:
            return
        with self._cache_lock:
            self._cache[url] = _CacheEntry(expires_at=time.time() + ttl, video=video)
            self._cache.move_to_end(url)
            while len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)

    def _acquire_flight(self, url: str) -> tuple[_Flight, bool]:
        with self._cache_lock:
            existing = self._inflight.get(url)
            if existing is not None:
                return existing, False
            flight = _Flight()
            self._inflight[url] = flight
            return flight, True

    def _release_flight(self, url: str, flight: _Flight) -> None:
        with self._cache_lock:
            if self._inflight.get(url) is flight:
                self._inflight.pop(url, None)
        flight.event.set()

    def purge_expired(self, *, now: float | None = None) -> int:
        current = now if now is not None else time.time()
        with self._cache_lock:
            expired = [key for key, entry in self._cache.items() if entry.expires_at <= current]
            for key in expired:
                self._cache.pop(key, None)
            return len(expired)

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    @property
    def cache_size(self) -> int:
        with self._cache_lock:
            return len(self._cache)

    # ------------------------------------------------------------ extraction
    def _friendly_error(self, exc: Exception) -> AppError:
        code, message = friendly_ytdlp_error(
            exc,
            cookies_configured=bool(self.settings.cookies_file and self.settings.cookies_file.is_file()),
        )
        return AppError(422, code, message)

    def _extract_info(self, ydl: YoutubeDL, url: str) -> dict[str, Any]:
        try:
            info = ydl.extract_info(url, download=False)
        except Exception as exc:  # yt-dlp raises DownloadError and others
            logger.warning("yt-dlp analyze failed: %s", describe_exception_for_log(exc))
            raise self._friendly_error(exc) from exc
        if not isinstance(info, dict):
            raise AppError(
                422,
                "analyze_failed",
                "Couldn't read details for this link. Make sure it points to a video page.",
            )
        return info

    def _extract_video(self, url: str) -> _AnalyzedVideo:
        # Public Instagram posts/reels are read from the lightweight public
        # embed page first. This avoids yt-dlp's slow, frequently login-gated
        # profile GraphQL path. Private/blocked/carousel/photo posts fail with
        # a precise error; any transient fast-path miss falls back to yt-dlp
        # (including when a cookies file is configured for authorized content).
        info: dict[str, Any] | None = None
        instagram_failure: instagram_fast.InstagramFastError | None = None
        pornhub_failure: pornhub_fast.PornhubFastError | None = None
        cookies_configured = bool(
            self.settings.cookies_file and self.settings.cookies_file.is_file()
        )
        if instagram_fast.is_instagram_url(url):
            try:
                info = instagram_fast.fetch_instagram_fast_info(
                    url,
                    timeout=float(self.settings.analyze_socket_timeout),
                    proxy=self.settings.proxy,
                )
            except instagram_fast.InstagramFastError as exc:
                # Only a confirmed photo/carousel is final. Removed/blocked/
                # unavailable verdicts from the lightweight public HTML paths
                # can be transient login/rate-limit shells, so always give
                # yt-dlp a chance before surfacing them.
                permanent_block = exc.permanent and (
                    exc.code in {
                        "playlist_unsupported",
                        "instagram_no_video",
                    }
                    or (exc.code == "instagram_private" and not cookies_configured)
                )
                if permanent_block:
                    logger.info(
                        "Instagram embed fast path rejected the link (%s): %s",
                        exc.code,
                        describe_exception_for_log(exc),
                    )
                    raise AppError(422, exc.code, exc.message) from exc
                instagram_failure = exc
                logger.info(
                    "Instagram fast path unavailable (%s); trying yt-dlp",
                    exc.code,
                )
            except Exception as exc:
                logger.warning(
                    "Instagram embed fast path crashed: %s",
                    describe_exception_for_log(exc),
                )

        # Public PornHub videos are resolved from the host the user pasted
        # (for example fr.pornhub.org) instead of yt-dlp's forced www.* host.
        # Premium/paywalled domains are never handled here.
        if info is None and pornhub_fast.is_pornhub_url(url):
            try:
                info = pornhub_fast.fetch_pornhub_fast_info(
                    url,
                    timeout=float(self.settings.analyze_socket_timeout),
                    proxy=self.settings.proxy,
                )
            except pornhub_fast.PornhubFastError as exc:
                if exc.permanent and not cookies_configured:
                    logger.info(
                        "PornHub fast path rejected the link (%s): %s",
                        exc.code,
                        describe_exception_for_log(exc),
                    )
                    raise AppError(422, exc.code, exc.message) from exc
                pornhub_failure = exc
                logger.info(
                    "PornHub fast path unavailable (%s); trying yt-dlp",
                    exc.code,
                )
            except Exception as exc:
                logger.warning(
                    "PornHub fast path crashed: %s",
                    describe_exception_for_log(exc),
                )

        if info is None:
            base_options = self.settings.yt_dlp_common_options()
            base_options.update(
                {
                    "skip_download": True,
                    # A single video page can include a playlist parameter; only
                    # ever process the one requested item.
                    "playlist_items": "1",
                }
            )
            attempt_options: list[dict[str, Any]] = []
            if youtube.is_youtube_url(url) and self.settings.js_runtimes:
                # Fast path: visionos needs no JS challenge. If YouTube asks it
                # for a sign-in check, retry with the JS-enabled default clients
                # (tv_samsung + visionos) using the bundled QuickJS runtime.
                attempt_options.append(youtube.fast_visionos_options(base_options))
            attempt_options.append(base_options)

            for index, options in enumerate(attempt_options):
                has_fallback = index + 1 < len(attempt_options)
                try:
                    youtube_dl = _youtube_dl_class()
                    with youtube_dl(options) as ydl:
                        info = self._extract_info(ydl, url)
                    if (
                        has_fallback
                        and isinstance(info, dict)
                        and not _is_playlist_like(info)
                        and not info.get("formats")
                    ):
                        logger.info(
                            "YouTube visionos client returned no formats; retrying with JS challenge clients"
                        )
                        info = None
                        continue
                    break
                except AppError as exc:
                    if has_fallback and exc.code in youtube.YOUTUBE_FAST_RETRY_CODES:
                        logger.info(
                            "YouTube visionos client failed (%s); retrying with JS challenge clients",
                            exc.code,
                        )
                        info = None
                        continue
                    if (
                        instagram_fast.is_instagram_url(url)
                        and exc.code in {"login_required", "bot_check"}
                    ):
                        # Anonymous Instagram extraction often falls back to
                        # a login/rate shell for public posts. Never surface
                        # the generic "Login required" wording for them.
                        if exc.code == "bot_check":
                            exc = AppError(
                                422,
                                "instagram_rate_limited",
                                INSTAGRAM_RATE_LIMITED_MESSAGE,
                            )
                        else:
                            exc = AppError(
                                422,
                                "instagram_fetch_failed",
                                INSTAGRAM_FETCH_FAILED_MESSAGE,
                            )
                    if _prefer_instagram_fast_failure(instagram_failure, exc.code):
                        raise AppError(422, instagram_failure.code, instagram_failure.message) from exc
                    if pornhub_failure is not None and exc.code in _PORNHUB_FALLBACK_CODES:
                        raise AppError(422, pornhub_failure.code, pornhub_failure.message) from exc
                    raise exc
                except Exception as exc:
                    error = self._friendly_error(exc)
                    if has_fallback and error.code in youtube.YOUTUBE_FAST_RETRY_CODES:
                        logger.info(
                            "YouTube visionos client failed (%s); retrying with JS challenge clients",
                            error.code,
                        )
                        info = None
                        continue
                    if (
                        instagram_fast.is_instagram_url(url)
                        and error.code in {"login_required", "bot_check"}
                    ):
                        if error.code == "bot_check":
                            error = AppError(
                                422,
                                "instagram_rate_limited",
                                INSTAGRAM_RATE_LIMITED_MESSAGE,
                            )
                        else:
                            error = AppError(
                                422,
                                "instagram_fetch_failed",
                                INSTAGRAM_FETCH_FAILED_MESSAGE,
                            )
                    logger.warning("yt-dlp setup failed: %s", describe_exception_for_log(exc))
                    if _prefer_instagram_fast_failure(instagram_failure, error.code):
                        raise AppError(422, instagram_failure.code, instagram_failure.message) from exc
                    if pornhub_failure is not None and error.code in _PORNHUB_FALLBACK_CODES:
                        raise AppError(422, pornhub_failure.code, pornhub_failure.message) from exc
                    raise error from exc

        if _is_playlist_like(info):
            raise AppError(
                422,
                "playlist_unsupported",
                "Playlists, channels, and profiles aren't supported. Paste a link to a single video.",
            )

        live_status = str(info.get("live_status") or "").lower()
        if info.get("is_live") or live_status in {"is_live", "is_upcoming"}:
            raise AppError(
                422,
                "live_unsupported",
                "Live streams and upcoming premieres aren't supported yet. Try again once the video is available.",
            )

        duration = info.get("duration")
        try:
            duration_seconds = int(round(float(duration))) if duration is not None else None
        except (TypeError, ValueError):
            duration_seconds = None
        if duration_seconds is not None and duration_seconds <= 0:
            duration_seconds = None

        try:
            catalog: FormatCatalog = build_format_catalog(
                info, ffmpeg_available=self.ffmpeg_available
            )
        except NoFormatsError as exc:
            raise AppError(422, "no_formats", str(exc)) from exc

        title = clean_text(info.get("title") or info.get("fulltitle"), 180) or "Untitled video"
        uploader = clean_text(
            info.get("channel") or info.get("uploader") or info.get("creator"), 100
        )
        extractor_key = str(info.get("extractor_key") or info.get("extractor") or "")
        extractor = str(info.get("extractor") or extractor_key)
        platform = friendly_platform(extractor_key, extractor)
        webpage_url = info.get("webpage_url") or url
        if not isinstance(webpage_url, str) or not webpage_url.lower().startswith(("http://", "https://")):
            webpage_url = url

        view_count: int | None = None
        raw_views = info.get("view_count")
        if raw_views is not None:
            try:
                parsed_views = int(raw_views)
                if parsed_views >= 0:
                    view_count = parsed_views
            except (TypeError, ValueError):
                view_count = None

        upload_date = str(info.get("upload_date") or "")
        description = clean_text(info.get("description"), 600)

        return _AnalyzedVideo(
            title=title,
            description=description,
            thumbnail=_pick_thumbnail(info),
            duration_seconds=duration_seconds,
            uploader=uploader,
            platform=platform,
            extractor=extractor,
            extractor_key=extractor_key,
            webpage_url=webpage_url,
            view_count=view_count,
            upload_date=upload_date,
            groups=catalog.groups,
            specs=catalog.specs,
            default_format=catalog.default_format,
            default_option_id=catalog.default_option_id,
        )

    # -------------------------------------------------------------- responses
    def _respond(
        self,
        url: str,
        video: _AnalyzedVideo,
        *,
        cached: bool,
        started: float,
    ) -> dict[str, Any]:
        now = time.time()
        record = AnalysisRecord(
            id=secrets.token_urlsafe(12),
            url=url,
            title=video.title,
            platform=video.platform,
            uploader=video.uploader,
            base_filename=video.title,
            created_at=now,
            expires_at=now + self.settings.analysis_ttl_seconds,
            groups=video.groups,
            specs=video.specs,
            default_format=video.default_format,
            default_option_id=video.default_option_id,
            duration_seconds=video.duration_seconds,
        )
        self.store.put(record)
        self.store.purge_expired(now=now)

        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        logger.info(
            "Analyzed %s item (%s): %d options in %d formats%s in %d ms",
            video.platform,
            video.extractor_key or "unknown",
            len(video.specs),
            len(video.groups),
            " [cached]" if cached else "",
            elapsed_ms,
        )

        return {
            "analysis_id": record.id,
            "title": video.title,
            "description": video.description,
            "thumbnail": video.thumbnail,
            "duration_seconds": video.duration_seconds,
            "duration_text": format_duration(video.duration_seconds),
            "uploader": video.uploader,
            "platform": video.platform,
            "extractor": video.extractor or video.extractor_key,
            "webpage_url": video.webpage_url,
            "view_count": video.view_count,
            "view_count_text": format_views(video.view_count),
            "upload_date": video.upload_date,
            "upload_date_text": format_upload_date(video.upload_date),
            "formats": video.groups,
            "default_format": video.default_format,
            "default_option_id": video.default_option_id,
            "expires_in_seconds": self.settings.analysis_ttl_seconds,
            "cached": cached,
            "elapsed_ms": elapsed_ms,
        }

    def analyze(self, raw_url: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            url = validate_media_url(raw_url)
        except UrlValidationError as exc:
            raise AppError(400, "invalid_url", str(exc)) from exc

        if self.settings.analysis_cache_seconds > 0:
            cached_video = self._cache_get(url, time.time())
            if cached_video is not None:
                return self._respond(url, cached_video, cached=True, started=started)

        flight, owner = self._acquire_flight(url)
        if not owner:
            # Another request is already analyzing this URL; wait for its result.
            flight.event.wait(timeout=120.0)
            if flight.error is not None:
                raise AppError(flight.error.status_code, flight.error.code, flight.error.message)
            cached_video = self._cache_get(url, time.time())
            if cached_video is not None:
                return self._respond(url, cached_video, cached=True, started=started)
            raise AppError(
                503,
                "analyze_failed",
                "The analysis didn't finish in time. Please try again.",
            )

        try:
            # Acquire a bounded analysis slot only after becoming the flight
            # owner; duplicate requests wait on the flight event instead.
            acquired = self._analysis_slots.acquire(timeout=120.0)
            if not acquired:
                raise AppError(
                    503,
                    "server_busy",
                    "The server is busy analyzing other links. Wait a moment and try again.",
                )
            try:
                video = self._extract_video(url)
            finally:
                self._analysis_slots.release()
            self._cache_put(url, video)
            return self._respond(url, video, cached=False, started=started)
        except AppError as exc:
            flight.error = exc
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("yt-dlp analyze crashed: %s", describe_exception_for_log(exc))
            error = self._friendly_error(exc)
            flight.error = error
            raise error from exc
        finally:
            self._release_flight(url, flight)




__all__ = [
    "AnalysisRecord",
    "AnalysisStore",
    "Analyzer",
    "detect_ffmpeg",
    "yt_dlp_version",
]
