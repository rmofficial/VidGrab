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
import gzip
import html as html_lib
import json
import zlib
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

from .errors import (
    INSTAGRAM_BLOCKED_MESSAGE,
    INSTAGRAM_CAROUSEL_MESSAGE,
    INSTAGRAM_FETCH_FAILED_MESSAGE,
    INSTAGRAM_NO_VIDEO_MESSAGE,
    INSTAGRAM_PRIVATE_MESSAGE,
    INSTAGRAM_RATE_LIMITED_MESSAGE,
    INSTAGRAM_UNAVAILABLE_MESSAGE,
)

# Internal yt-dlp format id for the embed fast path. The frontend never sees
# it; the analyzer only exposes it through the opaque option id. JobManager
# recognises this id so downloads reuse the same direct media URL instead of
# asking yt-dlp to extract Instagram again (which may be gated or slow).
INSTAGRAM_FAST_FORMAT_ID = "vidgrab_ig"
# Extra DASH video/audio formats from the public post's MPD manifest. They let
# the user pick lower qualities (the progressive video_versions URL is only
# the highest muxed MP4) while JobManager still reuses the cached public info.
INSTAGRAM_DASH_FORMAT_PREFIX = "vidgrab_ig_dash_"

EMBED_USER_AGENT = "Mozilla/5.0"
# The regular public post page serves its full logged-out JSON (including the
# multi-resolution VP9/AAC DASH manifest) only to a desktop-browser-like
# request. The minimal UA used for the lightweight embed gets a reduced page.
PUBLIC_PAGE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
)
INSTAGRAM_REFERER = "https://www.instagram.com/"
DOWNLOAD_HEADERS = {
    "User-Agent": EMBED_USER_AGENT,
    "Referer": INSTAGRAM_REFERER,
}
# Instagram appends 28 tracking/access characters to the 11-char shortcode in
# share links for private/followers-only posts. Public share links redirect to
# the plain 11-char canonical shortcode instead.
_PRIVATE_SHARE_CODE_MIN_LENGTH = 29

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
_MAX_HTML_BYTES = 5 * 1024 * 1024
_MAX_JSON_BYTES = 2 * 1024 * 1024
_CACHE_TTL_SECONDS = 240.0
_CACHE_MAX_ENTRIES = 64

