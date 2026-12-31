"""Background download jobs, progress tracking, cancellation and cleanup."""

from __future__ import annotations

import json
import logging
import math
import mimetypes
import os
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from . import instagram as instagram_fast
from . import pornhub as pornhub_fast
from . import tvcompat
from . import youtube
from .analyzer import AnalysisRecord
from .config import Settings
from .errors import (
    INSTAGRAM_FETCH_FAILED_MESSAGE,
    INSTAGRAM_RATE_LIMITED_MESSAGE,
    AppError,
    describe_exception_for_log,
    friendly_ytdlp_error,
    is_transient_download_error,
)
from .formats import FORMAT_META, OptionSpec
from .security import build_download_filename

logger = logging.getLogger("vidgrab.jobs")

# Imported lazily (and warmed up in the background by the embedded server) —
# see analyzer.py for the rationale.
YoutubeDL = None


def _youtube_dl_class():
    global YoutubeDL
    cls = YoutubeDL
    if cls is None:
        from yt_dlp import YoutubeDL as real_youtube_dl

        cls = real_youtube_dl
        YoutubeDL = cls
        # Only the real downloader needs the parallel HTTP hook; tests that
        # inject a fake YoutubeDL class stay on their own path.
        from . import fast_http

        fast_http.install()
    return cls


ACTIVE_STATUSES = {"queued", "downloading", "processing"}
TERMINAL_STATUSES = {"ready", "failed", "cancelled"}
_TEMP_SUFFIXES = {".part", ".ytdl", ".tmp", ".temp", ".json", ".description"}
STATE_FILE = "job.json"
_OPTION_FIELDS = {f.name for f in fields(OptionSpec)}
_REQUIRED_OPTION_FIELDS = (
    "id",
    "kind",
    "output_ext",
    "format_selector",
    "quality",
    "quality_label",
    "quality_px",
    "fps_band",
    "resolution_label",
    "resolution",
    "fps",
    "width",
    "height",
    "size_bytes",
    "size_is_estimate",
    "size_text",
    "codec_text",
    "source",
    "is_merged",
    "needs_ffmpeg",
    "bitrate_kbps",
    "file_tag",
    "note",
)


def _option_to_state(option: OptionSpec) -> dict[str, Any]:
    return {
        "id": option.id,
        "kind": option.kind,
        "output_ext": option.output_ext,
        "format_selector": option.format_selector,
        "quality": option.quality,
        "quality_label": option.quality_label,
        "quality_px": option.quality_px,
        "fps_band": option.fps_band,
        "resolution_label": option.resolution_label,
        "resolution": option.resolution,
        "fps": option.fps,
        "width": option.width,
        "height": option.height,
        "size_bytes": option.size_bytes,
        "size_is_estimate": option.size_is_estimate,
        "size_text": option.size_text,
        "codec_text": option.codec_text,
        "source": option.source,
        "is_merged": option.is_merged,
        "needs_ffmpeg": option.needs_ffmpeg,
        "bitrate_kbps": option.bitrate_kbps,
        "file_tag": option.file_tag,
        "note": option.note,
        "recommended": option.recommended,
        "best_quality": option.best_quality,
    }


def _option_from_state(raw: Any) -> OptionSpec | None:
    if not isinstance(raw, dict):
        return None
    data = {key: raw[key] for key in _OPTION_FIELDS if key in raw}
    if any(key not in data for key in _REQUIRED_OPTION_FIELDS):
        return None
    try:
        return OptionSpec(**data)
    except (TypeError, ValueError):
        return None
_MIME_OVERRIDES = {
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
    "mov": "video/quicktime",
    "3gp": "video/3gpp",
    "ts": "video/mp2t",
    "flv": "video/x-flv",
    "avi": "video/x-msvideo",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "aac": "audio/aac",
}


class DownloadCancelled(Exception):
    """Raised from inside a yt-dlp hook to abort the download."""


class DownloadPaused(Exception):
    """Raised from inside a yt-dlp hook to pause without losing progress."""


def mime_type_for_ext(ext: str) -> str:
    clean = (ext or "").lower().lstrip(".")
    if clean in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[clean]
    guessed, _encoding = mimetypes.guess_type(f"file.{clean}")
    return guessed or "application/octet-stream"


class _YdlLogForwarder:
    """Route yt-dlp's internal messages through our logger at debug level."""

    def __init__(self, job_id: str):
        self.job_id = job_id

    def debug(self, msg: str) -> None:
        if msg:
            logger.debug("[job %s] %s", self.job_id, msg)

    def info(self, msg: str) -> None:
        self.debug(msg)

    def warning(self, msg: str) -> None:
        if msg:
            logger.debug("[job %s] warning: %s", self.job_id, msg)

    def error(self, msg: str) -> None:
        if msg:
            logger.warning("[job %s] yt-dlp: %s", self.job_id, msg)


@dataclass
class Job:
    id: str
    analysis_id: str
    url: str
    title: str
    platform: str
    option: OptionSpec
    format_id: str
    format_label: str
    filename: str
    job_dir: Path
    status: str = "queued"
    stage: str = "Waiting in queue…"
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: float | None = None
    eta_seconds: int | None = None
    conversion_percent: float | None = None
    conversion_speed: float | None = None
    error: str | None = None
    error_code: str | None = None
    file_path: Path | None = None
    file_size: int | None = None
    mime_type: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    paused_at: float | None = None
    retry_count: int = 0
    retrying: bool = False
    resumable: bool = False
    expected_duration: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    wake_event: threading.Event = field(default_factory=threading.Event)


