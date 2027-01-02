from __future__ import annotations

import copy
import importlib.util
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from starlette.testclient import TestClient

from app.config import Settings
from app.main import create_app

VIDEO_URL = "https://www.youtube.com/watch?v=test1234567"
_VIDEO_BYTES = b"FAKEVIDEO" * 500
_AUDIO_BYTES = b"FAKEMP3__" * 100
_SLOW_MODE = False
_HOLD = threading.Event()


def _sample_info():
    def fmt(format_id, ext, *, vcodec="none", acodec="none", height=None, width=None, fps=None, tbr=None, abr=None, filesize=None):
        return {
            "format_id": format_id,
            "ext": ext,
            "vcodec": vcodec,
            "acodec": acodec,
            "height": height,
            "width": width,
            "fps": fps,
            "tbr": tbr,
            "abr": abr,
            "filesize": filesize,
            "protocol": "https",
        }

    return {
        "title": "Sample Video: Test & Demo",
        "duration": 100,
        "uploader": "Demo Channel",
        "channel": "Demo Channel",
        "view_count": 1234567,
        "upload_date": "20260115",
        "thumbnail": "https://i.ytimg.com/vi/test/hqdefault.jpg",
        "extractor_key": "Youtube",
        "extractor": "youtube",
        "webpage_url": VIDEO_URL,
        "formats": [
            fmt("18", "mp4", vcodec="avc1.42001E", acodec="mp4a.40.2", height=360, width=640, fps=30, tbr=500, filesize=1_000_000),
            fmt("22", "mp4", vcodec="avc1.64001F", acodec="mp4a.40.2", height=720, width=1280, fps=30, tbr=1500, filesize=3_000_000),
            fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=4500, filesize=12_000_000),
            fmt("248", "webm", vcodec="vp9", height=1080, width=1920, fps=30, tbr=3000, filesize=10_000_000),
            fmt("140", "m4a", acodec="mp4a.40.2", abr=128, tbr=128, filesize=400_000),
            fmt("251", "webm", acodec="opus", abr=140, tbr=140, filesize=450_000),
        ],
    }


class FakeAnalyzeYDL:
    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        return copy.deepcopy(_sample_info())


class FakeDownloadYDL:
    """Mimics enough of YoutubeDL.download to exercise JobManager."""

    last_opts: dict | None = None

    def __init__(self, opts):
        self.opts = opts
        type(self).last_opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @staticmethod
    def _tick(hooks, payload, steps=3):
        for i in range(1, steps + 1):
            part = dict(payload)
            part["downloaded_bytes"] = int(payload["total_bytes"] * i / steps)
            for hook in hooks:
                hook(part)
            if _SLOW_MODE:
                while not _HOLD.is_set():
                    for hook in hooks:
                        hook(part)  # raises DownloadCancelled when the job is cancelled
                    time.sleep(0.01)
            time.sleep(0.01)

    def extract_info(self, url, download=True):
        opts = self.opts
        hooks = opts.get("progress_hooks", [])
        pp_hooks = opts.get("postprocessor_hooks", [])
        outtmpl = str(opts["outtmpl"])
        selector = str(opts.get("format") or "")
        directory = Path(outtmpl).parent

        if opts.get("postprocessors"):
            target = Path(outtmpl.replace("%(ext)s", "mp3"))
            self._tick(
                hooks,
                {"status": "downloading", "filename": str(target) + ".part", "total_bytes": len(_AUDIO_BYTES), "speed": 2048.0, "eta": 1},
            )
            target.write_bytes(_AUDIO_BYTES)
            for hook in hooks:
                hook({"status": "finished", "filename": str(target)})
            for hook in pp_hooks:
                hook({"status": "started", "postprocessor": "FFmpegExtractAudioPP"})
            for hook in pp_hooks:
                hook({"status": "finished", "postprocessor": "FFmpegExtractAudioPP"})
            return {"requested_downloads": [{"filepath": str(target)}]}

        if opts.get("merge_output_format"):
            ext = opts["merge_output_format"]
            target = Path(outtmpl.replace("%(ext)s", ext))
            parts = selector.split("+")
            for index, format_id in enumerate(parts):
                input_ext = "mp4" if index == 0 else "m4a"
                tmp = directory / f"media.f{format_id}.{input_ext}"
                payload = {
                    "status": "downloading",
                    "filename": str(tmp),
                    "total_bytes": 1000,
                    "speed": 4096.0,
                    "eta": 2,
                }
                if len(parts) > 1:
                    # First input finishes only after a couple of progress ticks.
                    self._tick(hooks, payload, steps=2)
                    for hook in hooks:
                        hook({"status": "finished", "filename": str(tmp)})
                else:
                    self._tick(hooks, payload)
            target.write_bytes(_VIDEO_BYTES)
            for hook in pp_hooks:
                hook({"status": "started", "postprocessor": "Merger"})
            for hook in pp_hooks:
                hook({"status": "finished", "postprocessor": "Merger"})
            return {"requested_downloads": [{"filepath": str(target)}]}

        ext = "m4a" if selector in {"140", "251"} else "mp4"
        target = Path(outtmpl.replace("%(ext)s", ext))
        data = b"ORIGINALAUDIO" * 50 if ext == "m4a" else _VIDEO_BYTES
        self._tick(
            hooks,
            {"status": "downloading", "filename": str(target), "total_bytes": len(data), "speed": 8192.0, "eta": 1},
        )
        target.write_bytes(data)
        for hook in hooks:
            hook({"status": "finished", "filename": str(target)})
        return {"requested_downloads": [{"filepath": str(target)}]}


def _fake_ensure_universal_mp4(
    settings,
    source,
    target,
    *,
    on_mode=None,
    cancel_event=None,
    pause_event=None,
    **kwargs,
):
    """Host tests use dummy bytes, so just move them into the final MP4 name."""
    source = Path(source)
    target = Path(target)
    if on_mode:
        on_mode("copy")
    if source.resolve() != target.resolve():
        if target.exists():
            target.unlink()
        source.replace(target)
    return "copy"