# Public, logged-out Instagram web endpoints. These mirror the requests the
# regular public post page makes in an anonymous browser session: no login,
# no cookies from the user, no private account access.
_IG_HOME_URL = "https://www.instagram.com/"
_IG_GRAPHQL_URL = "https://www.instagram.com/api/graphql"
_IG_GRAPHQL_DOC_ID = "27130156389949648"
_IG_GRAPHQL_FRIENDLY_NAME = "PolarisLoggedOutDesktopWWWPostRootContentQuery"
_IG_APP_ID = "936619743392459"
_IG_OEMBED_URL = "https://www.instagram.com/api/v1/oembed/"
_GRAPHQL_SESSION_TTL_SECONDS = 900.0
_LSD_RE = re.compile(
    r'"LSD"\s*,\s*\[\s*\]\s*,\s*\{\s*"token"\s*:\s*"([^"]+)"'
)
_META_LSD_RE = re.compile(
    r'<meta\b[^>]*(?:name|property)=["\']lsd["\'][^>]*content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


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


def is_instagram_fast_format_selector(selector: str) -> bool:
    """True when a yt-dlp selector only references our synthetic IG formats.

    Instagram's fast-path info supplies the progressive ``vidgrab_ig`` format,
    alternate progressive variants and DASH video/audio streams. The catalog
    combines those into selectors such as
    ``vidgrab_ig_dash_<video>+vidgrab_ig_dash_<audio>``. Every part must belong
    to this synthetic namespace so a job can safely reuse the cached public
    info (or fall back to a generic selector if it is unavailable).
    """
    if not isinstance(selector, str):
        return False
    parts = [part.strip() for part in selector.split("+")]
    if not parts or any(not part for part in parts):
        return False
    prefix = INSTAGRAM_FAST_FORMAT_ID + "_"
    return all(
        part == INSTAGRAM_FAST_FORMAT_ID or part.startswith(prefix)
        for part in parts
    )


def _is_private_share_code(code: str) -> bool:
    """True for Instagram's private/followers-only share-link shortcode form.

    Public share links redirect to a normal 11-char shortcode; private share
    links append 28 extra characters to the shortcode (same rule yt-dlp uses).
    """
    return isinstance(code, str) and len(code) >= _PRIVATE_SHARE_CODE_MIN_LENGTH


def _raise(code: str, *, permanent: bool = False) -> InstagramFastError:
    messages = {
        "instagram_unavailable": INSTAGRAM_UNAVAILABLE_MESSAGE,
        "instagram_blocked": INSTAGRAM_BLOCKED_MESSAGE,
        "instagram_no_video": INSTAGRAM_NO_VIDEO_MESSAGE,
        "playlist_unsupported": INSTAGRAM_CAROUSEL_MESSAGE,
        "instagram_rate_limited": INSTAGRAM_RATE_LIMITED_MESSAGE,
        "instagram_fetch_failed": INSTAGRAM_FETCH_FAILED_MESSAGE,
        "instagram_private": INSTAGRAM_PRIVATE_MESSAGE,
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


def _parse_frame_rate(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if "/" in raw:
            numerator, denominator = raw.split("/", 1)
            numerator_f = float(numerator)
            denominator_f = float(denominator)
            if denominator_f <= 0:
                return None
            fps = numerator_f / denominator_f
        else:
            fps = float(raw)
    except (TypeError, ValueError):
        return None
    if fps != fps or fps <= 0 or fps > 240:
        return None
    return round(fps, 3)


def _local_xml_name(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _manifest_video_representations(manifest: Any) -> list[dict[str, Any]]:
    """Parse the public DASH MPD into plain video/audio representation dicts."""
    if not isinstance(manifest, str) or not manifest.strip():
        return []
    if len(manifest) > _MAX_JSON_BYTES:
        return []
    upper = manifest.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return []
    try:
        root = ET.fromstring(manifest)
    except ET.ParseError:
        return []

    reps: list[dict[str, Any]] = []
    for adaptation in root.iter():
        if _local_xml_name(adaptation.tag) != "AdaptationSet":
            continue
        content_type = (adaptation.attrib.get("contentType") or "").strip().lower()
        for rep in list(adaptation):
            if _local_xml_name(rep.tag) != "Representation":
                continue
            mime = (rep.attrib.get("mimeType") or "").strip().lower()
            kind = content_type
            if kind not in {"video", "audio"}:
                if "video" in mime:
                    kind = "video"
                elif "audio" in mime:
                    kind = "audio"
                else:
                    continue
            base_el = next(
                (child for child in list(rep) if _local_xml_name(child.tag) == "BaseURL"),
                None,
            )
            raw_url = (base_el.text or "").strip() if base_el is not None else ""
            url = _safe_http_url(raw_url)
            if not url:
                continue
            reps.append(
                {
                    "kind": kind,
                    "mime": mime,
                    "url": url,
                    "id": (rep.attrib.get("id") or "").strip(),
                    "codecs": (
                        rep.attrib.get("codecs")
                        or adaptation.attrib.get("codecs")
                        or ""
                    ).strip(),
                    "bandwidth": _positive_int(rep.attrib.get("bandwidth")),
                    "size_bytes": _positive_int(rep.attrib.get("FBContentLength"))
                    or _positive_int(rep.attrib.get("contentLength")),
                    "width": _positive_int(rep.attrib.get("width")),
                    "height": _positive_int(rep.attrib.get("height")),
                    "frame_rate": rep.attrib.get("frameRate"),
                    "quality_label": (rep.attrib.get("FBQualityLabel") or "").strip(),
                }
            )
    return reps


def _quality_hint_px(label: Any) -> int | None:
    if not isinstance(label, str):
        return None
    match = re.match(r"^\s*(\d{3,4})p(?:60)?\s*$", label, re.IGNORECASE)
    if not match:
        return None
    value = int(match.group(1))
    if 144 <= value <= 4320:
        return value
    return None


def _manifest_primary_video(
    manifest: Any,
) -> tuple[int, int, str | None] | None:
    """Pick the progressive MP4's real resolution from the DASH ladder.

    Instagram's media metadata (``original_width``/``original_height`` and the
    embed ``dimensions``) describes the upload aspect/size, not the muxed
    progressive transcode, which is capped around 720p. The DASH manifest
    carries the actual rendition sizes/labels; the matching muxed stream is the
    largest video tier with a short side <= 720. If every tier is larger, use
    the smallest one.
    """
    candidates: list[tuple[int, int, int, str | None]] = []
    for rep in _manifest_video_representations(manifest):
        if rep["kind"] != "video":
            continue
        width, height = rep["width"], rep["height"]
        if not width or not height:
            continue
        label = rep["quality_label"] or None
        candidates.append((width, height, _quality_hint_px(label) or min(width, height), label))
    if not candidates:
        return None
    within_cap = [item for item in candidates if min(item[0], item[1]) <= 720]
    pool = within_cap or candidates
    best = max(pool, key=lambda item: (min(item[0], item[1]), item[2], item[0] * item[1]))
    return best[0], best[1], best[3]


def _dash_manifest_formats(
    manifest: Any,
    *,
    primary_width: int | None,
    primary_height: int | None,
    primary_quality_hint: str | None = None,
) -> list[dict[str, Any]]:
    """Parse Instagram's public MPD manifest into yt-dlp format entries.

    Video representations are video-only (H.264 or VP9) and the manifest also
    carries the matching AAC audio representation; ``build_format_catalog``
    pairs them into selectable merged MP4/MKV options. The highest rendition
    is usually already covered by the muxed progressive ``video_url``, so skip
    the matching DASH rendition to keep the fast direct-download option. When
    a manifest reuses the same pixel dimensions for multiple quality tiers
    (e.g. 360p/540p/720p all encoded at 720x1280), keep every tier and expose
    ``FBQualityLabel`` as its quality hint so the catalog stays distinct.
    """
    formats: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    used_ids: set[str] = set()
    primary_hint = (primary_quality_hint or "").strip().lower()
    primary_short = (
        min(primary_width, primary_height)
        if primary_width and primary_height
        else None
    )
    for rep in _manifest_video_representations(manifest):
        url = rep["url"]
        if url in seen_urls:
            continue
        kind = rep["kind"]
        mime = rep["mime"]
        codecs = rep["codecs"]
        bandwidth = rep["bandwidth"]
        size_bytes = rep["size_bytes"]
        scheme = urlsplit(url).scheme.lower() or "https"
        base_id = re.sub(r"[^A-Za-z0-9_-]", "", rep["id"])[:48]
        if not base_id:
            base_id = f"rep{len(formats) + 1}"
        format_id = INSTAGRAM_DASH_FORMAT_PREFIX + base_id
        suffix = 2
        while format_id in used_ids:
            format_id = f"{INSTAGRAM_DASH_FORMAT_PREFIX}{base_id}_{suffix}"
            suffix += 1

        entry: dict[str, Any]
        if kind == "video":
            width = rep["width"]
            height = rep["height"]
            if not width or not height:
                continue
            quality_label = rep["quality_label"]
            hint_px = _quality_hint_px(quality_label)
            if (
                primary_width
                and primary_height
                and width == primary_width
                and height == primary_height
            ):
                # Only skip the one DASH tier that matches the muxed
                # progressive stream, not every tier sharing its pixel size.
                if hint_px is None or primary_short is None:
                    if not primary_hint or not quality_label or (
                        quality_label.strip().lower() == primary_hint
                    ):
                        continue
                elif primary_hint:
                    if quality_label.strip().lower() == primary_hint:
                        continue
                elif hint_px == primary_short:
                    continue
            entry = {
                "format_id": format_id,
                "url": url,
                "ext": "mp4",
                "protocol": scheme,
                "width": width,
                "height": height,
                "vcodec": codecs or "avc1",
                "acodec": "none",
                "http_headers": dict(DOWNLOAD_HEADERS),
            }
            if quality_label:
                entry["quality_hint"] = quality_label
            fps = _parse_frame_rate(rep["frame_rate"])
            if fps:
                entry["fps"] = fps
            if bandwidth:
                entry["tbr"] = round(bandwidth / 1000.0, 3)
        else:
            if "mp4" in mime or codecs.lower().startswith("mp4a"):
                ext = "m4a"
            elif "webm" in mime:
                ext = "webm"
            else:
                ext = "m4a"
            entry = {
                "format_id": format_id,
                "url": url,
                "ext": ext,
                "protocol": scheme,
                "vcodec": "none",
                "acodec": codecs or "mp4a.40.2",
                "http_headers": dict(DOWNLOAD_HEADERS),
            }
            if bandwidth:
                entry["abr"] = round(bandwidth / 1000.0, 3)
        if size_bytes:
            entry["filesize"] = size_bytes
        seen_urls.add(url)
        used_ids.add(format_id)
        formats.append(entry)
    return formats


_MPD_DURATION_RE = re.compile(
    r'mediaPresentationDuration\s*=\s*["\']PT(?:(\d+)H)?(?:(\d+)M)?([\d.]+)S["\']'
)


def _dash_manifest_duration(manifest: Any) -> float | None:
    """Read the video duration from the public MPD manifest (ISO-8601 PT)."""
    if not isinstance(manifest, str) or not manifest.strip():
        return None
    if len(manifest) > _MAX_JSON_BYTES:
        return None
    upper = manifest.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return None
    match = _MPD_DURATION_RE.search(manifest)
    if not match:
        return None
    try:
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = float(match.group(3) or 0)
    except (TypeError, ValueError):
        return None
    duration = hours * 3600 + minutes * 60 + seconds
    if duration <= 0 or duration > 24 * 3600:
        return None
    return round(duration, 3)


def _alternate_progressive_formats(
    media: dict[str, Any],
    *,
    primary_url: str,
    primary_width: int | None,
    primary_height: int | None,
) -> list[dict[str, Any]]:
    versions = media.get("video_versions")
    if isinstance(versions, dict):
        versions = list(versions.values())
    if not isinstance(versions, list):
        return []
    formats: list[dict[str, Any]] = []
    seen_urls = {primary_url}
    for item in versions:
        if not isinstance(item, dict):
            continue
        url = _safe_http_url(item.get("url"))
        width = _positive_int(item.get("width")) or _positive_int(item.get("original_width"))
        height = _positive_int(item.get("height")) or _positive_int(item.get("original_height"))
        if not url or not width or not height or url in seen_urls:
            continue
        if width == primary_width and height == primary_height:
            continue
        seen_urls.add(url)
        ext = str(item.get("ext") or "mp4").strip().lstrip(".").lower() or "mp4"
        entry: dict[str, Any] = {
            "format_id": f"{INSTAGRAM_FAST_FORMAT_ID}_p{len(formats) + 1}_{width}x{height}",
            "url": url,
            "ext": ext,
            "protocol": urlsplit(url).scheme.lower() or "https",
            "width": width,
            "height": height,
            "http_headers": dict(DOWNLOAD_HEADERS),
        }
        size_bytes = _positive_int(item.get("filesize")) or _positive_int(
            item.get("content_length")
        )
        if size_bytes:
            entry["filesize"] = size_bytes
        formats.append(entry)
    return formats


def _build_info(
    target: InstagramTarget,
    media: dict[str, Any],
    *,
    skip_primary_dash: bool = True,
) -> dict[str, Any]:
    video_url = _safe_http_url(media.get("video_url"))
    if not video_url:
        _raise("instagram_fetch_failed")

    dims = media.get("dimensions") if isinstance(media.get("dimensions"), dict) else {}
    width = _positive_int(dims.get("width")) or _positive_int(media.get("original_width")) or _positive_int(media.get("width"))
    height = _positive_int(dims.get("height")) or _positive_int(media.get("original_height")) or _positive_int(media.get("height"))
    duration = (
        _positive_float(media.get("video_duration"))
        or _positive_float(media.get("duration"))
        or _dash_manifest_duration(media.get("video_dash_manifest"))
    )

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
    # Instagram's progressive MP4 is H.264 + AAC; declaring the codecs makes
    # the catalog label it correctly and keeps it the fast-path default.
    format_entry: dict[str, Any] = {
        "format_id": INSTAGRAM_FAST_FORMAT_ID,
        "url": video_url,
        "ext": "mp4",
        "protocol": scheme,
        "vcodec": "avc1.4d401f",
        "acodec": "mp4a.40.2",
        "http_headers": dict(DOWNLOAD_HEADERS),
    }
    if width:
        format_entry["width"] = width
    if height:
        format_entry["height"] = height
    primary_hint = media.get("_primary_quality_hint")
    if isinstance(primary_hint, str) and primary_hint.strip():
        format_entry["quality_hint"] = primary_hint.strip()

    format_entries = [format_entry]
    format_entries.extend(
        _alternate_progressive_formats(
            media,
            primary_url=video_url,
            primary_width=width,
            primary_height=height,
        )
    )
    format_entries.extend(
        _dash_manifest_formats(
            media.get("video_dash_manifest"),
            primary_width=width if skip_primary_dash else None,
            primary_height=height if skip_primary_dash else None,
            primary_quality_hint=primary_hint if skip_primary_dash else None,
        )
    )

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
        "formats": format_entries,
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
            # Embed "removed" shells are unreliable for public posts; keep
            # this non-permanent so the public page/GraphQL/yt-dlp can verify.
            _raise("instagram_unavailable")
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


_SCRIPT_TAG_RE = re.compile(
    r"<script\b([^>]*)>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_JSON_SCRIPT_ATTR_RE = re.compile(
    r"(?:type\s*=\s*[\"']application/json[\"']|\bdata-sjs\b)",
    re.IGNORECASE,
)


def _iter_json_script_payloads(html: str):
    # The regular desktop post page embeds its full media object (including
    # ``video_dash_manifest``) in data-sjs / application/json script tags.
    # Match once per tag so large payloads are not JSON-decoded twice.
    for match in _SCRIPT_TAG_RE.finditer(html):
        if not _JSON_SCRIPT_ATTR_RE.search(match.group(1)):
            continue
        raw = match.group(2).strip()
        if not raw or len(raw) > _MAX_JSON_BYTES:
            continue
        if raw[0] not in "{[":
            continue
        try:
            yield json.loads(raw)
        except (TypeError, ValueError):
            continue


def _media_code(media: dict[str, Any]) -> str:
    return str(media.get("code") or media.get("shortcode") or "")


def _public_media_score(media: dict[str, Any], code: str) -> int:
    if _media_code(media) != code:
        return -1
    score = 0
    versions = media.get("video_versions")
    if isinstance(versions, (list, dict)) and versions:
        score += 20
    if _safe_http_url(media.get("video_url")):
        score += 20
    if media.get("media_type") is not None:
        score += 5
    if media.get("is_video") is True:
        score += 4
    if media.get("__typename") or media.get("__isXIGPolarisMedia"):
        score += 3
    if media.get("original_width") or media.get("original_height"):
        score += 2
    if isinstance(media.get("user"), dict) or isinstance(media.get("owner"), dict):
        score += 2
    if media.get("caption") or media.get("accessibility_caption"):
        score += 2
    if media.get("edge_media_to_caption"):
        score += 1
    if media.get("display_uri") or media.get("display_url"):
        score += 1
    return score


def _find_media_in_payload(payload: Any, code: str) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_score = 0

    def walk(node: Any) -> None:
        nonlocal best, best_score
        if isinstance(node, dict):
            if _media_code(node) == code:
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

    walk(payload)
    return best


def _find_public_page_media(html: str, target: InstagramTarget) -> dict[str, Any] | None:
    if not isinstance(html, str) or not html:
        return None
    best: dict[str, Any] | None = None
    best_score = 0
    for payload in _iter_json_script_payloads(html):
        media = _find_media_in_payload(payload, target.code)
        if media is not None:
            score = _public_media_score(media, target.code)
            if score > best_score:
                best_score = score
                best = media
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
    direct = _safe_http_url(media.get("display_uri")) or _safe_http_url(
        media.get("display_url")
    )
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
    media: dict[str, Any],
    target: InstagramTarget,
    *,
    skip_primary_dash: bool = True,
) -> dict[str, Any]:
    media_type = _positive_int(media.get("media_type"))
    typename = str(media.get("__typename") or media.get("__isXIGPolarisMedia") or "")
    product_type = str(media.get("product_type") or "")
    carousel_count = _positive_int(media.get("carousel_media_count"))
    carousel_media = media.get("carousel_media")
    carousel_children = media.get("edge_sidecar_to_children")
    has_carousel_children = isinstance(carousel_children, dict) and bool(
        carousel_children.get("edges")
    )
    if (
        media_type == 8
        or carousel_count is not None
        or "Carousel" in typename
        or "Sidecar" in typename
        or product_type in {"carousel_container", "carousel"}
        or (isinstance(carousel_media, list) and len(carousel_media) > 0)
        or has_carousel_children
    ):
        _raise("playlist_unsupported", permanent=True)

    selected = _select_video_version(media.get("video_versions"))
    direct_video_url = _safe_http_url(media.get("video_url"))
    if (
        media_type == 1
        or "ImageMedia" in typename
        or typename == "GraphImage"
        or (
            media.get("is_video") is False
            and selected is None
            and not direct_video_url
        )
    ):
        _raise("instagram_no_video", permanent=True)

    if selected is not None:
        video_url, version_width, version_height = selected
    elif direct_video_url:
        video_url, version_width, version_height = direct_video_url, None, None
    else:
        # A post the page recognizes as video without a playable progressive
        # URL is usually a transient/gated response; let yt-dlp try too.
        _raise("instagram_fetch_failed")

    dims = media.get("dimensions") if isinstance(media.get("dimensions"), dict) else {}
    manifest_primary = _manifest_primary_video(media.get("video_dash_manifest"))
    primary_hint: str | None = None
    if version_width and version_height:
        width, height = version_width, version_height
    elif manifest_primary is not None:
        width, height, primary_hint = manifest_primary
    else:
        width = (
            _positive_int(media.get("original_width"))
            or _positive_int(dims.get("width"))
            or _positive_int(media.get("width"))
        )
        height = (
            _positive_int(media.get("original_height"))
            or _positive_int(dims.get("height"))
            or _positive_int(media.get("height"))
        )
    raw_owner = media.get("user") if isinstance(media.get("user"), dict) else media.get("owner")
    raw_owner = raw_owner if isinstance(raw_owner, dict) else {}
    owner: dict[str, Any] = {}
    username = _clean_single_line(raw_owner.get("username"))
    if username:
        owner["username"] = username
    full_name = _clean_single_line(raw_owner.get("full_name"))
    if full_name:
        owner["full_name"] = full_name
    owner_id = _clean_single_line(raw_owner.get("pk") or raw_owner.get("id"))
    if owner_id:
        owner["id"] = owner_id

    media_info = dict(media)
    media_info["video_url"] = video_url
    media_info["dimensions"] = {"width": width, "height": height}
    if primary_hint:
        media_info["_primary_quality_hint"] = primary_hint
    if owner:
        media_info["owner"] = owner
    display_url = _display_uri_from_public_media(media)
    if display_url:
        media_info["display_url"] = display_url
        media_info["thumbnail_src"] = display_url
    if not media_info.get("caption") and media_info.get("accessibility_caption"):
        media_info["caption"] = media_info.get("accessibility_caption")
    duration = _positive_float(media.get("video_duration")) or _positive_float(
        media.get("duration")
    )
    if duration:
        media_info["video_duration"] = duration
    return _build_info(target, media_info, skip_primary_dash=skip_primary_dash)


def parse_instagram_public_html(
    html: str,
    target: InstagramTarget,
    *,
    skip_primary_dash: bool = True,
) -> dict[str, Any]:
    """Extract a public video from the regular post/reel page HTML.

    Public Instagram pages embed a JSON data payload containing a media object
    (``video_versions`` or ``video_url``, dimensions, owner, caption) even when
    the embed widget says the post was removed or copyright-blocked. The JSON
    payload is parsed before generic removed/rate-limit text so harmless
    boilerplate in the page shell cannot hide a valid video.
    """
    context = _load_context(html) if isinstance(html, str) else None
    if context is not None:
        return parse_instagram_embed_html(html, target)
    if not isinstance(html, str) or not html:
        _raise("instagram_fetch_failed")

    page_media = _find_public_page_media(html, target)
    if page_media is not None:
        return _parse_public_page_media(
            page_media, target, skip_primary_dash=skip_primary_dash
        )

    lower = html.lower()
    if any(needle in lower for needle in _RATE_LIMIT_NEEDLES):
        _raise("instagram_rate_limited")
    if any(needle in lower for needle in _REMOVED_NEEDLES):
        _raise("instagram_unavailable")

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
_graphql_session_lock = threading.Lock()
_graphql_session: dict[str, Any] | None = None


def clear_instagram_cache() -> None:
    global _graphql_session
    with _cache_lock:
        _cache.clear()
    with _graphql_session_lock:
        _graphql_session = None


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


def _decode_html_body(raw: Any, headers: Any) -> str:
    """Decode an HTTP body, transparently handling gzip/deflate responses."""
    if not isinstance(raw, bytes):
        return str(raw or "")
    encoding = ""
    if headers is not None:
        try:
            encoding = str(headers.get("Content-Encoding") or "").strip().lower()
        except Exception:
            encoding = ""
    if encoding in {"gzip", "x-gzip"}:
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    elif encoding == "deflate":
        try:
            raw = zlib.decompress(raw)
        except Exception:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                pass
    if len(raw) > _MAX_HTML_BYTES:
        raw = raw[:_MAX_HTML_BYTES]
    return raw.decode("utf-8", "replace")


def _fetch_embed_html(
    url: str,
    *,
    timeout: float,
    proxy: str | None,
    public_page: bool = False,
) -> tuple[str, str]:
    headers = {
        "User-Agent": EMBED_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Referer": INSTAGRAM_REFERER,
    }
    if public_page:
        # The full desktop page response includes every DASH quality tier.
        # Gzip cuts the ~750 KB HTML to ~160 KB, which is dramatically faster
        # and more reliable on mobile networks.
        headers = {
            "User-Agent": PUBLIC_PAGE_USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "en-us,en;q=0.5",
            "Accept-Encoding": "gzip, deflate",
            "Referer": INSTAGRAM_REFERER,
            "Sec-Fetch-Mode": "navigate",
        }
    request = urllib.request.Request(
        url,
        headers=headers,
        method="GET",
    )
    with _open_url(request, timeout=timeout, proxy=proxy) as response:
        status = int(getattr(response, "status", 200) or 200)
        final_url = str(response.geturl() if hasattr(response, "geturl") else url)
        response_headers = getattr(response, "headers", None)
        raw = response.read(_MAX_HTML_BYTES)
    if status != 200:
        _raise("instagram_fetch_failed")
    if "/accounts/login" in final_url or "/challenge/" in final_url:
        _raise("instagram_fetch_failed")
    html = _decode_html_body(raw, response_headers)
    return html, final_url


def _resolve_share_target(
    url: str,
    *,
    timeout: float,
    proxy: str | None,
) -> InstagramTarget | None:
    """Follow an Instagram ``/share/...`` redirect to its canonical post URL.

    A lightweight HEAD redirect is enough on the normal path (the share URL
    redirects to ``/reel/<code>/``); if HEAD does not expose a canonical post
    URL, fall back to a single GET and read any canonical link in the body.
    """
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": EMBED_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate",
                "Referer": INSTAGRAM_REFERER,
            },
            method=method,
        )
        try:
            with _open_url(request, timeout=timeout, proxy=proxy) as response:
                final_url = str(
                    response.geturl() if hasattr(response, "geturl") else url
                )
                target = parse_instagram_url(final_url)
                if target is not None:
                    return target
                response_headers = getattr(response, "headers", None)
                raw = response.read(_MAX_HTML_BYTES)
            html = _decode_html_body(raw, response_headers)
            target = _canonical_from_public_html(html)
            if target is not None:
                return target
        except urllib.error.HTTPError as exc:
            body = _http_error_body(exc)
            lower_body = body.lower()
            if exc.code == 429 or any(
                needle in lower_body for needle in _RATE_LIMIT_NEEDLES
            ):
                _raise("instagram_rate_limited")
            if method == "HEAD" and exc.code in {400, 403, 405, 501}:
                continue
            return None
        except (TimeoutError, socket.timeout):
            if method == "HEAD":
                continue
            _raise("instagram_fetch_failed")
        except urllib.error.URLError:
            if method == "HEAD":
                continue
            _raise("instagram_fetch_failed")
        except InstagramFastError:
            raise
        except Exception:
            if method == "HEAD":
                continue
            return None
    return None


def _cookie_pairs_from_response(response: Any) -> dict[str, str]:
    cookies: dict[str, str] = {}
    headers = getattr(response, "headers", None)
    values: list[str] = []
    if headers is not None:
        get_all = getattr(headers, "get_all", None)
        if callable(get_all):
            values = list(get_all("Set-Cookie") or [])
        elif hasattr(headers, "getheaders"):
            values = [
                value
                for key, value in headers.getheaders()
                if str(key).lower() == "set-cookie"
            ]
    for value in values:
        first = str(value).split(";", 1)[0]
        if "=" in first:
            name, cookie_value = first.split("=", 1)
            name = name.strip()
            if name:
                cookies[name] = cookie_value.strip()
    return cookies


def _fetch_graphql_session(
    *, timeout: float, proxy: str | None
) -> dict[str, Any]:
    global _graphql_session
    now = time.time()
    with _graphql_session_lock:
        if _graphql_session is not None and _graphql_session["expires_at"] > now:
            return _graphql_session
        request = urllib.request.Request(
            _IG_HOME_URL,
            headers={
                "User-Agent": EMBED_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate",
            },
            method="GET",
        )
        try:
            with _open_url(request, timeout=timeout, proxy=proxy) as response:
                cookies = _cookie_pairs_from_response(response)
                response_headers = getattr(response, "headers", None)
                raw = response.read(min(_MAX_HTML_BYTES, 1_000_000))
        except urllib.error.HTTPError as exc:
            body = _http_error_body(exc)
            lower_body = body.lower()
            if exc.code == 429 or any(
                needle in lower_body for needle in _RATE_LIMIT_NEEDLES
            ):
                _raise("instagram_rate_limited")
            _raise("instagram_fetch_failed")
        except (TimeoutError, socket.timeout):
            _raise("instagram_fetch_failed")
        except urllib.error.URLError:
            _raise("instagram_fetch_failed")
        except InstagramFastError:
            raise
        except Exception:
            _raise("instagram_fetch_failed")

        html = _decode_html_body(raw, response_headers)
        csrf = cookies.get("csrftoken")
        if not csrf:
            import secrets

            csrf = secrets.token_hex(16)
            cookies["csrftoken"] = csrf
        match = _LSD_RE.search(html) or _META_LSD_RE.search(html)
        lsd = match.group(1) if match else ""
        if not lsd:
            _raise("instagram_fetch_failed")
        cookie_header = "; ".join(f"{name}={value}" for name, value in cookies.items())
        _graphql_session = {
            "cookies": cookie_header,
            "csrf": csrf,
            "lsd": lsd,
            "expires_at": now + _GRAPHQL_SESSION_TTL_SECONDS,
        }
        return _graphql_session


def _invalidate_graphql_session() -> None:
    global _graphql_session
    with _graphql_session_lock:
        _graphql_session = None


def _media_id_from_code(code: str) -> str:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    value = 0
    for char in code:
        index = alphabet.find(char)
        if index < 0:
            _raise("instagram_fetch_failed")
        value = value * 64 + index
    if value <= 0:
        _raise("instagram_fetch_failed")
    return str(value)


def _fetch_graphql_media(
    target: InstagramTarget,
    *,
    timeout: float,
    proxy: str | None,
) -> dict[str, Any] | None:
    """Fetch the public media object via Instagram's logged-out web GraphQL.

    This is the same public ``PolarisLoggedOutDesktopWWWPostRootContentQuery``
    used by regular post pages in an anonymous browser session. It returns the
    media object (including ``video_versions``) even when the lightweight
    embed widget wrongly reports a public reel as removed/copyright-blocked.
    Returns ``None`` when a valid response says the media does not exist.
    """
    media_id = _media_id_from_code(target.code)
    last_error: InstagramFastError | None = None
    for attempt in range(2):
        session = _fetch_graphql_session(timeout=timeout, proxy=proxy)
        variables = json.dumps({"media_id": media_id}, separators=(",", ":"))
        body = urlencode(
            {
                "lsd": session["lsd"],
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": _IG_GRAPHQL_FRIENDLY_NAME,
                "server_timestamps": "true",
                "variables": variables,
                "doc_id": _IG_GRAPHQL_DOC_ID,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            _IG_GRAPHQL_URL,
            data=body,
            headers={
                "User-Agent": EMBED_USER_AGENT,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "identity",
                "Content-Type": "application/x-www-form-urlencoded",
                "X-FB-Friendly-Name": _IG_GRAPHQL_FRIENDLY_NAME,
                "X-CSRFToken": session["csrf"],
                "X-FB-LSD": session["lsd"],
                "X-IG-App-ID": _IG_APP_ID,
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "https://www.instagram.com",
                "Referer": target.canonical_url,
                "Cookie": session["cookies"],
            },
            method="POST",
        )
        try:
            with _open_url(request, timeout=timeout, proxy=proxy) as response:
                raw = response.read(_MAX_JSON_BYTES)
        except urllib.error.HTTPError as exc:
            error_body = _http_error_body(exc)
            lower_body = error_body.lower()
            if exc.code == 429 or any(
                needle in lower_body for needle in _RATE_LIMIT_NEEDLES
            ):
                _raise("instagram_rate_limited")
            if exc.code in {400, 401, 403} and attempt == 0:
                _invalidate_graphql_session()
                last_error = InstagramFastError(
                    "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
                )
                continue
            _raise("instagram_fetch_failed")
        except (TimeoutError, socket.timeout):
            _raise("instagram_fetch_failed")
        except urllib.error.URLError:
            _raise("instagram_fetch_failed")
        except InstagramFastError:
            raise
        except Exception:
            _raise("instagram_fetch_failed")

        if isinstance(raw, bytes):
            raw_text = raw.decode("utf-8", "replace")
        else:
            raw_text = str(raw)
        try:
            payload = json.loads(raw_text)
        except (TypeError, ValueError):
            if attempt == 0:
                _invalidate_graphql_session()
                last_error = InstagramFastError(
                    "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
                )
                continue
            _raise("instagram_fetch_failed")
        if not isinstance(payload, dict):
            _raise("instagram_fetch_failed")
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            error_text = json.dumps(errors).lower()
            if any(needle in error_text for needle in _RATE_LIMIT_NEEDLES):
                _raise("instagram_rate_limited")
            if attempt == 0 and "data" not in payload:
                _invalidate_graphql_session()
                last_error = InstagramFastError(
                    "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
                )
                continue
            if "data" not in payload:
                _raise("instagram_fetch_failed")
        data = payload.get("data")
        if not isinstance(data, dict):
            _raise("instagram_fetch_failed")
        polaris = data.get("xig_polaris_media")
        if isinstance(polaris, dict):
            direct = polaris.get("if_not_gated_logged_out")
            if isinstance(direct, dict) and _media_code(direct) in {"", target.code}:
                return direct
        media = _find_media_in_payload(data, target.code)
        return media
    if last_error is not None:
        raise last_error
    _raise("instagram_fetch_failed")


def _fetch_oembed_exists(
    target: InstagramTarget,
    *,
    timeout: float,
    proxy: str | None,
) -> bool | None:
    """Confirm whether the public oEmbed endpoint knows the post.

    Returns True for a live public post, False for an explicit 400/404, and
    None when the check itself is inconclusive (rate limit/network/shape).
    """
    api_url = _IG_OEMBED_URL + "?" + urlencode(
        {"url": target.canonical_url, "maxwidth": "540", "hidecaption": "0"}
    )
    request = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": EMBED_USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": INSTAGRAM_REFERER,
        },
        method="GET",
    )
    try:
        with _open_url(request, timeout=timeout, proxy=proxy) as response:
            status = int(getattr(response, "status", 200) or 200)
            raw = response.read(512 * 1024)
        if status != 200:
            return None
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        data = json.loads(text)
        if isinstance(data, dict) and (
            data.get("media_id")
            or data.get("thumbnail_url")
            or data.get("author_name")
            or data.get("title")
        ):
            return True
        return None
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 404}:
            return False
        return None
    except Exception:
        return None


