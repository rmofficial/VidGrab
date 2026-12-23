"""Fast, public-only PornHub metadata extraction.

yt-dlp's PornHub extractor forces ``www.<domain>`` even when the user pasted
a working regional host such as ``fr.pornhub.org``. On many mobile networks
``www`` is blocked or returns 403 while the regional host works, so analysis
failed with a generic "platform refused" error.

This module fetches the public video page from the regional host itself, reads
the server-rendered ``flashvars`` metadata, resolves the signed progressive
MP4 URLs through the site's public ``/video/get_media`` endpoint, and returns
a yt-dlp-compatible multi-format info dict.  No login, paid content, DRM or
private API is used.
"""

from __future__ import annotations

import copy
import html as html_lib
import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit

from .errors import (
    PORNHUB_BLOCKED_MESSAGE,
    PORNHUB_FETCH_FAILED_MESSAGE,
    PORNHUB_GEO_MESSAGE,
    PORNHUB_UNAVAILABLE_MESSAGE,
)
from .formatting import clean_text

logger = logging.getLogger("vidgrab.pornhub")

# Internal yt-dlp format id prefix for the regional-host fast path. The
# frontend only sees opaque option ids; JobManager recognises this prefix so
# downloads resolve fresh signed URLs instead of re-running yt-dlp's extractor.
PORNHUB_FAST_FORMAT_PREFIX = "vidgrab_ph_"

PORNHUB_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
PORNHUB_COOKIES = (
    "age_verified=1; accessAgeDisclaimerPH=1; "
    "accessAgeDisclaimerUK=1; accessPH=1"
)

_DOMAINS = ("pornhub.com", "pornhub.net", "pornhub.org")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,80}$")
_FLASHVARS_RE = re.compile(r"var\s+flashvars_\d+\s*=\s*(\{.+?\});", re.S)
_LD_JSON_RE = re.compile(
    r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.I | re.S
)
_H1_RE = re.compile(r'<h1[^>]*class=["\'][^"\']*\btitle\b[^"\']*["\'][^>]*>(.*?)</h1>', re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")

_REMOVED_NEEDLES = (
    "this video has been removed",
    "video has been removed",
    "video you are looking for",
    "video has been deleted",
    "this video is unavailable",
    "this content is unavailable",
    "removed due to",
    "has been flagged for review",
)
_GEO_NEEDLES = (
    "geoblocked",
    "not available in your country",
    "unavailable in your country",
)
_BLOCK_NEEDLES = (
    "just a moment",
    "cf-chl",
    "captcha",
    "access denied",
    "attention required",
    "checking your browser",
    "verify you are human",
)

_MAX_HTML_BYTES = 4 * 1024 * 1024
_MAX_JSON_BYTES = 1024 * 1024
_MAX_PLAYLIST_BYTES = 512 * 1024
_CACHE_TTL_SECONDS = 120.0
_CACHE_MAX_ENTRIES = 32


@dataclass(frozen=True)
class PornhubTarget:
    video_id: str
    host: str
    domain: str
    page_url: str


class PornhubFastError(Exception):
    """A specific, user-actionable PornHub fast-path failure."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        permanent: bool = False,
        transient: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.permanent = permanent
        # Connectivity / temporary server failures are worth retrying from the
        # download job loop; parse or content failures are not.
        self.transient = transient and not permanent


def _raise(
    code: str, *, permanent: bool = False, transient: bool = False
) -> None:
    messages = {
        "pornhub_unavailable": PORNHUB_UNAVAILABLE_MESSAGE,
        "pornhub_blocked": PORNHUB_BLOCKED_MESSAGE,
        "pornhub_fetch_failed": PORNHUB_FETCH_FAILED_MESSAGE,
        "geo_restricted": PORNHUB_GEO_MESSAGE,
    }
    raise PornhubFastError(
        code, messages[code], permanent=permanent, transient=transient
    )


def parse_pornhub_url(url: str) -> PornhubTarget | None:
    """Extract the video key and working regional host from a PornHub link."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    domain = next(
        (item for item in _DOMAINS if host == item or host.endswith(f".{item}")),
        None,
    )
    # Premium is a paid product; never bypass its paywall.
    if domain is None or "premium" in host:
        return None

    segments = [unquote(part) for part in parsed.path.split("/") if part]
    query = parse_qs(parsed.query)
    video_id = ""
    low_path = "/" + "/".join(segments).lower()
    if low_path in {"/view_video.php", "/video/show"}:
        values = query.get("viewkey") or []
        if values:
            video_id = values[-1].strip()
    elif len(segments) >= 2 and segments[0].lower() == "embed":
        video_id = segments[1].strip()
    if not video_id or not _VIDEO_ID_RE.fullmatch(video_id):
        return None
    page_url = f"https://{host}/view_video.php?viewkey={quote(video_id)}"
    return PornhubTarget(video_id=video_id, host=host, domain=domain, page_url=page_url)


