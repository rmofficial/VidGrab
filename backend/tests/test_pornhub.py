from __future__ import annotations

import json
import urllib.error

import pytest

from app import pornhub
from app.errors import (
    PORNHUB_BLOCKED_MESSAGE,
    PORNHUB_FETCH_FAILED_MESSAGE,
    PORNHUB_GEO_MESSAGE,
    PORNHUB_UNAVAILABLE_MESSAGE,
)
from app.formats import build_format_catalog
from app.pornhub import (
    PORNHUB_FAST_FORMAT_PREFIX,
    PornhubFastError,
    fetch_pornhub_fast_info,
    is_pornhub_url,
    parse_pornhub_page,
    parse_pornhub_url,
)

PH_URL = "https://fr.pornhub.org/view_video.php?viewkey=648719015"
PH_TARGET = parse_pornhub_url(PH_URL)


@pytest.fixture(autouse=True)
def _clear_pornhub_cache():
    pornhub.clear_pornhub_cache()
    yield
    pornhub.clear_pornhub_cache()


def _flashvars(**overrides):
    data = {
        "video_title": "Sample; Flashvars Title",
        "image_url": "https://ei.phncdn.com/pics/videos/thumb.jpg",
        "video_duration": 605,
        "author": "Sample Uploader",
        "mediaDefinitions": [
            {"format": "hls", "videoUrl": "https://fr.pornhub.org/hls/720/720p.m3u8", "height": 720},
            {
                "format": "mp4",
                "videoUrl": "https://www.pornhub.com/video/get_media",
                "height": 720,
            },
        ],
    }
    data.update(overrides)
    return data


def _page_html(flashvars=None, *, ld=None, extra=""):
    flashvars = _flashvars() if flashvars is None else flashvars
    ld_data = {
        "@context": "https://schema.org",
        "@type": "VideoObject",
        "name": "Sample Video",
        "description": "Sample description line",
        "thumbnailUrl": "https://ei.phncdn.com/pics/videos/thumb-ld.jpg",
        "uploadDate": "2026-01-15T12:00:00+00:00",
        "duration": "PT10M5S",
        "author": {"@type": "Person", "name": "LD Uploader"},
        "interactionStatistic": {
            "@type": "InteractionCounter",
            "interactionType": "https://schema.org/WatchAction",
            "userInteractionCount": 12345,
        },
    }
    if ld:
        ld_data.update(ld)
    return (
        "<!DOCTYPE html><html><head>"
        '<meta property="og:title" content="OG Sample Video">'
        '<meta property="og:image" content="https://ei.phncdn.com/pics/videos/og.jpg">'
        f'<script type="application/ld+json">{json.dumps(ld_data)}</script>'
        "</head><body>"
        '<h1 class="title">H1 Sample Video</h1>'
        "<script>var flashvars_123456 = "
        + json.dumps(flashvars)
        + "; var other = 1;</script>"
        + extra
        + "</body></html>"
    )


class _FakeResponse:
    def __init__(self, body, url, *, status=200, headers=None):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self._url = url
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self._url

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]


@pytest.mark.parametrize(
    ("url", "video_id", "host"),
    [
        (PH_URL, "648719015", "fr.pornhub.org"),
        ("https://www.pornhub.com/view_video.php?viewkey=648719015&pkey=abc", "648719015", "www.pornhub.com"),
        ("https://pornhub.org/embed/648719015", "648719015", "pornhub.org"),
        ("https://fr.pornhub.net/video/show?viewkey=abc_DEF-123", "abc_DEF-123", "fr.pornhub.net"),
    ],
)
def test_parse_pornhub_urls(url, video_id, host):
    target = parse_pornhub_url(url)
    assert target is not None
    assert target.video_id == video_id
    assert target.host == host
    assert target.page_url == f"https://{host}/view_video.php?viewkey={video_id}"
    assert is_pornhub_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "ftp://fr.pornhub.org/view_video.php?viewkey=648719015",
        "https://www.pornhub.com/",
        "https://www.pornhub.com/model/example",
        "https://www.pornhubpremium.com/view_video.php?viewkey=648719015",
        "https://fr.pornhubpremium.org/view_video.php?viewkey=648719015",
        "https://evilpornhub.org/view_video.php?viewkey=648719015",
        "https://fr.pornhub.org/view_video.php?viewkey=bad key!",
        "https://www.youtube.com/watch?v=test1234567",
    ],
)
def test_non_pornhub_and_premium_urls_are_ignored(url):
    assert parse_pornhub_url(url) is None
    assert is_pornhub_url(url) is False