_INFO_METADATA_KEYS = (
    "title",
    "description",
    "duration",
    "uploader",
    "channel",
    "uploader_id",
    "thumbnail",
    "view_count",
    "upload_date",
)


def _has_value(value: Any) -> bool:
    return value not in (None, "", [], {})


def _merge_public_info(
    base_info: dict[str, Any], enriched_info: dict[str, Any]
) -> dict[str, Any]:
    """Merge richer public formats on top of the embed's viewer metadata.

    The public page manifest has every DASH quality tier, while the embed has
    the accurate progressive MP4 dimensions and rendered caption/duration. The
    enriched primary progressive format inherits those dimensions and a DASH
    video copy at the same resolution is dropped so the direct H.264 MP4 stays
    the preferred fast download at that quality.
    """
    if not isinstance(base_info, dict) or not isinstance(base_info.get("formats"), list) or not base_info["formats"]:
        return copy.deepcopy(enriched_info)
    if not isinstance(enriched_info, dict) or not isinstance(enriched_info.get("formats"), list) or not enriched_info["formats"]:
        return copy.deepcopy(base_info)

    merged = copy.deepcopy(enriched_info)
    for key in _INFO_METADATA_KEYS:
        value = base_info.get(key)
        if _has_value(value):
            merged[key] = copy.deepcopy(value)
    for key in ("id", "webpage_url", "original_url"):
        if _has_value(base_info.get(key)):
            merged[key] = copy.deepcopy(base_info[key])

    base_primary = next(
        (
            fmt
            for fmt in base_info["formats"]
            if isinstance(fmt, dict)
            and fmt.get("format_id") == INSTAGRAM_FAST_FORMAT_ID
        ),
        None,
    )
    formats = copy.deepcopy(enriched_info["formats"])
    primary_width = primary_height = None
    primary_hint = ""
    for fmt in formats:
        if isinstance(fmt, dict) and fmt.get("format_id") == INSTAGRAM_FAST_FORMAT_ID:
            if base_primary is not None:
                # Prefer manifest-derived progressive dimensions. Only fill
                # gaps (e.g. a legacy page without dimensions/codecs) from
                # the embed copy.
                for key in ("width", "height"):
                    if not _positive_int(fmt.get(key)):
                        value = _positive_int(base_primary.get(key))
                        if value:
                            fmt[key] = value
                for key in ("vcodec", "acodec"):
                    if not _has_value(fmt.get(key)) and _has_value(base_primary.get(key)):
                        fmt[key] = base_primary[key]
                if not _has_value(fmt.get("quality_hint")) and _has_value(
                    base_primary.get("quality_hint")
                ):
                    fmt["quality_hint"] = base_primary["quality_hint"]
            primary_width = _positive_int(fmt.get("width"))
            primary_height = _positive_int(fmt.get("height"))
            primary_hint = str(fmt.get("quality_hint") or "").strip().lower()
            break

    filtered: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()

    def add_format(fmt: Any) -> None:
        if not isinstance(fmt, dict):
            return
        fmt_id = str(fmt.get("format_id") or "")
        url = fmt.get("url")
        if fmt_id and fmt_id in seen_ids:
            return
        if isinstance(url, str) and url and url in seen_urls:
            return
        if (
            fmt_id.startswith(INSTAGRAM_DASH_FORMAT_PREFIX)
            and str(fmt.get("vcodec") or "").strip().lower() != "none"
            and primary_width
            and primary_height
            and _positive_int(fmt.get("width")) == primary_width
            and _positive_int(fmt.get("height")) == primary_height
        ):
            rep_hint = str(fmt.get("quality_hint") or "").strip().lower()
            # Skip only the DASH copy of the muxed stream itself; tiers that
            # share pixel dimensions but have a distinct FBQualityLabel stay.
            if not rep_hint or not primary_hint or rep_hint == primary_hint:
                return
        if fmt_id:
            seen_ids.add(fmt_id)
        if isinstance(url, str) and url:
            seen_urls.add(url)
        filtered.append(fmt)

    for fmt in formats:
        add_format(fmt)
    # Keep any alternate progressive variants known only from the embed.
    for fmt in base_info["formats"]:
        if isinstance(fmt, dict) and fmt.get("format_id") == INSTAGRAM_FAST_FORMAT_ID:
            continue
        add_format(copy.deepcopy(fmt))

    if not filtered:
        return copy.deepcopy(base_info)
    merged["formats"] = filtered
    return merged