class JobManager:
    def __init__(self, settings: Settings, ffmpeg_available: bool):
        self.settings = settings
        self.ffmpeg_available = ffmpeg_available
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()
        self._shutting_down = threading.Event()
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_concurrent_downloads,
            thread_name_prefix="vidgrab-dl",
        )
        settings.ensure_directories()
        self._restore_jobs()

    # ------------------------------------------------------------------ setup
    def _job_state(self, job: Job) -> dict[str, Any]:
        return {
            "job_id": job.id,
            "analysis_id": job.analysis_id,
            "url": job.url,
            "title": job.title,
            "platform": job.platform,
            "option": _option_to_state(job.option),
            "format_id": job.format_id,
            "format_label": job.format_label,
            "filename": job.filename,
            "status": job.status,
            "progress": job.progress,
            "downloaded_bytes": job.downloaded_bytes,
            "total_bytes": job.total_bytes,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "paused_at": job.paused_at,
            "completed_at": job.completed_at,
            "file_size": job.file_size,
            "mime_type": job.mime_type,
            "retry_count": job.retry_count,
            "resumable": bool(job.resumable),
            "expected_duration": job.expected_duration,
        }

    def _persist_job_locked(self, job: Job) -> None:
        if not job.job_dir.is_dir():
            return
        path = job.job_dir / STATE_FILE
        tmp = job.job_dir / (STATE_FILE + ".tmp")
        try:
            tmp.write_text(
                json.dumps(self._job_state(job), ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, path)
        except OSError:
            logger.debug("Could not persist job state for %s", job.id)

    def _persist_job(self, job: Job) -> None:
        with self._lock:
            self._persist_job_locked(job)

    def _remove_orphan(self, path: Path) -> None:
        try:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not remove orphaned job path %s", path)

    def _job_from_state(self, job_dir: Path, raw: Any) -> Job | None:
        if not isinstance(raw, dict):
            return None
        job_id = raw.get("job_id")
        url = raw.get("url")
        filename = raw.get("filename")
        option = _option_from_state(raw.get("option"))
        if (
            not isinstance(job_id, str)
            or not job_id
            or job_id != job_dir.name
            or not isinstance(url, str)
            or not url.startswith(("http://", "https://"))
            or not isinstance(filename, str)
            or not filename
            or filename != Path(filename).name
            or option is None
        ):
            return None
        status = str(raw.get("status") or "queued")
        if status not in ACTIVE_STATUSES | {"paused", "ready", "failed"}:
            return None
        try:
            job = Job(
                id=job_id,
                analysis_id=str(raw.get("analysis_id") or ""),
                url=url,
                title=str(raw.get("title") or "Untitled video"),
                platform=str(raw.get("platform") or ""),
                option=option,
                format_id=str(raw.get("format_id") or option.output_ext),
                format_label=str(raw.get("format_label") or option.output_ext.upper()),
                filename=filename,
                job_dir=job_dir,
                status=status,
                stage="Resuming after restart…",
                progress=max(0.0, min(100.0, float(raw.get("progress") or 0.0))),
                downloaded_bytes=max(0, int(raw.get("downloaded_bytes") or 0)),
                total_bytes=(int(raw["total_bytes"]) if raw.get("total_bytes") else None),
                created_at=float(raw.get("created_at") or time.time()),
                started_at=(float(raw["started_at"]) if raw.get("started_at") else None),
                paused_at=(float(raw["paused_at"]) if raw.get("paused_at") else None),
                completed_at=(float(raw["completed_at"]) if raw.get("completed_at") else None),
                file_size=(int(raw["file_size"]) if raw.get("file_size") else None),
                mime_type=str(raw.get("mime_type") or mime_type_for_ext(option.output_ext)),
                retry_count=max(0, int(raw.get("retry_count") or 0)),
                resumable=bool(raw.get("resumable")),
                expected_duration=(
                    float(raw["expected_duration"])
                    if raw.get("expected_duration")
                    else None
                ),
            )
        except (TypeError, ValueError):
            return None
        return job

    def _restore_jobs(self) -> None:
        """Restore persisted jobs and resume unfinished downloads automatically.

        Completed files stay downloadable for the wake-up watcher (or for a
        retried device save), active jobs continue from their ``.part`` files,
        and paused jobs remain paused until the user taps Resume.
        """
        jobs_dir = self.settings.jobs_dir
        if not jobs_dir.is_dir():
            return
        pending_active: list[Job] = []
        for child in sorted(jobs_dir.iterdir()):
            try:
                if not child.is_dir():
                    self._remove_orphan(child)
                    continue
                state_path = child / STATE_FILE
                if not state_path.is_file():
                    self._remove_orphan(child)
                    continue
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                job = self._job_from_state(child, raw)
                if job is None:
                    self._remove_orphan(child)
                    continue
                if job.status == "ready":
                    target = (child / job.filename).resolve()
                    if target.parent != child.resolve() or not target.is_file():
                        self._remove_orphan(child)
                        continue
                    job.file_path = target
                    job.file_size = target.stat().st_size
                    job.stage = "Ready"
                    job.completed_at = job.completed_at or time.time()
                    self._jobs[job.id] = job
                elif job.status == "paused":
                    job.stage = "Paused"
                    job.retrying = False
                    job.error = None
                    job.error_code = None
                    job.resumable = False
                    self._jobs[job.id] = job
                elif job.status == "failed":
                    if job.resumable:
                        # Connectity failed past the retry window before the
                        # process died. Keep the partial files and continue.
                        job.status = "queued"
                        job.stage = "Resuming after restart…"
                        job.error = None
                        job.error_code = None
                        job.retrying = False
                        job.resumable = False
                        self._jobs[job.id] = job
                        pending_active.append(job)
                    else:
                        self._remove_orphan(child)
                else:
                    job.status = "queued"
                    job.stage = "Resuming after restart…"
                    job.error = None
                    job.error_code = None
                    job.retrying = False
                    job.resumable = False
                    self._jobs[job.id] = job
                    pending_active.append(job)
            except (OSError, ValueError, TypeError):
                self._remove_orphan(child)
        if not pending_active:
            return
        logger.info("Restoring %d unfinished download job(s) after restart", len(pending_active))
        for job in pending_active:
            try:
                self._executor.submit(self._run_job, job)
            except RuntimeError:
                break

    def _remove_dir(self, path: Path | None) -> None:
        if path is None:
            return
        try:
            resolved = path.resolve()
            base = self.settings.jobs_dir.resolve()
            if resolved.parent != base:
                return  # never delete outside the jobs directory
            shutil.rmtree(resolved, ignore_errors=True)
        except OSError:
            pass

    # --------------------------------------------------------------- lifecycle
    def create_job(self, record: AnalysisRecord, option: OptionSpec) -> dict[str, Any]:
        job_id = secrets.token_urlsafe(9)
        job_dir = self.settings.jobs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        is_video = option.kind == "video"
        delivered_ext = tvcompat.UNIVERSAL_EXT if is_video else option.output_ext
        meta = FORMAT_META.get(option.output_ext)
        label = str(meta["label"]) if meta else option.output_ext.upper()
        if is_video and option.output_ext != tvcompat.UNIVERSAL_EXT:
            # The selected source container is converted to a universal MP4
            # before delivery; tell the user what the finished file will be.
            label = f"{label} → {tvcompat.UNIVERSAL_EXT.upper()}"
        job = Job(
            id=job_id,
            analysis_id=record.id,
            url=record.url,
            title=record.title,
            platform=record.platform,
            option=option,
            format_id=option.output_ext,
            format_label=label,
            filename=build_download_filename(record.base_filename, option.file_tag, delivered_ext),
            job_dir=job_dir,
            mime_type=mime_type_for_ext(delivered_ext),
            expected_duration=(
                float(record.duration_seconds)
                if record.duration_seconds and record.duration_seconds > 0
                else None
            ),
        )
        with self._lock:
            self._jobs[job.id] = job
            self._persist_job_locked(job)
            snapshot = self._snapshot_locked(job)
        try:
            self._executor.submit(self._run_job, job)
        except RuntimeError as exc:
            # Executor is shutting down.
            with self._lock:
                job.status = "failed"
                job.stage = "Failed"
                job.error = "The server is shutting down. Try again in a moment."
                job.error_code = "server_shutting_down"
                job.completed_at = time.time()
            self._remove_dir(job_dir)
            raise AppError(503, "server_shutting_down", "The server is shutting down. Try again in a moment.") from exc
        logger.info("Created job %s (%s, selector=%s)", job.id, option.output_ext, option.format_selector)
        return snapshot

    def snapshot(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise AppError(404, "job_not_found", "Download job not found or already removed.")
            return self._snapshot_locked(job)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._snapshot_locked(job) for job in self._jobs.values()]

    def pause_job(self, job_id: str) -> dict[str, Any]:
        """Ask a running yt-dlp download to stop at the next progress tick.

        Partial files stay in the job directory so `resume_job` can continue
        from where it left off instead of re-downloading everything.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise AppError(404, "job_not_found", "Download job not found or already removed.")
            if job.status == "paused" or (job.status == "downloading" and job.pause_event.is_set()):
                return self._snapshot_locked(job)
            if job.cancel_event.is_set():
                raise AppError(409, "job_cancelling", "This download is already being cancelled.")
            if job.status != "downloading":
                raise AppError(
                    409,
                    "job_not_pausable",
                    "This download can't be paused right now. Pause is available while the file is downloading.",
                )
            job.pause_event.set()
            job.stage = "Pausing…"
            job.speed_bps = None
            job.eta_seconds = None
            return self._snapshot_locked(job)

    def wake_retries(self) -> int:
        """Wake jobs that are sleeping in retry backoff after a network drop.

        Android's connectivity callback and the web app call this when the
        connection returns so a waiting download resumes immediately instead
        of sitting through the rest of its backoff delay. An active yt-dlp
        attempt that is blocked on a dead socket still ends at the shortened
        socket timeout; any wake event stored during that attempt also skips
        the next backoff sleep.
        """
        woken = 0
        with self._lock:
            for job in self._jobs.values():
                if job.status != "downloading":
                    continue
                job.wake_event.set()
                if job.retrying:
                    job.stage = "Network is back — resuming download…"
                    self._persist_job_locked(job)
                    woken += 1
        return woken

    def resume_job(self, job_id: str) -> dict[str, Any]:
        """Continue a paused job using the partial files kept on disk."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise AppError(404, "job_not_found", "Download job not found or already removed.")
            resuming_failed = False
            if job.status == "failed":
                if not job.resumable or not job.job_dir.is_dir():
                    raise AppError(
                        409,
                        "job_not_resumable",
                        "This download failed permanently. Please start a new download.",
                    )
                resuming_failed = True
            elif job.status != "paused":
                # Idempotent: already queued/downloading/ready/cancelled.
                return self._snapshot_locked(job)
            job.status = "queued"
            job.stage = "Resuming…"
            job.error = None
            job.error_code = None
            job.retrying = False
            job.resumable = False
            if resuming_failed:
                job.retry_count = 0
            job.pause_event.clear()
            job.wake_event.clear()
            job.speed_bps = None
            job.eta_seconds = None
            job.completed_at = None
            self._persist_job_locked(job)
            snapshot = self._snapshot_locked(job)
        try:
            self._executor.submit(self._run_job, job)
        except RuntimeError as exc:
            with self._lock:
                current = self._jobs.get(job.id)
                if current is not None and current.status == "queued":
                    current.status = "failed"
                    current.stage = "Failed"
                    current.error = "The server is shutting down. Try again in a moment."
                    current.error_code = "server_shutting_down"
                    current.completed_at = time.time()
            raise AppError(503, "server_shutting_down", "The server is shutting down. Try again in a moment.") from exc
        return snapshot

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise AppError(404, "job_not_found", "Download job not found or already removed.")
            remove_dir: Path | None = None
            if job.status == "paused" or (job.status == "failed" and job.resumable):
                # No worker is running while paused/failed-resumable, so cancel
                # and clean up the partial files here.
                job.pause_event.clear()
                job.cancel_event.set()
                job.resumable = False
                job.retrying = False
                job.status = "cancelled"
                job.stage = "Cancelled"
                job.completed_at = time.time()
                job.speed_bps = None
                job.eta_seconds = None
                job.file_path = None
                job.file_size = None
                job.error = None
                job.error_code = None
                remove_dir = job.job_dir
            elif job.status in ACTIVE_STATUSES:
                job.cancel_event.set()
                if job.status == "queued":
                    job.status = "cancelled"
                    job.stage = "Cancelled"
                    job.completed_at = time.time()
                    job.speed_bps = None
                    job.eta_seconds = None
                else:
                    job.stage = "Cancelling…"
            snapshot = self._snapshot_locked(job)
        if remove_dir is not None:
            self._remove_dir(remove_dir)
        return snapshot

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise AppError(404, "job_not_found", "Download job not found or already removed.")
            if job.status in ACTIVE_STATUSES:
                raise AppError(
                    409,
                    "job_active",
                    "This download is still running. Cancel it before removing it.",
                )
            self._jobs.pop(job_id, None)
            job_dir = job.job_dir
        self._remove_dir(job_dir)
        return True

    def file_info(self, job_id: str) -> tuple[Path, str, str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise AppError(404, "job_not_found", "Download job not found or already removed.")
            if job.status != "ready" or job.file_path is None:
                if job.status == "failed":
                    raise AppError(409, "job_failed", job.error or "The download failed.")
                if job.status == "cancelled":
                    raise AppError(409, "job_cancelled", "The download was cancelled.")
                raise AppError(409, "job_not_ready", "The file isn't ready yet. Wait for the download to finish.")
            path = job.file_path
            filename = job.filename
            mime = job.mime_type or "application/octet-stream"
        if not path.is_file():
            raise AppError(410, "file_expired", "The file is no longer on the server. Please download it again.")
        return path, filename, mime

    def cleanup_expired(self, *, now: float | None = None) -> int:
        current = now if now is not None else time.time()
        ttl = self.settings.job_ttl_seconds
        resumable_ttl = max(ttl, int(self.settings.resumable_job_ttl_seconds))
        max_active_age = max(ttl * 4, 6 * 3600)
        dirs_to_remove: list[Path] = []
        removed = 0
        with self._lock:
            for job_id, job in list(self._jobs.items()):
                if job.status in TERMINAL_STATUSES:
                    completed = job.completed_at or job.created_at
                    keep_for = resumable_ttl if (job.status == "failed" and job.resumable) else ttl
                    if completed + keep_for <= current:
                        self._jobs.pop(job_id, None)
                        dirs_to_remove.append(job.job_dir)
                        removed += 1
                elif job.status == "paused":
                    # Explicitly paused jobs may be resumed at any time; never
                    # discard their saved partial files in the background.
                    continue
                elif job.status in ACTIVE_STATUSES and current - job.created_at > max_active_age:
                    # Stuck active job safety valve. Only truly running jobs
                    # are eligible; paused/resumable jobs are preserved above.
                    job.cancel_event.set()
                    job.status = "failed"
                    job.stage = "Failed"
                    job.error = "The download timed out on the server."
                    job.error_code = "job_timeout"
                    job.completed_at = current
                    self._jobs.pop(job_id, None)
                    dirs_to_remove.append(job.job_dir)
                    removed += 1
        for directory in dirs_to_remove:
            self._remove_dir(directory)
        return removed

    def shutdown(self) -> None:
        # Interrupt active downloads, but keep their partial files and mark
        # them resumable (the saved job.json makes them continue next launch).
        self._shutting_down.set()
        with self._lock:
            for job in self._jobs.values():
                if job.status in ACTIVE_STATUSES:
                    job.cancel_event.set()
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ---------------------------------------------------------------- internals
    def _snapshot_locked(self, job: Job) -> dict[str, Any]:
        return {
            "job_id": job.id,
            "analysis_id": job.analysis_id,
            "status": job.status,
            "stage": job.stage,
            "progress": round(float(job.progress), 2),
            "downloaded_bytes": int(job.downloaded_bytes or 0),
            "total_bytes": job.total_bytes,
            "speed_bps": job.speed_bps,
            "eta_seconds": job.eta_seconds,
            "conversion_percent": (
                round(float(job.conversion_percent), 2)
                if job.conversion_percent is not None
                else None
            ),
            "conversion_speed": (
                round(float(job.conversion_speed), 2)
                if job.conversion_speed is not None
                else None
            ),
            "error": job.error,
            "error_code": job.error_code,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "completed_at": job.completed_at,
            "paused_at": job.paused_at,
            "paused": job.status == "paused",
            "retrying": bool(job.retrying),
            "retry_count": int(job.retry_count or 0),
            "resumable": bool(
                job.status == "paused" or (job.status == "failed" and job.resumable)
            ),
            "title": job.title,
            "platform": job.platform,
            "format_id": job.format_id,
            "format_label": job.format_label,
            "filename": job.filename,
            "file_size": job.file_size,
            "mime_type": job.mime_type,
            "file_url": f"/api/v1/jobs/{job.id}/file" if job.status == "ready" else None,
            "option": job.option.public(),
        }

    def _update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            for key, value in fields.items():
                setattr(job, key, value)

    def _set_stage(self, job_id: str, status: str, stage: str, minimum_progress: float) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = status
            job.stage = stage
            if job.progress < minimum_progress:
                job.progress = minimum_progress

    def _build_download_options(self, job: Job, progress_state: "_ProgressState") -> dict[str, Any]:
        option = job.option
        options = self.settings.yt_dlp_common_options()
        options.update(
            {
                "skip_download": False,
                "format": option.format_selector,
                "outtmpl": str(job.job_dir / "media.%(ext)s"),
                "playlist_items": "1",
                "noplaylist": True,
                "continuedl": True,
                # Keep already-completed sub-streams during retries; partial
                # .part files are resumed with HTTP Range (continuedl).
                "overwrites": False,
                "retries": self.settings.download_retries,
                "fragment_retries": self.settings.download_fragment_retries,
                # Never let yt-dlp silently skip a failed HLS/DASH fragment:
                # a missing segment can still leave a playable-looking but
                # truncated file. Make it fatal so the job retries/resumes
                # from its saved fragment index and partial data.
                "skip_unavailable_fragments": False,
                "file_access_retries": 5,
                "extractor_retries": 2,
                "socket_timeout": self.settings.download_socket_timeout,
                # Parallel fragments speed up HLS/DASH downloads; the same
                # worker budget also drives the multi-connection Range engine.
                "concurrent_fragment_downloads": self.settings.fragment_downloads,
                # Larger ranged HTTP chunks cut connection/request overhead for
                # multi-GB files when the single-stream fallback is used.
                "http_chunk_size": 32 * 1024 * 1024,
                # Multi-connection Range downloader for direct HTTP(S) media:
                # splits each stream into small chunks and fetches them in
                # parallel with resumable per-chunk progress.
                "vidgrab_parallel_http": bool(self.settings.parallel_http_downloads),
                "vidgrab_parallel_connections": min(32, self.settings.fragment_downloads),
                "nopart": False,
                "trim_file_name": 120,
                "windowsfilenames": False,
                "restrictfilenames": False,
                "progress_hooks": [progress_state.on_download_progress],
                "postprocessor_hooks": [progress_state.on_postprocessor_progress],
                "logger": _YdlLogForwarder(job.id),
            }
        )
        if option.is_merged and not option.needs_ffmpeg:
            # Defensive: merging always needs FFmpeg.
            raise RuntimeError("Invalid merged option without FFmpeg")
        if option.is_merged:
            options["merge_output_format"] = option.output_ext
        if option.kind == "audio" and option.output_ext == "mp3":
            options["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                    "nopostoverwrites": False,
                }
            ]
        return options

    def _final_output_path(self, job: Job) -> Path:
        if job.option.kind == "video" and Path(job.filename).suffix.lower() != f".{tvcompat.UNIVERSAL_EXT}":
            return job.job_dir / (Path(job.filename).stem + f".{tvcompat.UNIVERSAL_EXT}")
        return job.job_dir / job.filename

    def _locate_output(self, info: Any, job: Job) -> Path | None:
        expected_suffix = f".{job.option.output_ext.lower()}"
        resolved_dir = job.job_dir.resolve()

        def safe_candidate(raw: Any) -> Path | None:
            if not isinstance(raw, (str, Path)):
                return None
            try:
                path = Path(raw)
                if not path.is_absolute():
                    path = (job.job_dir / path).resolve()
                else:
                    path = path.resolve()
                path.relative_to(resolved_dir)
            except (ValueError, OSError):
                return None
            if not path.is_file() or _looks_temporary(path):
                return None
            return path

        candidates: list[Path] = []
        if isinstance(info, dict):
            if info.get("filepath"):
                candidates.append(info["filepath"])
            requested = info.get("requested_downloads")
            if isinstance(requested, list):
                for entry in requested:
                    if not isinstance(entry, dict):
                        continue
                    for key in ("filepath", "_filename", "filename"):
                        if entry.get(key):
                            candidates.append(entry[key])

        safe_paths = [p for p in (safe_candidate(c) for c in candidates) if p is not None]
        # Prefer the final file with the expected extension.
        for path in safe_paths:
            if path.suffix.lower() == expected_suffix:
                return path
        if safe_paths:
            return safe_paths[-1]

        # Fallback: scan the job directory, preferring the requested extension
        # and then the largest non-temporary file.
        try:
            files = [
                p.resolve()
                for p in job.job_dir.iterdir()
                if p.is_file() and not p.name.startswith(".") and not _looks_temporary(p)
            ]
        except OSError:
            files = []
        if not files:
            return None
        matching = [p for p in files if p.suffix.lower() == expected_suffix]
        pool = matching or files
        try:
            return max(pool, key=lambda p: p.stat().st_size)
        except OSError:
            return pool[0]

    def _cleanup_job_dir_except(self, job: Job, keep: Path | None) -> None:
        try:
            children = list(job.job_dir.iterdir())
        except OSError:
            return
        keep_resolved = keep.resolve() if keep is not None else None
        for child in children:
            try:
                if child.name == STATE_FILE:
                    continue
                if keep_resolved is not None and child.resolve() == keep_resolved:
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _uses_instagram_fast_path(job: Job) -> bool:
        """True when this job option was produced from the Instagram fast info."""
        selector = (job.option.format_selector or "").strip()
        if instagram_fast.is_instagram_fast_format_selector(selector):
            return True
        # Progressive-only Instagram info emits an MP3 option with this generic
        # selector; the fast-path info supports it via FFmpegExtractAudio.
        return (
            job.option.kind == "audio"
            and job.option.output_ext.lower() == "mp3"
            and selector == "bestaudio/best"
        )

    @staticmethod
    def _uses_pornhub_fast_path(job: Job) -> bool:
        """True when this job option was produced from the regional-host PornHub info."""
        selector = (job.option.format_selector or "").strip()
        if selector.startswith(pornhub_fast.PORNHUB_FAST_FORMAT_PREFIX):
            return True
        # Progressive PornHub MP4s already include audio; the catalog's MP3
        # conversion option uses this generic selector against the same info.
        return (
            job.option.kind == "audio"
            and job.option.output_ext.lower() == "mp3"
            and selector == "bestaudio/best"
        )

    def _run_job_attempt(self, job: Job) -> None:
        if job.cancel_event.is_set():
            raise DownloadCancelled()

        with self._lock:
            current = self._jobs.get(job.id)
            if current is None:
                # The job was removed before it started.
                self._remove_dir(job.job_dir)
                return
            if job.status == "cancelled":
                self._remove_dir(job.job_dir)
                return
            job.status = "downloading"
            job.stage = "Resuming download…" if job.paused_at is not None or job.progress > 0 else "Starting download…"
            job.retrying = False
            job.conversion_percent = None
            job.conversion_speed = None
            if job.started_at is None:
                job.started_at = time.time()
            job.paused_at = None
            self._persist_job_locked(job)

        option = job.option
        # Start the network download immediately. FFmpeg is only needed once
        # the transfer has finished (MP3 extraction, merging or an older
        # container conversion), so waiting for it here used to stall every
        # video job behind the embedded payload extraction for no reason.
        progress_state = _ProgressState(self, job)
        ydl_options = self._build_download_options(job, progress_state)

        # Reuse the public embed fast path for Instagram options derived from
        # it. This skips re-running yt-dlp's slow/gated Instagram extraction
        # and downloads the already-resolved direct media URL (Range/resume,
        # progress hooks, chunking and MP3 postprocessing all still go through
        # yt-dlp). If the embed misses, yt-dlp's normal extractor is the fallback.
        fast_info: dict[str, Any] | None = None
        if instagram_fast.is_instagram_url(job.url) and self._uses_instagram_fast_path(job):
            try:
                fast_info = instagram_fast.fetch_instagram_fast_info(
                    job.url,
                    timeout=float(min(self.settings.download_socket_timeout, self.settings.analyze_socket_timeout)),
                    proxy=self.settings.proxy,
                )
            except instagram_fast.InstagramFastError as exc:
                logger.info(
                    "Job %s: Instagram embed fast path unavailable (%s); using yt-dlp",
                    job.id,
                    exc.code,
                )
            except Exception as exc:
                logger.warning(
                    "Job %s: Instagram embed fast path failed: %s",
                    job.id,
                    describe_exception_for_log(exc),
                )

        instagram_selector = (job.option.format_selector or "").strip()
        if (
            fast_info is None
            and instagram_fast.is_instagram_fast_format_selector(instagram_selector)
        ):
            # Synthetic Instagram selectors only exist in fast-path info. If
            # the public info was unreachable at job time, let the normal
            # extractor choose its best equivalent stream instead of failing
            # with "requested format is not available".
            ydl_options["format"] = (
                "bestaudio/best" if job.option.kind == "audio" else "best"
            )

        # PornHub signed media URLs are short-lived, so always resolve a fresh
        # fast-info at job/retry time instead of reusing the analysis copy.
        # This also resumes from expired tokens after pause or network loss.
        if (
            fast_info is None
            and pornhub_fast.is_pornhub_url(job.url)
            and self._uses_pornhub_fast_path(job)
        ):
            try:
                fast_info = pornhub_fast.fetch_pornhub_fast_info(
                    job.url,
                    timeout=float(
                        min(
                            self.settings.download_socket_timeout,
                            self.settings.analyze_socket_timeout,
                        )
                    ),
                    proxy=self.settings.proxy,
                    use_cache=False,
                )
            except pornhub_fast.PornhubFastError as exc:
                logger.info(
                    "Job %s: PornHub fast path unavailable (%s): %s",
                    job.id,
                    exc.code,
                    exc.message,
                )
                # A fast-path-only format id cannot be resolved by yt-dlp's
                # regular extractor. For the generic MP3 selector yt-dlp may
                # still handle the URL normally, so let it try that instead.
                selector = (job.option.format_selector or "").strip()
                if selector.startswith(pornhub_fast.PORNHUB_FAST_FORMAT_PREFIX):
                    raise
            except Exception as exc:
                logger.warning(
                    "Job %s: PornHub fast path failed: %s",
                    job.id,
                    describe_exception_for_log(exc),
                )

        if (
            fast_info is None
            and (job.option.format_selector or "").strip().startswith(
                pornhub_fast.PORNHUB_FAST_FORMAT_PREFIX
            )
        ):
            # Same safety net as Instagram: a fast-path-only format id cannot
            # be resolved by yt-dlp's regular extractor.
            ydl_options["format"] = "best"

        youtube_dl = _youtube_dl_class()
        download_attempts: list[dict[str, Any]] = []
        if (
            fast_info is None
            and youtube.is_youtube_url(job.url)
            and self.settings.js_runtimes
        ):
            download_attempts.append(youtube.fast_visionos_options(ydl_options))
        download_attempts.append(ydl_options)
        for index, attempt_options in enumerate(download_attempts):
            has_fallback = index + 1 < len(download_attempts)
            try:
                with youtube_dl(attempt_options) as ydl:
                    if fast_info is not None:
                        info = ydl.process_ie_result(fast_info, download=True)
                    else:
                        info = ydl.extract_info(job.url, download=True)
                break
            except Exception as exc:
                if (
                    has_fallback
                    and job.downloaded_bytes == 0
                    and not job.cancel_event.is_set()
                    and not job.pause_event.is_set()
                ):
                    code, _message = friendly_ytdlp_error(
                        exc,
                        cookies_configured=bool(
                            self.settings.cookies_file and self.settings.cookies_file.is_file()
                        ),
                        during_download=True,
                    )
                    if code in youtube.YOUTUBE_FAST_RETRY_CODES:
                        logger.info(
                            "Job %s: YouTube fast client failed (%s); retrying with JS challenge clients",
                            job.id,
                            code,
                        )
                        continue
                raise

        if job.cancel_event.is_set():
            raise DownloadCancelled()
        if job.pause_event.is_set():
            raise DownloadPaused()

        self._set_stage(job.id, "processing", "Finalizing file…", 99.0)
        found = self._locate_output(info, job)
        if found is None:
            raise RuntimeError("The downloaded file could not be found in the job directory")

        target = self._final_output_path(job)
        if option.kind == "video":
            conversion_stages = {
                "copy": "Finalizing file…",
                "remux": "Optimizing MP4 for TV playback…",
                "transcode": "Converting to H.264/AAC…",
            }
            conversion_mode = {"value": "transcode"}

            def _on_mode(mode: str) -> None:
                conversion_mode["value"] = mode
                stage_text = conversion_stages.get(mode, "Finalizing file…")
                with self._lock:
                    current = self._jobs.get(job.id)
                    if current is None:
                        return
                    current.status = "processing"
                    current.stage = stage_text
                    if current.progress < 99.0:
                        current.progress = 99.0
                    # A new FFmpeg pass starts from zero again (resume/retry).
                    current.conversion_percent = None
                    current.conversion_speed = None

            def _on_progress(progress: tvcompat.ConversionProgress) -> None:
                with self._lock:
                    current = self._jobs.get(job.id)
                    if current is None or current.status != "processing":
                        return
                    base = conversion_stages.get(
                        conversion_mode["value"], "Processing video…"
                    )
                    if progress.percent is not None:
                        percent = max(0.0, min(100.0, float(progress.percent)))
                        current.conversion_percent = round(percent, 2)
                        current.stage = f"{base} {int(percent)}%"
                    else:
                        current.conversion_percent = None
                        if progress.speed:
                            current.stage = f"{base} {progress.speed:.1f}x"
                        else:
                            current.stage = base
                    speed = progress.speed
                    current.conversion_speed = (
                        round(float(speed), 2)
                        if isinstance(speed, (int, float)) and speed > 0
                        else None
                    )

            try:
                tvcompat.ensure_universal_mp4(
                    self.settings,
                    found,
                    target,
                    on_mode=_on_mode,
                    on_progress=_on_progress,
                    cancel_event=job.cancel_event,
                    pause_event=job.pause_event,
                    expected_duration=job.expected_duration,
                )
            except tvcompat.TvCompatCancelled as exc:
                raise DownloadCancelled() from exc
            except tvcompat.TvCompatPaused as exc:
                raise DownloadPaused() from exc
        elif found.resolve() != target.resolve():
            if target.exists():
                target.unlink()
            shutil.move(str(found), str(target))
        self._cleanup_job_dir_except(job, target)

        if job.cancel_event.is_set():
            raise DownloadCancelled()
        if job.pause_event.is_set():
            raise DownloadPaused()

        file_size = target.stat().st_size
        if file_size <= 0:
            raise RuntimeError("The downloaded file is empty")

        with self._lock:
            current = self._jobs.get(job.id)
            if current is None:
                self._remove_dir(job.job_dir)
                return
            current.filename = target.name
            current.mime_type = (
                mime_type_for_ext(tvcompat.UNIVERSAL_EXT)
                if option.kind == "video"
                else (current.mime_type or mime_type_for_ext(option.output_ext))
            )
            current.file_path = target
            current.file_size = file_size
            current.total_bytes = file_size
            current.downloaded_bytes = file_size
            current.speed_bps = None
            current.eta_seconds = 0
            current.conversion_percent = None
            current.conversion_speed = None
            current.progress = 100.0
            current.status = "ready"
            current.stage = "Ready"
            current.error = None
            current.error_code = None
            current.retrying = False
            current.resumable = False
            current.completed_at = time.time()
            self._persist_job_locked(current)
        logger.info("Job %s ready: %s (%d bytes)", job.id, job.filename, file_size)

    def _run_job(self, job: Job) -> None:
        retry_attempt = 0
        retry_started: float | None = None
        while True:
            progress_before = job.progress
            bytes_before = job.downloaded_bytes
            try:
                self._run_job_attempt(job)
                return
            except DownloadCancelled:
                if self._shutting_down.is_set():
                    self._mark_suspended(job)
                else:
                    self._mark_cancelled(job)
                return
            except DownloadPaused:
                self._mark_paused(job)
                return
            except Exception as exc:
                if job.cancel_event.is_set():
                    if self._shutting_down.is_set():
                        self._mark_suspended(job)
                    else:
                        self._mark_cancelled(job)
                    return
                if job.pause_event.is_set():
                    # The abort caused by pausing can surface as a wrapped network
                    # error before a hook sees the event; keep the partial files.
                    self._mark_paused(job)
                    return
                if isinstance(exc, pornhub_fast.PornhubFastError):
                    code, message = exc.code, exc.message
                    transient = bool(exc.transient)
                else:
                    code, message = friendly_ytdlp_error(
                        exc,
                        cookies_configured=bool(
                            self.settings.cookies_file and self.settings.cookies_file.is_file()
                        ),
                        during_download=True,
                    )
                    if instagram_fast.is_instagram_url(job.url) and code in {
                        "login_required",
                        "bot_check",
                    }:
                        if code == "bot_check":
                            code = "instagram_rate_limited"
                            message = INSTAGRAM_RATE_LIMITED_MESSAGE
                        else:
                            code = "instagram_fetch_failed"
                            message = INSTAGRAM_FETCH_FAILED_MESSAGE
                    transient = is_transient_download_error(exc, code)
                now = time.monotonic()
                if job.downloaded_bytes > bytes_before or job.progress > progress_before + 0.05:
                    # Real bytes reached disk during this attempt, so the
                    # connection was working: restart the backoff and the
                    # no-progress window instead of eventually failing a
                    # slow/flaky but advancing download.
                    retry_attempt = 0
                    retry_started = now
                if retry_started is None:
                    retry_started = now
                window = max(0.0, float(self.settings.download_retry_window_seconds))
                if transient and window > 0 and (now - retry_started) < window:
                    retry_attempt += 1
                    base_delay = max(0.01, float(self.settings.download_retry_base_delay))
                    max_delay = max(base_delay, float(self.settings.download_retry_max_delay))
                    delay = min(max_delay, base_delay * (1.6 ** (retry_attempt - 1)))
                    logger.warning(
                        "Job %s transient failure (retry %d in %.1fs): %s",
                        job.id,
                        retry_attempt,
                        delay,
                        describe_exception_for_log(exc),
                    )
                    with self._lock:
                        current = self._jobs.get(job.id)
                        if current is None:
                            return
                        current.status = "downloading"
                        current.retrying = True
                        current.retry_count = retry_attempt
                        current.stage = (
                            f"Connection lost — retrying in {max(1, math.ceil(delay))}s "
                            f"(attempt {retry_attempt})…"
                        )
                        current.error = None
                        current.error_code = None
                        current.resumable = False
                        current.speed_bps = None
                        current.eta_seconds = None
                        self._persist_job_locked(current)
                    woke = self._wait_retry_delay(job, delay)
                    if job.cancel_event.is_set():
                        if self._shutting_down.is_set():
                            self._mark_suspended(job)
                        else:
                            self._mark_cancelled(job)
                        return
                    if job.pause_event.is_set():
                        self._mark_paused(job)
                        return
                    if woke:
                        retry_attempt = 0
                    with self._lock:
                        current = self._jobs.get(job.id)
                        if current is None:
                            return
                        current.retrying = False
                        if woke:
                            current.stage = "Network is back — resuming download…"
                        else:
                            current.stage = (
                                "Resuming download…" if job.progress > 0 else "Retrying download…"
                            )
                        self._persist_job_locked(current)
                    continue

                logger.warning("Job %s failed: %s", job.id, describe_exception_for_log(exc))
                if not transient:
                    # Delete the partial files before publishing the failed
                    # status so clients that poll the terminal state never see
                    # a half-cleaned job directory.
                    self._remove_dir(job.job_dir)
                with self._lock:
                    current = self._jobs.get(job.id)
                    if current is None:
                        return
                    current.status = "failed"
                    current.stage = "Failed"
                    current.error = message
                    current.error_code = code
                    current.retrying = False
                    current.retry_count = retry_attempt
                    current.speed_bps = None
                    current.eta_seconds = None
                    current.conversion_percent = None
                    current.conversion_speed = None
                    current.file_path = None
                    current.file_size = None
                    current.completed_at = time.time()
                    current.pause_event.clear()
                    # Network never returned within the retry window. Keep the
                    # partial files and mark the job resumable so the service,
                    # the app or a backend restart can continue from where it
                    # stopped instead of starting over.
                    current.resumable = bool(transient)
                    self._persist_job_locked(current)
                return

    def _wait_retry_delay(self, job: Job, delay: float) -> bool:
        """Sleep in short slices so cancel/pause/network-wake respond immediately.

        Returns True when a connectivity wake-up interrupted the wait.
        """
        deadline = time.monotonic() + delay
        while True:
            if job.cancel_event.is_set() or job.pause_event.is_set():
                return False
            if self._shutting_down.is_set():
                job.cancel_event.set()
                return False
            if job.wake_event.is_set():
                job.wake_event.clear()
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))

    def _mark_suspended(self, job: Job) -> None:
        """Server is shutting down: keep partial files for automatic resume."""
        with self._lock:
            current = self._jobs.get(job.id)
            if current is None:
                return
            if current.status in TERMINAL_STATUSES:
                return
            if current.pause_event.is_set():
                current.pause_event.clear()
                current.status = "paused"
                current.stage = "Paused"
                current.paused_at = time.time()
            else:
                current.status = "queued"
                current.stage = "Resuming after restart…"
            current.retrying = False
            current.speed_bps = None
            current.eta_seconds = None
            current.conversion_percent = None
            current.conversion_speed = None
            self._persist_job_locked(current)

    def _mark_paused(self, job: Job) -> None:
        """Park a job without deleting its partial download files."""
        cancelled = False
        with self._lock:
            current = self._jobs.get(job.id)
            if current is None:
                return
            if current.status in {"ready", "failed", "cancelled"}:
                return
            if current.cancel_event.is_set():
                # Cancel won the race against pause: finish cancelling and
                # remove the partial files instead of parking the job.
                cancelled = True
            else:
                current.pause_event.clear()
                current.status = "paused"
                current.stage = "Paused"
                current.speed_bps = None
                current.eta_seconds = None
                current.conversion_percent = None
                current.conversion_speed = None
                current.paused_at = time.time()
                current.completed_at = None
                current.retrying = False
                current.resumable = False
                self._persist_job_locked(current)
        if cancelled:
            self._mark_cancelled(job)
            return
        logger.info("Job %s paused at %.1f%%", job.id, job.progress)

    def _mark_cancelled(self, job: Job) -> None:
        if job.pause_event.is_set() and not self._shutting_down.is_set():
            # Cancel won against pause.
            pass
        self._remove_dir(job.job_dir)
        with self._lock:
            current = self._jobs.get(job.id)
            if current is None:
                return
            if current.status != "cancelled":
                current.status = "cancelled"
                current.stage = "Cancelled"
                current.completed_at = time.time()
            current.speed_bps = None
            current.eta_seconds = None
            current.conversion_percent = None
            current.conversion_speed = None
            current.file_path = None
            current.file_size = None
            current.error = None
            current.error_code = None
            current.retrying = False
            current.resumable = False


