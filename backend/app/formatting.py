"""Small formatting helpers shared by the analyzer and API layer."""

from __future__ import annotations

from datetime import datetime
from typing import Any

# Common resolution tiers. The short side of a video is used to pick a tier so
# vertical videos (e.g. 1080x1920 Shorts/Reels) are labelled 1080p, not 1920p.
_TIERS: list[tuple[int, str, str]] = [
    (4320, "4320p", "8K UHD"),
    (2160, "2160p", "4K UHD"),
    (1440, "1440p", "2K QHD"),
    (1080, "1080p", "Full HD"),
    (720, "720p", "HD"),
    (480, "480p", "SD"),
    (360, "360p", "SD"),
    (240, "240p", "Low"),
    (144, "144p", "Low"),
]

_VIEW_WORDS: dict[str, str] = {
    "youtube": "YouTube",
    "youtube_music": "YouTube Music",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "tiktok": "TikTok",
    "twitter": "X (Twitter)",
    "x": "X (Twitter)",
    "vimeo": "Vimeo",
    "dailymotion": "Dailymotion",
    "reddit": "Reddit",
    "pinterest": "Pinterest",
    "snapchat": "Snapchat",
    "twitch": "Twitch",
    "linkedin": "LinkedIn",
    "soundcloud": "SoundCloud",
    "bilibili": "Bilibili",
    "vk": "VK",
    "ok": "Odnoklassniki",
    "rumble": "Rumble",
    "streamable": "Streamable",
    "imgur": "Imgur",
    "tumblr": "Tumblr",
    "threads": "Threads",
    "likee": "Likee",
    "sharechat": "ShareChat",
    "mxplayer": "MX Player",
    "hotstar": "Disney+ Hotstar",
    "generic": "Direct link",
    "html5": "Direct video",
    "html5mediaembed": "Direct video",
}


def format_bytes(num_bytes: int | float | None) -> str:
    """Format a byte count into a compact human readable string."""
    if num_bytes is None:
        return "Size on download"
    try:
        value = float(num_bytes)
    except (TypeError, ValueError):
        return "Size on download"
    if value < 0 or value != value:  # negative or NaN
        return "Size on download"
    if value < 1024:
        return f"{int(value)} B"
    units = ["KB", "MB", "GB", "TB"]
    value /= 1024.0
    unit = units[0]
    for candidate in units:
        unit = candidate
        if value < 1024.0 or candidate == units[-1]:
            break
        value /= 1024.0
    if value >= 100:
        return f"{value:.0f} {unit}"
    if value >= 10:
        return f"{value:.1f} {unit}"
    return f"{value:.2f} {unit}"


def format_size_text(num_bytes: int | None, estimated: bool) -> str:
    if num_bytes is None:
        return "Size on download"
    prefix = "~" if estimated else ""
    return f"{prefix}{format_bytes(num_bytes)}"


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return ""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_views(count: int | float | None) -> str:
    if count is None:
        return ""
    try:
        value = int(count)
    except (TypeError, ValueError):
        return ""
    if value < 0:
        return ""
    if value < 1000:
        return f"{value} view{'s' if value != 1 else ''}"
    units = ["K", "M", "B", "T"]
    amount = float(value)
    for unit in units:
        amount /= 1000.0
        if amount < 1000.0 or unit == units[-1]:
            if amount >= 100:
                text = f"{amount:.0f}"
            elif amount >= 10:
                text = f"{amount:.1f}"
            else:
                text = f"{amount:.2f}".rstrip("0").rstrip(".")
            return f"{text}{unit} views"
    return f"{value} views"


def format_upload_date(raw: Any) -> str:
    """Convert yt-dlp's YYYYMMDD string to something friendly."""
    if not raw:
        return ""
    text = str(raw).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.strftime("%d %b %Y")
        except ValueError:
            continue
    return ""


def resolution_tier(short_side: int | None, actual_height: int | None = None) -> tuple[str, str, int]:
    """Return (quality label, tier name, canonical short side)."""
    side = short_side if short_side and short_side > 0 else actual_height
    if not side or side <= 0:
        return ("Original", "", 0)
    # Snap slightly off-standard encodes (e.g. 1076p after cropping, 704p)
    # to the nearest standard tier within a small tolerance.
    for threshold, label, tier in _TIERS:
        if side >= threshold * 0.95:
            return (label, tier, threshold)
    return (f"{int(side)}p", "Low", int(side))


def friendly_codec(codec: str | None, kind: str) -> str:
    if not codec:
        return ""
    raw = str(codec).strip()
    lower = raw.lower()
    if lower in {"none", "unknown", ""}:
        return ""
    if kind == "video":
        if lower.startswith(("avc1", "avc3", "h264", "x264")):
            return "H.264"
        if lower.startswith(("hev1", "hvc1", "hevc", "h265", "x265")):
            return "H.265"
        if lower.startswith(("vp09", "vp9")):
            return "VP9"
        if lower.startswith(("av01", "av1")):
            return "AV1"
        if lower.startswith("vp8"):
            return "VP8"
        if lower.startswith("mp4v"):
            return "MPEG-4"
        if lower.startswith("theora"):
            return "Theora"
    else:
        if lower.startswith(("mp4a", "aac")):
            return "AAC"
        if lower.startswith("opus"):
            return "Opus"
        if lower.startswith("vorbis"):
            return "Vorbis"
        if lower.startswith("mp3"):
            return "MP3"
        if lower.startswith(("ac-3", "ac3")):
            return "AC-3"
        if lower.startswith(("ec-3", "eac3")):
            return "E-AC-3"
        if lower.startswith("flac"):
            return "FLAC"
        if lower.startswith("pcm"):
            return "PCM"
    # Keep unknown codec names short and tidy.
    return raw.split(".")[0][:18].upper()


def friendly_platform(extractor_key: str | None, extractor: str | None = None) -> str:
    raw = (extractor_key or extractor or "generic").strip()
    # yt-dlp extractor names look like "Youtube", "Instagram", "TikTok".
    key = raw.split(":")[0].strip().lower().replace(" ", "_")
    if key in _VIEW_WORDS:
        return _VIEW_WORDS[key]
    # Fall back to a title-cased extractor name.
    pretty = raw.replace("_", " ").strip()
    return pretty[:1].upper() + pretty[1:] if pretty else "Video"


def clean_text(value: Any, max_length: int | None = None) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).replace("\x00", " ").split())
    if max_length and len(text) > max_length:
        return text[: max_length - 1].rstrip() + "…"
    return text