def _enrich_with_public_graphql(
    info: dict[str, Any],
    target: InstagramTarget,
    *,
    timeout: float,
    proxy: str | None,
) -> dict[str, Any]:
    """Add a public DASH quality ladder when the page response was reduced.

    Best-effort: any failure keeps the embed result untouched.
    """
    try:
        media = _fetch_graphql_media(target, timeout=timeout, proxy=proxy)
        if not isinstance(media, dict):
            return info
        enriched = _parse_public_page_media(media, target)
    except InstagramFastError:
        return info
    except Exception:
        return info
    if not isinstance(enriched, dict):
        return info
    return _merge_public_info(info, enriched)


def _run_html_stage(
    url: str,
    target: InstagramTarget,
    parser_kind: str,
    *,
    timeout: float,
    proxy: str | None,
    public_page: bool,
) -> dict[str, Any]:
    """Fetch and parse one public HTML page without raising soft errors."""
    result: dict[str, Any] = {
        "info": None,
        "soft": [],
        "definitive": None,
        "removed_hint": False,
        "rate_limited": False,
        "fatal": None,
    }
    try:
        html, _final_url = _fetch_embed_html(
            url, timeout=timeout, proxy=proxy, public_page=public_page
        )
    except urllib.error.HTTPError as exc:
        body = _http_error_body(exc)
        lower_body = body.lower()
        if exc.code == 429 or any(
            needle in lower_body for needle in _RATE_LIMIT_NEEDLES
        ):
            result["rate_limited"] = True
            result["fatal"] = InstagramFastError(
                "instagram_rate_limited", INSTAGRAM_RATE_LIMITED_MESSAGE
            )
        elif exc.code in {400, 404}:
            result["removed_hint"] = True
        else:
            result["soft"].append(
                InstagramFastError(
                    "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
                )
            )
        return result
    except (TimeoutError, socket.timeout, urllib.error.URLError):
        result["fatal"] = InstagramFastError(
            "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
        )
        return result
    except InstagramFastError as exc:
        if exc.code == "instagram_rate_limited":
            result["rate_limited"] = True
            result["fatal"] = exc
        else:
            result["soft"].append(exc)
        return result
    except Exception:
        result["soft"].append(
            InstagramFastError(
                "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
            )
        )
        return result

    try:
        if parser_kind == "page":
            info = parse_instagram_public_html(
                html, target, skip_primary_dash=True
            )
        else:
            info = parse_instagram_embed_html(html, target)
    except InstagramFastError as exc:
        if exc.code == "instagram_rate_limited":
            result["rate_limited"] = True
            result["fatal"] = exc
        elif exc.code in {"playlist_unsupported", "instagram_no_video"}:
            result["definitive"] = exc
        else:
            result["soft"].append(exc)
        return result
    result["info"] = info
    return result


