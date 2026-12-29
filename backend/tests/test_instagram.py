from __future__ import annotations

import io
import json
import urllib.error

import pytest

from app import instagram
from app.errors import (
    INSTAGRAM_BLOCKED_MESSAGE,
    INSTAGRAM_CAROUSEL_MESSAGE,
    INSTAGRAM_FETCH_FAILED_MESSAGE,
    INSTAGRAM_NO_VIDEO_MESSAGE,
    INSTAGRAM_RATE_LIMITED_MESSAGE,
    INSTAGRAM_UNAVAILABLE_MESSAGE,
    friendly_ytdlp_error,
)
from app.formats import build_format_catalog
from app.instagram import (
    INSTAGRAM_DASH_FORMAT_PREFIX,
    INSTAGRAM_FAST_FORMAT_ID,
    InstagramFastError,
    is_instagram_fast_format_selector,
    parse_instagram_embed_html,
    parse_instagram_url,
)

IG_URL = "https://www.instagram.com/reel/Dd9zglGT6sg/"
IG_TARGET = parse_instagram_url(IG_URL)
_REAL_FETCH_GRAPHQL_SESSION = instagram._fetch_graphql_session


@pytest.fixture(autouse=True)
def _clear_instagram_cache(monkeypatch):
    instagram.clear_instagram_cache()
    # Unit tests must never touch the live GraphQL/oEmbed fallbacks unless a
    # test explicitly overrides them.
    def _no_graphql_session(**kwargs):
        raise InstagramFastError(
            "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
        )

    monkeypatch.setattr(instagram, "_fetch_graphql_session", _no_graphql_session)
    monkeypatch.setattr(instagram, "_fetch_oembed_exists", lambda *a, **k: None)
    yield
    instagram.clear_instagram_cache()


def _sample_media(**overrides):
    media = {
        "__typename": "GraphVideo",
        "id": "3998578583404522272",
        "shortcode": "Dd9zglGT6sg",
        "is_video": True,
        "video_url": "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/video.mp4?_nc_cat=101&oe=TEST",
        "dimensions": {"width": 720, "height": 1280},
        "video_duration": 9.959,
        "display_url": "https://instagram.fccu9-6.fna.fbcdn.net/v/thumb.jpg",
        "thumbnail_src": "https://instagram.fccu9-6.fna.fbcdn.net/v/thumb2.jpg",
        "owner": {"id": "4230970654", "username": "naveensingh_bth"},
        "edge_media_to_caption": {"edges": [{"node": {"text": "Comment “CAR” for the Prompt\nSecond line"}}]},
        "video_view_count": 12345,
        "taken_at_timestamp": 1797774726,
        "product_type": "clips",
    }
    media.update(overrides)
    return media


def _sample_context(media=None, *, context_overrides=None):
    context = {"type": "GraphVideo", "shortcode": "Dd9zglGT6sg", "copyright_blocked": False}
    if context_overrides:
        context.update(context_overrides)
    return {"context": context, "gql_data": {"shortcode_media": _sample_media() if media is None else media}}


def _embed_html(context):
    encoded = json.dumps(context, ensure_ascii=False)
    # Mirror the real embed page: contextJSON is a JSON string inside JSON.
    return (
        "<!DOCTYPE html><html><script>"
        'requireLazy(["PolarisEmbed"], function(){ return {"contextJSON":'
        + json.dumps(encoded)
        + "}; });</script></html>"
    )