@contextmanager
def make_client(
    tmp_path: Path,
    monkeypatch,
    *,
    api_key: str = "",
    max_concurrent: int = 2,
    ffmpeg: bool = True,
    retry_base_delay: float = 0.01,
    retry_window_seconds: int = 3600,
    js_runtimes: dict | None = None,
):
    monkeypatch.setattr("app.main.detect_ffmpeg", lambda settings: (ffmpeg, "ffmpeg version fake" if ffmpeg else None))
    monkeypatch.setattr("app.analyzer.YoutubeDL", FakeAnalyzeYDL)
    monkeypatch.setattr("app.jobs.YoutubeDL", FakeDownloadYDL)
    monkeypatch.setattr("app.jobs.tvcompat.ensure_universal_mp4", _fake_ensure_universal_mp4)
    settings = Settings(
        data_dir=tmp_path / "data",
        api_key=api_key,
        max_concurrent_downloads=max_concurrent,
        job_ttl_seconds=60,
        analysis_ttl_seconds=60,
        download_retry_base_delay=retry_base_delay,
        download_retry_max_delay=max(0.02, retry_base_delay * 2),
        download_retry_window_seconds=retry_window_seconds,
        js_runtimes=js_runtimes or {},
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, app


def _analyze(client: TestClient, url: str = VIDEO_URL):
    response = client.post("/api/v1/analyze", json={"url": url})
    assert response.status_code == 200, response.text
    return response.json()


def _find_option(analysis, ext: str, quality: str | None = None):
    group = next(g for g in analysis["formats"] if g["id"] == ext)
    for option in group["options"]:
        if quality is None or option["quality"] == quality:
            return option
    raise AssertionError(f"No option {quality} in {ext}")


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 8.0, headers: dict | None = None):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        response = client.get(f"/api/v1/jobs/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] in {"ready", "failed", "cancelled"}:
            return last
        time.sleep(0.03)
    raise AssertionError(f"Job did not finish in time: {last}")


# ------------------------------------------------------------------ public API
def test_health_is_public_and_reports_features(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["name"] == "VidGrab API"
        assert data["ffmpeg_available"] is True
        assert data["ffmpeg_version"] == "ffmpeg version fake"
        assert data["auth_required"] is False
        assert data["yt_dlp_version"]
        assert data["max_concurrent_downloads"] == 2
        assert data["max_concurrent_analyses"] == 4
        assert data["fragment_downloads"] == 16
        assert data["analysis_cache_max_entries"] == 512
        assert data["pid"] > 0
        assert data["uptime_seconds"] >= 0

    with make_client(tmp_path / "noff", monkeypatch, ffmpeg=False) as (client, _app):
        data = client.get("/api/v1/health").json()
        assert data["status"] == "degraded"
        assert data["ffmpeg_available"] is False


def test_root_docs_and_sites(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        root = client.get("/")
        assert root.status_code == 200
        assert root.json()["health"] == "/api/v1/health"
        docs = client.get("/docs")
        assert docs.status_code == 200
        assert "VidGrab API" in docs.text
        sites = client.get("/api/v1/sites").json()
        assert sites["total_extractors"] > 100
        names = [site["name"] for site in sites["featured"]]
        assert {"YouTube", "Facebook", "Instagram"} <= set(names)


def test_unknown_route_and_method_return_json_errors(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        r = client.get("/api/v1/nope")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
        r = client.get("/api/v1/analyze")
        assert r.status_code == 405
        assert r.json()["error"]["code"] == "method_not_allowed"


# ------------------------------------------------------------------ validation
def test_analyze_validates_body_and_url(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        r = client.post("/api/v1/analyze", content=b"not json", headers={"Content-Type": "application/json"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_json"

        r = client.post("/api/v1/analyze", json={})
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "invalid_request"

        r = client.post("/api/v1/analyze", json={"url": "ftp://example.com/video"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_url"

        r = client.post("/api/v1/analyze", json={"url": "http://127.0.0.1/private"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_url"


def test_analyze_extracts_share_text(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        data = _analyze(client, f"Watch this cool video {VIDEO_URL} 😀")
        assert data["title"].startswith("Sample Video")


# ------------------------------------------------------------------------- auth
def test_api_key_protects_private_routes(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, api_key="topsecret") as (client, _app):
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["auth_required"] is True

        assert client.post("/api/v1/analyze", json={"url": VIDEO_URL}).status_code == 401
        r = client.post("/api/v1/analyze", json={"url": VIDEO_URL}, headers={"X-API-Key": "wrong"})
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"

        r = client.post("/api/v1/analyze", json={"url": VIDEO_URL}, headers={"X-API-Key": "topsecret"})
        assert r.status_code == 200
        analysis = r.json()
        option = _find_option(analysis, "mp4", "360p")
        assert client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]}).status_code == 401
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
            headers={"X-API-Key": "topsecret"},
        )
        assert r.status_code == 200
        headers = {"X-API-Key": "topsecret"}
        job = _wait_for_job(client, r.json()["job_id"], headers=headers)
        assert job["status"] == "ready"
        assert client.get(job["file_url"]).status_code == 401
        assert client.get(job["file_url"], headers=headers).status_code == 200
        assert client.get(job["file_url"], headers={"X-API-Key": "wrong"}).status_code == 401


def test_cors_preflight_allows_android_webview_origin(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, api_key="topsecret") as (client, _app):
        r = client.options(
            "/api/v1/analyze",
            headers={
                "Origin": "https://appassets.androidplatform.net",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-api-key",
            },
        )
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") in {"*", "https://appassets.androidplatform.net"}
        allowed_headers = r.headers.get("access-control-allow-headers", "").lower()
        assert "x-api-key" in allowed_headers or "*" in allowed_headers


# --------------------------------------------------------------- analyze output
def test_analyze_response_shape(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        data = _analyze(client)
        assert data["title"] == "Sample Video: Test & Demo"
        assert data["platform"] == "YouTube"
        assert data["duration_seconds"] == 100
        assert data["duration_text"] == "1:40"
        assert data["uploader"] == "Demo Channel"
        assert data["view_count"] == 1234567
        assert data["view_count_text"] == "1.23M views"
        assert data["upload_date_text"] == "15 Jan 2026"
        assert data["thumbnail"] == "https://i.ytimg.com/vi/test/hqdefault.jpg"
        assert data["analysis_id"]
        assert data["default_format"] == "mp4"
        assert [g["id"] for g in data["formats"]] == ["mp4", "webm", "mkv", "m4a", "mp3"]
        default = _find_option(data, "mp4")
        assert default["id"] == data["default_option_id"]
        assert default["quality"] == "1080p"
        assert default["recommended"] is True
        assert default["size_bytes"] == 12_400_000
        assert data["expires_in_seconds"] == 60


def test_download_rejects_unknown_analysis_and_option(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        r = client.post("/api/v1/download", json={"analysis_id": "does-not-exist", "option_id": "o_1234567890"})
        assert r.status_code == 410
        assert r.json()["error"]["code"] == "analysis_expired"

        analysis = _analyze(client)
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": "o_bogus00000"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_option"

        r = client.get("/api/v1/jobs/unknown-job")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "job_not_found"


# -------------------------------------------------------------------- full flow
def test_full_mp4_download_flow(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, app):
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "1080p")
        assert option["source"] == "merged"

        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 200, r.text
        created = r.json()
        assert created["format_id"] == "mp4"
        assert created["filename"] == "Sample Video Test & Demo [1080p].mp4"
        assert created["option"]["id"] == option["id"]

        job = _wait_for_job(client, created["job_id"])
        assert job["status"] == "ready", job
        assert job["progress"] == 100.0
        assert job["stage"] == "Ready"
        assert job["file_size"] == len(_VIDEO_BYTES)
        assert job["total_bytes"] == len(_VIDEO_BYTES)
        assert job["mime_type"] == "video/mp4"
        assert job["file_url"] == f"/api/v1/jobs/{job['job_id']}/file"

        file_response = client.get(job["file_url"])
        assert file_response.status_code == 200
        assert file_response.content == _VIDEO_BYTES
        assert file_response.headers["content-type"].startswith("video/mp4")
        disposition = file_response.headers["content-disposition"]
        assert disposition.startswith("attachment")
        assert ".mp4" in disposition

        # The server cleans up its copy when the app asks it to.
        r = client.delete(f"/api/v1/jobs/{job['job_id']}")
        assert r.status_code == 200
        assert r.json() == {"deleted": True}
        assert client.get(f"/api/v1/jobs/{job['job_id']}").status_code == 404
        assert client.get(f"/api/v1/jobs/{job['job_id']}/file").status_code == 404


def test_mp3_download_flow(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, app):
        analysis = _analyze(client)
        option = _find_option(analysis, "mp3")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 200
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["filename"] == "Sample Video Test & Demo [MP3 192kbps].mp3"
        assert job["mime_type"] == "audio/mpeg"
        assert job["option"]["size_text"].startswith("~")

        file_response = client.get(job["file_url"])
        assert file_response.status_code == 200
        assert file_response.content == _AUDIO_BYTES
        assert file_response.headers["content-type"].startswith("audio/mpeg")


def test_progressive_and_m4a_download_flows(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        analysis = _analyze(client)
        for ext, quality, expected in [
            ("mp4", "720p", _VIDEO_BYTES),
            ("m4a", None, b"ORIGINALAUDIO" * 50),
        ]:
            option = _find_option(analysis, ext, quality)
            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
            assert r.status_code == 200
            job = _wait_for_job(client, r.json()["job_id"])
            assert job["status"] == "ready", job
            assert job["filename"].endswith(f".{ext}")
            response = client.get(job["file_url"])
            assert response.status_code == 200
            assert response.content == expected


def test_video_download_always_delivers_universal_mp4(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        analysis = _analyze(client)
        for source_ext in ("webm", "mkv"):
            option = _find_option(analysis, source_ext)
            r = client.post(
                "/api/v1/download",
                json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
            )
            assert r.status_code == 200, r.text
            created = r.json()
            assert created["format_id"] == source_ext
            assert created["format_label"] == f"{source_ext.upper()} → MP4"
            assert created["filename"].endswith(".mp4")
            assert created["mime_type"] == "video/mp4"

            job = _wait_for_job(client, created["job_id"])
            assert job["status"] == "ready", job
            assert job["filename"].endswith(".mp4")
            assert job["mime_type"] == "video/mp4"
            response = client.get(job["file_url"])
            assert response.status_code == 200
            assert response.content == _VIDEO_BYTES


def test_incomplete_conversion_retries_and_keeps_downloaded_source(tmp_path, monkeypatch):
    from app.tvcompat import TvCompatError

    calls = {"count": 0}
    preserved = {"source": False, "expected": None}

    def flaky_convert(settings, source, target, **kwargs):
        calls["count"] += 1
        source = Path(source)
        target = Path(target)
        preserved["source"] = source.is_file()
        preserved["expected"] = kwargs.get("expected_duration")
        if calls["count"] == 1:
            raise TvCompatError(
                "The downloaded media is incomplete or truncated "
                "(3.0s of 100.0s expected)."
            )
        if kwargs.get("on_mode"):
            kwargs["on_mode"]("transcode")
        if source.resolve() != target.resolve():
            if target.exists():
                target.unlink()
            source.replace(target)
        return "transcode"

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.tvcompat.ensure_universal_mp4", flaky_convert)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        assert r.status_code == 200, r.text
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["retry_count"] == 1
        assert calls["count"] == 2
        assert preserved["source"] is True
        assert preserved["expected"] == 100.0
        assert client.get(job["file_url"]).content == _VIDEO_BYTES


def test_incomplete_conversion_error_is_transient_download_failure():
    from app.errors import friendly_ytdlp_error, is_transient_download_error

    exc = Exception(
        "The downloaded media is incomplete or truncated (3.0s of 100.0s expected)."
    )
    code, message = friendly_ytdlp_error(exc, during_download=True)
    assert code == "download_failed"
    assert "incomplete" in message.lower()
    assert is_transient_download_error(exc, code) is True


def test_video_conversion_failure_reports_playback_error(tmp_path, monkeypatch):
    from app.tvcompat import TvCompatError

    def failing_convert(settings, source, target, **kwargs):
        raise TvCompatError("FFmpeg couldn't prepare this video for playback: bad codec")

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.tvcompat.ensure_universal_mp4", failing_convert)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "failed"
        assert job["error_code"] == "ffmpeg_error"
        assert "phones and TVs" in job["error"]


def test_video_conversion_cancel_is_reported_as_cancelled(tmp_path, monkeypatch):
    from app.tvcompat import TvCompatCancelled

    def cancelled_convert(settings, source, target, **kwargs):
        raise TvCompatCancelled()

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.tvcompat.ensure_universal_mp4", cancelled_convert)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "cancelled"


def test_job_snapshot_exposes_live_conversion_progress(tmp_path, monkeypatch):
    from app import tvcompat

    entered = threading.Event()
    release = threading.Event()

    def slow_convert(settings, source, target, *, on_mode=None, on_progress=None, **kwargs):
        if on_mode:
            on_mode("transcode")
        if on_progress:
            on_progress(tvcompat.ConversionProgress(percent=42.0, speed=2.5, eta_seconds=3))
        entered.set()
        release.wait(5)
        if on_progress:
            on_progress(tvcompat.ConversionProgress(percent=100.0))
        source = Path(source)
        target = Path(target)
        if source.resolve() != target.resolve():
            if target.exists():
                target.unlink()
            source.replace(target)
        return "transcode"

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.tvcompat.ensure_universal_mp4", slow_convert)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        try:
            assert entered.wait(5)
            deadline = time.time() + 5
            snapshot = None
            while time.time() < deadline:
                data = client.get(f"/api/v1/jobs/{job_id}").json()
                if data.get("conversion_percent") == 42.0:
                    snapshot = data
                    break
                time.sleep(0.02)
            assert snapshot is not None
            assert snapshot["status"] == "processing"
            assert snapshot["conversion_percent"] == 42.0
            assert snapshot["conversion_speed"] == 2.5
            assert "Converting to H.264/AAC" in snapshot["stage"]
            assert "42%" in snapshot["stage"]
        finally:
            release.set()
        final = _wait_for_job(client, job_id)
        assert final["status"] == "ready", final
        assert final["conversion_percent"] is None
        assert final["conversion_speed"] is None


def test_pause_resume_and_cancel_paused_job(tmp_path, monkeypatch):
    global _SLOW_MODE
    _HOLD.clear()
    _SLOW_MODE = True
    try:
        with make_client(tmp_path, monkeypatch, max_concurrent=1) as (client, app):
            analysis = _analyze(client)
            option = _find_option(analysis, "mp4", "720p")
            jobs_dir = app.state.jobs.settings.jobs_dir

            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
            assert r.status_code == 200, r.text
            job_id = r.json()["job_id"]

            def wait_for_status(status, timeout=5.0):
                deadline = time.time() + timeout
                last = None
                while time.time() < deadline:
                    last = client.get(f"/api/v1/jobs/{job_id}").json()
                    if last["status"] == status:
                        return last
                    time.sleep(0.02)
                raise AssertionError(f"job never reached {status}: {last}")

            downloading = wait_for_status("downloading")
            while downloading["progress"] <= 0:
                time.sleep(0.02)
                downloading = client.get(f"/api/v1/jobs/{job_id}").json()

            # Pausing while downloading keeps the job directory for resume.
            r = client.post(f"/api/v1/jobs/{job_id}/pause")
            assert r.status_code == 200, r.text
            assert r.json()["status"] in {"downloading", "paused"}
            paused = wait_for_status("paused")
            assert paused["paused"] is True
            assert paused["stage"] == "Paused"
            assert paused["speed_bps"] is None and paused["eta_seconds"] is None
            assert paused["progress"] > 0
            assert (jobs_dir / job_id).is_dir()
            assert client.get(f"/api/v1/jobs/{job_id}/file").status_code == 409
            # Pausing an already paused job is idempotent.
            assert client.post(f"/api/v1/jobs/{job_id}/pause").json()["status"] == "paused"
            # Resume the same job: it runs to completion using the same job dir.
            r = client.post(f"/api/v1/jobs/{job_id}/resume")
            assert r.status_code == 200, r.text
            assert r.json()["status"] in {"queued", "downloading"}
            _HOLD.set()
            ready = wait_for_status("ready")
            assert ready["paused"] is False
            assert ready["file_size"] == len(_VIDEO_BYTES)
            file_response = client.get(ready["file_url"])
            assert file_response.status_code == 200
            assert file_response.content == _VIDEO_BYTES
            # Pause is rejected once the job is no longer downloading.
            r = client.post(f"/api/v1/jobs/{job_id}/pause")
            assert r.status_code == 409
            assert r.json()["error"]["code"] == "job_not_pausable"
            # Resume is idempotent for a finished job.
            assert client.post(f"/api/v1/jobs/{job_id}/resume").json()["status"] == "ready"
            assert client.delete(f"/api/v1/jobs/{job_id}").status_code == 200

            # Pause then cancel: the job becomes cancelled and partial files go.
            _HOLD.clear()
            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
            second_id = r.json()["job_id"]
            deadline = time.time() + 5
            while time.time() < deadline:
                snap = client.get(f"/api/v1/jobs/{second_id}").json()
                if snap["status"] == "downloading" and snap["progress"] > 0:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("second job never started downloading")
            assert client.post(f"/api/v1/jobs/{second_id}/pause").status_code == 200
            deadline = time.time() + 5
            while time.time() < deadline:
                snap = client.get(f"/api/v1/jobs/{second_id}").json()
                if snap["status"] == "paused":
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("second job never paused")
            r = client.post(f"/api/v1/jobs/{second_id}/cancel")
            assert r.status_code == 200
            assert r.json()["status"] == "cancelled"
            assert not (jobs_dir / second_id).exists()
            assert client.delete(f"/api/v1/jobs/{second_id}").status_code == 200
    finally:
        _HOLD.set()
        _SLOW_MODE = False


# ------------------------------------------------------- cancel / delete / TTL
def test_cancel_queued_and_running_jobs_and_delete_active(tmp_path, monkeypatch):
    global _SLOW_MODE
    _HOLD.clear()
    _SLOW_MODE = True
    try:
        with make_client(tmp_path, monkeypatch, max_concurrent=1) as (client, app):
            analysis = _analyze(client)
            first_option = _find_option(analysis, "mp4", "720p")
            second_option = _find_option(analysis, "mp3")

            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": first_option["id"]})
            first = r.json()["job_id"]
            # Wait until the first job is actually running (blocked in the fake download).
            deadline = time.time() + 5
            while time.time() < deadline:
                snap = client.get(f"/api/v1/jobs/{first}").json()
                if snap["status"] == "downloading" and snap["progress"] > 0:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("first job never started downloading")

            # Deleting an active job is rejected.
            r = client.delete(f"/api/v1/jobs/{first}")
            assert r.status_code == 409
            assert r.json()["error"]["code"] == "job_active"

            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": second_option["id"]})
            second = r.json()["job_id"]
            assert r.json()["status"] == "queued"

            # Cancel the queued job: it becomes cancelled immediately.
            r = client.post(f"/api/v1/jobs/{second}/cancel")
            assert r.status_code == 200
            assert r.json()["status"] == "cancelled"
            assert client.get(f"/api/v1/jobs/{second}/file").status_code == 409

            # Cancel the running job: it stops at the next progress hook.
            r = client.post(f"/api/v1/jobs/{first}/cancel")
            assert r.status_code == 200
            final_first = _wait_for_job(client, first)
            assert final_first["status"] == "cancelled", final_first
            assert final_first["error"] is None
            assert client.get(f"/api/v1/jobs/{first}/file").status_code == 409

            # Cancelled jobs can be removed, including their directories.
            jobs_dir = app.state.jobs.settings.jobs_dir
            assert client.delete(f"/api/v1/jobs/{first}").status_code == 200
            assert client.delete(f"/api/v1/jobs/{second}").status_code == 200
            assert client.delete(f"/api/v1/jobs/{first}").status_code == 404
            assert list(jobs_dir.iterdir()) == []
    finally:
        _HOLD.set()
        _SLOW_MODE = False


def test_failed_job_reports_friendly_error_and_is_cleaned_up(tmp_path, monkeypatch):
    class FailingYDL(FakeDownloadYDL):
        def extract_info(self, url, download=True):
            from yt_dlp.utils import DownloadError

            raise DownloadError("ERROR: [youtube] abc: Video unavailable")

    with make_client(tmp_path, monkeypatch) as (client, app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FailingYDL)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "failed"
        assert job["stage"] == "Failed"
        assert job["error_code"] == "video_unavailable"
        assert "isn't available" in job["error"]
        assert job["file_url"] is None
        assert client.get(f"/api/v1/jobs/{job['job_id']}/file").status_code == 409
        # Partial files are removed when a job fails.
        assert list(app.state.jobs.settings.jobs_dir.iterdir()) == []
        assert client.delete(f"/api/v1/jobs/{job['job_id']}").status_code == 200


def test_expired_jobs_are_removed_by_cleanup(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, app):
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "360p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready"
        jobs_dir = app.state.jobs.settings.jobs_dir
        assert any(jobs_dir.iterdir())

        removed = app.state.jobs.cleanup_expired(now=time.time() + 3600)
        assert removed >= 1
        assert list(jobs_dir.iterdir()) == []
        assert client.get(f"/api/v1/jobs/{job['job_id']}").status_code == 404


def test_resumable_failed_job_survives_cleanup_beyond_normal_ttl(tmp_path, monkeypatch):
    from yt_dlp.utils import DownloadError

    class AlwaysOfflineYDL(FakeDownloadYDL):
        def extract_info(self, url, download=True):
            outtmpl = str(self.opts["outtmpl"])
            target = Path(outtmpl.replace("%(ext)s", "mp4"))
            target.with_name(target.name + ".part").write_bytes(b"KEEP-ME")
            raise DownloadError("ERROR: HTTP Error 503: Service Unavailable")

    with make_client(tmp_path, monkeypatch, retry_base_delay=0.01, retry_window_seconds=1) as (client, app):
        monkeypatch.setattr("app.jobs.YoutubeDL", AlwaysOfflineYDL)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        job = _wait_for_job(client, r.json()["job_id"], timeout=6.0)
        assert job["status"] == "failed" and job["resumable"] is True
        settings = app.state.jobs.settings
        job_dir = settings.jobs_dir / job["job_id"]
        completed = job["completed_at"]

        # Past the ordinary TTL but inside the resumable grace period: the
        # saved .part files must stay available for automatic resume.
        removed = app.state.jobs.cleanup_expired(now=completed + settings.job_ttl_seconds + 5)
        assert removed == 0
        assert job_dir.is_dir()
        assert any(p.name.endswith(".part") for p in job_dir.iterdir())
        still_there = client.get(f"/api/v1/jobs/{job['job_id']}")
        assert still_there.status_code == 200
        assert still_there.json()["resumable"] is True

        # After the resumable grace period it is cleaned up normally.
        long_after = completed + max(settings.job_ttl_seconds, settings.resumable_job_ttl_seconds) + 5
        removed = app.state.jobs.cleanup_expired(now=long_after)
        assert removed >= 1
        assert not job_dir.exists()
        assert client.get(f"/api/v1/jobs/{job['job_id']}").status_code == 404


def test_paused_job_is_not_removed_by_active_age_safety_valve(tmp_path, monkeypatch):
    global _SLOW_MODE
    _HOLD.clear()
    _SLOW_MODE = True
    try:
        with make_client(tmp_path, monkeypatch, max_concurrent=1) as (client, app):
            analysis = _analyze(client)
            option = _find_option(analysis, "mp4", "720p")
            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
            job_id = r.json()["job_id"]
            deadline = time.time() + 5.0
            snap = None
            while time.time() < deadline:
                snap = client.get(f"/api/v1/jobs/{job_id}").json()
                if snap["status"] == "downloading" and snap["progress"] > 0:
                    break
                time.sleep(0.02)
            assert snap and snap["status"] == "downloading"
            assert client.post(f"/api/v1/jobs/{job_id}/pause").status_code == 200
            deadline = time.time() + 5.0
            while time.time() < deadline:
                snap = client.get(f"/api/v1/jobs/{job_id}").json()
                if snap["status"] == "paused":
                    break
                time.sleep(0.02)
            assert snap and snap["status"] == "paused"
            job_dir = app.state.jobs.settings.jobs_dir / job_id
            assert job_dir.is_dir()

            # Far beyond the active-age safety valve: paused jobs and their
            # partial files are still preserved.
            removed = app.state.jobs.cleanup_expired(now=time.time() + 30 * 24 * 3600)
            assert removed == 0
            assert job_dir.is_dir()
            assert client.get(f"/api/v1/jobs/{job_id}").json()["status"] == "paused"
            assert client.post(f"/api/v1/jobs/{job_id}/cancel").status_code == 200
            assert not job_dir.exists()
    finally:
        _HOLD.set()
        _SLOW_MODE = False


def test_analysis_expires_and_asks_for_refresh(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, app):
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "360p")
        # Force-expire the cache entry.
        app.state.store.purge_expired(now=time.time() + 120)
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 410
        assert r.json()["error"]["code"] == "analysis_expired"


# ------------------------------------------------------------ analysis cache
def test_health_reports_analysis_cache_setting(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        data = client.get("/api/v1/health").json()
        assert data["version"] == "1.4.22"
        assert data["analysis_cache_seconds"] == 900
        assert data["analysis_cache_max_entries"] == 512


def test_analyze_cache_reuses_work_but_issues_fresh_previews(tmp_path, monkeypatch):
    class CountingYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
        first = _analyze(client)
        second = _analyze(client)
        assert CountingYDL.calls == 1
        assert first["cached"] is False
        assert second["cached"] is True
        assert isinstance(first["elapsed_ms"], int) and first["elapsed_ms"] >= 0
        assert second["analysis_id"] != first["analysis_id"]
        assert second["title"] == first["title"]
        assert second["formats"] == first["formats"]
        # A cached preview can still start downloads.
        option = _find_option(second, "mp4", "720p")
        r = client.post("/api/v1/download", json={"analysis_id": second["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 200, r.text
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready"


def test_analyze_cache_can_be_disabled(tmp_path, monkeypatch):
    class CountingYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    with make_client(tmp_path, monkeypatch) as (client, app):
        app.state.analyzer.settings.analysis_cache_seconds = 0
        monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
        first = _analyze(client)
        second = _analyze(client)
        assert CountingYDL.calls == 2
        assert first["cached"] is False and second["cached"] is False


def test_analyze_single_flight_dedupes_concurrent_requests(tmp_path, monkeypatch):
    from app.analyzer import AnalysisStore, Analyzer

    started = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    class SlowYDL(FakeAnalyzeYDL):
        def extract_info(self, url, download=False):
            calls["count"] += 1
            started.set()
            assert release.wait(5)
            return super().extract_info(url, download)

    monkeypatch.setattr("app.analyzer.YoutubeDL", SlowYDL)
    settings = Settings(data_dir=tmp_path / "data", analysis_ttl_seconds=60, analysis_cache_seconds=300)
    analyzer = Analyzer(settings, AnalysisStore(60), True)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(analyzer.analyze(VIDEO_URL))
        except BaseException as exc:  # pragma: no cover - surfaced in assertion below
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t1.start()
    assert started.wait(3)
    t2 = threading.Thread(target=worker)
    t2.start()
    time.sleep(0.1)
    release.set()
    t1.join(5)
    t2.join(5)

    assert errors == []
    assert calls["count"] == 1
    assert len(results) == 2
    assert len({item["analysis_id"] for item in results}) == 2
    assert sorted(item["cached"] for item in results) == [False, True]


def test_json_responses_use_gzip_but_file_downloads_do_not(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        response = client.post(
            "/api/v1/analyze",
            json={"url": VIDEO_URL},
            headers={"Accept-Encoding": "gzip"},
        )
        assert response.status_code == 200, response.text
        assert response.headers.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in (response.headers.get("vary") or "")
        analysis = response.json()

        plain = client.post(
            "/api/v1/analyze",
            json={"url": VIDEO_URL},
            headers={"Accept-Encoding": "identity"},
        )
        assert plain.status_code == 200
        assert plain.headers.get("content-encoding") is None

        option = _find_option(analysis, "mp4", "720p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        job = _wait_for_job(client, created.json()["job_id"])
        file_response = client.get(
            f"/api/v1/jobs/{job['job_id']}/file",
            headers={"Accept-Encoding": "gzip"},
        )
        assert file_response.status_code == 200
        assert file_response.headers.get("content-encoding") is None
        assert file_response.content == _VIDEO_BYTES


# ------------------------------------------------------------ speed & large files
def test_settings_defaults_favor_fast_metadata_and_large_downloads(tmp_path):
    settings = Settings(data_dir=tmp_path / "data")
    assert settings.version == "1.4.22"
    assert settings.analysis_cache_seconds == 900
    assert settings.analysis_cache_max_entries == 512
    assert settings.analyze_socket_timeout == 12
    assert settings.analyze_retries == 1
    assert settings.fragment_downloads == 16
    assert settings.parallel_http_downloads is True
    assert settings.hardware_encoder == ""
    assert settings.ffmpeg_priority_nice == 10
    assert settings.download_retries == 3
    assert settings.download_fragment_retries == 3
    assert settings.job_ttl_seconds == 6 * 3600
    assert settings.resumable_job_ttl_seconds == 48 * 3600
    opts = settings.yt_dlp_common_options()
    assert opts["socket_timeout"] == 12
    assert opts["retries"] == 1
    assert opts["extractor_retries"] == 1


def test_download_options_use_parallel_fragments_large_chunks_and_original_stream(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as (client, _app):
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "1080p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 200
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready"
        opts = FakeDownloadYDL.last_opts
        assert opts is not None
        assert opts["concurrent_fragment_downloads"] == 16
        assert opts["http_chunk_size"] == 32 * 1024 * 1024
        assert opts["vidgrab_parallel_http"] is True
        assert opts["vidgrab_parallel_connections"] == 16
        assert opts["retries"] == 3
        assert opts["fragment_retries"] == 3
        assert opts["skip_unavailable_fragments"] is False
        assert opts["continuedl"] is True
        # Original video + audio streams are merged without re-encoding.
        assert opts["format"] == "137+140"
        assert "postprocessors" not in opts


def test_progress_state_smooths_speed_and_computes_stable_eta():
    from app.jobs import _ProgressState

    class _Event:
        def is_set(self):
            return False

    class _Option:
        format_selector = "137"
        is_merged = False
        size_bytes = 1000
        kind = "video"

    class _Job:
        id = "job-smooth"
        option = _Option()
        cancel_event = _Event()
        pause_event = _Event()

    class _Manager:
        def __init__(self):
            self.updates: dict = {}

        def _update(self, job_id, **fields):
            self.updates = fields

    manager = _Manager()
    state = _ProgressState(manager, _Job())
    state.on_download_progress(
        {
            "status": "downloading",
            "filename": "a.mp4",
            "downloaded_bytes": 200,
            "total_bytes": 1000,
            "speed": 1000.0,
            "eta": 5,
        }
    )
    assert manager.updates["speed_bps"] == 1000.0
    assert manager.updates["eta_seconds"] == 1

    state.on_download_progress(
        {
            "status": "downloading",
            "filename": "a.mp4",
            "downloaded_bytes": 500,
            "total_bytes": 1000,
            "speed": 2000.0,
            "eta": 9,
        }
    )
    # Smoothed with a 70/30 blend instead of jumping to the latest tick.
    assert manager.updates["speed_bps"] == 1300.0
    # Remaining bytes (500) / smoothed speed (1300 B/s) ≈ 0.38s → 0s.
    assert manager.updates["eta_seconds"] == 0
    assert manager.updates["total_bytes"] == 1000


# ------------------------------------------------------------ server tuning
def test_settings_from_env_reads_and_clamps_tuning(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDGRAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VIDGRAB_MAX_CONCURRENT_DOWNLOADS", "99")
    monkeypatch.setenv("VIDGRAB_MAX_CONCURRENT_ANALYSES", "0")
    monkeypatch.setenv("VIDGRAB_FRAGMENT_DOWNLOADS", "6")
    monkeypatch.setenv("VIDGRAB_PARALLEL_HTTP", "0")
    monkeypatch.setenv("VIDGRAB_HARDWARE_ENCODER", "h264_mediacodec")
    monkeypatch.setenv("VIDGRAB_FFMPEG_NICE", "15")
    monkeypatch.setenv("VIDGRAB_ANALYSIS_CACHE_MAX_ENTRIES", "5000")
    monkeypatch.setenv("VIDGRAB_DOWNLOAD_RETRIES", "7")
    monkeypatch.setenv("VIDGRAB_DOWNLOAD_FRAGMENT_RETRIES", "9")
    monkeypatch.setenv("VIDGRAB_DOWNLOAD_SOCKET_TIMEOUT", "45")
    monkeypatch.setenv("VIDGRAB_ANALYZE_SOCKET_TIMEOUT", "12")
    monkeypatch.setenv("VIDGRAB_ANALYZE_RETRIES", "3")
    settings = Settings.from_env()
    assert settings.max_concurrent_downloads == 16
    assert settings.max_concurrent_analyses == 1
    assert settings.fragment_downloads == 6
    assert settings.hardware_encoder == "h264_mediacodec"
    assert settings.ffmpeg_priority_nice == 15
    assert settings.parallel_http_downloads is False
    assert settings.analysis_cache_max_entries == 2048
    assert settings.download_retries == 7
    assert settings.download_fragment_retries == 9
    assert settings.download_socket_timeout == 45
    assert settings.analyze_socket_timeout == 12
    assert settings.analyze_retries == 3
    opts = settings.yt_dlp_common_options()
    assert opts["socket_timeout"] == 12
    assert opts["retries"] == 3


def test_settings_enable_configured_quickjs_runtime(monkeypatch, tmp_path):
    qjs = tmp_path / "libqjs-bin.so"
    qjs.write_text("#!/bin/sh\n")
    qjs.chmod(0o755)
    monkeypatch.setenv("VIDGRAB_JS_RUNTIMES", "quickjs")
    monkeypatch.setenv("VIDGRAB_JS_RUNTIME_OPTIONS", json.dumps({"quickjs": {"path": str(qjs)}}))
    monkeypatch.delenv("VIDGRAB_QUICKJS_PATH", raising=False)
    settings = Settings.from_env()
    assert settings.js_runtimes == {"quickjs": {"path": str(qjs)}}
    opts = settings.yt_dlp_common_options()
    assert opts["js_runtimes"] == {"quickjs": {"path": str(qjs)}}
    assert opts["extractor_args"]["youtube"]["skip"] == ["dash", "translated_subs"]


def test_settings_auto_detects_quickjs_from_env_path(monkeypatch, tmp_path):
    qjs = tmp_path / "qjs"
    qjs.write_text("#!/bin/sh\n")
    qjs.chmod(0o755)
    monkeypatch.setenv("VIDGRAB_JS_RUNTIMES", "auto")
    monkeypatch.delenv("VIDGRAB_JS_RUNTIME_OPTIONS", raising=False)
    monkeypatch.setenv("VIDGRAB_QUICKJS_PATH", str(qjs))
    monkeypatch.setattr("app.config.shutil.which", lambda name: None)
    settings = Settings.from_env()
    assert settings.js_runtimes == {"quickjs": {"path": str(qjs)}}


def test_embedded_launcher_enables_bundled_quickjs(monkeypatch, tmp_path):
    server_path = (
        Path(__file__).resolve().parents[2]
        / "android"
        / "app"
        / "src"
        / "main"
        / "python"
        / "vidgrab_server.py"
    )
    spec = importlib.util.spec_from_file_location("vidgrab_server_test", server_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    native = tmp_path / "native"
    native.mkdir()
    qjs_bin = native / "libqjs-bin.so"
    qjs_lib = native / "libqjs.so"
    qjs_bin.write_text("bin")
    qjs_lib.write_text("lib")
    for name in (
        "VIDGRAB_JS_RUNTIMES",
        "VIDGRAB_JS_RUNTIME_OPTIONS",
        "VIDGRAB_QUICKJS_PATH",
        "LD_LIBRARY_PATH",
    ):
        monkeypatch.delenv(name, raising=False)

    assert module._configure_quickjs_runtime(native) is True
    assert os.environ["VIDGRAB_JS_RUNTIMES"] == "quickjs"
    assert json.loads(os.environ["VIDGRAB_JS_RUNTIME_OPTIONS"]) == {
        "quickjs": {"path": str(qjs_bin)}
    }
    assert os.environ["VIDGRAB_QUICKJS_PATH"] == str(qjs_bin)
    assert str(native) in os.environ["LD_LIBRARY_PATH"].split(":")
    settings = Settings.from_env()
    assert settings.js_runtimes == {"quickjs": {"path": str(qjs_bin)}}

    # A missing bundled runtime leaves the environment untouched.
    for name in ("VIDGRAB_JS_RUNTIMES", "VIDGRAB_JS_RUNTIME_OPTIONS", "VIDGRAB_QUICKJS_PATH", "LD_LIBRARY_PATH"):
        os.environ.pop(name, None)
    assert module._configure_quickjs_runtime(tmp_path / "missing") is False
    assert "VIDGRAB_JS_RUNTIMES" not in os.environ

    # An explicit non-QuickJS runtime is not overridden.
    monkeypatch.setenv("VIDGRAB_JS_RUNTIMES", "node")
    explicit = json.dumps({"node": {"path": "/opt/node"}})
    monkeypatch.setenv("VIDGRAB_JS_RUNTIME_OPTIONS", explicit)
    assert module._configure_quickjs_runtime(native) is True
    assert os.environ["VIDGRAB_JS_RUNTIMES"] == "node"
    assert os.environ["VIDGRAB_JS_RUNTIME_OPTIONS"] == explicit
    os.environ.pop("VIDGRAB_QUICKJS_PATH", None)
    os.environ.pop("LD_LIBRARY_PATH", None)


def test_embedded_ffmpeg_extraction_skips_shadowed_system_libs(tmp_path):
    import zipfile

    server_path = (
        Path(__file__).resolve().parents[2]
        / "android"
        / "app"
        / "src"
        / "main"
        / "python"
        / "vidgrab_server.py"
    )
    spec = importlib.util.spec_from_file_location("vidgrab_server_lib_test", server_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        def add_file(name: str, data: bytes, mode: int = 0o100644) -> None:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            archive.writestr(info, data)

        def add_symlink(name: str, target: str) -> None:
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, target)

        add_file("usr/bin/ffmpeg", b"binary", 0o100755)
        add_file("usr/lib/libmediandk.so", b"wrapper")
        add_file("usr/lib/libandroid.so", b"wrapper")
        add_file("usr/lib/libz.so.1", b"zlib")
        add_symlink("usr/lib/libz.so", "libz.so.1")
        add_file("usr/lib/libavcodec.so.61", b"avcodec")
        add_symlink("usr/lib/libavcodec.so", "libavcodec.so.61")

    target = tmp_path / "ffmpeg"
    module._extract_ffmpeg(payload, target, "payload-id")
    lib_dir = target / "usr" / "lib"
    assert (target / "usr" / "bin" / "ffmpeg").is_file()
    assert not (lib_dir / "libmediandk.so").exists()
    assert not (lib_dir / "libandroid.so").exists()
    assert not (lib_dir / "libz.so").exists()
    assert (lib_dir / "libz.so.1").read_bytes() == b"zlib"
    assert (lib_dir / "libavcodec.so").is_symlink()
    assert (lib_dir / "libavcodec.so").read_bytes() == b"avcodec"

    # Existing cached extractions from older builds are pruned in place.
    (lib_dir / "libmediandk.so").write_bytes(b"old-wrapper")
    (lib_dir / "libz.so").write_bytes(b"old-z")
    module._extract_ffmpeg(payload, target, "payload-id")
    assert not (lib_dir / "libmediandk.so").exists()
    assert not (lib_dir / "libz.so").exists()
    assert (lib_dir / "libz.so.1").is_file()


def test_embedded_launcher_enables_hardware_encoder_with_fallback(monkeypatch):
    server_path = (
        Path(__file__).resolve().parents[2]
        / "android"
        / "app"
        / "src"
        / "main"
        / "python"
        / "vidgrab_server.py"
    )
    spec = importlib.util.spec_from_file_location("vidgrab_server_hw_test", server_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.delenv("VIDGRAB_HARDWARE_ENCODER", raising=False)
    assert module._configure_hardware_encoder() is True
    assert os.environ["VIDGRAB_HARDWARE_ENCODER"] == "h264_mediacodec"

    # User override (including an explicit empty value to force software) wins.
    monkeypatch.setenv("VIDGRAB_HARDWARE_ENCODER", "")
    assert module._configure_hardware_encoder() is False
    assert os.environ["VIDGRAB_HARDWARE_ENCODER"] == ""


def test_youtube_fast_visionos_options_does_not_mutate_base():
    from app import youtube

    base = {
        "extractor_args": {
            "youtube": {"skip": ["dash", "translated_subs"]},
            "generic": {"impersonate": True},
        },
        "js_runtimes": {"quickjs": {"path": "/fake/libqjs-bin.so"}},
    }
    fast = youtube.fast_visionos_options(base)
    assert fast["extractor_args"]["youtube"]["player_client"] == ["visionos"]
    assert fast["extractor_args"]["youtube"]["skip"] == ["dash", "translated_subs"]
    assert fast["extractor_args"]["generic"] == {"impersonate": True}
    assert fast["js_runtimes"] == {"quickjs": {"path": "/fake/libqjs-bin.so"}}
    assert "player_client" not in base["extractor_args"]["youtube"]
    assert youtube.is_youtube_url("https://www.youtube.com/watch?v=test1234567")
    assert youtube.is_youtube_url("https://youtu.be/test1234567")
    assert youtube.is_youtube_url("https://music.youtube.com/watch?v=test1234567")
    assert not youtube.is_youtube_url("https://example.com/watch?v=test1234567")


def test_analyze_youtube_retries_with_js_clients_after_bot_check(tmp_path, monkeypatch):
    js = {"quickjs": {"path": "/fake/libqjs-bin.so"}}

    class BotCheckingYDL(FakeAnalyzeYDL):
        attempts: list[dict] = []

        def extract_info(self, url, download=False):
            type(self).attempts.append(copy.deepcopy(self.opts))
            youtube_args = (self.opts.get("extractor_args") or {}).get("youtube") or {}
            if youtube_args.get("player_client") == ["visionos"]:
                raise RuntimeError(
                    "ERROR: [youtube] test1234567: Sign in to confirm you're not a bot. "
                    "Use --cookies-from-browser or --cookies for the authentication."
                )
            return super().extract_info(url, download)

    with make_client(tmp_path, monkeypatch, js_runtimes=js) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", BotCheckingYDL)
        health = client.get("/api/v1/health").json()
        assert health["js_runtimes_enabled"] == ["quickjs"]
        assert health["fast_mode"] is False

        data = _analyze(client)
        assert data["title"].startswith("Sample Video")
        assert len(BotCheckingYDL.attempts) == 2
        first, second = BotCheckingYDL.attempts
        assert first["extractor_args"]["youtube"]["player_client"] == ["visionos"]
        assert "player_client" not in second["extractor_args"]["youtube"]
        assert second["js_runtimes"] == js
        assert first["js_runtimes"] == js


def test_download_youtube_retries_with_js_clients_after_bot_check(tmp_path, monkeypatch):
    js = {"quickjs": {"path": "/fake/libqjs-bin.so"}}

    class BotCheckingDownloadYDL(FakeDownloadYDL):
        attempts: list[dict] = []

        def extract_info(self, url, download=True):
            type(self).attempts.append(
                {
                    "extractor_args": copy.deepcopy(self.opts.get("extractor_args") or {}),
                    "js_runtimes": copy.deepcopy(self.opts.get("js_runtimes")),
                }
            )
            youtube_args = (self.opts.get("extractor_args") or {}).get("youtube") or {}
            if youtube_args.get("player_client") == ["visionos"]:
                raise RuntimeError(
                    "ERROR: [youtube] test1234567: Sign in to confirm you're not a bot."
                )
            return super().extract_info(url, download)

    with make_client(tmp_path, monkeypatch, js_runtimes=js) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", BotCheckingDownloadYDL)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "1080p")
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        assert r.status_code == 200, r.text
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready", job
        assert len(BotCheckingDownloadYDL.attempts) == 2
        first, second = BotCheckingDownloadYDL.attempts
        assert first["extractor_args"]["youtube"]["player_client"] == ["visionos"]
        assert "player_client" not in second["extractor_args"]["youtube"]
        assert second["js_runtimes"] == js


def test_analyzer_cache_evicts_lru_and_purges_expired(tmp_path, monkeypatch):
    from app.analyzer import AnalysisStore, Analyzer

    class CountingYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
    settings = Settings(
        data_dir=tmp_path / "data",
        analysis_ttl_seconds=60,
        analysis_cache_seconds=300,
        analysis_cache_max_entries=8,
    )
    analyzer = Analyzer(settings, AnalysisStore(60), True)
    urls = [f"https://www.youtube.com/watch?v=vid{i:07d}" for i in range(9)]
    for url in urls[:8]:
        analyzer.analyze(url)
    assert CountingYDL.calls == 8
    assert analyzer.cache_size == 8
    analyzer.analyze(urls[8])
    assert CountingYDL.calls == 9
    assert analyzer.cache_size == 8
    # Oldest entry was evicted; the next oldest is still cached.
    analyzer.analyze(urls[0])
    assert CountingYDL.calls == 10
    analyzer.analyze(urls[2])
    assert CountingYDL.calls == 10
    purged = analyzer.purge_expired(now=time.time() + 9999)
    assert purged == 8
    assert analyzer.cache_size == 0


def test_analyzer_limits_concurrent_extractions(tmp_path, monkeypatch):
    from app.analyzer import AnalysisStore, Analyzer

    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = {"now": 0, "max": 0}

    class CountingYDL(FakeAnalyzeYDL):
        def extract_info(self, url, download=False):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            started.set()
            assert release.wait(5)
            with lock:
                active["now"] -= 1
            return super().extract_info(url, download)

    monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
    settings = Settings(
        data_dir=tmp_path / "data",
        analysis_ttl_seconds=60,
        analysis_cache_seconds=300,
        max_concurrent_analyses=1,
    )
    analyzer = Analyzer(settings, AnalysisStore(60), True)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker(url):
        try:
            results.append(analyzer.analyze(url))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    first = threading.Thread(target=worker, args=(VIDEO_URL,))
    first.start()
    assert started.wait(3)
    second = threading.Thread(target=worker, args=("https://www.youtube.com/watch?v=second12345",))
    second.start()
    time.sleep(0.2)
    assert len(results) == 0
    release.set()
    first.join(5)
    second.join(5)
    assert errors == []
    assert len(results) == 2
    assert active["max"] == 1


def test_transient_network_failure_retries_and_resumes_from_partial(tmp_path, monkeypatch):
    from yt_dlp.utils import DownloadError

    calls = {"count": 0}
    partial_seen = {"bytes": 0, "continuedl": False, "overwrites": True}

    class FlakyYDL(FakeDownloadYDL):
        def extract_info(self, url, download=True):
            calls["count"] += 1
            outtmpl = str(self.opts["outtmpl"])
            target = Path(outtmpl.replace("%(ext)s", "mp4"))
            part = target.with_name(target.name + ".part")
            if calls["count"] == 1:
                part.write_bytes(b"PARTIAL-DATA")
                partial_seen["continuedl"] = bool(self.opts.get("continuedl"))
                partial_seen["overwrites"] = bool(self.opts.get("overwrites"))
                raise DownloadError("ERROR: Unable to download webpage: <urlopen error [Errno 101] Network is unreachable>")
            partial_seen["bytes"] = part.length() if hasattr(part, "length") else (part.stat().st_size if part.exists() else 0)
            target.write_bytes(_VIDEO_BYTES)
            return {"requested_downloads": [{"filepath": str(target)}]}

    with make_client(tmp_path, monkeypatch) as (client, app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FlakyYDL)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 200
        job = _wait_for_job(client, r.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["file_size"] == len(_VIDEO_BYTES)
        assert calls["count"] == 2
        assert partial_seen["continuedl"] is True
        assert partial_seen["overwrites"] is False
        assert partial_seen["bytes"] == len(b"PARTIAL-DATA")
        assert job["retry_count"] == 1
        assert client.get(job["file_url"]).content == _VIDEO_BYTES


def test_wake_endpoint_interrupts_retry_backoff(tmp_path, monkeypatch):
    from yt_dlp.utils import DownloadError

    calls = {"count": 0}
    second_attempt = threading.Event()

    class WakeYDL(FakeDownloadYDL):
        def extract_info(self, url, download=True):
            calls["count"] += 1
            if calls["count"] == 1:
                raise DownloadError(
                    "ERROR: Unable to download webpage: <urlopen error [Errno 101] Network is unreachable>"
                )
            second_attempt.set()
            return super().extract_info(url, download)

    with make_client(
        tmp_path,
        monkeypatch,
        retry_base_delay=6.0,
        retry_window_seconds=60,
    ) as (client, app):
        monkeypatch.setattr("app.jobs.YoutubeDL", WakeYDL)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        assert r.status_code == 200
        job_id = r.json()["job_id"]
        deadline = time.time() + 3.0
        job = None
        while time.time() < deadline:
            job = client.get(f"/api/v1/jobs/{job_id}").json()
            if job.get("retrying"):
                break
            time.sleep(0.02)
        assert job and job["retrying"] is True and job["retry_count"] == 1, job

        started = time.monotonic()
        woke = client.post("/api/v1/jobs/wake")
        assert woke.status_code == 200, woke.text
        assert woke.json()["woken"] >= 1
        done = _wait_for_job(client, job_id, timeout=3.0)
        elapsed = time.monotonic() - started
        assert second_attempt.is_set()
        assert done["status"] == "ready", done
        assert elapsed < 3.0, elapsed


def test_transient_retry_window_exhaustion_preserves_partial_and_fails(tmp_path, monkeypatch):
    from yt_dlp.utils import DownloadError

    class AlwaysOfflineYDL(FakeDownloadYDL):
        def extract_info(self, url, download=True):
            outtmpl = str(self.opts["outtmpl"])
            target = Path(outtmpl.replace("%(ext)s", "mp4"))
            part = target.with_name(target.name + ".part")
            part.write_bytes(b"KEEP-ME")
            raise DownloadError("ERROR: HTTP Error 503: Service Unavailable")

    with make_client(tmp_path, monkeypatch, retry_base_delay=0.01, retry_window_seconds=1) as (client, app):
        monkeypatch.setattr("app.jobs.YoutubeDL", AlwaysOfflineYDL)
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        assert r.status_code == 200
        job = _wait_for_job(client, r.json()["job_id"], timeout=6.0)
        assert job["status"] == "failed", job
        assert job["error_code"] == "network_error"
        assert job["resumable"] is True
        assert "retry" in job["error"].lower() or "temporarily" in job["error"].lower()
        job_dir = app.state.jobs.settings.jobs_dir / job["job_id"]
        assert job_dir.is_dir()
        assert any(p.name.endswith(".part") for p in job_dir.iterdir())

        # Even after the backend retry window was exhausted, an explicit
        # resume (from the app or foreground watcher) continues from the
        # saved partial files instead of starting over.
        monkeypatch.setattr("app.jobs.YoutubeDL", FakeDownloadYDL)
        resumed = client.post(f"/api/v1/jobs/{job['job_id']}/resume")
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "queued"
        assert resumed.json()["resumable"] is False
        done = _wait_for_job(client, job["job_id"])
        assert done["status"] == "ready", done
        assert client.get(done["file_url"]).content == _VIDEO_BYTES

        # Cleanup still removes the job directory later.
        assert client.delete(f"/api/v1/jobs/{job['job_id']}").status_code == 200
        assert not job_dir.exists()


def test_saved_jobs_survive_backend_restart_and_auto_resume(tmp_path, monkeypatch):
    import json

    from app.config import Settings
    from app.main import create_app

    data_dir = tmp_path / "data"
    with make_client(tmp_path, monkeypatch) as (client, app):
        analysis = _analyze(client)
        option = _find_option(analysis, "mp4", "720p")
        r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]})
        job_id = r.json()["job_id"]
        ready = _wait_for_job(client, job_id)
        assert ready["status"] == "ready"
        job_dir = app.state.jobs.settings.jobs_dir / job_id
        assert (job_dir / "job.json").is_file()

        # Simulate the app process dying mid-download: only a partial file and
        # the persisted "downloading" state remain on disk.
        for child in list(job_dir.iterdir()):
            if child.name != "job.json":
                child.unlink()
        (job_dir / "media.mp4.part").write_bytes(b"PARTIAL")
        state = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        state["status"] = "downloading"
        state["progress"] = 21.0
        state["downloaded_bytes"] = 7
        state["file_size"] = None
        (job_dir / "job.json").write_text(json.dumps(state), encoding="utf-8")

    monkeypatch.setattr("app.main.detect_ffmpeg", lambda settings: (True, "ffmpeg version fake"))
    monkeypatch.setattr("app.analyzer.YoutubeDL", FakeAnalyzeYDL)
    monkeypatch.setattr("app.jobs.YoutubeDL", FakeDownloadYDL)
    settings = Settings(data_dir=data_dir, job_ttl_seconds=60, analysis_ttl_seconds=60)
    app2 = create_app(settings)
    with TestClient(app2) as client2:
        restored = _wait_for_job(client2, job_id)
        assert restored["status"] == "ready", restored
        assert restored["file_size"] == len(_VIDEO_BYTES)
        assert client2.get(restored["file_url"]).content == _VIDEO_BYTES

        # A completed file is also restored after a restart for the wake-up
        # watcher / device retry to fetch it.
        job_dir = settings.jobs_dir / job_id

    app3 = create_app(Settings(data_dir=data_dir, job_ttl_seconds=60, analysis_ttl_seconds=60))
    with TestClient(app3) as client3:
        later = client3.get(f"/api/v1/jobs/{job_id}")
        assert later.status_code == 200
        assert later.json()["status"] == "ready"
        assert client3.get(later.json()["file_url"]).content == _VIDEO_BYTES


def test_ffmpeg_ready_hook_runs_once_for_ffmpeg_jobs(tmp_path, monkeypatch):
    from app import runtime

    calls = {"count": 0}

    def waiter():
        calls["count"] += 1

    runtime.reset_ffmpeg_waiter()
    runtime.register_ffmpeg_waiter(waiter)
    try:
        with make_client(tmp_path, monkeypatch) as (client, _app):
            analysis = _analyze(client)
            merged = _find_option(analysis, "mp4", "1080p")
            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": merged["id"]})
            job = _wait_for_job(client, r.json()["job_id"])
            assert job["status"] == "ready"
            assert calls["count"] == 1

            # Non-FFmpeg progressive download does not need the hook again.
            plain = _find_option(analysis, "mp4", "360p")
            r = client.post("/api/v1/download", json={"analysis_id": analysis["analysis_id"], "option_id": plain["id"]})
            job = _wait_for_job(client, r.json()["job_id"])
            assert job["status"] == "ready"
            assert calls["count"] == 1
    finally:
        runtime.reset_ffmpeg_waiter()


def test_download_starts_before_ffmpeg_wait_finishes(tmp_path, monkeypatch):
    from app import runtime

    entered = threading.Event()
    release = threading.Event()

    def blocking_waiter():
        entered.set()
        # Simulates a slow first-run FFmpeg payload extraction. The video
        # bytes must already have been downloaded before this blocks.
        assert release.wait(8.0)

    runtime.reset_ffmpeg_waiter()
    runtime.register_ffmpeg_waiter(blocking_waiter)
    try:
        with make_client(tmp_path, monkeypatch) as (client, _app):
            analysis = _analyze(client)
            merged = _find_option(analysis, "mp4", "1080p")
            r = client.post(
                "/api/v1/download",
                json={"analysis_id": analysis["analysis_id"], "option_id": merged["id"]},
            )
            assert r.status_code == 200, r.text
            job_id = r.json()["job_id"]
            assert entered.wait(4.0), "merged video should reach its postprocessor hook"
            snap = client.get(f"/api/v1/jobs/{job_id}").json()
            # If the job had waited for FFmpeg before downloading, no bytes
            # would be on disk (and no progress hook would have fired) yet.
            assert snap["status"] == "downloading" or snap["status"] == "processing", snap
            assert snap["downloaded_bytes"] > 0
            assert snap["stage"] != "Preparing built-in FFmpeg…"
            release.set()
            job = _wait_for_job(client, job_id)
            assert job["status"] == "ready", job
    finally:
        release.set()
        runtime.reset_ffmpeg_waiter()


# ----------------------------------------------------------- Instagram fast path
def _instagram_fast_info():
    return {
        "_type": "video",
        "id": "Dd9zglGT6sg",
        "title": "Fast Instagram title",
        "description": "Fast Instagram title\nSecond line",
        "duration": 9.959,
        "uploader": "naveensingh_bth",
        "channel": "naveensingh_bth",
        "thumbnail": "https://instagram.fccu9-6.fna.fbcdn.net/v/thumb.jpg",
        "webpage_url": "https://www.instagram.com/reel/Dd9zglGT6sg/",
        "extractor": "Instagram",
        "extractor_key": "Instagram",
        "view_count": 12345,
        "upload_date": "20261220",
        "http_headers": {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.instagram.com/",
        },
        "formats": [
            {
                "format_id": "vidgrab_ig",
                "url": "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/video.mp4?oe=TEST",
                "ext": "mp4",
                "width": 720,
                "height": 1280,
                "protocol": "https",
                "http_headers": {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://www.instagram.com/",
                },
            }
        ],
    }


def test_analyze_and_download_use_instagram_embed_fast_path(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        return copy.deepcopy(_instagram_fast_info())

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fake_fetch)

    class FastYDL(FakeDownloadYDL):
        processed: list = []

        def process_ie_result(self, info, download=True):
            type(self).processed.append(copy.deepcopy(info))
            opts = self.opts
            target = Path(str(opts["outtmpl"]).replace("%(ext)s", "mp4"))
            data = _VIDEO_BYTES
            hooks = opts.get("progress_hooks", [])
            for hook in hooks:
                hook({
                    "status": "downloading",
                    "filename": str(target),
                    "downloaded_bytes": len(data),
                    "total_bytes": len(data),
                    "speed": 1024.0,
                    "eta": 0,
                })
            target.write_bytes(data)
            for hook in hooks:
                hook({"status": "finished", "filename": str(target)})
            return {"requested_downloads": [{"filepath": str(target)}]}

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FastYDL)
        url = "https://www.instagram.com/reel/Dd9zglGT6sg/?igsh=abc"
        analysis = _analyze(client, url)
        assert analysis["platform"] == "Instagram"
        assert analysis["title"] == "Fast Instagram title"
        assert analysis["uploader"] == "naveensingh_bth"
        assert analysis["duration_seconds"] == 10
        assert analysis["webpage_url"] == "https://www.instagram.com/reel/Dd9zglGT6sg/"
        assert [group["id"] for group in analysis["formats"]] == ["mp4", "mp3"]
        mp4 = _find_option(analysis, "mp4", "720p")
        assert "~" in mp4["size_text"]
        assert "unknown" not in mp4["size_text"].lower()
        assert mp4["size_bytes"] > 0
        assert len(calls) == 1
        assert calls[0][0] == url

        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp4["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert client.get(job["file_url"]).content == _VIDEO_BYTES
        # Analysis and download each resolved metadata through the embed fast
        # path, and the job passed that info straight to yt-dlp (no IG
        # extractor re-run).
        assert len(calls) == 2
        assert FastYDL.processed and FastYDL.processed[0]["formats"][0]["format_id"] == "vidgrab_ig"
        assert FastYDL.last_opts is not None
        assert FastYDL.last_opts["format"] == "vidgrab_ig"


def test_analyze_instagram_permanent_photo_error_skips_ytdlp(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_NO_VIDEO_MESSAGE
    from app.instagram import InstagramFastError

    class CountingYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    def fail_fast(url, **kwargs):
        raise InstagramFastError(
            "instagram_no_video", INSTAGRAM_NO_VIDEO_MESSAGE, permanent=True
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_fast)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
        r = client.post("/api/v1/analyze", json={"url": "https://www.instagram.com/reel/Dep1i9tvK5z/"})
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "instagram_no_video"
        assert error["message"] == INSTAGRAM_NO_VIDEO_MESSAGE
        assert CountingYDL.calls == 0


def test_analyze_instagram_private_share_error_skips_ytdlp_without_cookies(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_PRIVATE_MESSAGE
    from app.instagram import InstagramFastError

    class CountingYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    def fail_private(url, **kwargs):
        raise InstagramFastError(
            "instagram_private", INSTAGRAM_PRIVATE_MESSAGE, permanent=True
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_private)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
        r = client.post(
            "/api/v1/analyze",
            json={"url": "https://www.instagram.com/share/ItFegJuar"},
        )
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "instagram_private"
        assert error["message"] == INSTAGRAM_PRIVATE_MESSAGE
        assert "Login required" not in error["message"]
        assert CountingYDL.calls == 0


def test_analyze_instagram_unavailable_fast_error_still_falls_back_to_ytdlp(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_UNAVAILABLE_MESSAGE
    from app.instagram import InstagramFastError

    class FallbackYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    def fail_fast(url, **kwargs):
        raise InstagramFastError(
            "instagram_unavailable", INSTAGRAM_UNAVAILABLE_MESSAGE, permanent=True
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_fast)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", FallbackYDL)
        data = _analyze(client, "https://www.instagram.com/reel/Dd9zglGT6sg/")
        assert data["title"].startswith("Sample Video")
        assert FallbackYDL.calls == 1


def test_analyze_instagram_transient_fast_path_falls_back_and_reports_specific_error(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_RATE_LIMITED_MESSAGE
    from app.instagram import InstagramFastError

    class EmptyResponseYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            raise Exception(
                "ERROR: [Instagram] Dep1i9tvK5z: Instagram sent an empty media response. "
                "The post may be private."
            )

    def fail_rate(url, **kwargs):
        raise InstagramFastError(
            "instagram_rate_limited", INSTAGRAM_RATE_LIMITED_MESSAGE, permanent=False
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_rate)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", EmptyResponseYDL)
        r = client.post("/api/v1/analyze", json={"url": "https://www.instagram.com/reel/Dep1i9tvK5z/"})
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "instagram_rate_limited"
        assert error["message"] == INSTAGRAM_RATE_LIMITED_MESSAGE
        assert EmptyResponseYDL.calls == 1


def test_analyze_instagram_transient_fast_path_can_fall_back_successfully(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_FETCH_FAILED_MESSAGE
    from app.instagram import InstagramFastError

    class FallbackYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    def fail_transient(url, **kwargs):
        raise InstagramFastError(
            "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE, permanent=False
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_transient)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", FallbackYDL)
        data = _analyze(client, "https://www.instagram.com/reel/Dd9zglGT6sg/")
        assert data["title"].startswith("Sample Video")
        assert FallbackYDL.calls == 1


def test_instagram_fast_path_job_falls_back_to_ytdlp_when_embed_misses(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_FETCH_FAILED_MESSAGE
    from app.instagram import InstagramFastError

    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append(url)
        if len(fetch_calls) == 1:
            return copy.deepcopy(_instagram_fast_info())
        raise InstagramFastError("instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE)

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fake_fetch)

    class FallbackDownloadYDL(FakeDownloadYDL):
        process_calls = 0
        extract_calls: list = []

        def process_ie_result(self, info, download=True):
            type(self).process_calls += 1
            raise AssertionError("must not use fast info when the embed missed")

        def extract_info(self, url, download=True):
            type(self).extract_calls.append((url, self.opts.get("format")))
            return super().extract_info(url, download)

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FallbackDownloadYDL)
        url = "https://www.instagram.com/reel/Dd9zglGT6sg/?igsh=fallback"
        analysis = _analyze(client, url)
        mp4 = _find_option(analysis, "mp4", "720p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp4["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert client.get(job["file_url"]).content == _VIDEO_BYTES
        assert len(fetch_calls) == 2
        assert FallbackDownloadYDL.process_calls == 0
        assert FallbackDownloadYDL.extract_calls == [(url, "best")]


def test_instagram_fast_path_mp3_option_uses_process_ie_result(tmp_path, monkeypatch):
    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append(url)
        return copy.deepcopy(_instagram_fast_info())

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fake_fetch)

    class FastAudioYDL(FakeDownloadYDL):
        processed: list = []

        def process_ie_result(self, info, download=True):
            type(self).processed.append(copy.deepcopy(info))
            opts = self.opts
            target = Path(str(opts["outtmpl"]).replace("%(ext)s", "mp3"))
            hooks = opts.get("progress_hooks", [])
            pp_hooks = opts.get("postprocessor_hooks", [])
            for hook in hooks:
                hook({
                    "status": "downloading",
                    "filename": str(target),
                    "downloaded_bytes": len(_AUDIO_BYTES),
                    "total_bytes": len(_AUDIO_BYTES),
                    "speed": 2048.0,
                    "eta": 0,
                })
            target.write_bytes(_AUDIO_BYTES)
            for hook in hooks:
                hook({"status": "finished", "filename": str(target)})
            for hook in pp_hooks:
                hook({"status": "started", "postprocessor": "FFmpegExtractAudioPP"})
            for hook in pp_hooks:
                hook({"status": "finished", "postprocessor": "FFmpegExtractAudioPP"})
            return {"requested_downloads": [{"filepath": str(target)}]}

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FastAudioYDL)
        url = "https://www.instagram.com/reel/Dd9zglGT6sg/"
        analysis = _analyze(client, url)
        mp3 = _find_option(analysis, "mp3")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp3["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["mime_type"] == "audio/mpeg"
        assert client.get(job["file_url"]).content == _AUDIO_BYTES
        assert len(fetch_calls) == 2
        assert FastAudioYDL.processed and FastAudioYDL.processed[0]["formats"][0]["format_id"] == "vidgrab_ig"
        assert FastAudioYDL.last_opts["format"] == "bestaudio/best"
        assert FastAudioYDL.last_opts["postprocessors"][0]["key"] == "FFmpegExtractAudio"


def _instagram_fast_info_multi():
    info = _instagram_fast_info()
    info["formats"].extend(
        [
            {
                "format_id": "vidgrab_ig_dash_v360",
                "url": "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/dash-low.mp4?oe=LOW",
                "ext": "mp4",
                "protocol": "https",
                "width": 360,
                "height": 640,
                "vcodec": "avc1.4d001e",
                "acodec": "none",
                "tbr": 400.0,
                "filesize": 100_000,
                "http_headers": {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://www.instagram.com/",
                },
            },
            {
                "format_id": "vidgrab_ig_dash_a1",
                "url": "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/dash-audio.m4a?oe=AUDIO",
                "ext": "m4a",
                "protocol": "https",
                "vcodec": "none",
                "acodec": "mp4a.40.5",
                "abr": 64.0,
                "tbr": 64.0,
                "filesize": 40_000,
                "http_headers": {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://www.instagram.com/",
                },
            },
        ]
    )
    return info


def test_analyze_and_download_instagram_multiple_qualities_use_fast_info(tmp_path, monkeypatch):
    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append((url, kwargs))
        return copy.deepcopy(_instagram_fast_info_multi())

    class MultiFormatYDL(FakeDownloadYDL):
        processed: list = []

        def process_ie_result(self, info, download=True):
            type(self).processed.append(copy.deepcopy(info))
            opts = self.opts
            selector = str(opts.get("format") or "")
            if opts.get("postprocessors"):
                ext = "mp3"
                data = _AUDIO_BYTES
            elif opts.get("merge_output_format"):
                ext = opts["merge_output_format"]
                data = _VIDEO_BYTES
            elif selector.endswith("_a1"):
                ext = "m4a"
                data = _AUDIO_BYTES
            else:
                ext = "mp4"
                data = _VIDEO_BYTES
            target = Path(str(opts["outtmpl"]).replace("%(ext)s", ext))
            hooks = opts.get("progress_hooks", [])
            for hook in hooks:
                hook({
                    "status": "downloading",
                    "filename": str(target),
                    "downloaded_bytes": len(data),
                    "total_bytes": len(data),
                    "speed": 2048.0,
                    "eta": 0,
                })
            target.write_bytes(data)
            for hook in hooks:
                hook({"status": "finished", "filename": str(target)})
            return {"requested_downloads": [{"filepath": str(target)}]}

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fake_fetch)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", MultiFormatYDL)
        url = "https://www.instagram.com/reel/Dd9zglGT6sg/"
        analysis = _analyze(client, url)
        assert [group["id"] for group in analysis["formats"]] == [
            "mp4",
            "mkv",
            "m4a",
            "mp3",
        ]
        mp4_group = next(g for g in analysis["formats"] if g["id"] == "mp4")
        assert [o["quality"] for o in mp4_group["options"]] == ["720p", "360p"]
        low_option = _find_option(analysis, "mp4", "360p")
        assert low_option["size_bytes"] == 140_000
        assert low_option["size_is_estimate"] is False

        low = _find_option(analysis, "mp4", "360p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": low["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert client.get(job["file_url"]).content == _VIDEO_BYTES
        assert MultiFormatYDL.processed[-1]["formats"][1]["format_id"] == "vidgrab_ig_dash_v360"
        assert MultiFormatYDL.last_opts["format"] == (
            "vidgrab_ig_dash_v360+vidgrab_ig_dash_a1"
        )
        assert MultiFormatYDL.last_opts["merge_output_format"] == "mp4"

        m4a = _find_option(analysis, "m4a")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": m4a["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert client.get(job["file_url"]).content == _AUDIO_BYTES
        assert MultiFormatYDL.last_opts["format"] == "vidgrab_ig_dash_a1"
        assert MultiFormatYDL.last_opts.get("postprocessors") is None

        mp3 = _find_option(analysis, "mp3")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp3["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["mime_type"] == "audio/mpeg"
        assert client.get(job["file_url"]).content == _AUDIO_BYTES
        assert MultiFormatYDL.last_opts["format"] == "vidgrab_ig_dash_a1"
        assert MultiFormatYDL.last_opts["postprocessors"][0]["key"] == "FFmpegExtractAudio"

        high = _find_option(analysis, "mp4", "720p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": high["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert MultiFormatYDL.last_opts["format"] == "vidgrab_ig"
        assert len(fetch_calls) == 5


def test_instagram_dash_job_falls_back_to_generic_selector_when_fast_info_misses(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_FETCH_FAILED_MESSAGE
    from app.instagram import InstagramFastError

    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append(url)
        if len(fetch_calls) == 1:
            return copy.deepcopy(_instagram_fast_info_multi())
        raise InstagramFastError(
            "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
        )

    class FallbackMultiYDL(FakeDownloadYDL):
        process_calls = 0
        extract_calls: list = []

        def process_ie_result(self, info, download=True):
            type(self).process_calls += 1
            raise AssertionError("must not use fast info when the embed missed")

        def extract_info(self, url, download=True):
            type(self).extract_calls.append((url, self.opts.get("format")))
            fmt = str(self.opts.get("format") or "")
            ext = "m4a" if fmt.startswith("bestaudio") else "mp4"
            target = Path(str(self.opts["outtmpl"]).replace("%(ext)s", ext))
            target.write_bytes(_AUDIO_BYTES if ext == "m4a" else _VIDEO_BYTES)
            return {"requested_downloads": [{"filepath": str(target)}]}

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fake_fetch)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FallbackMultiYDL)
        url = "https://www.instagram.com/reel/Dd9zglGT6sg/"
        analysis = _analyze(client, url)

        low = _find_option(analysis, "mp4", "360p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": low["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert client.get(job["file_url"]).content == _VIDEO_BYTES
        assert FallbackMultiYDL.process_calls == 0
        assert FallbackMultiYDL.extract_calls == [(url, "best")]

        m4a = _find_option(analysis, "m4a")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": m4a["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert client.get(job["file_url"]).content == _AUDIO_BYTES
        assert FallbackMultiYDL.process_calls == 0
        assert FallbackMultiYDL.extract_calls[-1] == (url, "bestaudio/best")
        assert len(fetch_calls) == 3


def test_analyze_instagram_soft_unavailable_does_not_override_ytdlp_failure(tmp_path, monkeypatch):
    from app.errors import (
        INSTAGRAM_FETCH_FAILED_MESSAGE,
        INSTAGRAM_UNAVAILABLE_MESSAGE,
    )
    from app.instagram import InstagramFastError

    class FailedYDL(FakeAnalyzeYDL):
        def extract_info(self, url, download=False):
            raise Exception(
                "ERROR: [Instagram] Dd9zglGT6sg: Requested content is not available, "
                "rate-limit reached or login required. Use --cookies"
            )

    def fail_fast(url, **kwargs):
        raise InstagramFastError(
            "instagram_unavailable", INSTAGRAM_UNAVAILABLE_MESSAGE, permanent=False
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_fast)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", FailedYDL)
        r = client.post(
            "/api/v1/analyze",
            json={"url": "https://www.instagram.com/reel/Dd9zglGT6sg/"},
        )
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "instagram_fetch_failed"
        assert error["message"] == INSTAGRAM_FETCH_FAILED_MESSAGE
        assert "unavailable" not in error["message"].lower()


def test_analyze_instagram_generic_login_error_is_not_forwarded(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_FETCH_FAILED_MESSAGE
    from app.instagram import InstagramFastError

    class LoginFailYDL(FakeAnalyzeYDL):
        def extract_info(self, url, download=False):
            raise Exception(
                "ERROR: Private video. Sign in if you've been granted access"
            )

    def fail_fast(url, **kwargs):
        raise InstagramFastError(
            "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE, permanent=False
        )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fail_fast)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", LoginFailYDL)
        r = client.post(
            "/api/v1/analyze",
            json={"url": "https://www.instagram.com/reel/Dd9zglGT6sg/"},
        )
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "instagram_fetch_failed"
        assert error["message"] == INSTAGRAM_FETCH_FAILED_MESSAGE
        assert "login" not in error["message"].lower()


def test_instagram_download_generic_login_error_is_not_login_required(tmp_path, monkeypatch):
    from app.errors import INSTAGRAM_FETCH_FAILED_MESSAGE

    def fake_fetch(url, **kwargs):
        return copy.deepcopy(_instagram_fast_info())

    class LoginFailDownloadYDL(FakeDownloadYDL):
        def process_ie_result(self, info, download=True):
            raise Exception(
                "ERROR: Private video. Sign in if you've been granted access"
            )

    monkeypatch.setattr("app.instagram.fetch_instagram_fast_info", fake_fetch)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", LoginFailDownloadYDL)
        url = "https://www.instagram.com/reel/Dd9zglGT6sg/"
        analysis = _analyze(client, url)
        mp4 = _find_option(analysis, "mp4", "720p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp4["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "failed", job
        assert job["error_code"] == "instagram_fetch_failed"
        assert job["error"] == INSTAGRAM_FETCH_FAILED_MESSAGE
        assert "login" not in (job["error"] or "").lower()


# ----------------------------------------------------------- PornHub fast path
PH_URL = "https://fr.pornhub.org/view_video.php?viewkey=648719015"


def _pornhub_fast_info():
    return {
        "_type": "video",
        "id": "648719015",
        "title": "Fast PornHub title",
        "description": "Fast PornHub description",
        "duration": 605,
        "uploader": "Sample Uploader",
        "channel": "Sample Uploader",
        "thumbnail": "https://ei.phncdn.com/pics/videos/thumb.jpg",
        "webpage_url": PH_URL,
        "original_url": PH_URL,
        "extractor": "PornHub",
        "extractor_key": "PornHub",
        "view_count": 12345,
        "upload_date": "20260115",
        "working_host": "fr.pornhub.org",
        "http_headers": {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://fr.pornhub.org/",
        },
        "formats": [
            {
                "format_id": "vidgrab_ph_mp4_720",
                "url": "https://cv.phncdn.com/videos/202601/15/648719015/720P.mp4?token=fresh",
                "ext": "mp4",
                "width": 1280,
                "height": 720,
                "filesize": 68_070_683,
                "protocol": "https",
                "vcodec": "h264",
                "acodec": "aac",
                "http_headers": {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://fr.pornhub.org/",
                },
            },
            {
                "format_id": "vidgrab_ph_mp4_480",
                "url": "https://cv.phncdn.com/videos/202601/15/648719015/480P.mp4?token=fresh",
                "ext": "mp4",
                "width": 854,
                "height": 480,
                "filesize": 36_486_137,
                "protocol": "https",
                "vcodec": "h264",
                "acodec": "aac",
                "http_headers": {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://fr.pornhub.org/",
                },
            },
        ],
    }


def test_analyze_and_download_use_pornhub_regional_fast_path(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        return copy.deepcopy(_pornhub_fast_info())

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fake_fetch)

    class FastYDL(FakeDownloadYDL):
        processed: list = []

        def process_ie_result(self, info, download=True):
            type(self).processed.append(copy.deepcopy(info))
            opts = self.opts
            target = Path(str(opts["outtmpl"]).replace("%(ext)s", "mp4"))
            data = _VIDEO_BYTES
            hooks = opts.get("progress_hooks", [])
            for hook in hooks:
                hook({
                    "status": "downloading",
                    "filename": str(target),
                    "downloaded_bytes": len(data),
                    "total_bytes": len(data),
                    "speed": 1024.0,
                    "eta": 0,
                })
            target.write_bytes(data)
            for hook in hooks:
                hook({"status": "finished", "filename": str(target)})
            return {"requested_downloads": [{"filepath": str(target)}]}

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FastYDL)
        url = "https://fr.pornhub.org/view_video.php?viewkey=648719015&pkey=extra"
        analysis = _analyze(client, url)
        assert analysis["platform"] == "PornHub"
        assert analysis["title"] == "Fast PornHub title"
        assert analysis["uploader"] == "Sample Uploader"
        assert analysis["duration_seconds"] == 605
        assert analysis["webpage_url"] == PH_URL
        assert analysis["view_count"] == 12345
        assert [group["id"] for group in analysis["formats"]] == ["mp4", "mp3"]
        mp4_720 = _find_option(analysis, "mp4", "720p")
        assert mp4_720["size_bytes"] == 68_070_683
        assert "unknown" not in mp4_720["size_text"].lower()
        assert len(calls) == 1
        assert calls[0][0] == url

        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp4_720["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["error"] is None
        assert client.get(job["file_url"]).content == _VIDEO_BYTES
        # Analysis resolved the fast info; the download job fetched a fresh
        # copy with signed URLs (use_cache=False) and used process_ie_result.
        assert len(calls) == 2
        assert calls[1][1].get("use_cache") is False
        assert FastYDL.processed and FastYDL.processed[0]["formats"][0]["format_id"] == "vidgrab_ph_mp4_720"
        assert FastYDL.last_opts is not None
        assert FastYDL.last_opts["format"] == "vidgrab_ph_mp4_720"


def test_analyze_pornhub_permanent_fast_path_error_skips_ytdlp(tmp_path, monkeypatch):
    from app.errors import PORNHUB_UNAVAILABLE_MESSAGE
    from app.pornhub import PornhubFastError

    class CountingYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    def fail_fast(url, **kwargs):
        raise PornhubFastError(
            "pornhub_unavailable", PORNHUB_UNAVAILABLE_MESSAGE, permanent=True
        )

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fail_fast)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", CountingYDL)
        r = client.post("/api/v1/analyze", json={"url": PH_URL})
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "pornhub_unavailable"
        assert error["message"] == PORNHUB_UNAVAILABLE_MESSAGE
        assert CountingYDL.calls == 0


def test_analyze_pornhub_transient_fast_path_falls_back_and_reports_specific_error(tmp_path, monkeypatch):
    from app.errors import PORNHUB_FETCH_FAILED_MESSAGE
    from app.pornhub import PornhubFastError

    class TimeoutYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            raise Exception("ERROR: [PornHub] 648719015: Unable to download webpage: timed out")

    def fail_transient(url, **kwargs):
        raise PornhubFastError(
            "pornhub_fetch_failed", PORNHUB_FETCH_FAILED_MESSAGE, transient=True
        )

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fail_transient)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", TimeoutYDL)
        r = client.post("/api/v1/analyze", json={"url": PH_URL})
        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == "pornhub_fetch_failed"
        assert error["message"] == PORNHUB_FETCH_FAILED_MESSAGE
        assert TimeoutYDL.calls == 1


def test_analyze_pornhub_transient_fast_path_can_fall_back_successfully(tmp_path, monkeypatch):
    from app.errors import PORNHUB_FETCH_FAILED_MESSAGE
    from app.pornhub import PornhubFastError

    class FallbackYDL(FakeAnalyzeYDL):
        calls = 0

        def extract_info(self, url, download=False):
            type(self).calls += 1
            return super().extract_info(url, download)

    def fail_transient(url, **kwargs):
        raise PornhubFastError(
            "pornhub_fetch_failed", PORNHUB_FETCH_FAILED_MESSAGE, transient=True
        )

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fail_transient)
    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.analyzer.YoutubeDL", FallbackYDL)
        data = _analyze(client, PH_URL)
        assert data["title"].startswith("Sample Video")
        assert FallbackYDL.calls == 1


def test_pornhub_fast_path_mp3_option_uses_process_ie_result(tmp_path, monkeypatch):
    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append((url, kwargs))
        return copy.deepcopy(_pornhub_fast_info())

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fake_fetch)

    class FastAudioYDL(FakeDownloadYDL):
        processed: list = []

        def process_ie_result(self, info, download=True):
            type(self).processed.append(copy.deepcopy(info))
            opts = self.opts
            target = Path(str(opts["outtmpl"]).replace("%(ext)s", "mp3"))
            hooks = opts.get("progress_hooks", [])
            pp_hooks = opts.get("postprocessor_hooks", [])
            for hook in hooks:
                hook({
                    "status": "downloading",
                    "filename": str(target),
                    "downloaded_bytes": len(_AUDIO_BYTES),
                    "total_bytes": len(_AUDIO_BYTES),
                    "speed": 2048.0,
                    "eta": 0,
                })
            target.write_bytes(_AUDIO_BYTES)
            for hook in hooks:
                hook({"status": "finished", "filename": str(target)})
            for hook in pp_hooks:
                hook({"status": "started", "postprocessor": "FFmpegExtractAudioPP"})
            for hook in pp_hooks:
                hook({"status": "finished", "postprocessor": "FFmpegExtractAudioPP"})
            return {"requested_downloads": [{"filepath": str(target)}]}

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FastAudioYDL)
        analysis = _analyze(client, PH_URL)
        mp3 = _find_option(analysis, "mp3")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": mp3["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "ready", job
        assert job["mime_type"] == "audio/mpeg"
        assert len(fetch_calls) == 2
        assert fetch_calls[1][1].get("use_cache") is False
        assert FastAudioYDL.processed and FastAudioYDL.processed[0]["formats"][0]["format_id"] == "vidgrab_ph_mp4_720"
        assert FastAudioYDL.last_opts["format"] == "bestaudio/best"
        assert FastAudioYDL.last_opts["postprocessors"][0]["key"] == "FFmpegExtractAudio"


def test_pornhub_job_retries_transient_fresh_fetch_failure(tmp_path, monkeypatch):
    from app.errors import PORNHUB_FETCH_FAILED_MESSAGE
    from app.pornhub import PornhubFastError

    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append(kwargs)
        if len(fetch_calls) == 2:
            raise PornhubFastError(
                "pornhub_fetch_failed", PORNHUB_FETCH_FAILED_MESSAGE, transient=True
            )
        return copy.deepcopy(_pornhub_fast_info())

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fake_fetch)

    class FastYDL(FakeDownloadYDL):
        def process_ie_result(self, info, download=True):
            target = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "mp4"))
            target.write_bytes(_VIDEO_BYTES)
            return {"requested_downloads": [{"filepath": str(target)}]}

    with make_client(tmp_path, monkeypatch, retry_base_delay=0.01) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", FastYDL)
        analysis = _analyze(client, PH_URL)
        option = _find_option(analysis, "mp4", "720p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"], timeout=6.0)
        assert job["status"] == "ready", job
        assert job["retry_count"] == 1
        # Analyze + failed attempt + successful retry, all fresh at job time.
        assert len(fetch_calls) == 3
        assert fetch_calls[1].get("use_cache") is False
        assert fetch_calls[2].get("use_cache") is False


def test_pornhub_job_permanent_fast_path_failure_reports_specific_error(tmp_path, monkeypatch):
    from app.errors import PORNHUB_BLOCKED_MESSAGE
    from app.pornhub import PornhubFastError

    fetch_calls = []

    def fake_fetch(url, **kwargs):
        fetch_calls.append(kwargs)
        if len(fetch_calls) == 1:
            return copy.deepcopy(_pornhub_fast_info())
        raise PornhubFastError(
            "pornhub_blocked", PORNHUB_BLOCKED_MESSAGE, permanent=True
        )

    monkeypatch.setattr("app.pornhub.fetch_pornhub_fast_info", fake_fetch)

    class NeverYDL(FakeDownloadYDL):
        def process_ie_result(self, info, download=True):
            raise AssertionError("must not process stale info")

    with make_client(tmp_path, monkeypatch) as (client, _app):
        monkeypatch.setattr("app.jobs.YoutubeDL", NeverYDL)
        analysis = _analyze(client, PH_URL)
        option = _find_option(analysis, "mp4", "720p")
        created = client.post(
            "/api/v1/download",
            json={"analysis_id": analysis["analysis_id"], "option_id": option["id"]},
        )
        assert created.status_code == 200, created.text
        job = _wait_for_job(client, created.json()["job_id"])
        assert job["status"] == "failed", job
        assert job["error_code"] == "pornhub_blocked"
        assert job["error"] == PORNHUB_BLOCKED_MESSAGE
        assert job["resumable"] is False