def test_fetch_pornhub_fast_info_returns_direct_formats_and_numeric_sizes(monkeypatch):
    calls = []

    def fake_open(request, *, timeout, proxy):
        url = request.full_url
        method = request.get_method()
        calls.append((method, url))
        if url.startswith("https://fr.pornhub.org/view_video.php"):
            return _FakeResponse(_page_html(), url)
        if url.startswith("https://fr.pornhub.org/video/get_media"):
            payload = {
                "mediaDefinitions": [
                    {
                        "format": "mp4",
                        "quality": "720",
                        "videoUrl": "https://cv.phncdn.com/videos/202601/15/648719015/720P.mp4?token=fresh",
                    },
                    {
                        "format": "mp4",
                        "quality": "480",
                        "videoUrl": "https://cv.phncdn.com/videos/202601/15/648719015/480P.mp4?token=fresh",
                    },
                ]
            }
            return _FakeResponse(json.dumps(payload), url)
        if method == "HEAD" and "720P.mp4" in url:
            return _FakeResponse(b"", url, headers={"Content-Length": "68070683"})
        if method == "HEAD" and "480P.mp4" in url:
            return _FakeResponse(b"", url, headers={"Content-Length": "36486137"})
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    info = fetch_pornhub_fast_info(PH_URL, timeout=5)

    assert info["id"] == "648719015"
    assert info["title"] == "Sample Video"
    assert info["description"] == "Sample description line"
    assert info["uploader"] == "LD Uploader"
    assert info["duration"] == 605.0
    assert info["upload_date"] == "20260115"
    assert info["view_count"] == 12345
    assert info["extractor_key"] == "PornHub"
    assert info["webpage_url"] == PH_URL
    assert info["_type"] == "video"
    formats = info["formats"]
    assert [fmt["format_id"] for fmt in formats] == [
        f"{PORNHUB_FAST_FORMAT_PREFIX}mp4_720",
        f"{PORNHUB_FAST_FORMAT_PREFIX}mp4_480",
    ]
    assert [fmt["filesize"] for fmt in formats] == [68070683, 36486137]
    assert all(fmt["url"].startswith("https://cv.phncdn.com/") for fmt in formats)
    # The get_media endpoint was rewritten from www to the pasted regional host.
    assert ("GET", "https://fr.pornhub.org/video/get_media") in calls
    assert info["http_headers"]["Referer"] == "https://fr.pornhub.org/"

    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert [group["id"] for group in catalog.groups] == ["mp4", "mp3"]
    mp4 = next(group for group in catalog.groups if group["id"] == "mp4")
    assert [opt["quality"] for opt in mp4["options"]] == ["720p", "480p"]
    assert all(opt["size_bytes"] > 0 for opt in mp4["options"])
    assert all("unknown" not in opt["size_text"].lower() for opt in mp4["options"])
    assert catalog.default_format == "mp4"


def test_fetch_uses_flashvars_direct_urls_when_get_media_headers_are_not_needed(monkeypatch):
    flashvars = _flashvars(
        mediaDefinitions=[
            {
                "format": "mp4",
                "videoUrl": "https://cv.phncdn.com/videos/202601/15/648719015/720P.mp4",
                "height": 720,
            }
        ]
    )

    def fake_open(request, *, timeout, proxy):
        url = request.full_url
        if request.get_method() == "HEAD":
            raise OSError("HEAD not supported")
        return _FakeResponse(_page_html(flashvars), url)

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    info = fetch_pornhub_fast_info(PH_URL, timeout=5, use_cache=False)
    assert [fmt["format_id"] for fmt in info["formats"]] == [f"{PORNHUB_FAST_FORMAT_PREFIX}mp4_720"]
    assert "filesize" not in info["formats"][0]
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4 = next(group for group in catalog.groups if group["id"] == "mp4")
    # formats.py still provides a numeric estimate when HEAD fails.
    option = mp4["options"][0]
    assert option["size_bytes"] > 0
    assert option["size_is_estimate"] is True
    assert "~" in option["size_text"]


def test_parse_page_handles_semicolon_in_flashvars_and_template_removed_text():
    html = _page_html(
        _flashvars(author="Uploader; With Semicolon"),
        extra="<script>var template = 'this video has been removed';</script>",
    )
    metadata, media_defs = parse_pornhub_page(html, PH_TARGET, "fr.pornhub.org")
    assert metadata["title"] == "Sample Video"
    assert metadata["uploader"] == "LD Uploader"
    assert len(media_defs) == 2


def test_parse_page_uses_flashvars_author_and_thumbnail_when_ld_missing():
    html = _page_html(
        ld={
            "@type": "VideoObject",
            "name": "",
            "description": "",
            "thumbnailUrl": "",
            "duration": "",
            "interactionStatistic": [],
        }
    )
    metadata, _ = parse_pornhub_page(html, PH_TARGET, "fr.pornhub.org")
    assert metadata["title"] == "OG Sample Video"
    assert metadata["thumbnail"] == "https://ei.phncdn.com/pics/videos/thumb.jpg"
    assert metadata["uploader"] == "Sample Uploader"


