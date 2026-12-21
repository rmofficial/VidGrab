"""VidGrab API — a small, dependency-light Starlette backend.

Endpoints
---------
GET    /api/v1/health
GET    /api/v1/sites
POST   /api/v1/analyze
POST   /api/v1/download
GET    /api/v1/jobs
GET    /api/v1/jobs/{job_id}
GET    /api/v1/jobs/{job_id}/file
POST   /api/v1/jobs/{job_id}/pause
POST   /api/v1/jobs/{job_id}/resume
POST   /api/v1/jobs/{job_id}/cancel
POST   /api/v1/jobs/wake
DELETE /api/v1/jobs/{job_id}
"""

from __future__ import annotations

import asyncio
import logging
import gzip
import os
import shutil
import time
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator, Awaitable, Callable

from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .analyzer import AnalysisStore, Analyzer, detect_ffmpeg, yt_dlp_version
from .config import Settings
from .errors import AppError
from .jobs import JobManager
from .security import api_key_matches

logger = logging.getLogger("vidgrab")

FEATURED_SITES: list[dict[str, Any]] = [
    {"name": "YouTube", "domains": ["youtube.com", "youtu.be"], "color": "#FF0033", "featured": True},
    {"name": "Facebook", "domains": ["facebook.com", "fb.watch"], "color": "#1877F2", "featured": True},
    {"name": "Instagram", "domains": ["instagram.com", "instagr.am"], "color": "#E4405F", "featured": True},
    {"name": "TikTok", "domains": ["tiktok.com", "vm.tiktok.com"], "color": "#25F4EE", "featured": True},
    {"name": "X (Twitter)", "domains": ["x.com", "twitter.com"], "color": "#94A3B8", "featured": True},
    {"name": "Vimeo", "domains": ["vimeo.com"], "color": "#1AB7EA", "featured": True},
    {"name": "Dailymotion", "domains": ["dailymotion.com", "dai.ly"], "color": "#0F6FFF", "featured": True},
    {"name": "Reddit", "domains": ["reddit.com", "redd.it"], "color": "#FF4500", "featured": True},
    {"name": "Pinterest", "domains": ["pinterest.com", "pin.it"], "color": "#E60023", "featured": True},
    {"name": "Snapchat", "domains": ["snapchat.com"], "color": "#FFFC00", "featured": True},
    {"name": "LinkedIn", "domains": ["linkedin.com"], "color": "#0A66C2", "featured": True},
    {"name": "Twitch", "domains": ["twitch.tv"], "color": "#9146FF", "featured": True},
]

# Matches the pinned yt-dlp version bundled in the APK. The embedded server
# fills in the exact extractor count from a background warm-up thread once
# yt-dlp has been imported, so the first /sites call never blocks the event loop
# behind yt-dlp's large module tree.
_TOTAL_EXTRACTORS_FALLBACK = 1755
_SITES_CACHE: dict[str, Any] | None = None
_WARMED_UP = False


def _sites_response() -> dict[str, Any]:
    global _SITES_CACHE
    if _SITES_CACHE is None:
        _SITES_CACHE = {
            "total_extractors": _TOTAL_EXTRACTORS_FALLBACK,
            "featured": FEATURED_SITES,
        }
    return _SITES_CACHE


def warm_up() -> None:
    """Import yt-dlp off the startup path so the first analyze is quick."""
    global _WARMED_UP, _SITES_CACHE
    if _WARMED_UP:
        return
    try:
        from .analyzer import _youtube_dl_class, refresh_yt_dlp_version

        _youtube_dl_class()
        refresh_yt_dlp_version()
        try:
            from yt_dlp.extractor import gen_extractor_classes

            total = len(gen_extractor_classes())
        except Exception:
            total = _TOTAL_EXTRACTORS_FALLBACK
        current = _sites_response()
        _SITES_CACHE = {"total_extractors": total, "featured": current["featured"]}
    except Exception:  # pragma: no cover - warm-up must never crash the server
        logger.debug("yt-dlp background warm-up failed", exc_info=True)
    finally:
        _WARMED_UP = True