def is_pornhub_url(url: str) -> bool:
    return parse_pornhub_url(url) is not None


def _candidate_hosts(target: PornhubTarget) -> list[str]:
    hosts = [target.host]
    if target.domain == "pornhub.com":
        # The .com domain is commonly blocked even when the .org mirror works,
        # so keep the known-good French .org host as the alternate.
        hosts.append("fr.pornhub.org")
    elif not target.host.startswith("fr."):
        hosts.append(f"fr.{target.domain}")
    else:
        hosts.append(f"www.{target.domain}")
    # Try the pasted host first, then one working alternate.  Two attempts cap
    # worst-case latency while covering www-blocked and regional-blocked cases.
    unique: list[str] = []
    for host in hosts:
        if host not in unique:
            unique.append(host)
    return unique[:2]


def _clean(value: Any, max_length: int | None = None) -> str:
    if value is None:
        return ""
    text = html_lib.unescape(str(value))
    text = _TAG_RE.sub(" ", text)
    return clean_text(text, max_length)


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


def _meta_content(html: str, *keys: str) -> str:
    for key in keys:
        escaped = re.escape(key)
        patterns = (
            rf'<meta[^>]+(?:property|name|itemprop)=["\']{escaped}["\'][^>]+content=["\']([^"\']*)["\']',
            rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name|itemprop)=["\']{escaped}["\']',
        )
        for pattern in patterns:
            match = re.search(pattern, html, re.I | re.S)
            if match and match.group(1).strip():
                return _clean(match.group(1))
    return ""


