"""Fast, public-only Instagram metadata extraction.

yt-dlp's Instagram extractor walks the full web profile/post GraphQL flow,
which is slow and often returns a login-gated shell for anonymous requests.
Instagram's public embed page (``/<kind>/<shortcode>/embed/captioned/``)
instead server-renders a compact ``contextJSON`` containing the post's
``video_url``, dimensions, duration, caption, owner and thumbnail.  This
module fetches only that public page, with a minimal browser User-Agent and
no credentials, so it works for public single videos and fails clearly for
private, removed, blocked, photo or carousel posts.
"""

from __future__ import annotations

import copy
import html as html_lib
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from .errors import (
    INSTAGRAM_BLOCKED_MESSAGE,
    INSTAGRAM_CAROUSEL_MESSAGE,
    INSTAGRAM_FETCH_FAILED_MESSAGE,
    INSTAGRAM_NO_VIDEO_MESSAGE,
    INSTAGRAM_RATE_LIMITED_MESSAGE,
    INSTAGRAM_UNAVAILABLE_MESSAGE,
)

# Internal yt-dlp format id for the embed fast path. The frontend never sees
# it; the analyzer only exposes it through the opaque option id. JobManager
# recognises this id so downloads reuse the same direct media URL instead of
# asking yt-dlp to extract Instagram again (which may be gated or slow).
INSTAGRAM_FAST_FORMAT_ID = "vidgrab_ig"

EMBED_USER_AGENT = "Mozilla/5.0"
INSTAGRAM_REFERER = "https://www.instagram.com/"
DOWNLOAD_HEADERS = {
    "User-Agent": EMBED_USER_AGENT,
    "Referer": INSTAGRAM_REFERER,
}

_SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,40}$")
_CONTEXT_RE = re.compile(r'"contextJSON"\s*:\s*"((?:\\.|[^"\\])*)"')
_IG_DOMAINS = ("instagram.com", "instagr.am")
_MEDIA_SEGMENTS = {"p", "reel", "reels", "tv"}
_KIND_ALIASES = {"reels": "reel"}

_REMOVED_NEEDLES = (
    "post may have been removed",
    "link to this photo or video may be broken",
    "sorry, this page isn't available",
    "the link you followed may be broken",
)
_RATE_LIMIT_NEEDLES = (
    "please wait a few minutes",
    "please wait a few minutes before you try again",
    "too many requests",
    "rate limit",
    "rate_limit",
)
_MAX_HTML_BYTES = 3 * 1024 * 1024
_CACHE_TTL_SECONDS = 240.0
_CACHE_MAX_ENTRIES = 64


@dataclass(frozen=True)
class InstagramTarget:
    code: str
    kind: str
    canonical_url: str

    @property
    def embed_kinds(self) -> tuple[str, ...]:
        # /p/ works for posts and usually reels; /reel/ is the canonical reel
        # path. Try the matching one first and the other only if the first
        # gives no usable context (never on explicit removed/blocked pages).
        if self.kind == "p":
            return ("p", "reel")
        if self.kind == "tv":
            return ("tv", "p")
        return ("reel", "p")

    @property
    def embed_paths(self) -> tuple[str, ...]:
        return tuple(f"/{kind}/{self.code}/embed/captioned/" for kind in self.embed_kinds)


class InstagramFastError(Exception):
    """A specific, user-actionable Instagram fast-path failure."""

    def __init__(self, code: str, message: str, *, permanent: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.permanent = permanent


def _is_instagram_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in _IG_DOMAINS)


