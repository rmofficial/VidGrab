"""Application errors and friendly translations of yt-dlp failures."""

from __future__ import annotations

from typing import Any

# Shared user-facing messages for Instagram failures. Keep them here so the
# public embed fast path, yt-dlp fallback and tests all report the same wording.
INSTAGRAM_UNAVAILABLE_MESSAGE = (
    "This Instagram post isn't available. It may have been removed, made private, or the link is wrong."
)
INSTAGRAM_BLOCKED_MESSAGE = (
    "Instagram has blocked this video — often because of a copyright or music restriction. "
    "It isn't available for public download."
)
INSTAGRAM_NO_VIDEO_MESSAGE = (
    "This Instagram link is a photo, not a video. Paste a link to an Instagram video or reel."
)
INSTAGRAM_CAROUSEL_MESSAGE = (
    "This Instagram post contains multiple media items (a carousel). "
    "Paste a link to a single video or reel."
)
INSTAGRAM_RATE_LIMITED_MESSAGE = (
    "Instagram is temporarily limiting requests from this connection. "
    "Wait a minute or switch networks, then try again."
)
INSTAGRAM_FETCH_FAILED_MESSAGE = (
    "Instagram didn't return this video's details. Make sure the post is public and still available, "
    "then try again in a minute."
)
INSTAGRAM_PRIVATE_MESSAGE = (
    "This Instagram post is private or limited to followers, so it can't be downloaded publicly "
    "without access to that account."
)
PORNHUB_UNAVAILABLE_MESSAGE = (
    "This PornHub video isn't available. It may have been removed, made private, or the link is wrong."
)
PORNHUB_BLOCKED_MESSAGE = (
    "PornHub refused the request from this connection. Try again in a moment or switch networks."
)
PORNHUB_FETCH_FAILED_MESSAGE = (
    "PornHub didn't return usable video details. Make sure the link is public, "
    "then try again in a moment."
)
PORNHUB_GEO_MESSAGE = (
    "This PornHub video is region-locked and isn't available from this connection's location."
)