def _fetch_from_embed(
    target: InstagramTarget,
    *,
    timeout: float,
    proxy: str | None,
) -> dict[str, Any]:
    """Resolve a public Instagram video using layered public-only fallbacks.

    1. Captioned embed (viewer metadata) and the regular public desktop page
       (full multi-resolution DASH manifest) are fetched concurrently.
    2. Anonymous logged-out web GraphQL public post query.
    3. Alternate embed path (``/p/`` vs ``/reel/``).
    4. Public oEmbed existence check before reporting an error.

    Removed/blocked verdicts from any single HTML shell are never trusted as
    final on their own; only an explicit oEmbed 404 confirms removal. Private
    share links (shortcode + 28 extra characters) fail fast with a clear
    private/followers-only message.
    """
    kinds = target.embed_kinds
    primary_kind = kinds[0]
    alternate_kind = kinds[1] if len(kinds) > 1 else None

    soft_error: InstagramFastError | None = None
    definitive_error: InstagramFastError | None = None
    saw_removed_hint = False

    def absorb(result: dict[str, Any], *, prefer_definitive: bool = False) -> None:
        nonlocal soft_error, definitive_error, saw_removed_hint
        if result.get("removed_hint"):
            saw_removed_hint = True
        for exc in result.get("soft") or []:
            if exc.code in {"instagram_unavailable", "instagram_blocked"}:
                saw_removed_hint = True
            if soft_error is None or (
                exc.code == "instagram_blocked" and soft_error.code != "instagram_blocked"
            ):
                soft_error = exc
        definitive = result.get("definitive")
        if definitive is not None and (definitive_error is None or prefer_definitive):
            definitive_error = definitive

    embed_url = f"https://www.instagram.com/{primary_kind}/{target.code}/embed/captioned/"
    page_url = f"https://www.instagram.com/{primary_kind}/{target.code}/"
    # Both public HTML layers are fetched concurrently with a bounded timeout
    # so a slow/gated one never drags the whole analysis to the socket limit.
    html_timeout = min(float(timeout), 5.0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        embed_future = pool.submit(
            _run_html_stage,
            embed_url,
            target,
            "embed",
            timeout=html_timeout,
            proxy=proxy,
            public_page=False,
        )
        page_future = pool.submit(
            _run_html_stage,
            page_url,
            target,
            "page",
            timeout=html_timeout,
            proxy=proxy,
            public_page=True,
        )
        embed_result = embed_future.result()
        page_result = page_future.result()

    absorb(embed_result)
    absorb(page_result, prefer_definitive=True)
    embed_info = embed_result.get("info")
    page_info = page_result.get("info")

    if embed_info is not None and page_info is not None:
        return _merge_public_info(embed_info, page_info)
    if page_info is not None:
        return page_info
    if embed_info is not None:
        return _enrich_with_public_graphql(
            embed_info,
            target,
            timeout=min(float(timeout), 5.0),
            proxy=proxy,
        )

    if embed_result.get("rate_limited") or page_result.get("rate_limited"):
        _raise("instagram_rate_limited")
    if _is_private_share_code(target.code):
        _raise("instagram_private", permanent=True)
    if page_result.get("definitive") is not None:
        raise page_result["definitive"]
    fatal = embed_result.get("fatal") or page_result.get("fatal")
    if fatal is not None:
        raise fatal

    # Anonymous logged-out GraphQL fallback and the alternate embed path
    # (/p/ vs /reel/) run concurrently. Both are bounded so a removed or
    # restricted post fails clearly much faster than a long serial chain.
    fallback_timeout = min(float(timeout), 4.0)
    graphql_media: dict[str, Any] | None = None
    graphql_exc: InstagramFastError | None = None
    alt_result: dict[str, Any] | None = None
    with ThreadPoolExecutor(max_workers=2 if alternate_kind and alternate_kind != primary_kind else 1) as pool:
        graphql_future = pool.submit(
            _fetch_graphql_media,
            target,
            timeout=fallback_timeout,
            proxy=proxy,
        )
        alt_future = None
        if alternate_kind and alternate_kind != primary_kind:
            alt_url = (
                f"https://www.instagram.com/{alternate_kind}/{target.code}/"
                "embed/captioned/"
            )
            alt_future = pool.submit(
                _run_html_stage,
                alt_url,
                target,
                "embed",
                timeout=fallback_timeout,
                proxy=proxy,
                public_page=False,
            )
        try:
            graphql_media = graphql_future.result()
        except InstagramFastError as exc:
            graphql_exc = exc
        except Exception:
            graphql_exc = InstagramFastError(
                "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
            )
        if alt_future is not None:
            alt_result = alt_future.result()

    if graphql_exc is not None:
        if graphql_exc.code == "instagram_rate_limited":
            raise graphql_exc
        if graphql_exc.code == "instagram_fetch_failed":
            absorb({"soft": [graphql_exc]})
        else:
            raise graphql_exc

    graphql_info: dict[str, Any] | None = None
    if isinstance(graphql_media, dict):
        try:
            graphql_info = _parse_public_page_media(graphql_media, target)
        except InstagramFastError as exc:
            if exc.code == "instagram_rate_limited":
                raise
            if exc.code in {"playlist_unsupported", "instagram_no_video"}:
                raise
            absorb({"soft": [exc]})

    alt_info = alt_result.get("info") if alt_result is not None else None
    if alt_info is not None and graphql_info is not None:
        return _merge_public_info(alt_info, graphql_info)
    if graphql_info is not None:
        return graphql_info
    if alt_info is not None:
        return alt_info
    if alt_result is not None:
        if alt_result.get("rate_limited"):
            _raise("instagram_rate_limited")
        if alt_result.get("fatal") is not None:
            raise alt_result["fatal"]
        absorb(alt_result)

    # Public oEmbed existence check. A 200 here proves the post exists, so
    # never tell the user it was removed; a 400/404 is an explicit removal.
    oembed_exists = _fetch_oembed_exists(target, timeout=fallback_timeout, proxy=proxy)
    if oembed_exists is True:
        if definitive_error is not None:
            raise definitive_error
        raise InstagramFastError(
            "instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE
        )
    if oembed_exists is False:
        _raise("instagram_unavailable")
    if definitive_error is not None:
        raise definitive_error
    if soft_error is not None and soft_error.code == "instagram_rate_limited":
        raise soft_error
    # A missing GraphQL media object, login-gated HTML shell or removed/blocked
    # boilerplate is not enough to claim a public post was deleted. Only an
    # explicit public oEmbed 400/404 confirms removal; everything else stays
    # transient so the analyzer can let yt-dlp try next.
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
    if _is_private_share_code(target.code):
        _raise("instagram_private", permanent=True)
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
    "INSTAGRAM_DASH_FORMAT_PREFIX",
    "INSTAGRAM_FAST_FORMAT_ID",
    "INSTAGRAM_REFERER",
    "InstagramFastError",
    "InstagramTarget",
    "clear_instagram_cache",
    "fetch_instagram_fast_info",
    "is_instagram_fast_format_selector",
    "is_instagram_url",
    "parse_instagram_embed_html",
    "parse_instagram_public_html",
    "parse_instagram_url",
]