def parse_instagram_url(url: str) -> InstagramTarget | None:
    """Extract the post/reel shortcode and canonical URL from an IG link."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return None
    if not _is_instagram_host(parsed.hostname or ""):
        return None
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    if len(segments) < 2:
        return None

    kind: str | None = None
    code: str | None = None
    if (
        len(segments) >= 3
        and segments[0].lower() == "share"
        and segments[1].lower() in _MEDIA_SEGMENTS
    ):
        kind, code = segments[1].lower(), segments[2]
    elif segments[0].lower() in _MEDIA_SEGMENTS:
        kind, code = segments[0].lower(), segments[1]
    elif len(segments) >= 3 and segments[1].lower() in _MEDIA_SEGMENTS:
        # e.g. /username/reel/CODE/ or /username/p/CODE/
        kind, code = segments[1].lower(), segments[2]
    if kind is None or code is None:
        return None
    kind = _KIND_ALIASES.get(kind, kind)
    code = code.strip()
    if not _SHORTCODE_RE.fullmatch(code):
        return None
    return InstagramTarget(
        code=code,
        kind=kind,
        canonical_url=f"https://www.instagram.com/{kind}/{code}/",
    )


def _is_instagram_share_url(url: str) -> bool:
    """True for short share links such as ``instagram.com/share/BA.../``.

    Those links redirect to the canonical ``/reel/<code>/`` or ``/p/<code>/``
    page, so the shortcode can only be resolved with one lightweight request.
    """
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return False
    if not _is_instagram_host(parsed.hostname or ""):
        return False
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    return len(segments) >= 2 and segments[0].lower() == "share"


def is_instagram_url(url: str) -> bool:
    return parse_instagram_url(url) is not None or _is_instagram_share_url(url)


def _raise(code: str, *, permanent: bool = False) -> InstagramFastError:
    messages = {
        "instagram_unavailable": INSTAGRAM_UNAVAILABLE_MESSAGE,
        "instagram_blocked": INSTAGRAM_BLOCKED_MESSAGE,
        "instagram_no_video": INSTAGRAM_NO_VIDEO_MESSAGE,
        "playlist_unsupported": INSTAGRAM_CAROUSEL_MESSAGE,
        "instagram_rate_limited": INSTAGRAM_RATE_LIMITED_MESSAGE,
        "instagram_fetch_failed": INSTAGRAM_FETCH_FAILED_MESSAGE,
    }
    raise InstagramFastError(code, messages[code], permanent=permanent)


def _load_context(html: str) -> dict[str, Any] | None:
    match = _CONTEXT_RE.search(html)
    if not match:
        return None
    raw = match.group(1)
    try:
        # The JS payload stores contextJSON as a JSON string containing JSON.
        decoded = json.loads(f'"{raw}"')
        if isinstance(decoded, str):
            decoded = json.loads(decoded)
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _clean_single_line(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\x00", " ").split())


def _positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:
        return None
    return number


def _caption_text(media: dict[str, Any]) -> str:
    edges = (media.get("edge_media_to_caption") or {}).get("edges")
    if isinstance(edges, list):
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            node = edge.get("node")
            if isinstance(node, dict):
                text = node.get("text")
                if isinstance(text, str) and text.strip():
                    return text
    caption = media.get("caption")
    if isinstance(caption, dict):
        text = caption.get("text")
        if isinstance(text, str) and text.strip():
            return text
    if isinstance(caption, str) and caption.strip():
        return caption
    return ""


def _single_line_title(caption: str, uploader: str, fallback_id: str) -> str:
    for line in caption.splitlines():
        cleaned = _clean_single_line(line)
        if cleaned:
            if len(cleaned) > 180:
                cleaned = cleaned[:179].rstrip() + "…"
            return cleaned
    if uploader:
        return f"Instagram video by {uploader}"
    return f"Instagram video {fallback_id}"


def _safe_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return candidate


def _build_info(target: InstagramTarget, media: dict[str, Any]) -> dict[str, Any]:
    video_url = _safe_http_url(media.get("video_url"))
    if not video_url:
        _raise("instagram_fetch_failed")

    dims = media.get("dimensions") if isinstance(media.get("dimensions"), dict) else {}
    width = _positive_int(dims.get("width")) or _positive_int(media.get("original_width")) or _positive_int(media.get("width"))
    height = _positive_int(dims.get("height")) or _positive_int(media.get("original_height")) or _positive_int(media.get("height"))
    duration = _positive_float(media.get("video_duration")) or _positive_float(media.get("duration"))

    owner = media.get("owner") if isinstance(media.get("owner"), dict) else {}
    uploader = _clean_single_line(owner.get("username") or owner.get("full_name"))
    owner_id = _clean_single_line(owner.get("id"))
    caption = _caption_text(media)
    title = _single_line_title(caption, uploader, target.code)

    thumbnail = _safe_http_url(media.get("display_url")) or _safe_http_url(media.get("thumbnail_src"))
    view_count = None
    for key in ("video_view_count", "play_count"):
        raw_views = media.get(key)
        if raw_views is None or isinstance(raw_views, bool):
            continue
        try:
            parsed_views = int(raw_views)
        except (TypeError, ValueError):
            continue
        if parsed_views >= 0:
            view_count = parsed_views
            break

    upload_date = ""
    for key in ("taken_at_timestamp", "taken_at"):
        raw_taken = media.get(key)
        if raw_taken is None or isinstance(raw_taken, bool):
            continue
        try:
            taken = int(raw_taken)
        except (TypeError, ValueError):
            continue
        if taken > 0:
            upload_date = time.strftime("%Y%m%d", time.gmtime(taken))
            break

    scheme = urlsplit(video_url).scheme.lower() or "https"
    format_entry: dict[str, Any] = {
        "format_id": INSTAGRAM_FAST_FORMAT_ID,
        "url": video_url,
        "ext": "mp4",
        "protocol": scheme,
        "http_headers": dict(DOWNLOAD_HEADERS),
    }
    if width:
        format_entry["width"] = width
    if height:
        format_entry["height"] = height

    info: dict[str, Any] = {
        "_type": "video",
        "id": target.code,
        "title": title,
        "description": caption,
        "duration": duration,
        "uploader": uploader,
        "channel": uploader,
        "uploader_id": owner_id,
        "thumbnail": thumbnail,
        "webpage_url": target.canonical_url,
        "original_url": target.canonical_url,
        "extractor": "Instagram",
        "extractor_key": "Instagram",
        "http_headers": dict(DOWNLOAD_HEADERS),
        "formats": [format_entry],
    }
    # Only include optional date metadata when present; yt-dlp parses
    # upload_date as YYYYMMDD and rejects an empty string during download.
    if upload_date:
        info["upload_date"] = upload_date
    if view_count is not None:
        info["view_count"] = view_count
    return info


def parse_instagram_embed_html(html: str, target: InstagramTarget) -> dict[str, Any]:
    """Parse an embed page into a yt-dlp-compatible single-format info dict.

    Raises ``InstagramFastError`` with a precise code for removed/blocked,
    photo, carousel, rate-limited or incomplete pages.  Only public embed
    HTML is parsed; no login or private endpoints are used.
    """
    lower = html.lower() if isinstance(html, str) else ""
    context = _load_context(html) if isinstance(html, str) else None
    if context is None:
        if any(needle in lower for needle in _REMOVED_NEEDLES):
            _raise("instagram_unavailable", permanent=True)
        if any(needle in lower for needle in _RATE_LIMIT_NEEDLES):
            _raise("instagram_rate_limited")
        _raise("instagram_fetch_failed")

    post_context = context.get("context") if isinstance(context.get("context"), dict) else {}
    gql_data = context.get("gql_data") if isinstance(context.get("gql_data"), dict) else {}
    media = gql_data.get("shortcode_media")
    if not isinstance(media, dict):
        if post_context.get("copyright_blocked"):
            # The logged-out embed sometimes flags a public clip as
            # copyright-blocked while the regular public page still exposes
            # its playable video_versions. Treat this as a soft hint so the
            # caller can check the public page before rejecting.
            _raise("instagram_blocked")
        _raise("instagram_fetch_failed")

    typename = str(media.get("__typename") or post_context.get("type") or "")
    if (
        typename in {"GraphSidecar", "XDTGraphSidecar"}
        or media.get("edge_sidecar_to_children")
        or media.get("carousel_media")
        or str(media.get("product_type") or "") in {"carousel_container", "carousel"}
    ):
        _raise("playlist_unsupported", permanent=True)

    if typename == "GraphImage" or media.get("is_video") is False:
        _raise("instagram_no_video", permanent=True)

    if media.get("copyright_blocked") or post_context.get("copyright_blocked"):
        # Same as above: do not permanently reject a public clip from the
        # embed's copyright flag alone; the public page is checked first.
        _raise("instagram_blocked")

    return _build_info(target, media)


_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>`]+))"""
)
_VIDEO_URL_RE = re.compile(r'"video_url"\s*:\s*"((?:\\.|[^"\\])*)"')
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_PUBLIC_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:reel|reels|p|tv)/[A-Za-z0-9_-]{5,40}/?"
)