class AppError(Exception):
    """An error that should be shown to the app with a stable code."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _error_text(exc: Any) -> str:
    text = str(exc) or exc.__class__.__name__
    # yt-dlp prefixes errors with "ERROR: "; the API supplies its own wording.
    while text.startswith("ERROR:"):
        text = text[len("ERROR:") :].strip()
    return text


def friendly_ytdlp_error(
    exc: Any,
    *,
    cookies_configured: bool = False,
    during_download: bool = False,
) -> tuple[str, str]:
    """Translate a yt-dlp exception into (code, user-friendly message)."""
    raw = _error_text(exc)
    lower = raw.lower()

    cookie_hint = (
        "Update or replace the configured cookies file."
        if cookies_configured
        else "Public videos work without cookies; cookies are only for self-hosted setups with authorized access."
    )

    def has(*needles: str) -> bool:
        return any(needle in lower for needle in needles)

    # Instagram's anonymous extractor often gets a login-gated/empty response.
    # Recognise its exact messages instead of falling through to the generic
    # "analyze_failed" wording so users know whether to wait or check the post.
    if has(
        "empty media response",
        "sent an empty media response",
        "instagram sent an empty",
    ):
        return ("instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE)
    if has("instagram") and has(
        "please wait a few minutes before you try again",
        "please wait a few minutes",
        "require_login",
        "checkpoint_required",
        "rate-limit for accessing",
        "exceeded the rate-limit",
        "too many requests",
        "http error 429",
    ):
        return ("instagram_rate_limited", INSTAGRAM_RATE_LIMITED_MESSAGE)
    if has("instagram") and has(
        "copyright_blocked",
        "copyright blocked",
        "media is copyright",
    ):
        return ("instagram_blocked", INSTAGRAM_BLOCKED_MESSAGE)
    # yt-dlp's anonymous Instagram extractor reports public posts with this
    # ambiguous message ("not available, rate-limit reached or login required").
    # It is neither proof that the post is private nor a reason to tell the
    # user to configure cookies; keep it an Instagram-specific fetch failure
    # unless Instagram explicitly asked us to slow down.
    if has("requested content is not available") or (
        has("instagram")
        and has(
            "requested content is not available",
            "rate-limit reached",
            "rate limit reached",
        )
    ):
        if has("please wait a few minutes", "too many requests"):
            return ("instagram_rate_limited", INSTAGRAM_RATE_LIMITED_MESSAGE)
        return ("instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE)
    # Instagram's extractor also emits bare login/private wording for public
    # posts when its web API rejects anonymous requests. Keep the generic
    # login_required classification for other platforms, but treat Instagram's
    # extraction message as a fetch failure unless the fast path already gave
    # a concrete private/removed verdict.
    if has("instagram") and has(
        "login required",
        "login_required",
        "please log in",
        "please sign in",
        "redirected to the login",
        "login page",
        "registered users",
        "only available for registered",
        "follow this account",
        "restricted video",
        "not granting access",
        "private video",
        "private post",
        "private account",
        "is private",
        "content is only available",
    ):
        return ("instagram_fetch_failed", INSTAGRAM_FETCH_FAILED_MESSAGE)

    if has("drm", "digital rights management", "widevine", "fairplay", "playready"):
        return (
            "drm_protected",
            "This video is DRM-protected. VidGrab does not bypass DRM or paid content protection.",
        )
    if has("no space left on device", "enospc", "disk full"):
        return (
            "server_storage_full",
            "The device ran out of storage space. Free some space and try again.",
        )
    if has("sign in to confirm", "not a bot", "confirm you're not a bot", "confirm you’re not a bot", "bot check"):
        return (
            "bot_check",
            "The platform asked for a sign-in check for this server. "
            + cookie_hint,
        )
    if has("age-restricted", "age restricted", "confirm your age", "inappropriate for some users"):
        return (
            "age_restricted",
            "This video is age-restricted. " + cookie_hint,
        )
    if has(
        "login required",
        "login_required",
        "please log in",
        "please sign in",
        "sign in if you've been granted access",
        "you need to log in",
        "private video",
        "this video is private",
        "is private",
        "members-only",
        "members only",
        "join this channel",
        "available to this channel's members",
        "registered users",
        "requires authentication",
        "cookies are needed",
        "cookies needed",
    ):
        return (
            "login_required",
            "This video is private, members-only, or requires a login. " + cookie_hint,
        )
    if has("live event", "is live", "live stream", "premieres in", "upcoming", "will begin"):
        return (
            "live_unsupported",
            "Live streams and upcoming premieres aren't supported yet. Try again once the video is available.",
        )
    if has("not available in your country", "geo restrict", "geo-restrict", "blocked it in your country", "not available from your location"):
        return (
            "geo_restricted",
            "This video is region-locked and isn't available from this connection's location.",
        )
    if has("requested format is not available", "format is not available", "no video formats found"):
        if during_download:
            return (
                "format_unavailable",
                "That format is no longer available. Fetch the link again and choose a format.",
            )
        return (
            "format_unavailable",
            "No usable format was offered for this video by the platform.",
        )
    if has("incomplete or truncated"):
        return (
            "download_failed",
            "The downloaded video was incomplete. VidGrab will retry automatically; if it keeps happening, choose another quality or format.",
        )
    if has("couldn't prepare this video", "universal playback", "doesn't contain a video track"):
        return (
            "ffmpeg_error",
            "VidGrab couldn't prepare this video for playback on phones and TVs. Try another quality or format.",
        )
    if has("ffmpeg", "ffprobe", "postprocessing", "merging of multiple formats"):
        if during_download:
            return (
                "ffmpeg_error",
                "VidGrab couldn't merge or convert this file. Try a different quality or format.",
            )
    if has("unsupported url"):
        return (
            "unsupported_url",
            "This link isn't supported. Paste a direct link to a video from YouTube, Facebook, Instagram, TikTok, X, or another supported site.",
        )
    if has(
        "http error 429",
        "too many requests",
        "http error 500",
        "http error 502",
        "http error 503",
        "http error 504",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "temporarily unavailable",
    ):
        return (
            "network_error",
            "The platform is temporarily unavailable. VidGrab will keep retrying automatically.",
        )
    if has("video unavailable", "this video is unavailable", "video has been removed", "does not exist", "404", "not found", "been terminated", "account associated with this video has been terminated"):
        return (
            "video_unavailable",
            "This video isn't available. It may have been removed, made private, or the link may be wrong.",
        )
    if has("playlist", "channel", "user's videos"):
        return (
            "playlist_unsupported",
            "Playlists, channels, and profiles aren't supported. Paste a link to a single video.",
        )
    if has("http error 403", "forbidden", "unable to download video data", "unable to download webpage", "failed to download", "giving up after", "fragment"):
        return (
            "download_failed",
            "The platform refused or interrupted the request. Switch networks or try again in a moment.",
        )
    if has("timed out", "timeout", "read operation timed out"):
        return (
            "timeout",
            "The platform took too long to respond. VidGrab will retry automatically.",
        )
    if has(
        "failed to resolve",
        "name or service not known",
        "no address associated with hostname",
        "temporary failure in name resolution",
        "connection refused",
        "connection reset",
        "connection aborted",
        "connection timed out",
        "connection broken",
        "software caused connection abort",
        "remote end closed",
        "broken pipe",
        "network is unreachable",
        "network unreachable",
        "network is down",
        "unable to connect",
        "urlopen error",
        "getaddrinfo failed",
        "incompleteread",
        "unexpected eof",
        "no route to host",
        "temporary failure",
        "i/o error",
        "ssl",
    ):
        return (
            "network_error",
            "The phone couldn't reach the platform. VidGrab will resume automatically when the connection returns.",
        )
    if has("unable to extract", "no video formats found", "failed to parse", "unexpected response"):
        return (
            "extract_failed",
            "The platform changed its page or sent an unexpected response. Try again in a moment, or switch networks if the problem continues.",
        )
    if during_download:
        return (
            "download_failed",
            "The download failed. Try again, or pick another quality or format.",
        )
    return (
        "analyze_failed",
        "Couldn't fetch details for this link. Make sure it's a public, single video and try again.",
    )


def describe_exception_for_log(exc: Any) -> str:
    """A compact single-line description for server logs."""
    text = _error_text(exc).replace("\n", " ").strip()
    return text[:500]


# Download errors that are worth retrying automatically while keeping partial
# files. yt-dlp has its own short retry budget; the job manager wraps it with
# a longer backoff window so a phone switching networks resumes by itself.
_TRANSIENT_DOWNLOAD_CODES = frozenset({"network_error", "timeout"})
_TRANSIENT_DOWNLOAD_NEEDLES = (
    "timed out",
    "timeout",
    "connection",
    "network",
    "temporarily unavailable",
    "http error 429",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "incompleteread",
    "remote end closed",
    "broken pipe",
    "unexpected eof",
    "unable to download",
    "failed to download",
    "giving up after",
    "fragment",
    "incomplete or truncated",
    "urlopen error",
    "ssl",
    "no route to host",
    "eof occurred",
    "no address associated with hostname",
    "name or service not known",
    "connection timed out",
    "software caused connection abort",
    "network is down",
    "i/o error",
)


def is_transient_download_error(exc: Any, code: str | None = None) -> bool:
    """True when a download failure is likely caused by connectivity/network."""
    lower = _error_text(exc).lower()
    # Permanent platform/content errors should never loop in the background.
    if any(
        needle in lower
        for needle in (
            "video unavailable",
            "private video",
            "drm",
            "age-restricted",
            "age restricted",
            "not available in your country",
            "geo restrict",
            "geo-restrict",
            "unsupported url",
            "requested format is not available",
            "no video formats",
            "no space left",
            "disk full",
            "ffmpeg",
            "extraction failed",
            "could not be started",
            "not available on the server",
            "permission",
            "empty",
            "invalid",
        )
    ):
        return False
    if code is not None:
        return code in _TRANSIENT_DOWNLOAD_CODES or any(
            needle in lower for needle in _TRANSIENT_DOWNLOAD_NEEDLES
        )
    return any(needle in lower for needle in _TRANSIENT_DOWNLOAD_NEEDLES)
