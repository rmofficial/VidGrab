from __future__ import annotations

import socket

import pytest

from app.formatting import (
    format_bytes,
    format_duration,
    format_size_text,
    format_upload_date,
    format_views,
    friendly_codec,
    friendly_platform,
    resolution_tier,
)
from app.security import (
    UrlValidationError,
    api_key_matches,
    build_download_filename,
    clear_dns_cache,
    extract_url,
    sanitize_filename,
    validate_media_url,
)


# --------------------------------------------------------------------- formatting
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "Size on download"),
        (0, "0 B"),
        (512, "512 B"),
        (1024, "1.00 KB"),
        (1536, "1.50 KB"),
        (10 * 1024, "10.0 KB"),
        (850 * 1024, "850 KB"),
        (int(52.4 * 1024 * 1024), "52.4 MB"),
        (int(1.24 * 1024**3), "1.24 GB"),
    ],
)
def test_format_bytes(value, expected):
    assert format_bytes(value) == expected


def test_format_size_text_marks_estimates():
    assert format_size_text(1024 * 1024, True) == "~1.00 MB"
    assert format_size_text(1024 * 1024, False) == "1.00 MB"
    assert format_size_text(None, True) == "Size on download"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(None, ""), (0, ""), (19, "0:19"), (65, "1:05"), (635, "10:35"), (3723, "1:02:03")],
)
def test_format_duration(seconds, expected):
    assert format_duration(seconds) == expected


@pytest.mark.parametrize(
    ("count", "expected"),
    [(None, ""), (0, "0 views"), (1, "1 view"), (999, "999 views"), (1500, "1.5K views"), (23_700_000, "23.7M views"), (2_000_000_000, "2B views")],
)
def test_format_views(count, expected):
    assert format_views(count) == expected


def test_format_upload_date():
    assert format_upload_date("20260105") == "05 Jan 2026"
    assert format_upload_date("") == ""
    assert format_upload_date("not-a-date") == ""


@pytest.mark.parametrize(
    ("side", "height", "label", "tier", "canonical"),
    [
        (None, 1080, "1080p", "Full HD", 1080),
        (1080, 1080, "1080p", "Full HD", 1080),
        (1076, 1076, "1080p", "Full HD", 1080),
        (720, 720, "720p", "HD", 720),
        (704, 704, "720p", "HD", 720),
        (360, 360, "360p", "SD", 360),
        (2160, 2160, "2160p", "4K UHD", 2160),
        (1440, 1440, "1440p", "2K QHD", 1440),
        (None, None, "Original", "", 0),
    ],
)
def test_resolution_tier(side, height, label, tier, canonical):
    assert resolution_tier(side, height) == (label, tier, canonical)


@pytest.mark.parametrize(
    ("codec", "kind", "expected"),
    [
        ("avc1.640028", "video", "H.264"),
        ("vp09.00.51.08", "video", "VP9"),
        ("av01.0.09M.08", "video", "AV1"),
        ("hev1.1.6", "video", "H.265"),
        ("mp4a.40.2", "audio", "AAC"),
        ("opus", "audio", "Opus"),
        ("none", "audio", ""),
        (None, "video", ""),
    ],
)
def test_friendly_codec(codec, kind, expected):
    assert friendly_codec(codec, kind) == expected


def test_friendly_platform():
    assert friendly_platform("Youtube") == "YouTube"
    assert friendly_platform("Instagram") == "Instagram"
    assert friendly_platform("TikTok") == "TikTok"
    assert friendly_platform("Twitter") == "X (Twitter)"
    assert friendly_platform("HTML5MediaEmbed", "html5") == "Direct video"
    assert friendly_platform("SomeCustomSite") == "SomeCustomSite"


# ----------------------------------------------------------------------- security
def test_extract_url_from_share_text():
    assert extract_url("Watch this: https://youtu.be/abc123?si=xyz.") == "https://youtu.be/abc123?si=xyz"
    assert extract_url("https://en.wikipedia.org/wiki/Video_(disambiguation) ok") == (
        "https://en.wikipedia.org/wiki/Video_(disambiguation)"
    )
    assert extract_url("no link here") is None