def _decode_js_string(raw: str) -> str:
    try:
        decoded = json.loads(f'"{raw}"')
        return decoded if isinstance(decoded, str) else raw
    except (TypeError, ValueError):
        return raw.replace("\\/", "/")


def _meta_content(html: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for tag in _META_TAG_RE.findall(html):
        attrs: dict[str, str] = {}
        for match in _ATTR_RE.finditer(tag):
            key = match.group(1).lower()
            value = next((g for g in match.groups()[1:] if g is not None), "")
            attrs[key] = html_lib.unescape(value)
        key = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        content = attrs.get("content") or ""
        if not key or not content:
            continue
        if key not in values:
            values[key] = content
    return values


def _canonical_from_public_html(html: str) -> InstagramTarget | None:
    if not isinstance(html, str) or not html:
        return None
    for tag in _LINK_TAG_RE.findall(html):
        attrs: dict[str, str] = {}
        for match in _ATTR_RE.finditer(tag):
            key = match.group(1).lower()
            value = next((g for g in match.groups()[1:] if g is not None), "")
            attrs[key] = html_lib.unescape(value)
        if "canonical" in (attrs.get("rel") or "").lower().split():
            target = parse_instagram_url(attrs.get("href") or "")
            if target is not None:
                return target
    metas = _meta_content(html)
    for key in ("og:url", "twitter:url"):
        target = parse_instagram_url(metas.get(key) or "")
        if target is not None:
            return target
    for match in _PUBLIC_URL_RE.finditer(html):
        target = parse_instagram_url(match.group(0))
        if target is not None:
            return target
    return None


_JSON_SCRIPT_RE = re.compile(
    r"<script\b[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)


def _iter_json_script_payloads(html: str):
    for match in _JSON_SCRIPT_RE.finditer(html):
        raw = match.group(1).strip()
        if not raw or len(raw) > 2_000_000:
            continue
        try:
            yield json.loads(raw)
        except (TypeError, ValueError):
            continue


def _public_media_score(media: dict[str, Any], code: str) -> int:
    if str(media.get("code") or "") != code:
        return -1
    score = 0
    versions = media.get("video_versions")
    if isinstance(versions, (list, dict)) and versions:
        score += 20
    if media.get("media_type") is not None:
        score += 5
    if media.get("__typename") or media.get("__isXIGPolarisMedia"):
        score += 3
    if media.get("original_width") or media.get("original_height"):
        score += 2
    if isinstance(media.get("user"), dict):
        score += 2
    if media.get("caption") or media.get("accessibility_caption"):
        score += 2
    if media.get("display_uri"):
        score += 1
    return score


def _find_public_page_media(html: str, target: InstagramTarget) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_score = 0
    code = target.code

    def walk(node: Any) -> None:
        nonlocal best, best_score
        if isinstance(node, dict):
            if node.get("code") == code:
                score = _public_media_score(node, code)
                if score > best_score:
                    best_score = score
                    best = node
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                if isinstance(value, (dict, list)):
                    walk(value)

    if not isinstance(html, str) or not html:
        return None
    for payload in _iter_json_script_payloads(html):
        walk(payload)
    return best


def _select_video_version(versions: Any) -> tuple[str, int | None, int | None] | None:
    if isinstance(versions, dict):
        versions = list(versions.values())
    if not isinstance(versions, list):
        return None
    best: tuple[int, str, int | None, int | None] | None = None
    for item in versions:
        if isinstance(item, str):
            url = _safe_http_url(item)
            width = height = None
        elif isinstance(item, dict):
            url = _safe_http_url(item.get("url"))
            width = _positive_int(item.get("width")) or _positive_int(item.get("original_width"))
            height = _positive_int(item.get("height")) or _positive_int(item.get("original_height"))
        else:
            continue
        if not url:
            continue
        area = (width or 0) * (height or 0)
        if best is None or area > best[0]:
            best = (area, url, width, height)
    if best is None:
        return None
    return best[1], best[2], best[3]


def _display_uri_from_public_media(media: dict[str, Any]) -> str | None:
    direct = _safe_http_url(media.get("display_uri"))
    if direct:
        return direct
    images = media.get("image_versions2")
    if isinstance(images, dict):
        candidates = images.get("candidates")
        if isinstance(candidates, list):
            for item in candidates:
                if isinstance(item, dict):
                    url = _safe_http_url(item.get("url"))
                    if url:
                        return url
    return None


def _parse_public_page_media(
    media: dict[str, Any], target: InstagramTarget
) -> dict[str, Any]:
    media_type = media.get("media_type")
    typename = str(media.get("__typename") or media.get("__isXIGPolarisMedia") or "")
    product_type = str(media.get("product_type") or "")
    carousel_count = _positive_int(media.get("carousel_media_count"))
    if (
        media_type == 8
        or carousel_count is not None
        or "Carousel" in typename
        or "Sidecar" in typename
        or product_type in {"carousel_container", "carousel"}
        or isinstance(media.get("carousel_media"), list)
        or isinstance(media.get("edge_sidecar_to_children"), dict)
    ):
        _raise("playlist_unsupported", permanent=True)

    if media_type == 1 or "ImageMedia" in typename or typename == "GraphImage":
        _raise("instagram_no_video", permanent=True)

    selected = _select_video_version(media.get("video_versions"))
    if selected is None:
        if media_type == 2 or "Video" in typename or typename == "GraphVideo":
            # The page knows this is a video but did not expose a playable
            # progressive URL; treat as transient so yt-dlp can try.
            _raise("instagram_fetch_failed")
        _raise("instagram_fetch_failed")

    video_url, version_width, version_height = selected
    width = _positive_int(media.get("original_width")) or version_width
    height = _positive_int(media.get("original_height")) or version_height
    user = media.get("user") if isinstance(media.get("user"), dict) else {}
    owner: dict[str, Any] = {}
    username = _clean_single_line(user.get("username"))
    if username:
        owner["username"] = username
    full_name = _clean_single_line(user.get("full_name"))
    if full_name:
        owner["full_name"] = full_name
    owner_id = _clean_single_line(user.get("pk") or user.get("id"))
    if owner_id:
        owner["id"] = owner_id

    caption = media.get("caption")
    if not isinstance(caption, (dict, str)):
        caption = media.get("accessibility_caption") or ""

    media_info: dict[str, Any] = {
        "video_url": video_url,
        "dimensions": {"width": width, "height": height},
        "owner": owner,
        "caption": caption,
        "display_url": _display_uri_from_public_media(media),
        "taken_at_timestamp": media.get("taken_at"),
        "video_view_count": media.get("play_count") or media.get("view_count"),
    }
    duration = _positive_float(media.get("video_duration")) or _positive_float(
        media.get("duration")
    )
    if duration:
        media_info["video_duration"] = duration
    return _build_info(target, media_info)


def parse_instagram_public_html(html: str, target: InstagramTarget) -> dict[str, Any]:
    """Extract a public video from the regular post/reel page HTML.

    Public Instagram pages embed a JSON data payload containing a media object
    (``video_versions``, dimensions, owner, caption) even when the embed widget
    says the post was removed or copyright-blocked. Anything weaker (login
    wall, removed post, rate limit) produces a precise error.
    """
    context = _load_context(html) if isinstance(html, str) else None
    if context is not None:
        return parse_instagram_embed_html(html, target)
    lower = html.lower() if isinstance(html, str) else ""
    if any(needle in lower for needle in _REMOVED_NEEDLES):
        _raise("instagram_unavailable", permanent=True)
    if any(needle in lower for needle in _RATE_LIMIT_NEEDLES):
        _raise("instagram_rate_limited")
    if not isinstance(html, str) or not html:
        _raise("instagram_fetch_failed")

    page_media = _find_public_page_media(html, target)
    if page_media is not None:
        return _parse_public_page_media(page_media, target)

    metas = _meta_content(html)
    video_url: str | None = None
    for key in ("og:video:secure_url", "og:video", "og:video:url", "twitter:player:stream"):
        video_url = _safe_http_url(metas.get(key))
        if video_url:
            break
    if not video_url:
        match = _VIDEO_URL_RE.search(html)
        if match:
            video_url = _safe_http_url(_decode_js_string(match.group(1)))
    if not video_url:
        _raise("instagram_fetch_failed")

    media: dict[str, Any] = {
        "video_url": video_url,
        "caption": metas.get("og:description") or metas.get("twitter:description") or "",
        "display_url": metas.get("og:image") or metas.get("twitter:image") or "",
    }
    width = _positive_int(metas.get("og:video:width"))
    height = _positive_int(metas.get("og:video:height"))
    if width or height:
        media["dimensions"] = {"width": width, "height": height}
    return _build_info(target, media)


# ----------------------------------------------------------------- small cache
_cache_lock = threading.Lock()
_cache: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()


def clear_instagram_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cache_get(code: str) -> dict[str, Any] | None:
    now = time.time()
    with _cache_lock:
        entry = _cache.get(code)
        if entry is None:
            return None
        expires_at, info = entry
        if expires_at <= now:
            _cache.pop(code, None)
            return None
        _cache.move_to_end(code)
        return copy.deepcopy(info)


def _cache_put(code: str, info: dict[str, Any]) -> None:
    with _cache_lock:
        _cache[code] = (time.time() + _CACHE_TTL_SECONDS, copy.deepcopy(info))
        _cache.move_to_end(code)
        while len(_cache) > _CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)


# -------------------------------------------------------------------- network
def _open_url(request: urllib.request.Request, *, timeout: float, proxy: str | None):
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(256 * 1024)
    except Exception:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw or "")