def _public_page_html(media):
    payload = {
        "require": [
            [
                "ScheduledServerJS",
                "handle",
                None,
                [
                    {
                        "__bbox": {
                            "require": [
                                [
                                    "PolarisPostActionLoadPostQueryQuery",
                                    "handle",
                                    None,
                                    [
                                        {
                                            "__bbox": {
                                                "result": {
                                                    "data": {
                                                        "xig_polaris_media": {
                                                            "if_not_gated_logged_out": media
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    ],
                                ]
                            ]
                        }
                    }
                ],
            ]
        ]
    }
    return (
        "<html><head><title>Instagram</title></head><body>"
        '<script type="application/json" nonce="x" data-sjs>'
        + json.dumps(payload, ensure_ascii=False)
        + "</script></body></html>"
    )


def _sample_public_page_media(**overrides):
    media = {
        "__typename": "XIGPolarisVideoMedia",
        "__isXIGPolarisMedia": "XIGPolarisVideoMedia",
        "code": "Dd9zglGT6sg",
        "media_type": 2,
        "product_type": "clips",
        "original_width": 720,
        "original_height": 1280,
        "caption": {"text": "Public page caption\nSecond line"},
        "display_uri": "https://scontent.cdninstagram.com/thumb.jpg",
        "taken_at": 1797774726,
        "user": {"pk": "4230970654", "username": "naveensingh_bth", "full_name": "Naveen"},
        "video_versions": [
            {
                "type": 101,
                "url": "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/page-video.mp4?oe=TEST",
            },
            {
                "type": 102,
                "url": "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/page-video-low.mp4?oe=TEST",
            },
        ],
    }
    media.update(overrides)
    return media


class _FakeResponse:
    def __init__(self, body: str, url: str, status: int = 200):
        self._body = body.encode("utf-8")
        self._url = url
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self._url

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]


@pytest.mark.parametrize(
    ("url", "kind", "code", "canonical"),
    [
        (IG_URL, "reel", "Dd9zglGT6sg", IG_URL),
        ("https://www.instagram.com/reel/Dd9zglGT6sg/?igsh=abc&utm_source=ig_web", "reel", "Dd9zglGT6sg", IG_URL),
        ("https://www.instagram.com/p/Chunk8-jurw/", "p", "Chunk8-jurw", "https://www.instagram.com/p/Chunk8-jurw/"),
        ("https://instagram.com/reels/Dd9zglGT6sg?igsh=x", "reel", "Dd9zglGT6sg", IG_URL),
        ("https://m.instagram.com/naveensingh_bth/reel/Dd9zglGT6sg/", "reel", "Dd9zglGT6sg", IG_URL),
        ("https://www.instagram.com/share/reel/Dd9zglGT6sg/", "reel", "Dd9zglGT6sg", IG_URL),
        ("https://www.instagram.com/tv/AbC123_-x/", "tv", "AbC123_-x", "https://www.instagram.com/tv/AbC123_-x/"),
        ("https://www.instagr.am/p/Chunk8-jurw/", "p", "Chunk8-jurw", "https://www.instagram.com/p/Chunk8-jurw/"),
    ],
)
def test_parse_instagram_urls(url, kind, code, canonical):
    target = parse_instagram_url(url)
    assert target is not None
    assert (target.kind, target.code, target.canonical_url) == (kind, code, canonical)
    assert instagram.is_instagram_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "https://www.youtube.com/watch?v=test1234567",
        "https://www.instagram.com/naveensingh_bth/",
        "https://www.instagram.com/explore/tags/cars/",
        "https://www.instagram.com/reel/ab/",
        "https://evilinstagram.com/reel/Dd9zglGT6sg/",
        "ftp://www.instagram.com/reel/Dd9zglGT6sg/",
    ],
)
def test_non_instagram_or_non_media_urls_are_ignored(url):
    assert parse_instagram_url(url) is None
    assert instagram.is_instagram_url(url) is False


def test_parse_embed_builds_single_progressive_info_with_numeric_sizes():
    info = parse_instagram_embed_html(_embed_html(_sample_context()), IG_TARGET)
    assert info["id"] == "Dd9zglGT6sg"
    assert info["title"] == "Comment “CAR” for the Prompt"
    assert info["description"].startswith("Comment “CAR” for the Prompt\nSecond line")
    assert info["uploader"] == "naveensingh_bth"
    assert info["channel"] == "naveensingh_bth"
    assert info["duration"] == 9.959
    assert info["webpage_url"] == IG_URL
    assert info["extractor_key"] == "Instagram"
    assert info["thumbnail"] == "https://instagram.fccu9-6.fna.fbcdn.net/v/thumb.jpg"
    assert info["view_count"] == 12345
    assert info["upload_date"] == "20261220"

    assert len(info["formats"]) == 1
    fmt = info["formats"][0]
    assert fmt["format_id"] == INSTAGRAM_FAST_FORMAT_ID
    assert fmt["ext"] == "mp4"
    assert fmt["url"].startswith("https://instagram.fccu9-3.fna.fbcdn.net/")
    assert (fmt["width"], fmt["height"]) == (720, 1280)
    assert fmt["http_headers"]["Referer"] == "https://www.instagram.com/"
    assert fmt["http_headers"]["User-Agent"] == instagram.EMBED_USER_AGENT

    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert [group["id"] for group in catalog.groups] == ["mp4", "mp3"]
    assert catalog.default_format == "mp4"
    video = next(spec for spec in catalog.specs.values() if spec.kind == "video")
    assert video.format_selector == INSTAGRAM_FAST_FORMAT_ID
    audio = next(spec for spec in catalog.specs.values() if spec.kind == "audio")
    assert audio.output_ext == "mp3"
    assert audio.format_selector == "bestaudio/best"
    assert audio.needs_ffmpeg is True
    for group in catalog.groups:
        for option in group["options"]:
            assert option["size_bytes"] and option["size_bytes"] > 0
            assert option["size_text"]
            assert "unknown" not in option["size_text"].lower()


@pytest.mark.parametrize(
    ("html", "code", "permanent", "message"),
    [
        (
            "<html>Login • Instagram</html>",
            "instagram_fetch_failed",
            False,
            INSTAGRAM_FETCH_FAILED_MESSAGE,
        ),
        (
            "<html>The link to this photo or video may be broken, or the post may have been removed.</html>",
            "instagram_unavailable",
            False,
            INSTAGRAM_UNAVAILABLE_MESSAGE,
        ),
        (
            _embed_html(_sample_context(context_overrides={"copyright_blocked": True})),
            "instagram_blocked",
            False,
            INSTAGRAM_BLOCKED_MESSAGE,
        ),
        (
            _embed_html(
                _sample_context(
                    _sample_media(
                        __typename="GraphSidecar",
                        is_video=False,
                        edge_sidecar_to_children={"edges": [{"node": {}}]},
                        video_url=None,
                    )
                )
            ),
            "playlist_unsupported",
            True,
            INSTAGRAM_CAROUSEL_MESSAGE,
        ),
        (
            _embed_html(_sample_context(_sample_media(__typename="GraphImage", is_video=False, video_url=None))),
            "instagram_no_video",
            True,
            INSTAGRAM_NO_VIDEO_MESSAGE,
        ),
        (
            _embed_html(_sample_context(_sample_media(video_url=None))),
            "instagram_fetch_failed",
            False,
            INSTAGRAM_FETCH_FAILED_MESSAGE,
        ),
        (
            _embed_html({"context": {"copyright_blocked": False}, "gql_data": {}}),
            "instagram_fetch_failed",
            False,
            INSTAGRAM_FETCH_FAILED_MESSAGE,
        ),
    ],
)
def test_parse_embed_specific_failures(html, code, permanent, message):
    with pytest.raises(InstagramFastError) as caught:
        parse_instagram_embed_html(html, IG_TARGET)
    exc = caught.value
    assert exc.code == code
    assert exc.permanent is permanent
    assert exc.message == message


def test_fetch_fast_info_caches_by_shortcode_and_returns_copies(monkeypatch):
    calls = []
    html = _embed_html(_sample_context())

    def fake_urlopen(request, timeout=None):
        calls.append((request.full_url, request.get_header("User-agent"), timeout))
        return _FakeResponse(html, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)

    first = instagram.fetch_instagram_fast_info(IG_URL + "?igsh=abc", timeout=9)
    second = instagram.fetch_instagram_fast_info("https://www.instagram.com/p/Dd9zglGT6sg/", timeout=9)
    assert first is not None and second is not None
    assert len(calls) == 2
    assert {call[0] for call in calls} == {
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
    }
    assert any(call[1] == "Mozilla/5.0" for call in calls)
    assert any("Chrome/" in (call[1] or "") for call in calls)
    # Bounded concurrent HTML stage timeout.
    assert all(call[2] == 5.0 for call in calls)
    assert first == second

    first["formats"][0]["url"] = "https://changed.example/video.mp4"
    third = instagram.fetch_instagram_fast_info(IG_URL, timeout=9)
    assert third is not None
    assert third["formats"][0]["url"].startswith("https://instagram.fccu9-3.fna.fbcdn.net/")
    assert len(calls) == 2


def test_fetch_fast_info_retries_alternate_embed_path_on_404(monkeypatch):
    calls = []
    html = _embed_html(_sample_context())

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if "/reel/" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        return _FakeResponse(html, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert info is not None
    assert calls == [
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
        "https://www.instagram.com/p/Dd9zglGT6sg/embed/captioned/",
    ]


def test_fetch_fast_info_reports_unavailable_after_both_404(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(instagram, "_fetch_oembed_exists", lambda *a, **k: False)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert caught.value.code == "instagram_unavailable"
    assert caught.value.permanent is False
    assert calls == [
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
        "https://www.instagram.com/p/Dd9zglGT6sg/embed/captioned/",
    ]


def test_fetch_fast_info_rate_limit_does_not_retry_alternate_path(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"wait"))

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert caught.value.code == "instagram_rate_limited"
    assert caught.value.permanent is False
    assert caught.value.message == INSTAGRAM_RATE_LIMITED_MESSAGE
    assert set(calls) == {
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
    }
    assert len(calls) == 2


def test_fetch_fast_info_handles_timeout_without_alternate_retry(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        raise TimeoutError("timed out")

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert caught.value.code == "instagram_fetch_failed"
    assert caught.value.permanent is False
    assert set(calls) == {
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
    }
    assert len(calls) == 2


def test_fetch_fast_info_returns_none_for_other_sites(monkeypatch):
    def fail_urlopen(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("network should not be touched for non-Instagram URLs")

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fail_urlopen)
    assert instagram.fetch_instagram_fast_info("https://www.youtube.com/watch?v=test1234567") is None


def test_fetch_fast_info_falls_back_to_public_page_metadata(monkeypatch):
    calls = []
    public_html = (
        '<html><head><meta property="og:video" '
        'content="https://scontent.cdninstagram.com/v/reel.mp4?oe=1&amp;x=2">'
        '<meta property="og:description" content="Public reel caption">'
        '<meta property="og:image" content="https://scontent.cdninstagram.com/thumb.jpg">'
        '</head></html>'
    )

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if "/embed/" in request.full_url:
            return _FakeResponse("<html>Login • Instagram</html>", request.full_url)
        return _FakeResponse(public_html, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert info is not None
    assert info["title"] == "Public reel caption"
    assert info["formats"][0]["url"] == "https://scontent.cdninstagram.com/v/reel.mp4?oe=1&x=2"
    assert calls[-1] == "https://www.instagram.com/reel/Dd9zglGT6sg/"


def test_fetch_fast_info_resolves_share_redirect(monkeypatch):
    calls = []
    share_url = "https://www.instagram.com/share/BAxyz123/"
    html = _embed_html(_sample_context())

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if request.full_url == share_url:
            return _FakeResponse(
                '<link rel="canonical" href="https://www.instagram.com/reel/Dd9zglGT6sg/">',
                "https://www.instagram.com/accounts/login/",
            )
        return _FakeResponse(html, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    assert instagram.parse_instagram_url(share_url) is None
    assert instagram.is_instagram_url(share_url) is True
    info = instagram.fetch_instagram_fast_info(share_url, timeout=5)
    assert info is not None
    assert calls[0] == share_url
    assert set(calls[1:]) == {
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
    }
    assert len(calls) == 3


def test_parse_public_html_reports_removed_or_login_shell():
    with pytest.raises(InstagramFastError) as removed:
        instagram.parse_instagram_public_html(
            "<html>Sorry, this page isn't available</html>", IG_TARGET
        )
    assert removed.value.code == "instagram_unavailable"
    assert removed.value.permanent is False
    with pytest.raises(InstagramFastError) as shell:
        instagram.parse_instagram_public_html("<html>Login • Instagram</html>", IG_TARGET)
    assert shell.value.code == "instagram_fetch_failed"


def test_parse_public_page_video_versions_metadata():
    html = _public_page_html(_sample_public_page_media())
    info = instagram.parse_instagram_public_html(html, IG_TARGET)
    assert info["title"] == "Public page caption"
    assert info["uploader"] == "naveensingh_bth"
    assert info["thumbnail"] == "https://scontent.cdninstagram.com/thumb.jpg"
    assert info.get("view_count") is None
    assert info["upload_date"] == "20261220"
    fmt = info["formats"][0]
    assert fmt["url"] == "https://instagram.fccu9-3.fna.fbcdn.net/o1/v/t2/page-video.mp4?oe=TEST"
    assert (fmt["width"], fmt["height"]) == (720, 1280)


def test_parse_public_page_classifies_photo_and_carousel():
    photo = _public_page_html(
        _sample_public_page_media(
            __typename="XIGPolarisImageMedia",
            __isXIGPolarisMedia="XIGPolarisImageMedia",
            media_type=1,
            product_type="feed",
            video_versions=None,
        )
    )
    with pytest.raises(InstagramFastError) as caught:
        instagram.parse_instagram_public_html(photo, IG_TARGET)
    assert caught.value.code == "instagram_no_video"
    assert caught.value.permanent is True

    carousel = _public_page_html(
        _sample_public_page_media(
            __typename="XIGPolarisCarouselMedia",
            __isXIGPolarisMedia="XIGPolarisCarouselMedia",
            media_type=8,
            product_type="carousel_container",
            carousel_media_count=2,
        )
    )
    with pytest.raises(InstagramFastError) as caught:
        instagram.parse_instagram_public_html(carousel, IG_TARGET)
    assert caught.value.code == "playlist_unsupported"
    assert caught.value.permanent is True


def test_fetch_fast_info_uses_public_page_when_embed_flags_copyright_blocked(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(
                _embed_html(_sample_context(context_overrides={"copyright_blocked": True})),
                request.full_url,
            )
        return _FakeResponse(
            _public_page_html(_sample_public_page_media()), request.full_url
        )

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert info is not None
    assert info["title"] == "Public page caption"
    assert calls == [
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
    ]


def test_fetch_fast_info_uses_public_page_when_embed_says_removed(monkeypatch):
    calls = []
    removed = "<html>The link to this photo or video may be broken, or the post may have been removed.</html>"

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(removed, request.full_url)
        return _FakeResponse(
            _public_page_html(_sample_public_page_media()), request.full_url
        )

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert info is not None
    assert info["formats"][0]["url"].endswith("page-video.mp4?oe=TEST")
    assert set(calls) == {
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
    }


def test_fetch_fast_info_reports_unavailable_when_embed_and_page_have_no_media(monkeypatch):
    removed = "<html>The link to this photo or video may be broken, or the post may have been removed.</html>"
    shell = "<html><title>Instagram</title><body>Login</body></html>"

    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(removed, request.full_url)
        return _FakeResponse(shell, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    # Inconclusive fallbacks (oEmbed unknown/GraphQL unavailable) stay
    # transient rather than falsely claiming the post was removed.
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert caught.value.code == "instagram_fetch_failed"
    assert caught.value.permanent is False

    monkeypatch.setattr(instagram, "_fetch_oembed_exists", lambda *a, **k: False)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert caught.value.code == "instagram_unavailable"
    assert caught.value.permanent is False


def test_fetch_fast_info_uses_graphql_when_embed_and_page_html_are_shells(monkeypatch):
    calls = []
    shells = {
        "embed": _embed_html(_sample_context(context_overrides={"copyright_blocked": True})),
        "page": "<html><title>Instagram</title><body>Login</body></html>",
    }

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(shells["embed"], request.full_url)
        return _FakeResponse(shells["page"], request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        instagram,
        "_fetch_graphql_media",
        lambda target, **kwargs: _sample_public_page_media(),
    )
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert info is not None
    assert info["title"] == "Public page caption"
    assert info["uploader"] == "naveensingh_bth"
    assert info["formats"][0]["url"].endswith("page-video.mp4?oe=TEST")
    assert set(calls) == {
        "https://www.instagram.com/reel/Dd9zglGT6sg/embed/captioned/",
        "https://www.instagram.com/reel/Dd9zglGT6sg/",
        "https://www.instagram.com/p/Dd9zglGT6sg/embed/captioned/",
    }


def test_graphql_media_does_not_use_removed_or_blocked_html_hints(monkeypatch):
    # Valid public JSON must win over generic "removed" boilerplate on the
    # public page shell.
    html = _public_page_html(_sample_public_page_media()).replace(
        "</body>",
        "The link to this photo or video may be broken, or the post may have been removed.</body>",
    )
    info = instagram.parse_instagram_public_html(html, IG_TARGET)
    assert info["formats"][0]["url"].endswith("page-video.mp4?oe=TEST")


def test_fetch_fast_info_uses_oembed_to_avoid_false_unavailable(monkeypatch):
    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(
                "<html>Sorry, this page isn't available</html>", request.full_url
            )
        return _FakeResponse("<html><body>Login</body></html>", request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(instagram, "_fetch_oembed_exists", lambda *a, **k: True)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    # The post exists according to oEmbed, so never report it as removed.
    assert caught.value.code == "instagram_fetch_failed"
    assert caught.value.permanent is False


def test_fetch_fast_info_oembed_404_is_the_only_removed_confirmation(monkeypatch):
    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(
                _embed_html(_sample_context(context_overrides={"copyright_blocked": True})),
                request.full_url,
            )
        return _FakeResponse("<html><body>Login</body></html>", request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(instagram, "_fetch_oembed_exists", lambda *a, **k: False)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5)
    assert caught.value.code == "instagram_unavailable"
    assert caught.value.permanent is False


def test_fetch_graphql_media_parses_public_video_payload(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["body"] = request.data
        payload = {
            "data": {
                "xig_polaris_media": {
                    "if_not_gated_logged_out": _sample_public_page_media()
                }
            }
        }
        return _FakeResponse(json.dumps(payload), request.full_url)

    monkeypatch.setattr(
        instagram,
        "_fetch_graphql_session",
        lambda **kwargs: {
            "cookies": "csrftoken=test; mid=abc",
            "csrf": "test",
            "lsd": "lsd-token",
            "expires_at": 9999999999.0,
        },
    )
    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    media = instagram._fetch_graphql_media(IG_TARGET, timeout=5, proxy=None)
    assert media is not None
    assert media["code"] == "Dd9zglGT6sg"
    assert captured["url"] == "https://www.instagram.com/api/graphql"
    assert captured["headers"]["x-fb-lsd"] == "lsd-token"
    assert captured["headers"]["x-csrftoken"] == "test"
    assert captured["headers"]["referer"] == IG_URL
    assert b"PolarisLoggedOutDesktopWWWPostRootContentQuery" in captured["body"]
    info = instagram._parse_public_page_media(media, IG_TARGET)
    assert info["formats"][0]["url"].endswith("page-video.mp4?oe=TEST")


def test_fetch_graphql_media_returns_none_for_valid_missing_post(monkeypatch):
    def fake_urlopen(request, timeout=None):
        payload = {"data": {"xig_polaris_media": {"if_not_gated_logged_out": None}}}
        return _FakeResponse(json.dumps(payload), request.full_url)

    monkeypatch.setattr(
        instagram,
        "_fetch_graphql_session",
        lambda **kwargs: {
            "cookies": "csrftoken=test; mid=abc",
            "csrf": "test",
            "lsd": "lsd-token",
            "expires_at": 9999999999.0,
        },
    )
    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    assert instagram._fetch_graphql_media(IG_TARGET, timeout=5, proxy=None) is None


def test_fetch_graphql_session_parses_homepage_cookies_and_lsd(monkeypatch):
    class _Headers:
        def get_all(self, name):
            if name.lower() == "set-cookie":
                return [
                    "csrftoken=csrf123; expires=Wed, 02-Feb-2028 05:55:09 GMT",
                    "mid=mid456; expires=Wed, 02-Feb-2028 05:55:09 GMT",
                ]
            return []

    class _HomeResponse(_FakeResponse):
        def __init__(self):
            super().__init__(
                '<html><script>["LSD",[],{"token":"lsd789"}]</script></html>',
                "https://www.instagram.com/",
            )
            self.headers = _Headers()

    monkeypatch.setattr(
        instagram.urllib.request, "urlopen", lambda request, timeout=None: _HomeResponse()
    )
    instagram.clear_instagram_cache()
    session = _REAL_FETCH_GRAPHQL_SESSION(timeout=5, proxy=None)
    assert session["csrf"] == "csrf123"
    assert session["lsd"] == "lsd789"
    assert "csrftoken=csrf123" in session["cookies"]
    assert "mid=mid456" in session["cookies"]


def test_friendly_errors_for_instagram_extractor_messages():
    code, message = friendly_ytdlp_error(
        Exception("ERROR: [Instagram] Dep1i9tvK5z: Instagram sent an empty media response. The post may be private.")
    )
    assert code == "instagram_fetch_failed"
    assert message == INSTAGRAM_FETCH_FAILED_MESSAGE

    code, message = friendly_ytdlp_error(
        Exception("ERROR: [Instagram] Please wait a few minutes before you try again. require_login")
    )
    assert code == "instagram_rate_limited"
    assert message == INSTAGRAM_RATE_LIMITED_MESSAGE

    code, message = friendly_ytdlp_error(Exception("ERROR: [Instagram] copyright_blocked is true"))
    assert code == "instagram_blocked"
    assert message == INSTAGRAM_BLOCKED_MESSAGE

    code, message = friendly_ytdlp_error(
        Exception(
            "ERROR: [Instagram] Dd9zglGT6sg: Requested content is not available, "
            "rate-limit reached or login required. Use --cookies"
        )
    )
    assert code == "instagram_fetch_failed"
    assert message == INSTAGRAM_FETCH_FAILED_MESSAGE
    assert "Login required" not in message

    code, message = friendly_ytdlp_error(Exception("ERROR: [Instagram] login required"))
    assert code == "instagram_fetch_failed"
    assert message == INSTAGRAM_FETCH_FAILED_MESSAGE

    # Generic private-video errors still keep one concise login hint.
    code, message = friendly_ytdlp_error(Exception("ERROR: Private video. Sign in if you've been granted access"))
    assert code == "login_required"
    assert message.count("Public videos work without cookies") == 1


_DASH_MANIFEST = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v720" bandwidth="2000000" codecs="avc1.64001f"
        width="720" height="1280" frameRate="30" FBContentLength="500000">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v720.mp4?oe=1&amp;x=2</BaseURL>
      </Representation>
      <Representation id="v360" bandwidth="400000" codecs="avc1.4d001e"
        width="360" height="640" frameRate="30/1" FBContentLength="120000">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v360.mp4?oe=3</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4" codecs="mp4a.40.5">
      <Representation id="a1" bandwidth="64000" codecs="mp4a.40.5" FBContentLength="40000">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/a1.m4a?oe=4</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("vidgrab_ig", True),
        ("vidgrab_ig_dash_v360", True),
        ("vidgrab_ig_p1_720x1280", True),
        (
            "vidgrab_ig_dash_v360+vidgrab_ig_dash_a1",
            True,
        ),
        ("", False),
        ("best", False),
        ("bestaudio/best", False),
        ("vidgrab_ig_dash_v360+bestaudio", False),
        ("vidgrab_igfoo", False),
        ("18+140", False),
    ],
)
def test_is_instagram_fast_format_selector(selector, expected):
    assert is_instagram_fast_format_selector(selector) is expected


def test_parse_public_page_dash_manifest_exposes_multiple_qualities():
    media = _sample_public_page_media(
        video_dash_manifest=_DASH_MANIFEST,
        original_width=720,
        original_height=1280,
    )
    info = instagram._parse_public_page_media(media, IG_TARGET)
    formats = {fmt["format_id"]: fmt for fmt in info["formats"]}
    # The progressive 720p MP4 stays as the fast direct option; the duplicate
    # 720p DASH video representation is skipped, while 360p video + AAC audio
    # are exposed for smaller downloads.
    assert INSTAGRAM_FAST_FORMAT_ID in formats
    assert INSTAGRAM_DASH_FORMAT_PREFIX + "v720" not in formats
    low_video = formats[INSTAGRAM_DASH_FORMAT_PREFIX + "v360"]
    assert low_video["url"] == "https://instagram.fccu9-3.fna.fbcdn.net/dash/v360.mp4?oe=3"
    assert (low_video["width"], low_video["height"]) == (360, 640)
    assert low_video["vcodec"] == "avc1.4d001e"
    assert low_video["acodec"] == "none"
    assert low_video["fps"] == 30.0
    assert low_video["filesize"] == 120000
    audio = formats[INSTAGRAM_DASH_FORMAT_PREFIX + "a1"]
    assert audio["ext"] == "m4a"
    assert audio["vcodec"] == "none"
    assert audio["acodec"] == "mp4a.40.5"
    assert audio["filesize"] == 40000

    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert [group["id"] for group in catalog.groups] == ["mp4", "mkv", "m4a", "mp3"]
    mp4_group = next(group for group in catalog.groups if group["id"] == "mp4")
    assert [option["quality"] for option in mp4_group["options"]] == ["720p", "360p"]
    low_spec = next(
        spec
        for spec in catalog.specs.values()
        if spec.kind == "video"
        and spec.quality == "360p"
        and spec.output_ext == "mp4"
    )
    assert low_spec.format_selector == (
        "vidgrab_ig_dash_v360+vidgrab_ig_dash_a1"
    )
    assert is_instagram_fast_format_selector(low_spec.format_selector)
    m4a_spec = next(
        spec
        for spec in catalog.specs.values()
        if spec.kind == "audio" and spec.output_ext == "m4a"
    )
    assert m4a_spec.format_selector == "vidgrab_ig_dash_a1"


def test_dash_manifest_with_unsafe_or_invalid_xml_is_ignored():
    media = _sample_public_page_media(
        video_dash_manifest='<!DOCTYPE MPD [<!ENTITY x "y">]><MPD/>'
    )
    info = instagram._parse_public_page_media(media, IG_TARGET)
    assert [fmt["format_id"] for fmt in info["formats"]] == [
        INSTAGRAM_FAST_FORMAT_ID
    ]


def test_fetch_fast_info_enriches_embed_with_public_dash_qualities(monkeypatch):
    graphql_calls = []

    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(_embed_html(_sample_context()), request.full_url)
        if request.full_url == "https://www.instagram.com/reel/Dd9zglGT6sg/":
            # A reduced login-shell public page: enrichment falls back to the
            # anonymous public GraphQL media object.
            return _FakeResponse(
                "<html><title>Instagram</title><body>Login</body></html>",
                request.full_url,
            )
        raise AssertionError(f"unexpected network call: {request.full_url}")

    def fake_graphql(target, **kwargs):
        graphql_calls.append(target.code)
        return _sample_public_page_media(
            video_dash_manifest=_DASH_MANIFEST,
            original_width=720,
            original_height=1280,
        )

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(instagram, "_fetch_graphql_media", fake_graphql)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5, use_cache=False)
    assert info is not None
    assert graphql_calls == ["Dd9zglGT6sg"]
    # Embed metadata (caption, duration) is preserved; formats come from the
    # richer public GraphQL media object.
    assert info["title"] == "Comment “CAR” for the Prompt"
    assert info["duration"] == 9.959
    format_ids = [fmt["format_id"] for fmt in info["formats"]]
    assert INSTAGRAM_FAST_FORMAT_ID in format_ids
    assert "vidgrab_ig_dash_v360" in format_ids
    assert "vidgrab_ig_dash_a1" in format_ids

    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4_group = next(group for group in catalog.groups if group["id"] == "mp4")
    assert [option["quality"] for option in mp4_group["options"]] == ["720p", "360p"]
    assert any(spec.output_ext == "m4a" for spec in catalog.specs.values())
    assert any(spec.output_ext == "mp3" for spec in catalog.specs.values())


def test_fetch_fast_info_keeps_embed_when_graphql_enrichment_is_missing(monkeypatch):
    def fake_urlopen(request, timeout=None):
        return _FakeResponse(_embed_html(_sample_context()), request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(instagram, "_fetch_graphql_media", lambda target, **kwargs: None)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5, use_cache=False)
    assert info is not None
    assert [fmt["format_id"] for fmt in info["formats"]] == [
        INSTAGRAM_FAST_FORMAT_ID
    ]
    assert info["title"] == "Comment “CAR” for the Prompt"


def test_fetch_fast_info_graphql_missing_without_oembed_is_transient(monkeypatch):
    removed = "<html>The link to this photo or video may be broken, or the post may have been removed.</html>"
    shell = "<html><title>Instagram</title><body>Login</body></html>"

    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(removed, request.full_url)
        return _FakeResponse(shell, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(instagram, "_fetch_graphql_media", lambda target, **kwargs: None)
    monkeypatch.setattr(instagram, "_fetch_oembed_exists", lambda *a, **k: None)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(IG_URL, timeout=5, use_cache=False)
    assert caught.value.code == "instagram_fetch_failed"
    assert caught.value.permanent is False


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        (
            "ERROR: [Instagram] This content is only available for registered users who follow this account",
            "instagram_fetch_failed",
        ),
        (
            "ERROR: [Instagram] Restricted Video: This video is restricted",
            "instagram_fetch_failed",
        ),
        (
            "ERROR: [Instagram] The webpage request was redirected to the login page. "
            "You have exceeded the rate-limit for accessing posts anonymously",
            "instagram_rate_limited",
        ),
        (
            "ERROR: [Instagram] Instagram API is not granting access",
            "instagram_fetch_failed",
        ),
        (
            "ERROR: [Instagram] Dep1i9tvK5z: login required",
            "instagram_fetch_failed",
        ),
        (
            "ERROR: [Instagram] This account is private",
            "instagram_fetch_failed",
        ),
    ],
)
def test_friendly_errors_never_report_login_required_for_instagram(raw, expected_code):
    code, message = friendly_ytdlp_error(Exception(raw))
    assert code == expected_code
    assert code != "login_required"
    assert "Login required" not in message
    if expected_code == "instagram_fetch_failed":
        assert message == INSTAGRAM_FETCH_FAILED_MESSAGE
    else:
        assert message == INSTAGRAM_RATE_LIMITED_MESSAGE


_RICH_DASH_MANIFEST = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT12.042S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v360" bandwidth="216589" codecs="vp09.00.21.08" width="360" height="640" FBQualityLabel="360p" FBContentLength="1567567">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v360.mp4?oe=1</BaseURL>
      </Representation>
      <Representation id="v540" bandwidth="603216" codecs="vp09.00.30.08" width="540" height="960" FBQualityLabel="540p" FBContentLength="4365781">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v540.mp4?oe=2</BaseURL>
      </Representation>
      <Representation id="v720" bandwidth="1068809" codecs="vp09.00.31.08" width="720" height="1280" FBQualityLabel="720p" FBContentLength="7735509">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v720.mp4?oe=3</BaseURL>
      </Representation>
      <Representation id="v1080" bandwidth="1459846" codecs="vp09.00.40.08" width="1080" height="1920" FBQualityLabel="1080p" FBContentLength="10565641">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v1080.mp4?oe=4</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4" codecs="mp4a.40.5">
      <Representation id="a1" bandwidth="57770" codecs="mp4a.40.5" FBContentLength="419379">
        <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/a1.m4a?oe=5</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""


def test_parse_data_sjs_page_exposes_all_archival_qualities_and_labels_720p_primary():
    # Like real rich pages: original metadata claims 1080x1920, while the
    # muxed progressive video is actually the 720p tier.
    media = _sample_public_page_media(
        original_width=1080,
        original_height=1920,
        video_dash_manifest=_RICH_DASH_MANIFEST,
    )
    html = _public_page_html(media).replace(
        'type="application/json" ', ""
    )
    info = instagram.parse_instagram_public_html(html, IG_TARGET)
    primary = next(f for f in info["formats"] if f["format_id"] == INSTAGRAM_FAST_FORMAT_ID)
    assert (primary["width"], primary["height"]) == (720, 1280)
    assert primary.get("quality_hint") == "720p"
    assert primary["vcodec"].startswith("avc1")
    assert primary["acodec"].startswith("mp4a")
    assert info["duration"] == 12.042

    formats = {f["format_id"]: f for f in info["formats"]}
    # The DASH copy of the 720p progressive stream is dropped; all other
    # VP9 tiers remain, including 1080p, 540p and 360p.
    assert "vidgrab_ig_dash_v720" not in formats
    for rep in ("v360", "v540", "v1080"):
        assert "vidgrab_ig_dash_" + rep in formats
    assert formats["vidgrab_ig_dash_v1080"]["quality_hint"] == "1080p"
    assert formats["vidgrab_ig_dash_v360"]["filesize"] == 1567567
    assert "vidgrab_ig_dash_a1" in formats

    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4_group = next(group for group in catalog.groups if group["id"] == "mp4")
    assert [option["quality"] for option in mp4_group["options"]] == [
        "1080p",
        "720p",
        "540p",
        "360p",
    ]
    direct_option = next(
        option
        for option in mp4_group["options"]
        if option["quality"] == "720p"
    )
    assert catalog.specs[direct_option["id"]].format_selector == INSTAGRAM_FAST_FORMAT_ID
    assert catalog.specs[catalog.default_option_id].quality == "1080p"


def test_manifest_same_pixel_dims_with_distinct_quality_labels_stay_selectable():
    # Some reels list 7 quality tiers all encoded at 720x1280; only their
    # FBQualityLabel differs. None of the lower tiers may collapse or be
    # silently skipped as "720p duplicates".
    manifest = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period><AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="v240" bandwidth="127557" codecs="vp09.00.31.08" width="720" height="1280" FBQualityLabel="240p" FBContentLength="192000">
          <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v240.mp4</BaseURL>
        </Representation>
        <Representation id="v360" bandwidth="191594" codecs="vp09.00.31.08" width="720" height="1280" FBQualityLabel="360p" FBContentLength="288389">
          <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v360.mp4</BaseURL>
        </Representation>
        <Representation id="v540" bandwidth="371694" codecs="vp09.00.31.08" width="720" height="1280" FBQualityLabel="540p" FBContentLength="559477">
          <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v540.mp4</BaseURL>
        </Representation>
        <Representation id="v720" bandwidth="658540" codecs="vp09.00.31.08" width="720" height="1280" FBQualityLabel="720p" FBContentLength="991241">
          <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v720.mp4</BaseURL>
        </Representation>
        <Representation id="v1080" bandwidth="900286" codecs="vp09.00.40.08" width="1080" height="1920" FBQualityLabel="1080p" FBContentLength="1355119">
          <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/v1080.mp4</BaseURL>
        </Representation>
      </AdaptationSet><AdaptationSet contentType="audio" mimeType="audio/mp4" codecs="mp4a.40.5">
        <Representation id="a1" bandwidth="73315" codecs="mp4a.40.5" FBContentLength="110930">
          <BaseURL>https://instagram.fccu9-3.fna.fbcdn.net/dash/a1.m4a</BaseURL>
        </Representation>
      </AdaptationSet></Period></MPD>"""
    media = _sample_public_page_media(
        original_width=1080,
        original_height=1920,
        video_dash_manifest=manifest,
    )
    info = instagram._parse_public_page_media(media, IG_TARGET)
    ids = {f["format_id"] for f in info["formats"]}
    assert "vidgrab_ig_dash_v720" not in ids
    for rep in ("v240", "v360", "v540", "v1080"):
        assert "vidgrab_ig_dash_" + rep in ids
    primary = next(f for f in info["formats"] if f["format_id"] == INSTAGRAM_FAST_FORMAT_ID)
    assert (primary["width"], primary["height"]) == (720, 1280)
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4_group = next(group for group in catalog.groups if group["id"] == "mp4")
    assert [option["quality"] for option in mp4_group["options"]] == [
        "1080p",
        "720p",
        "540p",
        "360p",
        "240p",
    ]


def test_fetch_fast_info_merges_concurrent_embed_and_rich_page(monkeypatch):
    import threading

    calls = []
    lock = threading.Lock()
    rich_media = _sample_public_page_media(
        original_width=1080,
        original_height=1920,
        video_dash_manifest=_RICH_DASH_MANIFEST,
    )
    public_html = _public_page_html(rich_media)

    def fake_urlopen(request, timeout=None):
        with lock:
            calls.append(request.full_url)
        if request.full_url.endswith("/embed/captioned/"):
            return _FakeResponse(_embed_html(_sample_context()), request.full_url)
        return _FakeResponse(public_html, request.full_url)

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    info = instagram.fetch_instagram_fast_info(IG_URL, timeout=5, use_cache=False)
    assert info is not None
    assert len(calls) == 2
    assert "Comment “CAR” for the Prompt" == info["title"]
    assert info["duration"] == 9.959
    primary = info["formats"][0]
    assert primary["format_id"] == INSTAGRAM_FAST_FORMAT_ID
    assert (primary["width"], primary["height"]) == (720, 1280)
    assert "vidgrab_ig_dash_v1080" in {f["format_id"] for f in info["formats"]}
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4_group = next(group for group in catalog.groups if group["id"] == "mp4")
    assert [option["quality"] for option in mp4_group["options"]] == [
        "1080p",
        "720p",
        "540p",
        "360p",
    ]


def test_shared_private_followers_only_link_fails_fast_without_page_fetches(monkeypatch):
    calls = []
    share_url = "https://www.instagram.com/share/ItFegJuar"
    long_code = "DfKQMi1To_bHyh58v7wcwFAeP4JRUIefB2Eaoo0"

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        return _FakeResponse(
            "<html></html>",
            f"https://www.instagram.com/reel/{long_code}/?fqnt=abc",
        )

    monkeypatch.setattr(instagram.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(InstagramFastError) as caught:
        instagram.fetch_instagram_fast_info(share_url, timeout=5, use_cache=False)
    exc = caught.value
    assert exc.code == "instagram_private"
    assert exc.permanent is True
    assert "private or limited to followers" in exc.message
    assert calls == [share_url]

    # A directly pasted long share-code URL also fails immediately, without
    # even resolving a redirect or hitting the embed endpoints.
    calls.clear()
    with pytest.raises(InstagramFastError) as direct:
        instagram.fetch_instagram_fast_info(
            f"https://www.instagram.com/reel/{long_code}/", timeout=5, use_cache=False
        )
    assert direct.value.code == "instagram_private"
    assert calls == []