def test_parse_page_geo_restricted_is_permanent():
    html = "<html><body>This video is not available in your country</body></html>"
    with pytest.raises(PornhubFastError) as info:
        parse_pornhub_page(html, PH_TARGET)
    assert info.value.code == "geo_restricted"
    assert info.value.permanent is True
    assert info.value.message == PORNHUB_GEO_MESSAGE


def test_parse_page_removed_without_media_is_permanent():
    html = "<html><body><div class='removed'>This video has been removed</div></body></html>"
    with pytest.raises(PornhubFastError) as info:
        parse_pornhub_page(html, PH_TARGET)
    assert info.value.code == "pornhub_unavailable"
    assert info.value.permanent is True
    assert info.value.message == PORNHUB_UNAVAILABLE_MESSAGE


def test_fetch_permanent_404_does_not_try_alternate_host(monkeypatch):
    calls = []

    def fake_open(request, *, timeout, proxy):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    with pytest.raises(PornhubFastError) as info:
        fetch_pornhub_fast_info(PH_URL, timeout=5)
    assert info.value.code == "pornhub_unavailable"
    assert info.value.permanent is True
    assert info.value.transient is False
    assert len(calls) == 1


def test_fetch_transient_network_failure_tries_regional_alternate_then_raises_transient(monkeypatch):
    calls = []

    def fake_open(request, *, timeout, proxy):
        calls.append(request.full_url)
        raise TimeoutError("timed out")

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    with pytest.raises(PornhubFastError) as info:
        fetch_pornhub_fast_info(PH_URL, timeout=5)
    assert info.value.code == "pornhub_fetch_failed"
    assert info.value.message == PORNHUB_FETCH_FAILED_MESSAGE
    assert info.value.permanent is False
    assert info.value.transient is True
    assert len(calls) == 2
    assert calls[0].startswith("https://fr.pornhub.org/")
    assert calls[1].startswith("https://www.pornhub.org/")


def test_fetch_transient_failure_first_host_falls_back_to_alternate(monkeypatch):
    seen = []

    def fake_open(request, *, timeout, proxy):
        url = request.full_url
        seen.append(url)
        if "www.pornhub.org" in url:
            raise urllib.error.URLError("connection refused")
        if request.get_method() == "HEAD":
            return _FakeResponse(
                b"",
                url,
                headers={"Content-Length": "1000000"},
            )
        flashvars = _flashvars(
            mediaDefinitions=[
                {
                    "format": "mp4",
                    "videoUrl": "https://cv.phncdn.com/videos/202601/15/648719015/720P.mp4",
                    "height": 720,
                }
            ]
        )
        return _FakeResponse(_page_html(flashvars), url)

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    info = fetch_pornhub_fast_info("https://www.pornhub.org/view_video.php?viewkey=648719015", timeout=5)
    assert info["working_host"] == "fr.pornhub.org"
    assert any("fr.pornhub.org/view_video.php" in url for url in seen)


def test_fetch_429_and_5xx_are_retryable_but_403_is_not(monkeypatch):
    def raise_http(request, *, timeout, proxy, status):
        raise urllib.error.HTTPError(request.full_url, status, "err", {}, None)

    monkeypatch.setattr(
        pornhub, "_open_url", lambda request, *, timeout, proxy: raise_http(request, timeout=timeout, proxy=proxy, status=403)
    )
    with pytest.raises(PornhubFastError) as forbidden:
        fetch_pornhub_fast_info(PH_URL, timeout=5)
    assert forbidden.value.code == "pornhub_blocked"
    assert forbidden.value.message == PORNHUB_BLOCKED_MESSAGE
    assert forbidden.value.transient is False

    monkeypatch.setattr(
        pornhub, "_open_url", lambda request, *, timeout, proxy: raise_http(request, timeout=timeout, proxy=proxy, status=503)
    )
    with pytest.raises(PornhubFastError) as unavailable:
        fetch_pornhub_fast_info(PH_URL, timeout=5)
    assert unavailable.value.code == "pornhub_fetch_failed"
    assert unavailable.value.transient is True