def _fetch_embed_html(
    url: str,
    *,
    timeout: float,
    proxy: str | None,
) -> tuple[str, str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": EMBED_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": INSTAGRAM_REFERER,
        },
        method="GET",
    )
    with _open_url(request, timeout=timeout, proxy=proxy) as response:
        status = int(getattr(response, "status", 200) or 200)
        final_url = str(response.geturl() if hasattr(response, "geturl") else url)
        raw = response.read(_MAX_HTML_BYTES)
    if status != 200:
        _raise("instagram_fetch_failed")
    if "/accounts/login" in final_url or "/challenge/" in final_url:
        _raise("instagram_fetch_failed")
    html = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    return html, final_url


def _resolve_share_target(
    url: str,
    *,
    timeout: float,
    proxy: str | None,
) -> InstagramTarget | None:
    """Follow an Instagram ``/share/...`` redirect to its canonical post URL."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": EMBED_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": INSTAGRAM_REFERER,
        },
        method="GET",
    )
    try:
        with _open_url(request, timeout=timeout, proxy=proxy) as response:
            final_url = str(response.geturl() if hasattr(response, "geturl") else url)
            target = parse_instagram_url(final_url)
            if target is not None:
                return target
            raw = response.read(_MAX_HTML_BYTES)
        html = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return _canonical_from_public_html(html)
    except urllib.error.HTTPError as exc:
        body = _http_error_body(exc)
        lower_body = body.lower()
        if exc.code == 429 or any(needle in lower_body for needle in _RATE_LIMIT_NEEDLES):
            _raise("instagram_rate_limited")
        return None
    except (TimeoutError, socket.timeout):
        _raise("instagram_fetch_failed")
    except urllib.error.URLError:
        _raise("instagram_fetch_failed")
    except InstagramFastError:
        raise
    except Exception:
        return None


def _fetch_candidates(target: InstagramTarget) -> list[tuple[str, str]]:
    """Return ``(url, parser_kind)`` candidates in fastest-first order.

    The canonical embed page is fastest when it works. The regular public page
    comes second because it still exposes ``video_versions`` when the embed
    says the post is copyright-blocked or unavailable.
    """
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(url: str, parser_kind: str) -> None:
        if url not in seen:
            seen.add(url)
            candidates.append((url, parser_kind))

    kinds = target.embed_kinds
    for kind in kinds:
        add(f"https://www.instagram.com/{kind}/{target.code}/embed/captioned/", "embed")
        add(f"https://www.instagram.com/{kind}/{target.code}/", "page")
    for kind in kinds:
        add(f"https://www.instagram.com/{kind}/{target.code}/embed/", "embed")
    for kind in kinds:
        add(f"https://www.instagram.com/{kind}/{target.code}/", "page")
    return candidates


def _fetch_from_embed(
    target: InstagramTarget,
    *,
    timeout: float,
    proxy: str | None,
) -> dict[str, Any]:
    last_missing: InstagramFastError | None = None
    saw_removed_or_blocked = False
    saw_response = False
    candidates = _fetch_candidates(target)
    for index, (url, parser_kind) in enumerate(candidates):
        has_more = index + 1 < len(candidates)
        try:
            html, _final_url = _fetch_embed_html(url, timeout=timeout, proxy=proxy)
        except urllib.error.HTTPError as exc:
            body = _http_error_body(exc)
            lower_body = body.lower()
            if exc.code == 429 or any(needle in lower_body for needle in _RATE_LIMIT_NEEDLES):
                _raise("instagram_rate_limited")
            if exc.code in {400, 404}:
                if saw_response and last_missing is not None and not last_missing.permanent:
                    if has_more:
                        continue
                    raise last_missing from exc
                last_missing = InstagramFastError(
                    "instagram_unavailable", INSTAGRAM_UNAVAILABLE_MESSAGE, permanent=True
                )
                if has_more:
                    continue
                raise last_missing from exc
            _raise("instagram_fetch_failed")
        except (TimeoutError, socket.timeout):
            _raise("instagram_fetch_failed")
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                _raise("instagram_fetch_failed")
            _raise("instagram_fetch_failed")
        except InstagramFastError:
            raise
        except Exception:
            _raise("instagram_fetch_failed")

        saw_response = True
        try:
            if parser_kind == "page":
                return parse_instagram_public_html(html, target)
            return parse_instagram_embed_html(html, target)
        except InstagramFastError as exc:
            # Explicit photo/carousel/rate-limit verdicts are final.
            if exc.code in {
                "playlist_unsupported",
                "instagram_no_video",
                "instagram_rate_limited",
            }:
                raise
            if exc.code == "instagram_blocked":
                saw_removed_or_blocked = True
            if exc.permanent:
                # "Removed" pages from the embed are not trusted as final:
                # the public page is checked next before giving up.
                saw_removed_or_blocked = True
                last_missing = InstagramFastError(
                    "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
                )
                if has_more:
                    continue
                if not saw_removed_or_blocked:
                    raise
                raise
            last_missing = exc
            if has_more:
                continue
            if saw_removed_or_blocked:
                _raise("instagram_unavailable", permanent=True)
            raise

    if saw_response and last_missing is not None:
        if saw_removed_or_blocked and last_missing.code == "instagram_fetch_failed":
            _raise("instagram_unavailable", permanent=True)
        raise last_missing
    if last_missing is not None:
        raise last_missing
    _raise("instagram_fetch_failed")


def fetch_instagram_fast_info(
    url: str,
    *,
    timeout: float = 12.0,
    proxy: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Return a single-format info dict for a public IG post, or None if not IG.

    Raises ``InstagramFastError`` for failures.  Results are cached briefly (by
    shortcode) so starting a download right after analysis does not refetch the
    embed page or hit Instagram twice.
    """
    target = parse_instagram_url(url)
    if target is None:
        if not _is_instagram_share_url(url):
            return None
        target = _resolve_share_target(
            url, timeout=max(2.0, float(timeout)), proxy=proxy
        )
        if target is None:
            _raise("instagram_fetch_failed")
    if use_cache:
        cached = _cache_get(target.code)
        if cached is not None:
            return cached
    info = _fetch_from_embed(target, timeout=max(2.0, float(timeout)), proxy=proxy)
    if use_cache:
        _cache_put(target.code, info)
    return copy.deepcopy(info)


__all__ = [
    "EMBED_USER_AGENT",
    "INSTAGRAM_FAST_FORMAT_ID",
    "INSTAGRAM_REFERER",
    "InstagramFastError",
    "InstagramTarget",
    "clear_instagram_cache",
    "fetch_instagram_fast_info",
    "is_instagram_url",
    "parse_instagram_embed_html",
    "parse_instagram_public_html",
    "parse_instagram_url",
]