def _ld_candidates(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _ld_candidates(child)
    elif isinstance(value, list):
        for child in value:
            yield from _ld_candidates(child)


def _load_ld_video(html: str) -> dict[str, Any]:
    for raw in _LD_JSON_RE.findall(html):
        try:
            parsed = json.loads(raw.strip())
        except (TypeError, ValueError):
            continue
        fallback: dict[str, Any] | None = None
        for item in _ld_candidates(parsed):
            types = item.get("@type")
            type_text = " ".join(types) if isinstance(types, list) else str(types or "")
            if "videoobject" in type_text.lower() or item.get("duration"):
                if item.get("name") or item.get("duration") or item.get("thumbnailUrl"):
                    return item
            if fallback is None and item.get("name") and (
                item.get("uploadDate") or item.get("thumbnailUrl")
            ):
                fallback = item
        if fallback is not None:
            return fallback
    return {}


def _parse_iso_duration(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _positive_float(value)
    text = str(value).strip().upper()
    match = re.fullmatch(
        r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", text
    )
    if not match:
        return None
    days, hours, minutes, seconds = match.groups()
    total = (
        float(days or 0) * 86400
        + float(hours or 0) * 3600
        + float(minutes or 0) * 60
        + float(seconds or 0)
    )
    return total if total > 0 else None


def _person_name(value: Any) -> str:
    if isinstance(value, dict):
        return _clean(value.get("name"), 100)
    if isinstance(value, str):
        return _clean(value, 100)
    if isinstance(value, list) and value:
        return _person_name(value[0])
    return ""


def _thumbnail_from_ld(value: Any) -> str:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    if isinstance(value, dict):
        return _thumbnail_from_ld(value.get("url") or value.get("contentUrl"))
    if isinstance(value, list):
        for item in value:
            found = _thumbnail_from_ld(item)
            if found:
                return found
    return ""


def _view_count_from_ld(value: Any) -> int | None:
    interactions = value if isinstance(value, list) else [value]
    for item in interactions:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("interactionType") or "").lower()
        if "watch" not in kind and item.get("userInteractionCount") is None:
            continue
        raw = item.get("userInteractionCount")
        if raw is None or isinstance(raw, bool):
            continue
        try:
            count = int(raw)
        except (TypeError, ValueError):
            continue
        if count >= 0:
            return count
    return None


def _parse_upload_date(value: Any) -> str:
    text = str(value or "")
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return "".join(match.groups())
    match = re.fullmatch(r"\s*(\d{8})\s*", text)
    return match.group(1) if match else ""


def _parse_flashvars(html: str) -> dict[str, Any] | None:
    match = re.search(r"var\s+flashvars_\d+\s*=\s*", html)
    if not match:
        return None
    try:
        parsed, _end = json.JSONDecoder().raw_decode(html, match.end())
    except (TypeError, ValueError):
        fallback = _FLASHVARS_RE.search(html)
        if not fallback:
            return None
        try:
            parsed = json.loads(fallback.group(1))
        except (TypeError, ValueError):
            return None
    return parsed if isinstance(parsed, dict) else None


def _safe_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return candidate


def _page_headers(host: str) -> dict[str, str]:
    return {
        "User-Agent": PORNHUB_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "Cookie": PORNHUB_COOKIES,
        "Referer": f"https://{host}/",
    }


def _media_headers(host: str, *, page_url: str | None = None) -> dict[str, str]:
    return {
        "User-Agent": PORNHUB_USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": page_url or f"https://{host}/",
        "Cookie": PORNHUB_COOKIES,
    }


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


def parse_pornhub_page(
    html: str, target: PornhubTarget, host: str | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse a public video page into metadata and raw media definitions."""
    if not isinstance(html, str) or not html.strip():
        _raise("pornhub_fetch_failed")
    lower = html.lower()
    flashvars = _parse_flashvars(html)
    ld = _load_ld_video(html)
    definitions = flashvars.get("mediaDefinitions") if flashvars else None
    media_defs = (
        [item for item in definitions if isinstance(item, dict)]
        if isinstance(definitions, list)
        else []
    )
    has_media = any(
        _safe_http_url(item.get("videoUrl") or item.get("url"))
        for item in media_defs
    )

    if any(needle in lower for needle in _GEO_NEEDLES) or re.search(
        r'class=["\'][^"\']*\bgeoblocked\b', lower
    ):
        _raise("geo_restricted", permanent=True)

    # Only treat removed/error wording as conclusive when the page did not
    # expose usable media; normal pages sometimes carry similar text inside
    # their JS templates.
    if not has_media and (
        re.search(
            r'class=["\'][^"\']*\b(?:removed|noVideo|videoRemoved)\b', html, re.I
        )
        or any(needle in lower for needle in _REMOVED_NEEDLES)
    ):
        _raise("pornhub_unavailable", permanent=True)

    if flashvars is None and not ld:
        if any(needle in lower for needle in _BLOCK_NEEDLES):
            _raise("pornhub_blocked", transient=True)
        _raise("pornhub_fetch_failed")

    flashvars = flashvars or {}
    working_host = host or target.host

    h1 = _H1_RE.search(html)
    title = (
        _clean(ld.get("name"), 180)
        or _meta_content(html, "og:title", "twitter:title")
        or (_clean(h1.group(1), 180) if h1 else "")
        or f"PornHub video {target.video_id}"
    )

    description = (
        _clean(ld.get("description"), 600)
        or _meta_content(html, "og:description", "description")
    )
    thumbnail = (
        _safe_http_url(flashvars.get("image_url"))
        or _thumbnail_from_ld(ld.get("thumbnailUrl"))
        or _safe_http_url(_meta_content(html, "og:image", "twitter:image"))
    )
    duration = (
        _positive_float(flashvars.get("video_duration"))
        or _parse_iso_duration(ld.get("duration"))
    )
    uploader = (
        _person_name(ld.get("creator"))
        or _person_name(ld.get("author"))
        or _clean(flashvars.get("author"), 100)
    )
    upload_date = _parse_upload_date(ld.get("uploadDate")) or _parse_upload_date(
        _meta_content(html, "uploadDate", "datePublished")
    )
    view_count = _view_count_from_ld(ld.get("interactionStatistic"))

    metadata: dict[str, Any] = {
        "id": target.video_id,
        "title": title,
        "description": description,
        "thumbnail": thumbnail,
        "duration": duration,
        "uploader": uploader,
        "channel": uploader,
        "webpage_url": target.page_url,
        "original_url": target.page_url,
        "extractor": "PornHub",
        "extractor_key": "PornHub",
        "http_headers": {
            "User-Agent": PORNHUB_USER_AGENT,
            "Referer": f"https://{working_host}/",
        },
        "working_host": working_host,
    }
    if upload_date:
        metadata["upload_date"] = upload_date
    if view_count is not None:
        metadata["view_count"] = view_count
    return metadata, media_defs


def _query_url_for_host(url: str, host: str, domain: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
        netloc = parsed.hostname.lower()
        if any(netloc == item or netloc.endswith(f".{item}") for item in _DOMAINS):
            return urlunsplit(("https", host, parsed.path, parsed.query, ""))
        return url
    if url.startswith("//"):
        parsed = urlsplit("https:" + url)
        return urlunsplit(("https", host, parsed.path, parsed.query, ""))
    return f"https://{host}/{url.lstrip('/')}"


def _fetch_json_url(
    url: str, *, host: str, page_url: str, timeout: float, proxy: str | None
) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": PORNHUB_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": page_url,
            "Cookie": PORNHUB_COOKIES,
        },
        method="GET",
    )
    with _open_url(request, timeout=timeout, proxy=proxy) as response:
        raw = response.read(_MAX_JSON_BYTES)
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    return json.loads(text)


def _media_items_from_payload(payload: Any) -> list[dict[str, Any]]:
    def expand(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, list):
            out: list[dict[str, Any]] = []
            for item in value:
                out.extend(expand(item))
            return out
        if isinstance(value, dict):
            for key in ("mediaDefinitions", "formats", "items", "sources", "data"):
                nested = value.get(key)
                if isinstance(nested, (list, dict)):
                    return expand(nested)
            if value.get("videoUrl") or value.get("url"):
                return [value]
        return []

    return expand(payload)


def _height_from_url(url: str) -> int | None:
    match = re.search(r"[_-](\d{3,4})[pP](?:[_\-.?]|$)", urlsplit(url).path)
    return int(match.group(1)) if match else None


def _format_entry(
    *,
    format_id: str,
    url: str,
    host: str,
    page_url: str,
    ext: str = "mp4",
    protocol: str = "https",
    width: int | None = None,
    height: int | None = None,
    filesize: int | None = None,
    note: str = "",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "format_id": format_id,
        "url": url,
        "ext": ext,
        "protocol": protocol,
        "vcodec": "h264",
        "acodec": "aac",
        "http_headers": _media_headers(host, page_url=page_url),
        "format_note": note or (f"{height}p" if height else ""),
    }
    if width:
        entry["width"] = width
    if height:
        entry["height"] = height
    if filesize and filesize > 0:
        entry["filesize"] = filesize
    return entry


def _head_content_length(url: str, *, host: str, timeout: float, proxy: str | None) -> int | None:
    request = urllib.request.Request(
        url,
        headers=_media_headers(host),
        method="HEAD",
    )
    try:
        with _open_url(request, timeout=timeout, proxy=proxy) as response:
            if int(getattr(response, "status", 200) or 200) != 200:
                return None
            value = response.headers.get("Content-Length")
            return _positive_int(value)
    except Exception:
        return None


def _resolve_hls_media_url(
    url: str,
    *,
    host: str,
    page_url: str,
    timeout: float,
    proxy: str | None,
) -> str | None:
    """Resolve an HLS playlist URL to a media playlist yt-dlp can download.

    PornHub's ``mediaDefinitions`` point at a per-quality ``master.m3u8``
    playlist. yt-dlp's native HLS downloader expects a media playlist with
    ``#EXTINF`` fragment entries; given a master playlist it downloads the
    variant playlist itself as the only "fragment", producing a tiny m3u8 text
    file named ``.mp4`` instead of video. In that case FFmpeg/ffprobe then
    fails with "Invalid data found when processing input", which used to
    surface as the generic "couldn't merge or convert" download error.
    """
    request = urllib.request.Request(
        url,
        headers=_media_headers(host, page_url=page_url),
        method="GET",
    )
    with _open_url(request, timeout=timeout, proxy=proxy) as response:
        final_url = str(
            response.geturl() if hasattr(response, "geturl") else url
        )
        raw = response.read(_MAX_PLAYLIST_BYTES)
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    lines = [line.strip() for line in text.splitlines()]
    if not lines or not lines[0].startswith("#EXTM3U"):
        return None
    is_master = any(line.startswith("#EXT-X-STREAM-INF") for line in lines)
    if not is_master:
        if any(
            line.startswith("#EXTINF") or line.startswith("#EXT-X-TARGETDURATION")
            for line in lines
        ):
            return final_url or url
        return None

    best_bandwidth = -1.0
    best_url: str | None = None
    pending_bandwidth: float | None = None
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF"):
            match = re.search(r"BANDWIDTH=(\d+)", line)
            pending_bandwidth = float(match.group(1)) if match else 0.0
            continue
        if not line or line.startswith("#"):
            continue
        if pending_bandwidth is not None:
            candidate = urljoin(final_url or url, line)
            if pending_bandwidth > best_bandwidth:
                best_bandwidth = pending_bandwidth
                best_url = candidate
            pending_bandwidth = None
    return best_url


def _resolve_formats(
    media_defs: list[dict[str, Any]],
    *,
    target: PornhubTarget,
    host: str,
    timeout: float,
    proxy: str | None,
) -> list[dict[str, Any]]:
    direct: list[dict[str, Any]] = []
    hls: list[dict[str, Any]] = []
    endpoints: list[str] = []

    def add_target(raw: dict[str, Any], *, default_format: str = "") -> None:
        url = _safe_http_url(raw.get("videoUrl") or raw.get("url"))
        if not url:
            return
        kind = str(raw.get("format") or default_format or "").lower()
        height = (
            _positive_int(raw.get("height"))
            or _positive_int(raw.get("quality"))
            or _height_from_url(url)
        )
        width = _positive_int(raw.get("width"))
        bucket = {"url": url, "height": height, "width": width}
        if kind == "hls" or ".m3u8" in urlsplit(url).path.lower():
            hls.append(bucket)
        elif kind == "mp4" or urlsplit(url).path.lower().endswith(".mp4"):
            direct.append(bucket)

    for definition in media_defs:
        url = _safe_http_url(definition.get("videoUrl") or definition.get("url"))
        if not url:
            continue
        kind = str(definition.get("format") or "").lower()
        path_low = urlsplit(url).path.lower()
        if kind == "mp4" and (path_low.endswith("/get_media") or "/video/get_media" in path_low):
            endpoints.append(_query_url_for_host(url, host, target.domain))
            continue
        add_target(definition)

    for endpoint in endpoints:
        try:
            payload = _fetch_json_url(
                endpoint,
                host=host,
                page_url=target.page_url,
                timeout=timeout,
                proxy=proxy,
            )
        except Exception as exc:
            logger.info("PornHub get_media fallback skipped: %s", type(exc).__name__)
            continue
        for item in _media_items_from_payload(payload):
            if isinstance(item, dict):
                add_target(item, default_format="mp4")

    # Deduplicate by URL and cap duplicate quality entries deterministically.
    def dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen_urls: set[str] = set()
        result: list[dict[str, Any]] = []
        for item in items:
            if item["url"] in seen_urls:
                continue
            seen_urls.add(item["url"])
            result.append(item)
        return result

    direct = dedupe(direct)
    hls = dedupe(hls)

    direct_entries: list[tuple[int, dict[str, Any]]] = []
    for index, item in enumerate(direct):
        height = item["height"]
        tag = str(height) if height else f"src{index + 1}"
        direct_entries.append(
            (
                height or 0,
                _format_entry(
                    format_id=f"{PORNHUB_FAST_FORMAT_PREFIX}mp4_{tag}",
                    url=item["url"],
                    host=host,
                    page_url=target.page_url,
                    width=item["width"],
                    height=height,
                    note=f"{height}p" if height else "MP4",
                ),
            )
        )

    # Exact content sizes make the format cards more useful. A HEAD failure is
    # harmless: formats.py produces a numeric estimate from duration/resolution.
    if direct_entries:
        size_timeout = max(1.5, min(float(timeout), 3.5))
        with ThreadPoolExecutor(max_workers=min(4, len(direct_entries))) as pool:
            futures = {
                pool.submit(
                    _head_content_length,
                    entry["url"],
                    host=host,
                    timeout=size_timeout,
                    proxy=proxy,
                ): entry
                for _height, entry in direct_entries
            }
            for future, entry in futures.items():
                try:
                    size = future.result()
                except Exception:
                    size = None
                if size:
                    entry["filesize"] = size

    # Prefer direct progressive MP4s; keep HLS as a fallback when no MP4
    # resolution exists. formats.py also de-duplicates equal qualities.
    seen_heights = {height for height, _entry in direct_entries if height}
    pending_hls = [
        (index, item)
        for index, item in enumerate(hls)
        if not item["height"] or item["height"] not in seen_heights
    ]
    resolved_hls: dict[int, str | None] = {}
    if pending_hls:
        # HLS entries only need a network round-trip when they can actually be
        # shown (i.e. no direct MP4 already covers that resolution).
        playlist_timeout = max(2.0, min(float(timeout), 8.0))
        with ThreadPoolExecutor(max_workers=min(4, len(pending_hls))) as pool:
            futures = {
                pool.submit(
                    _resolve_hls_media_url,
                    item["url"],
                    host=host,
                    page_url=target.page_url,
                    timeout=playlist_timeout,
                    proxy=proxy,
                ): index
                for index, item in pending_hls
            }
            for future, index in futures.items():
                try:
                    resolved_hls[index] = future.result()
                except Exception as exc:
                    logger.info(
                        "PornHub HLS playlist could not be resolved: %s",
                        type(exc).__name__,
                    )
                    resolved_hls[index] = None

    hls_entries: list[tuple[int, dict[str, Any]]] = []
    for index, item in pending_hls:
        media_url = resolved_hls.get(index)
        if not media_url:
            continue
        height = item["height"]
        tag = str(height) if height else f"src{index + 1}"
        hls_entries.append(
            (
                height or 0,
                _format_entry(
                    format_id=f"{PORNHUB_FAST_FORMAT_PREFIX}hls_{tag}",
                    url=media_url,
                    host=host,
                    page_url=target.page_url,
                    protocol="m3u8_native",
                    width=item["width"],
                    height=height,
                    note=f"{height}p" if height else "HLS",
                ),
            )
        )

    formats: list[dict[str, Any]] = []
    for _height, entry in sorted(
        direct_entries, key=lambda pair: pair[0], reverse=True
    ):
        formats.append(entry)
    for _height, entry in sorted(hls_entries, key=lambda pair: pair[0], reverse=True):
        formats.append(entry)

    if not formats:
        _raise("pornhub_fetch_failed")
    return formats


def _fetch_from_network(
    target: PornhubTarget, *, timeout: float, proxy: str | None
) -> dict[str, Any]:
    last_error: PornhubFastError | None = None
    for host in _candidate_hosts(target):
        page_url = f"https://{host}/view_video.php?viewkey={quote(target.video_id)}"
        request = urllib.request.Request(
            page_url,
            headers=_page_headers(host),
            method="GET",
        )
        try:
            with _open_url(request, timeout=timeout, proxy=proxy) as response:
                status = int(getattr(response, "status", 200) or 200)
                final_url = str(response.geturl() if hasattr(response, "geturl") else page_url)
                raw = response.read(_MAX_HTML_BYTES)
            if status != 200:
                _raise("pornhub_fetch_failed")
            if "/login" in final_url.lower() or "age_verify" in final_url.lower():
                _raise("pornhub_blocked")
            html = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            metadata, media_defs = parse_pornhub_page(html, target, host)
            formats = _resolve_formats(
                media_defs, target=target, host=host, timeout=timeout, proxy=proxy
            )
            metadata = dict(metadata)
            metadata["working_host"] = host
            metadata["webpage_url"] = page_url
            metadata["original_url"] = page_url
            metadata["formats"] = formats
            metadata["_type"] = "video"
            return metadata
        except PornhubFastError as exc:
            if exc.permanent:
                raise
            last_error = exc
            continue
        except urllib.error.HTTPError as exc:
            body = _http_error_body(exc).lower()
            if exc.code in {404, 410}:
                _raise("pornhub_unavailable", permanent=True)
            if exc.code in {403, 429, 451} or any(
                needle in body for needle in _BLOCK_NEEDLES
            ):
                last_error = PornhubFastError(
                    "pornhub_blocked",
                    PORNHUB_BLOCKED_MESSAGE,
                    transient=exc.code != 403,
                )
            elif exc.code >= 500:
                last_error = PornhubFastError(
                    "pornhub_fetch_failed",
                    PORNHUB_FETCH_FAILED_MESSAGE,
                    transient=True,
                )
            else:
                last_error = PornhubFastError(
                    "pornhub_fetch_failed", PORNHUB_FETCH_FAILED_MESSAGE
                )
            continue
        except (TimeoutError, socket.timeout, urllib.error.URLError, OSError):
            last_error = PornhubFastError(
                "pornhub_fetch_failed",
                PORNHUB_FETCH_FAILED_MESSAGE,
                transient=True,
            )
            continue
        except Exception as exc:
            logger.info("PornHub fast path host failed: %s", type(exc).__name__)
            last_error = PornhubFastError(
                "pornhub_fetch_failed", PORNHUB_FETCH_FAILED_MESSAGE
            )
            continue
    if last_error is not None:
        raise last_error
    _raise("pornhub_fetch_failed")


# ----------------------------------------------------------------- small cache
_cache_lock = threading.Lock()
_cache: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()


def clear_pornhub_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cache_get(video_id: str) -> dict[str, Any] | None:
    now = time.time()
    with _cache_lock:
        entry = _cache.get(video_id)
        if entry is None:
            return None
        expires_at, info = entry
        if expires_at <= now:
            _cache.pop(video_id, None)
            return None
        _cache.move_to_end(video_id)
        return copy.deepcopy(info)


def _cache_put(video_id: str, info: dict[str, Any]) -> None:
    with _cache_lock:
        _cache[video_id] = (time.time() + _CACHE_TTL_SECONDS, copy.deepcopy(info))
        _cache.move_to_end(video_id)
        while len(_cache) > _CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)


def fetch_pornhub_fast_info(
    url: str,
    *,
    timeout: float = 12.0,
    proxy: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Return a yt-dlp-compatible info dict for a public PornHub video.

    Raises ``PornhubFastError`` on failures.  Callers can fetch again with
    ``use_cache=False`` at download time to obtain freshly signed media URLs.
    """
    target = parse_pornhub_url(url)
    if target is None:
        return None
    if use_cache:
        cached = _cache_get(target.video_id)
        if cached is not None:
            return cached
    info = _fetch_from_network(target, timeout=max(2.0, float(timeout)), proxy=proxy)
    if use_cache:
        _cache_put(target.video_id, info)
    return copy.deepcopy(info)


__all__ = [
    "PORNHUB_FAST_FORMAT_PREFIX",
    "PORNHUB_USER_AGENT",
    "PornhubFastError",
    "PornhubTarget",
    "clear_pornhub_cache",
    "fetch_pornhub_fast_info",
    "is_pornhub_url",
    "parse_pornhub_page",
    "parse_pornhub_url",
]