class JsonGZipMiddleware:
    """Compress JSON API responses when the client accepts gzip.

    File downloads (`/api/v1/jobs/{id}/file`) are deliberately excluded: they
    are already-compressed media streamed to DownloadManager and must keep
    their exact bytes and Content-Length. Buffering only small JSON bodies keeps
    the analyze/job payloads ~5-10x smaller over Wi-Fi/LAN and faster to parse.
    """

    def __init__(self, app: Any, minimum_size: int = 512, compresslevel: int = 6) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = str(scope.get("path", ""))
        if (
            scope.get("type") != "http"
            or not path.startswith("/api/")
            or path.endswith("/file")
            or scope.get("method") == "HEAD"
        ):
            await self.app(scope, receive, send)
            return
        request_headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        if b"gzip" not in request_headers.get(b"accept-encoding", b""):
            await self.app(scope, receive, send)
            return

        messages: list[dict[str, Any]] = []

        async def capture(message: dict[str, Any]) -> None:
            messages.append(message)

        await self.app(scope, receive, capture)
        start = next((m for m in messages if m.get("type") == "http.response.start"), None)
        body_messages = [m for m in messages if m.get("type") == "http.response.body"]
        single_body = len(body_messages) == 1 and not body_messages[0].get("more_body", False)
        if start is None or not single_body:
            for message in messages:
                await send(message)
            return
        start_headers = list(start.get("headers") or [])
        content_type = next((v for k, v in start_headers if k.lower() == b"content-type"), b"")
        body = body_messages[0].get("body", b"")
        already_encoded = any(k.lower() == b"content-encoding" for k, _ in start_headers)
        if (
            already_encoded
            or b"application/json" not in content_type.lower()
            or len(body) < self.minimum_size
        ):
            for message in messages:
                await send(message)
            return
        compressed = gzip.compress(body, compresslevel=self.compresslevel)
        headers = [
            (k, v)
            for k, v in start_headers
            if k.lower() not in (b"content-length", b"content-encoding")
        ]
        headers.append((b"content-encoding", b"gzip"))
        headers.append((b"content-length", str(len(compressed)).encode("latin-1")))
        headers.append((b"vary", b"Accept-Encoding"))
        await send({"type": "http.response.start", "status": start["status"], "headers": headers})
        await send({"type": "http.response.body", "body": compressed, "more_body": False})


