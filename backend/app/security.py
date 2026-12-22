"""Input validation and small security helpers."""

from __future__ import annotations

import hmac
import ipaddress
import re
import socket
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?)]}>'\""
# DNS answers are cached briefly so repeated analyses/downloads of the same
# host don't each pay a synchronous resolver round-trip. Blocked (private)
# answers are never cached, and public answers expire quickly to limit
# DNS-rebinding exposure.
_DNS_CACHE_TTL_SECONDS = 300.0
_DNS_CACHE_MAX_ENTRIES = 256
_dns_cache: "OrderedDict[str, tuple[float, tuple[str, ...]]]" = OrderedDict()
_dns_cache_lock = threading.Lock()
_BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "instance-data",
}
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".lan",
    ".home",
    ".home.arpa",
    ".intranet",
    ".corp",
    ".private",
)
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class UrlValidationError(ValueError):
    """Raised when a user supplied URL is not safe or valid to process."""


def extract_url(text: str) -> str | None:
    """Pull the first http(s) URL out of pasted text or share-sheet text."""
    if not text:
        return None
    match = _URL_PATTERN.search(text.strip())
    if not match:
        return None
    url = match.group(0)
    # Strip trailing punctuation that commonly follows a link in shared text.
    while url and url[-1] in _TRAILING_PUNCTUATION:
        # Keep a closing parenthesis if it balances an opening one in the URL
        # (some sites put parentheses in paths).
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url or None


def clear_dns_cache() -> None:
    """Drop cached DNS answers (used by tests and after connectivity changes)."""
    with _dns_cache_lock:
        _dns_cache.clear()


def _resolve_public_addresses(host: str, port: int) -> tuple[str, ...]:
    """Resolve ``host`` and reject private/local addresses, with a short LRU cache."""
    now = time.monotonic()
    with _dns_cache_lock:
        cached = _dns_cache.get(host)
        if cached is not None and cached[0] > now:
            _dns_cache.move_to_end(host)
            return cached[1]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise UrlValidationError(
            "Couldn't find that website. Check the link or your server's internet connection."
        ) from exc
    if not infos:
        raise UrlValidationError("Couldn't find that website. Check the link and try again.")
    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4]
        resolved_raw = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved = ipaddress.ip_address(resolved_raw)
        except ValueError:
            continue
        if _is_blocked_ip(resolved):
            raise UrlValidationError("Local or private network links aren't allowed.")
        addresses.append(resolved_raw)
    if not addresses:
        raise UrlValidationError("Couldn't find that website. Check the link and try again.")
    result = tuple(addresses)
    with _dns_cache_lock:
        _dns_cache[host] = (now + _DNS_CACHE_TTL_SECONDS, result)
        _dns_cache.move_to_end(host)
        while len(_dns_cache) > _DNS_CACHE_MAX_ENTRIES:
            _dns_cache.popitem(last=False)
    return result


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global


def validate_media_url(raw: str, *, resolve_dns: bool = True) -> str:
    """Validate and normalize a media page URL.

    Only public http(s) destinations are accepted. Local/private network
    addresses are rejected to reduce SSRF risk when the backend is exposed
    beyond a trusted LAN.
    """
    if not isinstance(raw, str):
        raise UrlValidationError("Paste a valid video link.")
    stripped = raw.strip()
    if not stripped:
        raise UrlValidationError("Paste a video link first.")
    if len(stripped) > 4096:
        raise UrlValidationError("That link is too long. Please paste just the video URL.")

    candidate = extract_url(stripped)
    if not candidate:
        raise UrlValidationError(
            "That doesn't look like a valid link. Paste a full http:// or https:// video URL."
        )
    if len(candidate) > 2048:
        raise UrlValidationError("That link is too long. Please paste just the video URL.")
    if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise UrlValidationError("That link contains invalid characters.")

    try:
        parsed = urlsplit(candidate)
        _ = parsed.port  # forces validation of a malformed port
    except ValueError as exc:
        raise UrlValidationError("That link is malformed. Check it and try again.") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise UrlValidationError("Only http:// and https:// links are supported.")
    if parsed.username or parsed.password:
        raise UrlValidationError("Links containing a username or password aren't supported.")

    host = parsed.hostname
    if not host:
        raise UrlValidationError("That link has no website address.")
    host_clean = host.rstrip(".").lower()

    if host_clean in _BLOCKED_HOSTS or host_clean.endswith(_BLOCKED_SUFFIXES):
        raise UrlValidationError("Local or private network links aren't allowed.")
    if any(ch in host_clean for ch in ("/", "\\", " ")):
        raise UrlValidationError("That link has an invalid website address.")

    # Literal IP addresses can be checked immediately.
    literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        literal_ip = ipaddress.ip_address(host_clean)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and _is_blocked_ip(literal_ip):
        raise UrlValidationError("Local or private network links aren't allowed.")

    if resolve_dns:
        port = parsed.port or (443 if scheme == "https" else 80)
        _resolve_public_addresses(host_clean, port)

    return candidate


def api_key_matches(provided: str | None, expected: str) -> bool:
    """Constant-time API key comparison."""
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def sanitize_filename(name: str, *, max_length: int = 110, fallback: str = "video") -> str:
    """Make a filename safe for Android's public Downloads directory."""
    text = (name or "").replace("\x00", " ")
    # Remove characters that are illegal or problematic on common filesystems.
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = fallback
    # Avoid hidden dot-files and Windows reserved device names.
    stem = text.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        text = f"_{text}"
    if len(text) > max_length:
        text = text[:max_length].rstrip(" .")
    return text or fallback


def build_download_filename(title: str, tag: str, output_ext: str) -> str:
    """Build a tidy, safe filename such as 'My Video [1080p60].mp4'."""
    ext = re.sub(r"[^a-zA-Z0-9]", "", output_ext or "").lower() or "bin"
    safe_title = sanitize_filename(title, max_length=82, fallback="video")
    safe_tag = sanitize_filename(tag, max_length=28, fallback="")
    suffix = f" [{safe_tag}]" if safe_tag else ""
    # Reserve room for " [tag].ext" inside Android's comfortable path length.
    max_title = max(20, 110 - len(suffix) - len(ext) - 1)
    if len(safe_title) > max_title:
        safe_title = safe_title[:max_title].rstrip(" .")
    filename = f"{safe_title}{suffix}.{ext}"
    return sanitize_filename(filename, max_length=130, fallback=f"video.{ext}")