def test_fetch_cache_can_be_bypassed_for_fresh_signed_urls(monkeypatch):
    counter = {"n": 0}

    def fake_open(request, *, timeout, proxy):
        url = request.full_url
        if request.get_method() == "HEAD":
            return _FakeResponse(b"", url, headers={"Content-Length": "1000000"})
        counter["n"] += 1
        token = f"token{counter['n']}"
        flashvars = _flashvars(
            mediaDefinitions=[
                {
                    "format": "mp4",
                    "videoUrl": f"https://cv.phncdn.com/videos/202601/15/648719015/720P.mp4?{token}",
                    "height": 720,
                }
            ]
        )
        return _FakeResponse(_page_html(flashvars), url)

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    first = fetch_pornhub_fast_info(PH_URL, timeout=5)
    cached = fetch_pornhub_fast_info(PH_URL, timeout=5)
    fresh = fetch_pornhub_fast_info(PH_URL, timeout=5, use_cache=False)
    assert "token1" in first["formats"][0]["url"]
    assert "token1" in cached["formats"][0]["url"]
    assert "token2" in fresh["formats"][0]["url"]
    assert counter["n"] == 2


def test_resolve_hls_master_playlist_returns_variant_media_playlist(monkeypatch):
    master_url = "https://em-h.phncdn.com/hls/1080/master.m3u8?token=1"
    variant_url = "https://em-h.phncdn.com/hls/1080/index-v1-a1.m3u8?token=1"
    playlist = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=8132893,RESOLUTION=1920x1080\n'
        "index-v1-a1.m3u8?token=1\n"
    )

    def fake_open(request, *, timeout, proxy):
        assert request.full_url == master_url
        return _FakeResponse(playlist, master_url)

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    resolved = pornhub._resolve_hls_media_url(
        master_url, host="fr.pornhub.org", page_url=PH_URL, timeout=5, proxy=None
    )
    assert resolved == variant_url


def test_resolve_hls_media_playlist_returns_itself(monkeypatch):
    media_url = "https://em-h.phncdn.com/hls/1080/index-v1-a1.m3u8?token=1"
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:17\n"
        "#EXTINF:8.533,\n"
        "seg-1-v1-a1.ts?token=1\n"
        "#EXT-X-ENDLIST\n"
    )
    monkeypatch.setattr(
        pornhub, "_open_url", lambda request, *, timeout, proxy: _FakeResponse(playlist, media_url)
    )
    resolved = pornhub._resolve_hls_media_url(
        media_url, host="fr.pornhub.org", page_url=PH_URL, timeout=5, proxy=None
    )
    assert resolved == media_url


def test_fetch_resolves_hls_masters_when_only_hls_formats_exist(monkeypatch):
    master_1080 = "https://em-h.phncdn.com/hls/1080/master.m3u8?token=1"
    master_720 = "https://em-h.phncdn.com/hls/720/master.m3u8?token=1"
    media_1080 = "https://em-h.phncdn.com/hls/1080/index-v1-a1.m3u8?token=1"
    media_720 = "https://em-h.phncdn.com/hls/720/index-v1-a1.m3u8?token=1"
    flashvars = _flashvars(
        mediaDefinitions=[
            {"format": "hls", "videoUrl": master_1080, "height": 1080, "width": 1920},
            {"format": "hls", "videoUrl": master_720, "height": 720, "width": 1280},
        ]
    )
    variant_playlist = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=4000000,RESOLUTION=1280x720\n'
        "index-v1-a1.m3u8?token=1\n"
    )
    seen = []

    def fake_open(request, *, timeout, proxy):
        url = request.full_url
        seen.append(url)
        if url.startswith("https://fr.pornhub.org/view_video.php"):
            return _FakeResponse(_page_html(flashvars), url)
        if url == master_1080 or url == master_720:
            return _FakeResponse(variant_playlist, url)
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    info = fetch_pornhub_fast_info(PH_URL, timeout=5, use_cache=False)
    formats = info["formats"]
    assert [(fmt["height"], fmt["protocol"]) for fmt in formats] == [
        (1080, "m3u8_native"),
        (720, "m3u8_native"),
    ]
    assert [fmt["url"] for fmt in formats] == [media_1080, media_720]
    assert all("master.m3u8" not in fmt["url"] for fmt in formats)
    assert master_1080 in seen and master_720 in seen


def test_fetch_www_pornhub_com_falls_back_to_fr_pornhub_org(monkeypatch):
    calls = []

    def fake_open(request, *, timeout, proxy):
        calls.append(request.full_url)
        raise TimeoutError("timed out")

    monkeypatch.setattr(pornhub, "_open_url", fake_open)
    with pytest.raises(PornhubFastError):
        fetch_pornhub_fast_info(
            "https://www.pornhub.com/view_video.php?viewkey=648719015", timeout=5
        )
    assert calls[0].startswith("https://www.pornhub.com/")
    assert calls[1].startswith("https://fr.pornhub.org/")


def test_fetch_non_pornhub_url_returns_none():
    assert fetch_pornhub_fast_info("https://example.com/watch?v=1") is None