class _ProgressState:
    """Bridges yt-dlp progress hooks to JobManager updates."""

    def __init__(self, manager: JobManager, job: Job):
        self.manager = manager
        self.job = job
        selector = job.option.format_selector
        if job.option.is_merged and "+" in selector and "best" not in selector.lower():
            self.part_count = max(2, len(selector.split("+")))
        else:
            self.part_count = 1
        self.seen_files: list[str] = []
        self.phase = 0
        # Smoothed speed/ETA so the UI doesn't flicker between yt-dlp ticks.
        self._speed_ema: float | None = None
        self._speed_phase: int | None = None
        self._last_eta: int | None = None

    def _check_cancel(self) -> None:
        if self.job.cancel_event.is_set():
            raise DownloadCancelled()
        if self.job.pause_event.is_set():
            raise DownloadPaused()

    def on_download_progress(self, data: dict[str, Any]) -> None:
        self._check_cancel()
        status = str(data.get("status") or "")
        option = self.job.option
        if status == "downloading":
            filename_key = str(data.get("tmpfilename") or data.get("filename") or "")
            if filename_key and filename_key not in self.seen_files:
                self.seen_files.append(filename_key)
                self.phase = min(len(self.seen_files) - 1, self.part_count - 1)

            downloaded = int(data.get("downloaded_bytes") or 0)
            total_raw = data.get("total_bytes") or data.get("total_bytes_estimate")
            total: int | None = int(total_raw) if total_raw else None
            if total is None and self.part_count == 1 and option.size_bytes:
                total = int(option.size_bytes)
            fragment_index = data.get("fragment_index")
            fragment_count = data.get("fragment_count")
            if total and total > 0:
                fraction = max(0.0, min(1.0, downloaded / total))
            elif fragment_index and fragment_count:
                try:
                    fraction = max(0.0, min(1.0, float(fragment_index) / float(fragment_count)))
                except (TypeError, ValueError, ZeroDivisionError):
                    fraction = 0.0
            else:
                fraction = 0.0

            if self.part_count > 1:
                overall = (self.phase + fraction) / self.part_count * 96.0
                if option.size_bytes:
                    display_total: int | None = int(option.size_bytes)
                    display_downloaded = int(option.size_bytes * overall / 100.0)
                else:
                    display_total = None
                    display_downloaded = downloaded
                if option.kind == "audio":
                    stage = "Downloading audio…"
                elif self.phase == 0:
                    stage = "Downloading video…"
                else:
                    stage = "Downloading audio…"
            else:
                overall = fraction * 96.0
                display_total = total
                display_downloaded = downloaded
                stage = "Downloading audio…" if option.kind == "audio" else "Downloading…"

            if self._speed_phase != self.phase:
                # A new stream (e.g. the audio part of a merged video) has its
                # own throughput; don't blend it with the previous stream.
                self._speed_phase = self.phase
                self._speed_ema = None
                self._last_eta = None

            raw_speed = data.get("speed")
            speed_val = (
                float(raw_speed)
                if isinstance(raw_speed, (int, float)) and raw_speed > 0
                else None
            )
            if speed_val is not None:
                if self._speed_ema is None:
                    self._speed_ema = speed_val
                else:
                    self._speed_ema = self._speed_ema * 0.7 + speed_val * 0.3
            smoothed_speed = (
                round(self._speed_ema, 1)
                if self._speed_ema is not None and self._speed_ema > 0
                else None
            )

            eta_val: int | None = None
            if display_total and display_total > 0 and smoothed_speed:
                remaining = max(0, display_total - display_downloaded)
                if remaining <= 0:
                    eta_val = 0
                else:
                    estimate = remaining / smoothed_speed
                    if estimate <= 7 * 24 * 3600:
                        eta_val = int(round(estimate))
            if eta_val is None:
                raw_eta = data.get("eta")
                if isinstance(raw_eta, (int, float)) and raw_eta >= 0:
                    eta_val = int(raw_eta)

            self._last_eta = eta_val
            self.manager._update(
                self.job.id,
                status="downloading",
                stage=stage,
                progress=round(overall, 2),
                downloaded_bytes=display_downloaded,
                total_bytes=display_total,
                speed_bps=smoothed_speed,
                eta_seconds=eta_val,
            )
        elif status == "finished":
            self._speed_ema = None
            self._speed_phase = None
            self._last_eta = None
            self._check_cancel()
            # For a merged format yt-dlp reports "finished" after each input
            # stream; only move to the processing stage after the last one.
            if self.part_count > 1 and self.phase < self.part_count - 1:
                return
            with self.manager._lock:
                current = self.manager._jobs.get(self.job.id)
                progress = current.progress if current is not None else 96.0
            self.manager._update(
                self.job.id,
                status="processing",
                stage="Preparing file…",
                progress=max(progress, 96.0),
                speed_bps=None,
                eta_seconds=None,
            )

    def on_postprocessor_progress(self, data: dict[str, Any]) -> None:
        self._check_cancel()
        status = str(data.get("status") or "")
        processor = str(data.get("postprocessor") or "")
        if status in {"started", "processing"}:
            if "Merger" in processor:
                stage = "Merging video & audio…"
            elif "ExtractAudio" in processor:
                stage = "Converting audio to MP3…"
            else:
                stage = "Processing file…"
            self.manager._set_stage(self.job.id, "processing", stage, 97.0)
            self.manager._update(self.job.id, speed_bps=None, eta_seconds=None)
            # yt-dlp calls the postprocessor hook right before an FFmpeg
            # postprocessor runs. This is the earliest safe point to wait for
            # the embedded FFmpeg payload: the download itself already ran
            # at full speed without blocking on extraction.
            from .runtime import ensure_ffmpeg_ready

            ensure_ffmpeg_ready()
        elif status == "finished":
            self.manager._set_stage(self.job.id, "processing", "Finalizing file…", 99.0)


def _looks_temporary(path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() in _TEMP_SUFFIXES:
        return True
    if ".part" in name or ".ytdl" in name or ".temp." in name:
        return True
    return False