@pytest.mark.parametrize(
    "url",
    [
        "",
        "just some words",
        "ftp://example.com/video",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://localhost:8000/video",
        "http://127.0.0.1/video",
        "http://192.168.1.10/video",
        "http://10.0.0.5/video",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/video",
        "http://user:pass@example.com/video",
        "https://example.com/" + "a" * 2100,
    ],
)
def test_validate_media_url_rejects_bad_input(url):
    with pytest.raises(UrlValidationError):
        validate_media_url(url, resolve_dns=False)


def test_validate_media_url_accepts_share_text_and_public_ip():
    assert validate_media_url("look https://www.youtube.com/watch?v=abc.", resolve_dns=False) == (
        "https://www.youtube.com/watch?v=abc"
    )
    assert validate_media_url("https://8.8.8.8/video", resolve_dns=False) == "https://8.8.8.8/video"


def test_validate_media_url_blocks_private_dns_resolution(monkeypatch):
    def fake_getaddrinfo(host, port, type=None):  # noqa: A002
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.20", port or 443))]

    monkeypatch.setattr("app.security.socket.getaddrinfo", fake_getaddrinfo)
    with pytest.raises(UrlValidationError, match="Local or private"):
        validate_media_url("https://rebind.example.com/video")


def test_validate_media_url_accepts_public_dns_resolution(monkeypatch):
    def fake_getaddrinfo(host, port, type=None):  # noqa: A002
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.72.14", port or 443))]

    monkeypatch.setattr("app.security.socket.getaddrinfo", fake_getaddrinfo)
    assert validate_media_url("https://video.example.com/watch?v=1") == "https://video.example.com/watch?v=1"


def test_validate_media_url_caches_public_dns_resolution(monkeypatch):
    clear_dns_cache()
    calls: list[str] = []

    def fake_getaddrinfo(host, port, type=None):  # noqa: A002
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.72.14", port or 443))]

    monkeypatch.setattr("app.security.socket.getaddrinfo", fake_getaddrinfo)
    try:
        assert validate_media_url("https://cached.example.com/watch?v=1") == "https://cached.example.com/watch?v=1"
        assert validate_media_url("https://cached.example.com/watch?v=2") == "https://cached.example.com/watch?v=2"
        assert calls == ["cached.example.com"]
    finally:
        clear_dns_cache()


def test_validate_media_url_never_caches_private_dns_answers(monkeypatch):
    clear_dns_cache()
    calls: list[str] = []

    def fake_getaddrinfo(host, port, type=None):  # noqa: A002
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.20", port or 443))]

    monkeypatch.setattr("app.security.socket.getaddrinfo", fake_getaddrinfo)
    try:
        for _ in range(2):
            with pytest.raises(UrlValidationError, match="Local or private"):
                validate_media_url("https://rebind-cache.example.com/video")
        assert len(calls) == 2
    finally:
        clear_dns_cache()


def test_api_key_matches():
    assert api_key_matches(None, "") is True
    assert api_key_matches("anything", "") is True
    assert api_key_matches("secret", "secret") is True
    assert api_key_matches("wrong", "secret") is False
    assert api_key_matches(None, "secret") is False


def test_sanitize_filename():
    assert sanitize_filename('My: "Video" / Test? *.mp4') == "My Video Test .mp4"
    assert sanitize_filename("   ...   ") == "video"
    assert sanitize_filename("CON") == "_CON"
    long_name = sanitize_filename("x" * 300, max_length=50)
    assert len(long_name) <= 50


def test_build_download_filename():
    name = build_download_filename("A very nice video: 100% working!", "1080p60", "mp4")
    assert name == "A very nice video 100% working! [1080p60].mp4"
    long_name = build_download_filename("Long " * 60, "1080p60", "webm")
    assert len(long_name) <= 130
    assert long_name.endswith(" [1080p60].webm")
    assert "/" not in long_name
