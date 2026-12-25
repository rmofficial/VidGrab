"""YouTube URL helpers and client-attempt policy.

Public YouTube extraction works without cookies, but yt-dlp 2026.12.x needs a
supported JavaScript runtime to use its default ``tv_samsung`` client (which
avoids the sign-in/bot check that the JS-less ``visionos``-only path often
hits). The ``visionos`` client itself is fast and needs no JS challenge, so we
try it first and fall back to the JS-enabled default clients whenever it is
challenged or returns nothing.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

_YOUTUBE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
)

YOUTUBE_FAST_RETRY_CODES = frozenset(
    {
        "bot_check",
        "format_unavailable",
        "extract_failed",
        "analyze_failed",
    }
)


def is_youtube_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in _YOUTUBE_DOMAINS)


def fast_visionos_options(options: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of yt-dlp options restricted to the fast visionos client."""
    fast = dict(options)
    extractor_args = dict(fast.get("extractor_args") or {})
    youtube_args = dict(extractor_args.get("youtube") or {})
    youtube_args["player_client"] = ["visionos"]
    extractor_args["youtube"] = youtube_args
    fast["extractor_args"] = extractor_args
    return fast
