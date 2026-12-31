"""Turn yt-dlp format metadata into clean, selectable download options.

The Android app never sends raw yt-dlp format selectors. It receives opaque
option IDs and asks the backend to download one of those exact options, which
keeps user input away from yt-dlp's format expression parser.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .formatting import (
    format_size_text,
    friendly_codec,
    resolution_tier,
)
from .security import sanitize_filename

VIDEO_EXTS = {
    "mp4",
    "webm",
    "mkv",
    "mov",
    "m4v",
    "3gp",
    "3g2",
    "flv",
    "ts",
    "avi",
    "wmv",
    "mpg",
    "mpeg",
}
AUDIO_EXTS = {"m4a", "mp3", "aac", "opus", "ogg", "oga", "wav", "flac", "wma", "weba", "mka"}
SKIP_EXTS = {"mhtml", "none", "", "json", "vtt", "srt", "ass", "jpg", "png", "webp", "gif"}

MP3_BITRATE_KBPS = 192
# Used only when an extractor publishes neither a size nor a duration. Every
# option still gets a numeric estimate (marked with "~"), so the UI never has
# to show an "unknown" file size.
FALLBACK_DURATION_SECONDS = 30.0
FALLBACK_AUDIO_KBPS = 128.0
FALLBACK_VIDEO_KBPS = 1500.0
# Approximate H.264/VP9 bitrate ladder (kbps) at ~30 fps, used when a site
# omits bitrate + size metadata (common for Instagram/TikTok progressive MP4s).
_VIDEO_BITRATE_LADDER: tuple[tuple[int, float], ...] = (
    (4320, 40000.0),
    (2160, 16000.0),
    (1440, 8000.0),
    (1080, 4000.0),
    (720, 2200.0),
    (480, 1100.0),
    (360, 650.0),
    (240, 380.0),
    (144, 180.0),
)

FORMAT_META: dict[str, dict[str, Any]] = {
    "mp4": {
        "label": "MP4",
        "kind": "video",
        "description": "Plays on almost every device and app.",
        "priority": 10,
    },
    "webm": {
        "label": "WEBM",
        "kind": "video",
        "description": "Efficient open format, ideal for the web and smaller files.",
        "priority": 20,
    },
    "mkv": {
        "label": "MKV",
        "kind": "video",
        "description": "High-quality container that can hold any video and audio codec.",
        "priority": 30,
    },
    "mov": {
        "label": "MOV",
        "kind": "video",
        "description": "Apple QuickTime video format.",
        "priority": 40,
    },
    "3gp": {
        "label": "3GP",
        "kind": "video",
        "description": "Compact legacy mobile video format.",
        "priority": 50,
    },
    "flv": {
        "label": "FLV",
        "kind": "video",
        "description": "Flash-era video container.",
        "priority": 60,
    },
    "m4a": {
        "label": "M4A",
        "kind": "audio",
        "description": "Original AAC audio — no re-encoding, keeps full quality.",
        "priority": 80,
    },
    "mp3": {
        "label": "MP3",
        "kind": "audio",
        "description": "Universal audio format, converted at 192 kbps.",
        "priority": 90,
    },
}


class NoFormatsError(ValueError):
    """Raised when nothing downloadable can be built from an info dict."""


@dataclass
class OptionSpec:
    id: str
    kind: str  # "video" | "audio"
    output_ext: str
    format_selector: str
    quality: str
    quality_label: str
    quality_px: int
    fps_band: int
    resolution_label: str
    resolution: str
    fps: int | None
    width: int | None
    height: int | None
    size_bytes: int | None
    size_is_estimate: bool
    size_text: str
    codec_text: str
    source: str  # "muxed" | "merged" | "audio" | "extracted"
    is_merged: bool
    needs_ffmpeg: bool
    bitrate_kbps: int | None
    file_tag: str
    note: str
    recommended: bool = False
    best_quality: bool = False
    rank: tuple[float, ...] = field(default=(), repr=False, compare=False)
    video_codec: str = field(default="", repr=False, compare=False)
    audio_codec: str = field(default="", repr=False, compare=False)
    premium: bool = field(default=False, repr=False, compare=False)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "output_ext": self.output_ext,
            "quality": self.quality,
            "quality_label": self.quality_label,
            "resolution_label": self.resolution_label,
            "resolution": self.resolution,
            "fps": self.fps,
            "width": self.width,
            "height": self.height,
            "size_bytes": self.size_bytes,
            "size_is_estimate": self.size_is_estimate,
            "size_text": self.size_text,
            "codec_text": self.codec_text,
            "source": self.source,
            "is_merged": self.is_merged,
            "needs_ffmpeg": self.needs_ffmpeg,
            "bitrate_kbps": self.bitrate_kbps,
            "file_tag": self.file_tag,
            "note": self.note,
            "recommended": self.recommended,
            "best_quality": self.best_quality,
        }


@dataclass
class FormatCatalog:
    groups: list[dict[str, Any]]
    specs: dict[str, OptionSpec]
    default_format: str
    default_option_id: str


@dataclass
class RawFormat:
    id: str
    ext: str
    has_video: bool
    has_audio: bool
    width: int | None
    height: int | None
    fps: float | None
    vcodec: str
    acodec: str
    size_bytes: int | None
    size_estimated: bool
    tbr: float | None
    abr: float | None
    note: str
    protocol: str = ""
    preview: bool = False
    quality_hint: str = ""
    premium: bool = False

    @property
    def direct_download(self) -> float:
        """Prefer direct HTTPS/DASH streams over HLS manifests at equal quality.

        YouTube exposes extra HLS (m3u8) variants with inflated bitrate
        estimates; the direct DASH equivalent is faster, smaller and has a
        reliable file size, so it should win when quality/label is the same.
        """
        proto = (self.protocol or "").lower()
        if proto.startswith("m3u8") or proto.startswith("hls"):
            return 0.0
        return 1.0

    @property
    def fps_display(self) -> int | None:
        if self.fps is None or self.fps <= 0:
            return None
        return int(round(self.fps))

    @property
    def fps_band(self) -> int:
        fps = self.fps or 0
        if fps >= 50:
            return 60
        if fps >= 20:
            return 30
        return 0


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed <= 0:  # NaN, zero, negative
        return None
    return parsed


def _pos_int(value: Any) -> int | None:
    number = _num(value)
    if number is None:
        return None
    return int(round(number))


def _estimate_video_kbps(width: int | None, height: int | None, fps: float | None) -> float | None:
    if width and height:
        short = min(width, height)
    else:
        short = height or width or 0
    if short <= 0:
        return None
    rate = 250.0
    for threshold, candidate in _VIDEO_BITRATE_LADDER:
        if short >= threshold * 0.95:
            rate = candidate
            break
    if fps and fps > 30:
        rate *= min(fps / 30.0, 2.0)
    return rate


def _duration_for_estimate(duration: float | None) -> float:
    if duration and duration > 0:
        return duration
    return FALLBACK_DURATION_SECONDS


def _size_info(
    fmt: dict[str, Any],
    duration: float | None,
    *,
    audio_only: bool,
    has_audio: bool = True,
) -> tuple[int, bool]:
    """Return (bytes, is_estimated); always a positive size.

    Exact metadata wins, then ``filesize_approx``, then bitrate x duration,
    then a resolution-based estimate and finally a small generic fallback. A
    missing size is never surfaced as "unknown".
    """
    exact = _pos_int(fmt.get("filesize"))
    if exact is not None:
        return exact, False
    approx = _pos_int(fmt.get("filesize_approx"))
    if approx is not None:
        return approx, True
    kbps: float | None = None
    if audio_only:
        kbps = _num(fmt.get("abr")) or _num(fmt.get("tbr")) or FALLBACK_AUDIO_KBPS
    else:
        kbps = _num(fmt.get("tbr"))
        if kbps is None:
            vbr = _num(fmt.get("vbr")) or 0.0
            abr = _num(fmt.get("abr")) or 0.0
            kbps = (vbr + abr) or None
        if kbps is None:
            estimated_video = _estimate_video_kbps(
                _pos_int(fmt.get("width")),
                _pos_int(fmt.get("height")),
                _num(fmt.get("fps")),
            )
            if estimated_video is not None:
                kbps = estimated_video + (FALLBACK_AUDIO_KBPS if has_audio else 0.0)
            else:
                kbps = FALLBACK_VIDEO_KBPS + (FALLBACK_AUDIO_KBPS if has_audio else 0.0)
    seconds = _duration_for_estimate(duration)
    return max(1, int(kbps * 125.0 * seconds)), True


_URL_CLEN_RE = re.compile(r"(?:^|[/?&;])clen(?:=|%3D)(\d+)", re.IGNORECASE)


def _clen_from_url(url: Any) -> int | None:
    """Read the content length embedded in some HLS manifest URLs.

    YouTube's HLS playlist URLs carry ``sgovp/clen%3D<bytes>%3Bdur...`` with
    the real byte size of the underlying stream. yt-dlp only exposes an
    inflated bitrate estimate for these formats (notably 1080p Premium), so
    using ``clen`` as an approximate size produces a far more honest display
    size without an extra network request.
    """
    if not isinstance(url, str) or not url:
        return None
    match = _URL_CLEN_RE.search(url)
    if not match:
        return None
    try:
        value = int(match.group(1))
    except ValueError:
        return None
    if 0 < value <= 10**12:
        return value
    return None


def _infer_height_from_url(url: Any) -> int | None:
    """Infer a resolution from CDN file names such as ``/trailer/1080.mp4``.

    yt-dlp's generic HTML5 extractor does not read width/height from plain
    ``<video>`` tags, so many direct-video sites would otherwise lose their
    quality label. Only well-known resolution suffixes are accepted.
    """
    if not isinstance(url, str) or not url:
        return None
    path = urlsplit(url).path.lower()
    match = re.search(
        r"(?:^|[/_\-])(\d{3,4})p?(?:\.(?:mp4|m4v|mov|webm|mkv|3gp))?$", path
    )
    if not match:
        return None
    height = int(match.group(1))
    if 144 <= height <= 4320:
        return height
    return None


def _is_preview_media_url(url: Any) -> bool:
    """True for public trailer/preview/teaser files on direct-video sites."""
    if not isinstance(url, str) or not url:
        return False
    path = urlsplit(url).path.lower()
    return bool(
        re.search(r"/(?:trailer|trailers|preview|previews|teaser|teasers|sample|samples)/", path)
        or re.search(r"(?:^|[/_\-])heat-preview(?:[_/\-.]|$)", path)
    )


def _normalize(
    raw_formats: list[dict[str, Any]],
    duration: float | None,
    *,
    html5_media: bool = False,
) -> list[RawFormat]:
    normalized: list[RawFormat] = []
    seen_ids: set[str] = set()
    for fmt in raw_formats:
        if not isinstance(fmt, dict):
            continue
        ext = str(fmt.get("ext") or "").strip().lower()
        if ext in SKIP_EXTS:
            continue
        note = str(fmt.get("format_note") or "").strip()
        quality_hint = str(fmt.get("quality_hint") or "").strip()
        protocol = str(fmt.get("protocol") or "").lower()
        if "storyboard" in note.lower() or "mhtml" in protocol:
            continue
        format_id = str(fmt.get("format_id") or "").strip()
        if not format_id:
            # Top-level extractor info used as a fallback single format.
            format_id = "best"
        if format_id in seen_ids:
            # Make duplicate format IDs deterministic and unique.
            suffix = 2
            while f"{format_id}_{suffix}" in seen_ids:
                suffix += 1
            format_id = f"{format_id}_{suffix}"
        seen_ids.add(format_id)

        vcodec_raw = fmt.get("vcodec")
        acodec_raw = fmt.get("acodec")
        vcodec = "" if vcodec_raw in (None, "none") else str(vcodec_raw)
        acodec = "" if acodec_raw in (None, "none") else str(acodec_raw)
        url = fmt.get("url")
        video_ext_hint = str(fmt.get("video_ext") or "").strip().lower()
        direct_html5_video = html5_media and (
            video_ext_hint in VIDEO_EXTS or ext in VIDEO_EXTS
        )

        if vcodec_raw == "none" and not direct_html5_video:
            has_video = False
        elif vcodec:
            has_video = True
        else:
            has_video = (
                direct_html5_video
                or bool(fmt.get("height") or fmt.get("width"))
                or (acodec_raw is None and ext in VIDEO_EXTS)
            )

        if acodec_raw == "none" and not direct_html5_video:
            has_audio = False
        elif acodec:
            has_audio = True
        else:
            # Codec metadata is missing (common on generic/direct links). If
            # the file looks like an audio container treat it as audio-only,
            # otherwise assume a normal video-with-audio file.
            if not has_video:
                has_audio = ext in AUDIO_EXTS or bool(fmt.get("abr"))
            else:
                has_audio = True

        if direct_html5_video:
            # yt-dlp's HTML5MediaEmbed reports acodec="none" when it only saw a
            # plain <video>/<source> tag, even though muxed MP4 files have
            # audio. Treating it as a normal muxed video keeps the public
            # stream downloadable instead of dropping it as "no formats".
            has_video = True
            has_audio = True

        if has_video and not (fmt.get("height") or fmt.get("width")) and ext in AUDIO_EXTS:
            has_video = False
            has_audio = True
        if not has_video and not has_audio:
            continue

        width = _pos_int(fmt.get("width"))
        height = _pos_int(fmt.get("height"))
        if height is None and not width:
            height = _infer_height_from_url(url)
        fps = _num(fmt.get("fps"))
        audio_only = has_audio and not has_video
        size_fmt = fmt
        if width != _pos_int(fmt.get("width")) or height != _pos_int(fmt.get("height")):
            size_fmt = {**fmt, "width": width, "height": height}
        if (
            _pos_int(size_fmt.get("filesize")) is None
            and _pos_int(size_fmt.get("filesize_approx")) is None
        ):
            clen = _clen_from_url(url)
            if clen is not None:
                size_fmt = {**size_fmt, "filesize_approx": clen}
        size_bytes, size_estimated = _size_info(
            size_fmt, duration, audio_only=audio_only, has_audio=has_audio
        )

        tbr = _num(fmt.get("tbr"))
        if tbr is None:
            vbr_part = _num(fmt.get("vbr")) or 0.0
            abr_part = _num(fmt.get("abr")) or 0.0
            tbr = (vbr_part + abr_part) or None
        abr = _num(fmt.get("abr")) or _num(fmt.get("tbr"))

        normalized.append(
            RawFormat(
                id=format_id,
                ext=ext,
                has_video=has_video,
                has_audio=has_audio,
                width=width,
                height=height,
                fps=fps,
                vcodec=vcodec,
                acodec=acodec,
                size_bytes=size_bytes,
                size_estimated=size_estimated,
                tbr=tbr,
                abr=abr,
                note=note,
                protocol=protocol,
                preview=_is_preview_media_url(url),
                quality_hint=quality_hint,
                premium=note.strip().lower() == "premium",
            )
        )
    return normalized


def _short_side(fmt: RawFormat) -> int | None:
    if fmt.width and fmt.height:
        return min(fmt.width, fmt.height)
    return fmt.height or fmt.width


_QUALITY_HINT_RE = re.compile(r"^(\d{3,4})p(60)?$", re.IGNORECASE)


def _quality_identity(fmt: RawFormat) -> tuple[int, int, str, str, str, str]:
    """Return (quality_px, label, tier_name, resolution_text, token, key_token)."""
    hint = (fmt.quality_hint or "").strip()
    hint_match = _QUALITY_HINT_RE.fullmatch(hint)
    if hint_match:
        # Some platforms (Instagram's DASH manifest) publish multiple
        # bitrate/quality tiers at the same encoded pixel dimensions and
        # distinguish them with an explicit quality label. Honour that label
        # for display, sorting and deduplication.
        hint_px = int(hint_match.group(1))
        if 144 <= hint_px <= 4320:
            label = f"{hint_px}p"
            tier = resolution_tier(hint_px, fmt.height)[1]
            if fmt.width and fmt.height:
                resolution_text = f"{fmt.width} × {fmt.height}"
            elif fmt.height:
                resolution_text = f"{fmt.height}p"
            elif fmt.width:
                resolution_text = f"{fmt.width}px"
            else:
                resolution_text = f"{hint_px}p"
            return hint_px, label, tier, resolution_text, "", (
                f"hint:{hint_px}:premium" if fmt.premium else f"hint:{hint_px}"
            )
    short = _short_side(fmt)
    if not short:
        # No pixel dimensions from the extractor: fall back to the platform's
        # own label (e.g. "HD", "SD") instead of showing a generic label.
        note_label = re.sub(r"\s+", " ", fmt.note).strip()[:24] or "Original"
        note_key = note_label.lower() or "original"
        return 0, note_label, "", "", note_label, f"note:{note_key}:{fmt.height or 0}"

    label, tier, canonical = resolution_tier(short, fmt.height)
    quality_px = canonical or short or 0
    if fmt.width and fmt.height:
        resolution_text = f"{fmt.width} × {fmt.height}"
    elif fmt.height:
        resolution_text = f"{fmt.height}p"
    elif fmt.width:
        resolution_text = f"{fmt.width}px"
    else:
        resolution_text = ""
    return quality_px, label, tier, resolution_text, "", (
        f"px{quality_px}:premium" if fmt.premium else f"px{quality_px}"
    )


def _kbps_from_size(size_bytes: int | None, duration: float | None) -> float | None:
    if size_bytes and duration and duration > 0:
        return size_bytes * 8.0 / duration / 1000.0
    return None


def _friendly_pair(vcodec: str, acodec: str, *, is_video: bool) -> str:
    v = friendly_codec(vcodec, "video")
    a = friendly_codec(acodec, "audio")
    if is_video:
        if v and a:
            return f"{v} + {a}"
        return v or a or "Video + Audio"
    return a or "Audio"


def _codec_family(codec: str) -> str:
    value = (codec or "").strip().lower()
    if value.startswith(("avc", "h264", "x264")):
        return "h264"
    if value.startswith(("vp9", "vp09")):
        return "vp9"
    if value.startswith(("hev", "h265", "hevc")):
        return "hevc"
    if value.startswith(("av01", "av1")):
        return "av1"
    return "other"


def _video_codec_pref(vcodec: str) -> float:
    """Prefer source codecs that are fastest to save/convert on a phone.

    H.264 needs no video re-encode at all. When a transcode is unavoidable,
    VP9 software decoding is roughly twice as fast as AV1 dav1d on phones
    without an AV1 hardware decoder, so VP9 is preferred over AV1 at equal
    quality.
    """
    family = _codec_family(vcodec)
    if family == "h264":
        return 3.0
    if family == "vp9":
        return 2.0
    if family == "hevc":
        return 1.5
    if family == "av1":
        return 1.0
    return 0.5


def _audio_codec_pref(acodec: str) -> float:
    """Prefer AAC sources at equal quality for universal MP4 compatibility."""
    codec = (acodec or "").strip().lower()
    return 1.0 if codec.startswith(("mp4a", "aac")) else 0.0


def _audio_rank(audio: RawFormat) -> tuple[float, float, float, float]:
    kbps = audio.abr or audio.tbr or 0.0
    return (
        1.0 if audio.size_bytes is not None and not audio.size_estimated else 0.0,
        kbps,
        _audio_codec_pref(audio.acodec),
        float(audio.size_bytes or 0),
    )


def _best_audio(audio_only: list[RawFormat], allowed_exts: set[str] | None = None) -> RawFormat | None:
    candidates = audio_only
    if allowed_exts is not None:
        filtered = [a for a in candidates if a.ext in allowed_exts]
        candidates = filtered
    if not candidates:
        return None
    return max(candidates, key=_audio_rank)


def _safer(candidate: OptionSpec, existing: OptionSpec) -> bool:
    if candidate.rank > existing.rank:
        return True
    if candidate.rank == existing.rank:
        return candidate.source == "merged" and existing.source != "merged"
    return False


def build_format_catalog(info: dict[str, Any], *, ffmpeg_available: bool = True) -> FormatCatalog:
    """Build the public format groups plus internal download specs."""
    duration = _num(info.get("duration"))
    raw_list = info.get("formats")
    if not isinstance(raw_list, list) or not raw_list:
        # Some extractors return a single format at the top level.
        raw_list = [info] if info.get("url") or info.get("ext") else []
    extractor_key = str(info.get("extractor_key") or info.get("extractor") or "").strip().lower()
    html5_media = extractor_key in {"html5mediaembed", "html5"}
    formats = _normalize(
        [f for f in raw_list if isinstance(f, dict)],
        duration,
        html5_media=html5_media,
    )

    progressive = [f for f in formats if f.has_video and f.has_audio]
    video_only = [f for f in formats if f.has_video and not f.has_audio]
    audio_only = [f for f in formats if f.has_audio and not f.has_video]

    best_aac_audio = _best_audio(audio_only, {"m4a", "mp4"})
    best_m4a_audio = _best_audio(audio_only, {"m4a"})
    best_webm_audio = _best_audio(audio_only, {"webm", "weba"})
    best_any_audio = _best_audio(audio_only)

    # Candidates are deduplicated by container + quality + fps band. Adaptive
    # streams normally win over lower-bitrate progressive streams at the same
    # label, so the list stays clean (one option per quality per container).
    video_by_key: dict[tuple[Any, ...], OptionSpec] = {}

    def add_video(key: tuple[Any, ...], candidate: OptionSpec) -> None:
        existing = video_by_key.get(key)
        if existing is None or _safer(candidate, existing):
            video_by_key[key] = candidate

    # 1) Progressive (video + audio already muxed) formats.
    for fmt in progressive:
        out_ext = fmt.ext if fmt.ext in VIDEO_EXTS else "mp4"
        quality_px, q_label, tier_name, resolution_text, token, key_token = _quality_identity(fmt)
        if fmt.preview and q_label:
            q_label = f"{q_label} Trailer"
        if fmt.premium and not q_label.endswith(" Premium"):
            q_label = f"{q_label} Premium" if q_label else "Premium"
        band = fmt.fps_band
        fps_display = fmt.fps_display
        quality = f"{q_label}{band}" if band == 60 and quality_px > 0 else q_label
        kbps = fmt.tbr or _kbps_from_size(fmt.size_bytes, duration)
        spec = OptionSpec(
            id="",
            kind="video",
            output_ext=out_ext,
            format_selector=fmt.id,
            quality=quality,
            quality_label=q_label,
            quality_px=quality_px,
            fps_band=band,
            resolution_label=tier_name if quality_px else "",
            resolution=resolution_text,
            fps=fps_display,
            width=fmt.width,
            height=fmt.height,
            size_bytes=fmt.size_bytes,
            size_is_estimate=fmt.size_estimated,
            size_text=format_size_text(fmt.size_bytes, fmt.size_estimated),
            codec_text=_friendly_pair(fmt.vcodec, fmt.acodec, is_video=True),
            source="muxed",
            is_merged=False,
            needs_ffmpeg=False,
            bitrate_kbps=int(round(kbps)) if kbps else None,
            file_tag=quality,
            note="Preview trailer" if fmt.preview else "Video + Audio",
            rank=(
                fmt.direct_download,
                _video_codec_pref(fmt.vcodec) + _audio_codec_pref(fmt.acodec),
                kbps or 0.0,
                1.0 if fmt.size_bytes is not None and not fmt.size_estimated else 0.0,
                float(fmt.size_bytes or 0),
                0.0,
            ),
            video_codec=fmt.vcodec,
            audio_codec=fmt.acodec,
            premium=fmt.premium,
        )
        add_video((out_ext, key_token, band), spec)

    # 2) Adaptive video-only streams paired with the best matching audio.
    if ffmpeg_available and video_only and audio_only:
        for fmt in video_only:
            quality_px, q_label, tier_name, resolution_text, token, key_token = _quality_identity(fmt)
            if fmt.premium and not q_label.endswith(" Premium"):
                q_label = f"{q_label} Premium" if q_label else "Premium"
            band = fmt.fps_band
            fps_display = fmt.fps_display
            quality = f"{q_label}{band}" if band == 60 and quality_px > 0 else q_label

            targets: list[tuple[str, RawFormat | None]] = []
            if fmt.ext == "mp4":
                targets.append(("mp4", best_aac_audio))
            elif fmt.ext == "webm":
                targets.append(("webm", best_webm_audio))
            targets.append(("mkv", best_any_audio))

            for out_ext, audio in targets:
                if audio is None:
                    continue
                if out_ext == "mp4" and audio.ext not in {"m4a", "mp4"}:
                    continue
                if out_ext == "webm" and audio.ext not in {"webm", "weba"}:
                    continue

                total_kbps = (fmt.tbr or 0.0) + (audio.abr or audio.tbr or 0.0)
                if total_kbps <= 0:
                    total_kbps = (
                        _kbps_from_size(fmt.size_bytes, duration) or 0.0
                    ) + (_kbps_from_size(audio.size_bytes, duration) or 0.0)
                if total_kbps <= 0:
                    total_kbps = (
                        _estimate_video_kbps(fmt.width, fmt.height, fmt.fps)
                        or FALLBACK_VIDEO_KBPS
                    ) + (audio.abr or audio.tbr or FALLBACK_AUDIO_KBPS)

                size_bytes: int
                size_estimated = True
                if fmt.size_bytes is not None and audio.size_bytes is not None:
                    size_bytes = fmt.size_bytes + audio.size_bytes
                    size_estimated = fmt.size_estimated or audio.size_estimated
                else:
                    size_bytes = max(
                        1, int(total_kbps * 125.0 * _duration_for_estimate(duration))
                    )
                    size_estimated = True

                vcodec_text = friendly_codec(fmt.vcodec, "video") or "Video"
                acodec_text = friendly_codec(audio.acodec, "audio") or "Audio"
                spec = OptionSpec(
                    id="",
                    kind="video",
                    output_ext=out_ext,
                    format_selector=f"{fmt.id}+{audio.id}",
                    quality=quality,
                    quality_label=q_label,
                    quality_px=quality_px,
                    fps_band=band,
                    resolution_label=tier_name if quality_px else "",
                    resolution=resolution_text,
                    fps=fps_display,
                    width=fmt.width,
                    height=fmt.height,
                    size_bytes=size_bytes,
                    size_is_estimate=size_estimated,
                    size_text=format_size_text(size_bytes, size_estimated),
                    codec_text=f"{vcodec_text} + {acodec_text}",
                    source="merged",
                    is_merged=True,
                    needs_ffmpeg=True,
                    bitrate_kbps=int(round(total_kbps)) if total_kbps > 0 else None,
                    file_tag=quality,
                    note="Video + Audio",
                    rank=(
                        fmt.direct_download,
                        _video_codec_pref(fmt.vcodec) + _audio_codec_pref(audio.acodec),
                        total_kbps or 0.0,
                        1.0 if size_bytes is not None and not size_estimated else 0.0,
                        float(size_bytes or 0),
                        1.0,
                    ),
                    video_codec=fmt.vcodec,
                    audio_codec=audio.acodec,
                    premium=fmt.premium,
                )
                add_video((out_ext, key_token, band), spec)

    # Group video options by output extension.
    grouped_specs: dict[str, list[OptionSpec]] = {}
    for (out_ext, _key_token, _band), spec in video_by_key.items():
        grouped_specs.setdefault(out_ext, []).append(spec)

    # 3) Audio-only downloads.
    has_audio_source = bool(audio_only) or any(f.has_audio for f in progressive)
    audio_specs: list[OptionSpec] = []
    if has_audio_source:
        if best_m4a_audio is not None:
            audio = best_m4a_audio
            codec = friendly_codec(audio.acodec, "audio") or "AAC"
            kbps = audio.abr or audio.tbr
            kbps_int = int(round(kbps)) if kbps else None
            quality = f"{kbps_int} kbps" if kbps_int else "Original quality"
            codec_text = f"{codec} • {kbps_int} kbps" if kbps_int else codec
            spec = OptionSpec(
                id="",
                kind="audio",
                output_ext="m4a",
                format_selector=audio.id,
                quality=quality,
                quality_label="M4A",
                quality_px=0,
                fps_band=0,
                resolution_label="Audio",
                resolution="",
                fps=None,
                width=None,
                height=None,
                size_bytes=audio.size_bytes,
                size_is_estimate=audio.size_estimated,
                size_text=format_size_text(audio.size_bytes, audio.size_estimated),
                codec_text=codec_text,
                source="audio",
                is_merged=False,
                needs_ffmpeg=False,
                bitrate_kbps=kbps_int,
                file_tag=f"M4A {kbps_int}kbps" if kbps_int else "M4A",
                note="Audio only",
                rank=(0.0, 0.0, float(audio.size_bytes or 0), 0.0),
            )
            audio_specs.append(spec)

        if ffmpeg_available:
            audio_selector = best_any_audio.id if best_any_audio is not None else "bestaudio/best"
            mp3_size = max(
                1,
                int(
                    _duration_for_estimate(duration)
                    * MP3_BITRATE_KBPS
                    * 125.0
                ),
            )
            spec = OptionSpec(
                id="",
                kind="audio",
                output_ext="mp3",
                format_selector=audio_selector,
                quality=f"{MP3_BITRATE_KBPS} kbps",
                quality_label="MP3",
                quality_px=0,
                fps_band=0,
                resolution_label="Audio",
                resolution="",
                fps=None,
                width=None,
                height=None,
                size_bytes=mp3_size,
                size_is_estimate=True,
                size_text=format_size_text(mp3_size, True),
                codec_text=f"MP3 • {MP3_BITRATE_KBPS} kbps",
                source="extracted",
                is_merged=False,
                needs_ffmpeg=True,
                bitrate_kbps=MP3_BITRATE_KBPS,
                file_tag=f"MP3 {MP3_BITRATE_KBPS}kbps",
                note="Audio only",
                rank=(0.0, 0.0, float(mp3_size or 0), 0.0),
            )
            audio_specs.append(spec)

    for spec in audio_specs:
        grouped_specs.setdefault(spec.output_ext, []).append(spec)

    if not grouped_specs:
        if video_only and not ffmpeg_available:
            raise NoFormatsError(
                "This link only offers separate video and audio streams, and the built-in "
                "converter isn't ready on this device. Try again in a moment."
            )
        raise NoFormatsError("No downloadable video or audio formats were found for this link.")

    # Build groups in a predictable order: video first (MP4, WEBM, MKV, ...),
    # then audio (M4A, MP3).
    groups: list[dict[str, Any]] = []
    specs: dict[str, OptionSpec] = {}

    def group_sort_key(ext: str) -> tuple[int, int, str]:
        meta = FORMAT_META.get(ext)
        if meta:
            return (0 if meta["kind"] == "video" else 1, int(meta["priority"]), ext)
        kind = 0 if any(s.kind == "video" for s in grouped_specs[ext]) else 1
        return (kind, 70, ext)

    for ext in sorted(grouped_specs, key=group_sort_key):
        options = grouped_specs[ext]
        is_audio_group = all(s.kind == "audio" for s in options)
        options.sort(
            key=lambda s: (
                s.quality_px,
                s.fps_band,
                s.bitrate_kbps or 0,
                s.size_bytes or 0,
            ),
            reverse=True,
        )
        # Assign unique opaque IDs.
        for spec in options:
            oid = f"o_{secrets.token_hex(5)}"
            while oid in specs:
                oid = f"o_{secrets.token_hex(5)}"
            spec.id = oid
            specs[oid] = spec

        meta = FORMAT_META.get(ext)
        label = meta["label"] if meta else ext.upper()
        kind = "audio" if is_audio_group else "video"
        description = (
            meta["description"]
            if meta
            else ("Audio-only download." if is_audio_group else "Video format.")
        )
        groups.append(
            {
                "id": ext,
                "label": sanitize_filename(label, max_length=12, fallback=ext.upper()),
                "kind": kind,
                "description": description,
                "options": [spec.public() for spec in options],
            }
        )

    # Pick the default video option for fast saving on a phone.
    #
    # * If a ready-to-play H.264 + AAC option (1080p or higher) exists while
    #   the best resolution is 1440p/4K/8K, preselect the best compatible
    #   stream: it needs no slow video transcode at all and still looks great
    #   on phones and 1080p TVs. Higher-resolution options stay selectable.
    # * Otherwise keep the highest resolution/fps. At the same resolution/fps
    #   a YouTube HLS-only "Premium" (enhanced-bitrate) stream is preferred so
    #   the default matches the best publicly offered quality; otherwise on a
    #   quality tie prefer the codec that converts fastest (H.264 > VP9 > HEVC
    #   > AV1) so a 4K/2K transcode decodes much faster than AV1 when VP9 is
    #   available.
    video_specs = [s for s in specs.values() if s.kind == "video"]
    default_pool = video_specs or list(specs.values())
    if video_specs:
        best_video_rank = max((s.quality_px, s.fps_band) for s in video_specs)
        fast_compatible = [
            s
            for s in video_specs
            if _codec_family(s.video_codec) == "h264"
            and (
                not s.audio_codec
                or s.audio_codec.strip().lower().startswith(("mp4a", "aac"))
            )
            and s.quality_px >= 1080
        ]
        if best_video_rank[0] > 1080 and fast_compatible:
            default_spec = min(
                fast_compatible,
                key=lambda s: (
                    -s.quality_px,
                    -s.fps_band,
                    0 if s.output_ext == "mp4" else 1,
                    int((FORMAT_META.get(s.output_ext) or {}).get("priority", 70)),
                    -(s.bitrate_kbps or 0),
                    -(s.size_bytes or 0),
                    s.output_ext,
                ),
            )
        else:
            tied = [
                s for s in video_specs
                if (s.quality_px, s.fps_band) == best_video_rank
            ]
            default_spec = min(
                tied,
                key=lambda s: (
                    0 if s.premium else 1,
                    -(_video_codec_pref(s.video_codec) * 10 + _audio_codec_pref(s.audio_codec)),
                    0 if s.output_ext == "mp4" else 1,
                    int((FORMAT_META.get(s.output_ext) or {}).get("priority", 70)),
                    -(s.bitrate_kbps or 0),
                    s.output_ext,
                ),
            )
    else:
        default_spec = min(
            default_pool,
            key=lambda s: (
                0 if s.output_ext == "mp4" else 1,
                int((FORMAT_META.get(s.output_ext) or {}).get("priority", 70)),
                -(s.bitrate_kbps or 0),
                s.output_ext,
            ),
        )
    default_spec.recommended = True
    default_group = next(g for g in groups if g["id"] == default_spec.output_ext)

    # Mark the highest-quality video option across all containers. A YouTube
    # HLS-only "Premium" stream is genuinely higher quality than the standard
    # stream at the same resolution/fps, even though yt-dlp reports only an
    # inflated bitrate estimate for it.
    if video_specs:
        best = max(
            video_specs,
            key=lambda s: (
                s.quality_px,
                s.fps_band,
                1 if s.premium else 0,
                s.size_bytes or 0,
                s.bitrate_kbps or 0,
            ),
        )
        best.best_quality = True

    # Rebuild the public options now that flags are set.
    for group in groups:
        group["options"] = [specs[o["id"]].public() for o in group["options"]]

    return FormatCatalog(
        groups=groups,
        specs=specs,
        default_format=str(default_group["id"]),
        default_option_id=default_spec.id,
    )


def describe_selector(spec: OptionSpec) -> str:
    """Human readable selector for logs (never exposed to clients)."""
    return f"{spec.output_ext} [{spec.format_selector}]"


__all__ = [
    "FormatCatalog",
    "NoFormatsError",
    "OptionSpec",
    "build_format_catalog",
    "describe_selector",
]