def _error_json(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


async def _require_api_key(request: Request) -> None:
    expected: str = request.app.state.settings.api_key
    if expected and not api_key_matches(request.headers.get("x-api-key"), expected):
        raise AppError(401, "unauthorized", "Invalid or missing API key. Update it in the app's Settings.")


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise AppError(400, "invalid_json", "Request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise AppError(400, "invalid_json", "Request body must be a JSON object.")
    return payload


def _require_string(payload: dict[str, Any], field: str, *, max_length: int, label: str | None = None) -> str:
    value = payload.get(field)
    name = label or field
    if not isinstance(value, str) or not value.strip():
        raise AppError(422, "invalid_request", f"{name} is required.")
    if len(value) > max_length:
        raise AppError(422, "invalid_request", f"{name} is too long.")
    return value


async def _cleanup_loop(store: AnalysisStore, jobs: JobManager, analyzer: Analyzer | None = None) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(store.purge_expired)
            if analyzer is not None:
                await asyncio.to_thread(analyzer.purge_expired)
            await asyncio.to_thread(jobs.cleanup_expired)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive background loop
            logger.exception("Background cleanup failed")


def _docs_html(settings: Settings, ffmpeg_available: bool) -> str:
    state = "FFmpeg detected" if ffmpeg_available else "FFmpeg missing — merging/MP3 disabled"
    auth = "API key required (send X-API-Key header)" if settings.api_key else "No API key configured"
    cache = (
        f"Analysis cache {settings.analysis_cache_seconds}s"
        if settings.analysis_cache_seconds > 0
        else "Analysis cache off"
    )
    fast = "Fast mode" if not settings.js_runtimes else f"JS runtimes: {', '.join(sorted(settings.js_runtimes))}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{settings.app_name} · API docs</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; padding: 32px 18px 60px; background: #08070f; color: #ece9fb;
         font: 15px/1.65 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
  main {{ max-width: 820px; margin: 0 auto; }}
  h1 {{ font-size: 30px; margin: 0 0 6px; letter-spacing: -0.03em; }}
  h2 {{ margin-top: 34px; font-size: 20px; }}
  p.sub {{ color: #a9a3c2; margin-top: 0; }}
  .pill {{ display: inline-block; margin: 4px 6px 4px 0; padding: 4px 11px; border-radius: 999px;
           background: #181528; border: 1px solid #2c2744; font-size: 12px; color: #c9c3e4; }}
  code {{ background: #171426; border: 1px solid #2a2540; border-radius: 6px; padding: 1px 6px;
          font: 13px ui-monospace, SFMono-Regular, Menlo, monospace; color: #d9d2ff; }}
  .endpoint {{ display: flex; gap: 12px; align-items: baseline; padding: 11px 14px; margin: 8px 0;
               border-radius: 12px; background: #100e1b; border: 1px solid #221e35; flex-wrap: wrap; }}
  .method {{ font: 700 12px ui-monospace, monospace; padding: 3px 8px; border-radius: 6px; min-width: 54px;
             text-align: center; background: #2b2154; color: #c9b8ff; }}
  .method.post {{ background: #143a33; color: #7df0cf; }}
  .method.delete {{ background: #431d2a; color: #ffa3b5; }}
  .path {{ font: 600 14px ui-monospace, monospace; color: #fff; }}
  .desc {{ color: #a9a3c2; flex-basis: 100%; }}
  pre {{ background: #100e1b; border: 1px solid #221e35; border-radius: 12px; padding: 14px; overflow: auto;
         font: 13px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; color: #d9d2ff; }}
  a {{ color: #b9a4ff; }}
  .warn {{ padding: 12px 14px; border-radius: 12px; background: #2a2110; border: 1px solid #5d4715; color: #ffe2a2; }}
</style>
</head>
<body>
<main>
  <h1>{settings.app_name} <span style="opacity:.45;font-weight:500">v{settings.version}</span></h1>
  <p class="sub">JSON API for the VidGrab Android app. yt-dlp {yt_dlp_version()}.</p>
  <span class="pill">{state}</span><span class="pill">{auth}</span><span class="pill">{cache}</span><span class="pill">{fast}</span><span class="pill">CORS: {', '.join(settings.cors_origins)}</span>
  <h2>Endpoints</h2>
  <div class="endpoint"><span class="method">GET</span><span class="path">/api/v1/health</span><span class="desc">Server status, yt-dlp/FFmpeg availability, TTLs. Public.</span></div>
  <div class="endpoint"><span class="method">GET</span><span class="path">/api/v1/sites</span><span class="desc">Featured platforms and total supported extractor count. Public.</span></div>
  <div class="endpoint"><span class="method post">POST</span><span class="path">/api/v1/analyze</span><span class="desc">Body: <code>{{"url": "https://..."}}</code>. Returns metadata plus format groups and selectable quality/size options. Repeat links within the cache window return <code>cached: true</code> with a fresh <code>analysis_id</code>.</span></div>
  <div class="endpoint"><span class="method post">POST</span><span class="path">/api/v1/download</span><span class="desc">Body: <code>{{"analysis_id": "...", "option_id": "o_..."}}</code>. Starts a background download job.</span></div>
  <div class="endpoint"><span class="method">GET</span><span class="path">/api/v1/jobs/{{job_id}}</span><span class="desc">Poll status: queued → downloading → processing → ready (or paused while paused; failed / cancelled).</span></div>
  <div class="endpoint"><span class="method">GET</span><span class="path">/api/v1/jobs/{{job_id}}/file</span><span class="desc">Downloads the finished file with a Content-Disposition filename (supports HTTP Range resume).</span></div>
  <div class="endpoint"><span class="method post">POST</span><span class="path">/api/v1/jobs/{{job_id}}/pause</span><span class="desc">Pause a downloading job (partial files are kept for resume).</span></div>
  <div class="endpoint"><span class="method post">POST</span><span class="path">/api/v1/jobs/{{job_id}}/resume</span><span class="desc">Resume a paused job from its saved partial files.</span></div>
  <div class="endpoint"><span class="method post">POST</span><span class="path">/api/v1/jobs/{{job_id}}/cancel</span><span class="desc">Cancel a queued, downloading or paused job.</span></div>
  <div class="endpoint"><span class="method post">POST</span><span class="path">/api/v1/jobs/wake</span><span class="desc">Wake downloads sleeping in retry backoff after connectivity returns.</span></div>
  <div class="endpoint"><span class="method delete">DELETE</span><span class="path">/api/v1/jobs/{{job_id}}</span><span class="desc">Delete a finished job and its server-side file.</span></div>
  <h2>Quick test</h2>
  <pre>curl -s http://127.0.0.1:8000/api/v1/health
curl -s -X POST http://127.0.0.1:8000/api/v1/analyze \\
  -H 'Content-Type: application/json' \\
  -d '{{"url":"https://www.youtube.com/watch?v=..."}}'</pre>
  <p class="warn">Only download videos you own or have permission to save. VidGrab does not bypass DRM, paywalls, or private-content restrictions.</p>
</main>
</body>
</html>"""


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings.from_env()
    settings.ensure_directories()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("vidgrab").setLevel(logging.DEBUG if settings.debug else logging.INFO)

    ffmpeg_available, ffmpeg_version = detect_ffmpeg(settings)
    store = AnalysisStore(settings.analysis_ttl_seconds)
    analyzer = Analyzer(settings, store, ffmpeg_available)
    jobs = JobManager(settings, ffmpeg_available)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        app.state.started_at = time.time()
        cleanup_task = asyncio.create_task(_cleanup_loop(store, jobs, analyzer))
        logger.info(
            "%s %s ready (pid=%s, yt-dlp %s, ffmpeg=%s, api_key=%s, downloads=%s, analyses=%s)",
            settings.app_name,
            settings.version,
            os.getpid(),
            yt_dlp_version(),
            "yes" if ffmpeg_available else "NO",
            "on" if settings.api_key else "off",
            settings.max_concurrent_downloads,
            settings.max_concurrent_analyses,
        )
        try:
            yield
        finally:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task
            jobs.shutdown()

    # ------------------------------------------------------------------ routes
    async def root_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "name": settings.app_name,
                "version": settings.version,
                "docs": "/docs",
                "health": "/api/v1/health",
            }
        )

    async def docs_endpoint(request: Request) -> HTMLResponse:
        return HTMLResponse(_docs_html(settings, ffmpeg_available))

    async def health_endpoint(request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        started_at = getattr(request.app.state, "started_at", None)
        uptime = int(max(0.0, time.time() - started_at)) if started_at else 0
        return JSONResponse(
            {
                "status": "ok" if request.app.state.ffmpeg_available else "degraded",
                "name": s.app_name,
                "version": s.version,
                "pid": os.getpid(),
                "uptime_seconds": uptime,
                "supervised": os.getenv("VIDGRAB_SUPERVISED", "0") == "1",
                "embedded": os.getenv("VIDGRAB_EMBEDDED", "0") == "1",
                "yt_dlp_version": yt_dlp_version(),
                "ffmpeg_available": bool(request.app.state.ffmpeg_available),
                "ffmpeg_version": request.app.state.ffmpeg_version,
                "node_available": bool(shutil.which("node")),
                "deno_available": bool(shutil.which("deno")),
                "js_runtimes_enabled": sorted(s.js_runtimes.keys()),
                "fast_mode": not bool(s.js_runtimes),
                "cookies_configured": bool(s.cookies_file and s.cookies_file.is_file()),
                "auth_required": bool(s.api_key),
                "max_concurrent_downloads": s.max_concurrent_downloads,
                "max_concurrent_analyses": s.max_concurrent_analyses,
                "fragment_downloads": s.fragment_downloads,
                "job_ttl_seconds": s.job_ttl_seconds,
                "analysis_ttl_seconds": s.analysis_ttl_seconds,
                "analysis_cache_seconds": s.analysis_cache_seconds,
                "analysis_cache_max_entries": s.analysis_cache_max_entries,
            }
        )

    async def sites_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(_sites_response())

    async def analyze_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        payload = await _json_body(request)
        url = _require_string(payload, "url", max_length=4096, label="url")
        result = await asyncio.to_thread(request.app.state.analyzer.analyze, url)
        return JSONResponse(result)

    async def download_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        payload = await _json_body(request)
        analysis_id = _require_string(payload, "analysis_id", max_length=128, label="analysis_id")
        option_id = _require_string(payload, "option_id", max_length=64, label="option_id")
        record = request.app.state.store.get(analysis_id)
        if record is None:
            raise AppError(
                410,
                "analysis_expired",
                "This preview has expired. Fetch the link again to get fresh formats.",
            )
        spec = record.specs.get(option_id)
        if spec is None:
            raise AppError(
                400,
                "invalid_option",
                "That format isn't part of this preview. Fetch the link again and choose a format.",
            )
        snapshot = request.app.state.jobs.create_job(record, spec)
        return JSONResponse(snapshot)

    async def list_jobs_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        return JSONResponse(request.app.state.jobs.list_jobs())

    async def get_job_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        job_id = request.path_params["job_id"]
        return JSONResponse(request.app.state.jobs.snapshot(job_id))

    async def get_job_file_endpoint(request: Request) -> Response:
        await _require_api_key(request)
        job_id = request.path_params["job_id"]
        path, filename, mime = request.app.state.jobs.file_info(job_id)
        return FileResponse(
            path,
            media_type=mime,
            filename=filename,
            headers={"Cache-Control": "no-store"},
        )

    async def pause_job_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        job_id = request.path_params["job_id"]
        return JSONResponse(request.app.state.jobs.pause_job(job_id))

    async def resume_job_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        job_id = request.path_params["job_id"]
        return JSONResponse(request.app.state.jobs.resume_job(job_id))

    async def wake_jobs_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        return JSONResponse({"woken": request.app.state.jobs.wake_retries()})

    async def cancel_job_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        job_id = request.path_params["job_id"]
        return JSONResponse(request.app.state.jobs.cancel_job(job_id))

    async def delete_job_endpoint(request: Request) -> JSONResponse:
        await _require_api_key(request)
        job_id = request.path_params["job_id"]
        request.app.state.jobs.delete_job(job_id)
        return JSONResponse({"deleted": True})

    routes = [
        Route("/", root_endpoint, methods=["GET"]),
        Route("/docs", docs_endpoint, methods=["GET"]),
        Route("/api/v1/health", health_endpoint, methods=["GET"]),
        Route("/api/v1/sites", sites_endpoint, methods=["GET"]),
        Route("/api/v1/analyze", analyze_endpoint, methods=["POST"]),
        Route("/api/v1/download", download_endpoint, methods=["POST"]),
        Route("/api/v1/jobs", list_jobs_endpoint, methods=["GET"]),
        Route("/api/v1/jobs/wake", wake_jobs_endpoint, methods=["POST"]),
        Route("/api/v1/jobs/{job_id}", get_job_endpoint, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/file", get_job_file_endpoint, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/pause", pause_job_endpoint, methods=["POST"]),
        Route("/api/v1/jobs/{job_id}/resume", resume_job_endpoint, methods=["POST"]),
        Route("/api/v1/jobs/{job_id}/cancel", cancel_job_endpoint, methods=["POST"]),
        Route("/api/v1/jobs/{job_id}", delete_job_endpoint, methods=["DELETE"]),
    ]

    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["Content-Disposition", "Content-Length", "Accept-Ranges", "Content-Range"],
        ),
        Middleware(JsonGZipMiddleware, minimum_size=512, compresslevel=6),
    ]

    # -------------------------------------------------------------- exceptions
    async def handle_app_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, AppError)
        return _error_json(exc.status_code, exc.code, exc.message)

    async def handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, StarletteHTTPException)
        if exc.status_code == 404:
            return _error_json(404, "not_found", "The requested endpoint was not found.")
        if exc.status_code == 405:
            return _error_json(405, "method_not_allowed", "That method isn't allowed on this endpoint.")
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
        return _error_json(exc.status_code, "http_error", detail)

    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return _error_json(500, "internal_error", "Something went wrong on the server. Check the backend logs.")

    app = Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
        exception_handlers={
            AppError: handle_app_error,
            StarletteHTTPException: handle_http_exception,
            Exception: handle_unexpected_error,
        },
    )
    app.state.settings = settings
    app.state.store = store
    app.state.analyzer = analyzer
    app.state.jobs = jobs
    app.state.ffmpeg_available = ffmpeg_available
    app.state.ffmpeg_version = ffmpeg_version
    return app


app = create_app()
