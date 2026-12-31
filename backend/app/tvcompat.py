"""Prepare downloaded videos for universal playback (phones, players, TVs).

Every video download is delivered as an MP4 file with:

* H.264 (AVC) video, 8-bit yuv420p (Main profile, level chosen by x264)
* AAC-LC audio, at most stereo (mono/stereo AAC is copied if already valid)
* the ``moov`` atom at the front (``-movflags +faststart``)

Already-compatible MP4 files are simply moved into place. Sources whose
streams are already compatible (H.264 + AAC) are remuxed without re-encoding.
If only one stream is incompatible, that stream alone is re-encoded; the other
is copied. Old 24-inch LED TVs and set-top boxes are picky about container,
codecs, pixel format and the moov position, so the checks are strict.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("vidgrab.tvcompat")

# Keep the encoder as fast as possible on phone CPUs. ``ultrafast`` encodes
# roughly twice as fast as ``superfast`` with x264 on mobile ARM cores while
# still producing a standards-compliant H.264 Main profile stream that every
# player accepts. CRF 23 keeps the larger file-size trade-off reasonable.
VIDEO_PRESET = "ultrafast"
VIDEO_CRF = 23
VIDEO_PRESET_HIGH_RES = "ultrafast"
VIDEO_CRF_HIGH_RES = 23
HIGH_RES_MIN_HEIGHT = 1440
VIDEO_PROFILE = "main"
AUDIO_BITRATE = "192k"
UNIVERSAL_EXT = "mp4"
# Hardware encoder used on Android when enabled (VIDGRAB_HARDWARE_ENCODER).
# MediaCodec H.264 encoding offloads the heavy 4K/8K transcode from the CPU,
# which keeps the app UI responsive and is much faster than software x264.
DEFAULT_HARDWARE_ENCODER = "h264_mediacodec"
_PROBE_TIMEOUT_SECONDS = 30.0
_FFMPEG_POLL_SECONDS = 0.2
_PROGRESS_END_PERCENT = 99.9
# Remember hardware-encoder failures per resolution. A phone encoder that
# cannot handle 4K may still accelerate 1080p/1440p, so a 4K failure must not
# disable the encoder for every smaller video. ``None`` means a global failure;
# an integer is the smallest longest-side resolution that failed.
_hardware_failures: dict[str, int | None] = {}
_hardware_failures_lock = threading.Lock()


class TvCompatError(RuntimeError):
    """Raised when the downloaded video cannot be made universally playable."""


class TvCompatCancelled(Exception):
    """Raised when the job was cancelled while converting."""


class TvCompatPaused(Exception):
    """Raised when the job was paused while converting."""


@dataclass(frozen=True)
class MediaStreams:
    """The stream properties that matter for TV/player compatibility."""

    video_codec: str = ""
    video_profile: str = ""
    pix_fmt: str = ""
    width: int | None = None
    height: int | None = None
    audio_codec: str = ""
    audio_profile: str = ""
    audio_channels: int | None = None
    duration: float | None = None

    @property
    def video_ok(self) -> bool:
        # Full-range 4:2:0 (yuvj420p) is still an 8-bit H.264 stream that every
        # H.264 decoder plays; remuxing it preserves the original bitstream
        # instead of needlessly re-encoding and degrading the picture.
        return self.video_codec == "h264" and self.pix_fmt in {"yuv420p", "yuvj420p"}

    @property
    def audio_ok(self) -> bool:
        if not self.audio_codec:
            return True  # silent video is still universally playable
        if self.audio_codec != "aac":
            return False
        profile = (self.audio_profile or "").strip().lower()
        if profile and profile != "lc":
            return False
        if self.audio_channels is not None and self.audio_channels > 2:
            return False
        return True


def parse_probe_json(data: Any) -> MediaStreams:
    """Extract the first real video stream and first audio stream from ffprobe."""
    if not isinstance(data, dict):
        raise TvCompatError("FFmpeg couldn't read the downloaded video.")
    streams = data.get("streams")
    if not isinstance(streams, list):
        streams = []
    video: dict[str, Any] | None = None
    audio: dict[str, Any] | None = None
    for raw in streams:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("codec_type")
        if kind == "video" and video is None:
            disposition = raw.get("disposition")
            if isinstance(disposition, dict) and int(disposition.get("attached_pic") or 0) == 1:
                continue  # embedded cover art, not the video track
            video = raw
        elif kind == "audio" and audio is None:
            audio = raw
    if video is None:
        raise TvCompatError("The downloaded file doesn't contain a video track.")

    def _text(raw: dict[str, Any] | None, key: str) -> str:
        value = raw.get(key) if raw else None
        return str(value or "").strip()

    def _int(raw: dict[str, Any] | None, key: str) -> int | None:
        if not raw:
            return None
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    def _positive_float(raw: dict[str, Any] | None, key: str) -> float | None:
        if not raw:
            return None
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    format_info = data.get("format")
    if not isinstance(format_info, dict):
        format_info = {}
    duration = (
        _positive_float(format_info, "duration")
        or _positive_float(video, "duration")
        or _positive_float(audio, "duration")
    )

    return MediaStreams(
        video_codec=_text(video, "codec_name").lower(),
        video_profile=_text(video, "profile"),
        pix_fmt=_text(video, "pix_fmt").lower(),
        width=_int(video, "width"),
        height=_int(video, "height"),
        audio_codec=_text(audio, "codec_name").lower(),
        audio_profile=_text(audio, "profile"),
        audio_channels=_int(audio, "channels"),
        duration=duration,
    )


def ffprobe_command(ffprobe: str, path: Path) -> list[str]:
    return [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
    ]


def probe_media(ffprobe: str, path: Path, *, timeout: float = _PROBE_TIMEOUT_SECONDS) -> MediaStreams:
    try:
        result = subprocess.run(
            ffprobe_command(ffprobe, path),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TvCompatError(f"FFmpeg probe failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        tail = detail[-1][:160] if detail else f"exit {result.returncode}"
        raise TvCompatError(f"FFmpeg probe failed: {tail}")
    try:
        parsed = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise TvCompatError("FFmpeg probe returned unreadable data.") from exc
    return parse_probe_json(parsed)


def mp4_has_faststart(path: Path, *, max_boxes: int = 64) -> bool:
    """Return True when the MP4 ``moov`` atom occurs before ``mdat``."""
    try:
        total = path.stat().st_size
        with path.open("rb") as handle:
            position = 0
            for _ in range(max_boxes):
                if position + 8 > total:
                    return False
                handle.seek(position)
                header = handle.read(16)
                if len(header) < 8:
                    return False
                box_size = int.from_bytes(header[0:4], "big")
                box_type = header[4:8]
                header_len = 8
                if box_size == 1:
                    if len(header) < 16:
                        return False
                    box_size = int.from_bytes(header[8:16], "big")
                    header_len = 16
                elif box_size == 0:
                    box_size = total - position
                if box_size < header_len:
                    return False
                if box_type == b"moov":
                    return True
                if box_type == b"mdat":
                    return False
                position += box_size
    except OSError:
        return False
    return False


@dataclass(frozen=True)
class _Mp4Box:
    kind: bytes
    start: int
    end: int


def _read_mp4_box_header(handle: Any, position: int, limit: int) -> tuple[bytes, int, int] | None:
    if position + 8 > limit:
        return None
    handle.seek(position)
    header = handle.read(16)
    if len(header) < 8:
        return None
    box_size = int.from_bytes(header[0:4], "big")
    box_type = header[4:8]
    header_len = 8
    if box_size == 1:
        if len(header) < 16:
            return None
        box_size = int.from_bytes(header[8:16], "big")
        header_len = 16
    elif box_size == 0:
        box_size = limit - position
    if box_size < header_len or position + box_size > limit:
        return None
    return box_type, position + header_len, position + box_size


def _iter_mp4_boxes(handle: Any, start: int, end: int, *, max_boxes: int = 256):
    position = start
    count = 0
    while position + 8 <= end and count < max_boxes:
        parsed = _read_mp4_box_header(handle, position, end)
        if parsed is None:
            return
        box_type, payload_start, box_end = parsed
        yield _Mp4Box(box_type, payload_start, box_end)
        position = box_end
        count += 1


def _iter_mp4_boxes_bytes(data: bytes, start: int, end: int, *, max_boxes: int = 256):
    position = start
    count = 0
    while position + 8 <= end and count < max_boxes:
        box_size = int.from_bytes(data[position : position + 4], "big")
        box_type = data[position + 4 : position + 8]
        header_len = 8
        if box_size == 1:
            if position + 16 > end:
                return
            box_size = int.from_bytes(data[position + 8 : position + 16], "big")
            header_len = 16
        elif box_size == 0:
            box_size = end - position
        if box_size < header_len or position + box_size > end:
            return
        yield _Mp4Box(box_type, position + header_len, position + box_size)
        position += box_size
        count += 1


class _Mp4Bits:
    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    def read(self, bits: int) -> int:
        value = 0
        for _ in range(bits):
            byte_index = self.position >> 3
            if byte_index >= len(self.data):
                raise ValueError("unexpected end of bitstream")
            bit = (self.data[byte_index] >> (7 - (self.position & 7))) & 1
            value = (value << 1) | bit
            self.position += 1
        return value

    def ue(self) -> int:
        zeros = 0
        while self.read(1) == 0:
            zeros += 1
            if zeros > 32:
                raise ValueError("Exp-Golomb code too long")
        if zeros == 0:
            return 0
        return ((1 << zeros) - 1) + self.read(zeros)


def _unescape_h264_nal(data: bytes) -> bytes:
    out = bytearray()
    zeros = 0
    for byte in data:
        if zeros >= 2 and byte == 3:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


_H264_HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def _parse_avcc_sps(payload: bytes) -> tuple[bool, int | None, int | None]:
    if len(payload) < 7 or payload[0] != 1:
        raise ValueError("invalid avcC")
    num_sps = payload[5] & 0x1F
    position = 6
    if num_sps < 1 or position + 2 > len(payload):
        raise ValueError("missing SPS")
    sps_len = int.from_bytes(payload[position : position + 2], "big")
    position += 2
    if sps_len <= 0 or position + sps_len > len(payload):
        raise ValueError("invalid SPS length")
    sps = payload[position : position + sps_len]
    if len(sps) < 4 or (sps[0] & 0x1F) != 7:
        raise ValueError("not an SPS NAL")
    bits = _Mp4Bits(_unescape_h264_nal(sps[1:]))
    profile_idc = bits.read(8)
    bits.read(8)  # constraint flags
    bits.read(8)  # level_idc
    bits.ue()  # seq_parameter_set_id
    chroma_format_idc = 1
    separate_colour_plane = 0
    bit_depth_luma = 0
    bit_depth_chroma = 0
    if profile_idc in _H264_HIGH_PROFILES:
        chroma_format_idc = bits.ue()
        if chroma_format_idc == 3:
            separate_colour_plane = bits.read(1)
        bit_depth_luma = bits.ue()
        bit_depth_chroma = bits.ue()
    profile_ok = chroma_format_idc == 1 and separate_colour_plane == 0
    bit_depth_ok = bit_depth_luma == 0 and bit_depth_chroma == 0
    return bool(profile_ok and bit_depth_ok), chroma_format_idc, max(bit_depth_luma, bit_depth_chroma)


def _read_mp4_descriptor(data: bytes, position: int, end: int) -> tuple[int, int, int]:
    if position >= end:
        raise ValueError("missing descriptor")
    tag = data[position]
    position += 1
    size = 0
    for _ in range(4):
        if position >= end:
            raise ValueError("truncated descriptor length")
        byte = data[position]
        position += 1
        size = (size << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            break
    desc_end = position + size
    if desc_end > end:
        raise ValueError("descriptor exceeds box")
    return tag, position, desc_end


def _parse_mp4a_esds(payload: bytes, entry_channels: int | None) -> tuple[str, int | None] | None:
    if entry_channels is not None and entry_channels > 2:
        return None
    if len(payload) < 8:
        return None
    try:
        tag, start, end = _read_mp4_descriptor(payload, 4, len(payload))
        if tag != 0x03:
            return None
        position = start
        if position + 3 > end:
            return None
        position += 2  # ES_ID
        flags = payload[position]
        position += 1
        if flags & 0x80:
            position += 2
        if flags & 0x40:
            if position >= end:
                return None
            url_len = payload[position]
            position += 1 + url_len
        if flags & 0x20:
            position += 2
        if position > end:
            return None
        while position < end:
            tag2, start2, end2 = _read_mp4_descriptor(payload, position, end)
            if tag2 == 0x04:
                if start2 + 13 > end2:
                    return None
                oti = payload[start2]
                if oti not in (0x40, 0x66, 0x67, 0x68):
                    return None
                asc = b""
                cursor = start2 + 13
                if cursor < end2:
                    tag3, start3, end3 = _read_mp4_descriptor(payload, cursor, end2)
                    if tag3 == 0x05:
                        asc = payload[start3:end3]
                if not asc:
                    return None
                bits = _Mp4Bits(asc)
                audio_object_type = bits.read(5)
                if audio_object_type == 31:
                    audio_object_type = 32 + bits.read(5)
                sampling_frequency_index = bits.read(4)
                if sampling_frequency_index == 15:
                    bits.read(24)
                channel_config = bits.read(4)
                channels = channel_config or entry_channels
                if audio_object_type != 2:
                    return None
                if channels is not None and not (1 <= channels <= 2):
                    return None
                return "LC", channels
            position = end2
    except (ValueError, IndexError):
        return None
    return None


def _parse_mp4_sample_entry(entry: bytes, handler: str) -> MediaStreams | None:
    if len(entry) < 16:
        return None
    fourcc = entry[4:8]
    entry_size = len(entry)
    if handler == "vide":
        if fourcc not in {b"avc1", b"avc3"} or entry_size < 86:
            return None
        width = int.from_bytes(entry[32:34], "big") or None
        height = int.from_bytes(entry[34:36], "big") or None
        avcc: bytes | None = None
        for box in _iter_mp4_boxes_bytes(entry, 86, entry_size):
            if box.kind == b"avcC":
                avcc = entry[box.start : box.end]
                break
        if avcc is None:
            return None
        try:
            compatible, chroma, bit_depth = _parse_avcc_sps(avcc)
        except (ValueError, IndexError):
            return None
        if not compatible:
            return None
        return MediaStreams(
            video_codec="h264",
            video_profile="",
            pix_fmt="yuv420p",
            width=width,
            height=height,
        )
    if handler == "soun":
        if fourcc != b"mp4a" or entry_size < 36:
            return None
        version = int.from_bytes(entry[16:18], "big")
        if version != 0:
            return None
        entry_channels = int.from_bytes(entry[24:26], "big") or None
        esds: bytes | None = None
        for box in _iter_mp4_boxes_bytes(entry, 36, entry_size):
            if box.kind == b"esds":
                esds = entry[box.start : box.end]
                break
        if esds is None:
            return None
        parsed = _parse_mp4a_esds(esds, entry_channels)
        if parsed is None:
            return None
        profile, channels = parsed
        return MediaStreams(
            video_codec="",
            audio_codec="aac",
            audio_profile=profile,
            audio_channels=channels,
        )
    return None


def sniff_universal_mp4(path: Path) -> MediaStreams | None:
    """Fast pure-Python compatibility check for an already-universal MP4.

    Returns :class:`MediaStreams` when the file is faststart (``moov`` before
    ``mdat``), has an H.264 8-bit 4:2:0 video track and either no audio or
    AAC-LC audio with at most stereo channels. Returns ``None`` for anything
    uncertain or incompatible so callers fall back to the full FFmpeg probe.
    This avoids spawning FFmpeg/ffprobe (and waiting for their extraction) for
    the common direct H.264/AAC MP4 download.
    """
    path = Path(path)
    if path.suffix.lower() != ".mp4":
        return None
    try:
        total = path.stat().st_size
        if total < 32:
            return None
        with path.open("rb") as handle:
            saw_ftyp = False
            moov: _Mp4Box | None = None
            saw_mdat = False
            for box in _iter_mp4_boxes(handle, 0, total, max_boxes=512):
                if box.kind == b"ftyp":
                    saw_ftyp = True
                elif box.kind == b"moov":
                    if saw_mdat:
                        return None
                    moov = box
                elif box.kind == b"mdat":
                    if moov is None:
                        return None
                    saw_mdat = True
            if not (saw_ftyp and moov is not None and saw_mdat):
                return None

            video: MediaStreams | None = None
            audio: MediaStreams | None = None
            for trak in _iter_mp4_boxes(handle, moov.start, moov.end, max_boxes=256):
                if trak.kind != b"trak":
                    continue
                handler = ""
                stsd: _Mp4Box | None = None
                for mdia in _iter_mp4_boxes(handle, trak.start, trak.end, max_boxes=64):
                    if mdia.kind != b"mdia":
                        continue
                    for child in _iter_mp4_boxes(handle, mdia.start, mdia.end, max_boxes=64):
                        if child.kind == b"hdlr":
                            handle.seek(child.start)
                            header = handle.read(12)
                            if len(header) >= 12:
                                handler = header[8:12].decode("latin1")
                        elif child.kind == b"minf":
                            for minf_child in _iter_mp4_boxes(handle, child.start, child.end, max_boxes=64):
                                if minf_child.kind != b"stbl":
                                    continue
                                for stbl_child in _iter_mp4_boxes(
                                    handle, minf_child.start, minf_child.end, max_boxes=64
                                ):
                                    if stbl_child.kind == b"stsd":
                                        stsd = stbl_child
                if handler not in {"vide", "soun"} or stsd is None:
                    continue
                if stsd.end - stsd.start < 16:
                    return None
                handle.seek(stsd.start)
                header = handle.read(16)
                if len(header) < 16:
                    return None
                entry_count = int.from_bytes(header[4:8], "big")
                if entry_count < 1:
                    return None
                entry_size = int.from_bytes(header[8:12], "big")
                # Keep the read bounded; real sample entries are a few hundred
                # bytes, and anything huge should go through ffprobe instead.
                if entry_size < 8 or entry_size > 1024 * 1024:
                    return None
                if stsd.start + 8 + entry_size > stsd.end:
                    return None
                entry = header[8:16] + handle.read(entry_size - 8)
                if len(entry) != entry_size:
                    return None
                parsed = _parse_mp4_sample_entry(entry, handler)
                if parsed is None:
                    return None
                if handler == "vide":
                    if video is None:
                        video = parsed
                elif audio is None:
                    audio = parsed
            if video is None:
                return None
            streams = MediaStreams(
                video_codec=video.video_codec,
                video_profile=video.video_profile,
                pix_fmt=video.pix_fmt,
                width=video.width,
                height=video.height,
                audio_codec=audio.audio_codec if audio else "",
                audio_profile=audio.audio_profile if audio else "",
                audio_channels=audio.audio_channels if audio else None,
            )
            if streams.video_ok and streams.audio_ok:
                return streams
            return None
    except (OSError, ValueError, IndexError):
        return None


def is_universal_mp4(streams: MediaStreams, path: Path) -> bool:
    if path.suffix.lower() != ".mp4":
        return False
    return bool(streams.video_ok and streams.audio_ok and mp4_has_faststart(path))


def conversion_mode(streams: MediaStreams, source: Path) -> str:
    """Return ``copy`` for ready MP4s, ``remux`` for stream copy, else ``transcode``."""
    if is_universal_mp4(streams, source):
        return "copy"
    if streams.video_ok and streams.audio_ok:
        return "remux"
    return "transcode"


def video_encode_tuning(streams: MediaStreams) -> tuple[str, int]:
    """Pick the x264 preset/CRF for this source's resolution."""
    height = streams.height or 0
    if height >= HIGH_RES_MIN_HEIGHT:
        return VIDEO_PRESET_HIGH_RES, VIDEO_CRF_HIGH_RES
    return VIDEO_PRESET, VIDEO_CRF


# Target bitrates for hardware H.264 encoding.  MediaCodec expects a bitrate
# based rate-control configuration instead of x264's CRF/preset options.
_HARDWARE_BITRATE_LADDER: tuple[tuple[int, str], ...] = (
    (7000, "30000k"),  # 8K (7680 wide / 4320 tall)
    (3500, "16000k"),  # 4K
    (2500, "10000k"),  # 1440p
    (1800, "6000k"),   # 1080p
    (1200, "3500k"),   # 720p
)
_HARDWARE_DEFAULT_BITRATE = "2200k"


def hardware_encode_bitrate(streams: MediaStreams) -> str:
    """Pick a sensible H.264 bitrate for the source resolution."""
    longest = max(int(streams.width or 0), int(streams.height or 0))
    for threshold, bitrate in _HARDWARE_BITRATE_LADDER:
        if longest >= threshold:
            return bitrate
    return _HARDWARE_DEFAULT_BITRATE


def _double_bitrate(value: str) -> str:
    text = str(value or "").strip().lower()
    multiplier = 1
    if text.endswith("k"):
        base = text[:-1]
        multiplier = 1000
    elif text.endswith("m"):
        base = text[:-1]
        multiplier = 1_000_000
    else:
        base = text
    try:
        numeric = max(1, int(float(base) * multiplier * 2))
    except (TypeError, ValueError):
        numeric = 4_400_000
    if numeric % 1_000_000 == 0:
        return f"{numeric // 1_000_000}M"
    return f"{max(1, numeric // 1000)}k"


def hardware_encoder_available(encoder: str, *, longest_side: int | None = None) -> bool:
    """False when this encoder already failed for this source resolution.

    Without ``longest_side`` (or after a global failure) any remembered failure
    reports False. With a resolution, failures at the same or larger resolution
    disable the hardware path while smaller videos can still try it.
    """
    name = (encoder or "").strip()
    if not name:
        return False
    with _hardware_failures_lock:
        if name not in _hardware_failures:
            return True
        failed_at = _hardware_failures[name]
    if failed_at is None or longest_side is None:
        return False
    try:
        side = int(longest_side)
    except (TypeError, ValueError):
        return False
    return side < failed_at


def mark_hardware_encoder_failed(encoder: str, *, longest_side: int | None = None) -> None:
    name = (encoder or "").strip()
    if not name:
        return
    side: int | None = None
    if longest_side is not None:
        try:
            parsed = int(longest_side)
        except (TypeError, ValueError):
            parsed = 0
        if parsed > 0:
            side = parsed
    with _hardware_failures_lock:
        existing = _hardware_failures.get(name)
        if name in _hardware_failures and existing is None:
            return
        if side is None:
            _hardware_failures[name] = None
        elif name not in _hardware_failures or existing is None:
            _hardware_failures[name] = side
        else:
            _hardware_failures[name] = min(existing, side)


def reset_hardware_encoder_cache() -> None:
    """Clear remembered hardware-encoder failures (mainly for tests)."""
    with _hardware_failures_lock:
        _hardware_failures.clear()


def _needs_even_dimensions_scale(streams: MediaStreams) -> bool:
    """True when dimensions are unknown or odd (H.264 4:2:0 needs even sizes)."""
    width = streams.width
    height = streams.height
    if not width or not height:
        return True
    return bool(width % 2 or height % 2)


@dataclass(frozen=True)
class ConversionProgress:
    """Live progress of one FFmpeg pass (remux or transcode)."""

    percent: float | None = None
    speed: float | None = None
    frame: int | None = None
    fps: float | None = None
    out_time_seconds: float | None = None
    eta_seconds: int | None = None


def _parse_out_time_seconds(block: dict[str, str]) -> float | None:
    for key in ("out_time_us", "out_time_ms"):
        raw = block.get(key)
        if raw is None or raw == "N/A":
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value >= 0:
            # FFmpeg's out_time_ms has historically been microseconds too.
            return value / 1_000_000.0
    raw_time = (block.get("out_time") or "").strip()
    if raw_time and raw_time != "N/A":
        parts = raw_time.split(":")
        if len(parts) == 3:
            try:
                return max(0.0, int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
            except (TypeError, ValueError):
                return None
    return None


def _parse_positive_float_value(raw: Any) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip().lower().rstrip("x")
    if not text or text in {"n/a", "nan"}:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def parse_ffmpeg_progress_block(
    block: dict[str, str], duration: float | None
) -> ConversionProgress:
    """Turn one ``-progress pipe:1`` key/value block into UI-friendly progress."""
    out_time = _parse_out_time_seconds(block)
    speed = _parse_positive_float_value(block.get("speed"))
    frame: int | None = None
    try:
        parsed_frame = int(str(block.get("frame", "")).strip())
        if parsed_frame >= 0:
            frame = parsed_frame
    except (TypeError, ValueError):
        frame = None
    fps = _parse_positive_float_value(block.get("fps"))

    percent: float | None = None
    eta: int | None = None
    if duration and duration > 0 and out_time is not None:
        percent = max(0.0, min(_PROGRESS_END_PERCENT, (out_time / duration) * 100.0))
        percent = round(percent, 2)
        if speed and percent < _PROGRESS_END_PERCENT:
            media_remaining = max(0.0, duration - out_time)
            eta = max(0, int(round(media_remaining / speed)))
        elif percent >= _PROGRESS_END_PERCENT:
            eta = 0
    return ConversionProgress(
        percent=percent,
        speed=speed,
        frame=frame,
        fps=fps,
        out_time_seconds=out_time,
        eta_seconds=eta,
    )


def build_ffmpeg_command(
    ffmpeg: str,
    source: Path,
    output: Path,
    streams: MediaStreams,
    *,
    force_transcode: bool = False,
    video_preset: str | None = None,
    video_crf: int | None = None,
    video_bitrate: str | None = None,
    video_encoder: str | None = None,
    audio_bitrate: str = AUDIO_BITRATE,
) -> list[str]:
    """Build the FFmpeg command that writes a universal MP4 to ``output``."""
    transcode_video = force_transcode or not streams.video_ok
    # Only re-encode a stream that is actually incompatible. Previously the
    # transcode path forced audio re-encoding too, wasting time even when the
    # source already carried compatible AAC-LC stereo audio.
    transcode_audio = bool(streams.audio_codec) and not streams.audio_ok
    if video_preset is None or video_crf is None:
        default_preset, default_crf = video_encode_tuning(streams)
        video_preset = video_preset or default_preset
        video_crf = default_crf if video_crf is None else video_crf

    cmd: list[str] = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-progress",
        "pipe:1",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-dn",
        "-map_metadata",
        "0",
    ]
    if not transcode_video:
        cmd += ["-c:v", "copy", "-tag:v", "avc1"]
    else:
        encoder = (video_encoder or "").strip()
        if encoder:
            bitrate = (video_bitrate or hardware_encode_bitrate(streams)).strip()
            # MediaCodec exposes bitrate based rate control instead of x264's
            # CRF/preset options; CBR with a 2x buffer keeps 4K/8K output
            # stable and plays back on TVs the same way as the x264 path.
            cmd += [
                "-c:v",
                encoder,
                # FFmpeg's MediaCodec encoders default to JNI, which requires
                # a registered Java VM. FFmpeg runs as a standalone subprocess
                # here, so use the NDK backend (no JVM needed).
                "-ndk_codec",
                "1",
                "-b:v",
                bitrate,
                "-maxrate",
                bitrate,
                "-bufsize",
                _double_bitrate(bitrate),
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                VIDEO_PROFILE,
                "-tag:v",
                "avc1",
            ]
        else:
            cmd += [
                "-c:v",
                "libx264",
                "-preset",
                video_preset,
                "-crf",
                str(video_crf),
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                VIDEO_PROFILE,
                "-tag:v",
                "avc1",
            ]
        if _needs_even_dimensions_scale(streams):
            # yuv420p needs even dimensions; trim at most one pixel if odd.
            cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    if not transcode_audio:
        if streams.audio_codec:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-an"]
    else:
        cmd += [
            "-c:a",
            "aac",
            "-b:a",
            audio_bitrate,
            "-ac",
            "2",
            "-ar",
            "48000",
        ]
    cmd += ["-movflags", "+faststart", "-f", "mp4", str(output)]
    return cmd


def _resolve_tools(settings: Any) -> tuple[str, str]:
    # Imported lazily so the standalone analyzer/tests don't create a cycle.
    from .analyzer import _find_binary

    # The embedded app extracts its bundled FFmpeg payload in the background
    # while the download is already running. Wait here — the first moment
    # FFmpeg/ffprobe is actually needed — instead of before the download.
    try:
        from .runtime import ensure_ffmpeg_ready

        ensure_ffmpeg_ready()
    except Exception as exc:  # noqa: BLE001 - surface as a conversion error
        raise TvCompatError("Built-in FFmpeg isn't available to prepare this video.") from exc

    ffmpeg = _find_binary(settings, "ffmpeg") or shutil.which("ffmpeg")
    ffprobe = _find_binary(settings, "ffprobe") or shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise TvCompatError("Built-in FFmpeg isn't available to prepare this video.")
    return str(ffmpeg), str(ffprobe)


def _stop_process(process: subprocess.Popen[Any]) -> None:
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=4)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _apply_process_nice(pid: int, nice_value: int) -> None:
    """Lower a child process's CPU priority so the app UI stays responsive."""
    try:
        value = int(nice_value or 0)
    except (TypeError, ValueError):
        return
    if value <= 0:
        return
    value = max(0, min(19, value))
    setpriority = getattr(os, "setpriority", None)
    if setpriority is None:
        return
    try:
        setpriority(getattr(os, "PRIO_PROCESS", 0), int(pid), value)
    except (OSError, ValueError):
        logger.debug("Could not lower FFmpeg process priority", exc_info=True)


def hardware_encoder_supports_source(streams: MediaStreams) -> bool:
    """MediaCodec H.264 encoders on phones top out at 4K; keep 8K on x264."""
    width = int(streams.width or 0)
    height = int(streams.height or 0)
    longest = max(width, height)
    if longest <= 0:
        return True
    return longest <= 4096


def _validate_prepared_output(
    ffprobe: str,
    output: Path,
    source_streams: MediaStreams,
    *,
    expected_duration: float | None = None,
) -> MediaStreams:
    """Verify the prepared MP4 has both streams and is not truncated."""
    output_streams = probe_media(ffprobe, output)
    if source_streams.audio_codec and not output_streams.audio_codec:
        raise TvCompatError(
            "The downloaded media is incomplete or truncated: the audio track is missing."
        )
    reference = source_streams.duration
    if expected_duration and expected_duration > 0:
        if reference is None or expected_duration > reference:
            reference = float(expected_duration)
    output_duration = output_streams.duration
    if reference and output_duration:
        if output_duration + _duration_tolerance(reference) < reference:
            raise TvCompatError(
                "The downloaded media is incomplete or truncated "
                f"({output_duration:.1f}s of {reference:.1f}s expected)."
            )
    return output_streams


def _duration_tolerance(reference: float) -> float:
    """Allow container/rounding drift but catch a missing HLS segment (~5 s)."""
    return min(5.0, max(1.0, reference * 0.01))


def ensure_universal_mp4(
    settings: Any,
    source: Path,
    target: Path,
    *,
    on_mode: Callable[[str], None] | None = None,
    on_progress: Callable[[ConversionProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    ffmpeg_override: str | None = None,
    ffprobe_override: str | None = None,
    timeout: float | None = None,
    expected_duration: float | None = None,
) -> str:
    """Make ``target`` a universal MP4 from ``source`` and return the mode used.

    Modes: ``copy`` (already compatible, moved into place), ``remux`` (stream
    copy with faststart) or ``transcode`` (H.264/AAC conversion of any
    incompatible stream). ``target`` must end in ``.mp4`` in normal use.

    For remux/transcode paths the prepared output is probed before it replaces
    ``target``: a missing audio track or a duration noticeably shorter than
    the downloaded source / ``expected_duration`` is treated as an incomplete
    download instead of being marked ready.
    """
    source = Path(source)
    target = Path(target)
    if not source.is_file():
        raise TvCompatError("The downloaded video file could not be found.")
    target.parent.mkdir(parents=True, exist_ok=True)

    # Fast path: a direct H.264/AAC faststart MP4 is already universally
    # compatible. Move it into place without waiting for FFmpeg extraction or
    # spawning ffprobe at all. Anything uncertain falls back to the full probe.
    fast_streams = sniff_universal_mp4(source)
    cancel_event_checks = (
        (cancel_event, TvCompatCancelled),
        (pause_event, TvCompatPaused),
    )
    if fast_streams is not None:
        mode = conversion_mode(fast_streams, source)
        if mode == "copy":
            for event, exc_type in cancel_event_checks:
                if event is not None and event.is_set():
                    raise exc_type()
            if on_mode:
                on_mode("copy")
            if source.resolve() != target.resolve():
                if target.exists():
                    target.unlink()
                try:
                    os.replace(source, target)
                except OSError:
                    shutil.move(str(source), str(target))
            return "copy"

    if ffmpeg_override and ffprobe_override:
        ffmpeg, ffprobe = ffmpeg_override, ffprobe_override
    else:
        ffmpeg, ffprobe = _resolve_tools(settings)

    streams = probe_media(ffprobe, source)
    if cancel_event is not None and cancel_event.is_set():
        raise TvCompatCancelled()
    if pause_event is not None and pause_event.is_set():
        raise TvCompatPaused()
    mode = conversion_mode(streams, source)

    if mode == "copy":
        if cancel_event is not None and cancel_event.is_set():
            raise TvCompatCancelled()
        if pause_event is not None and pause_event.is_set():
            raise TvCompatPaused()
        if expected_duration and expected_duration > 0 and streams.duration:
            if streams.duration + _duration_tolerance(expected_duration) < expected_duration:
                raise TvCompatError(
                    "The downloaded media is incomplete or truncated "
                    f"({streams.duration:.1f}s of {expected_duration:.1f}s expected)."
                )
        if on_mode:
            on_mode("copy")
        if source.resolve() != target.resolve():
            if target.exists():
                target.unlink()
            try:
                os.replace(source, target)
            except OSError:
                shutil.move(str(source), str(target))
        return "copy"

    if on_mode:
        on_mode(mode)
    temp_output = target.with_name(f"{target.stem}.tv-tmp.mp4")
    error_log = target.with_name(f"{target.stem}.tv-tmp.log")
    _safe_unlink(temp_output)
    _safe_unlink(error_log)

    hardware_encoder = str(getattr(settings, "hardware_encoder", "") or "").strip()
    try:
        nice_level = int(getattr(settings, "ffmpeg_priority_nice", 0) or 0)
    except (TypeError, ValueError):
        nice_level = 0
    duration = streams.duration

    def report_progress(progress: ConversionProgress) -> None:
        if on_progress is None:
            return
        try:
            on_progress(progress)
        except Exception:  # noqa: BLE001 - UI/status callbacks must never abort FFmpeg
            logger.debug("Conversion progress callback failed", exc_info=True)

    if on_progress is not None and duration:
        report_progress(ConversionProgress(percent=0.0, eta_seconds=None))

    started = time.monotonic()

    def run_ffmpeg_pass(cmd: list[str]) -> int:
        reader_thread: threading.Thread | None = None
        with error_log.open("wb") as err_handle:
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err_handle,
            )
            # Set priority from the parent after spawn instead of preexec_fn:
            # preexec_fn is unsafe in this multi-threaded server process.
            _apply_process_nice(process.pid, nice_level)

            def _drain_progress() -> None:
                stream = process.stdout
                if stream is None:
                    return
                block: dict[str, str] = {}
                try:
                    for raw_line in iter(stream.readline, b""):
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        key, sep, value = line.partition("=")
                        if not sep:
                            continue
                        key = key.strip()
                        block[key] = value.strip()
                        if key == "progress":
                            report_progress(parse_ffmpeg_progress_block(block, duration))
                            block = {}
                    if block:
                        report_progress(parse_ffmpeg_progress_block(block, duration))
                except Exception:  # noqa: BLE001 - closed pipe during cancel/kill
                    pass
                finally:
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass

            reader_thread = threading.Thread(
                target=_drain_progress, name="vidgrab-ffmpeg-progress", daemon=True
            )
            reader_thread.start()
            try:
                while True:
                    code = process.poll()
                    if code is not None:
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        _stop_process(process)
                        raise TvCompatCancelled()
                    if pause_event is not None and pause_event.is_set():
                        _stop_process(process)
                        raise TvCompatPaused()
                    if timeout is not None and time.monotonic() - started > timeout:
                        _stop_process(process)
                        raise TvCompatError("FFmpeg conversion took too long and was stopped.")
                    time.sleep(_FFMPEG_POLL_SECONDS)
            except BaseException:
                if process.poll() is None:
                    _stop_process(process)
                raise
            finally:
                if reader_thread is not None:
                    reader_thread.join(timeout=2.0)
        return int(code or 0)

    # Hardware encoding is attempted only when the video stream itself needs
    # re-encoding (VP9/AV1/HEVC) and the source fits MediaCodec's 4K limit.
    # A failed hardware pass falls back transparently to software libx264.
    source_longest = max(int(streams.width or 0), int(streams.height or 0))
    attempts: list[str | None] = [None]
    if (
        not streams.video_ok
        and hardware_encoder
        and hardware_encoder_supports_source(streams)
        and hardware_encoder_available(hardware_encoder, longest_side=source_longest)
    ):
        attempts = [hardware_encoder, None]

    last_detail = ""
    last_code: int | None = None
    succeeded = False
    try:
        for attempt_index, encoder in enumerate(attempts):
            if attempt_index > 0:
                _safe_unlink(temp_output)
                _safe_unlink(error_log)
                if on_progress is not None and duration:
                    report_progress(ConversionProgress(percent=0.0, eta_seconds=None))
            cmd = build_ffmpeg_command(
                ffmpeg,
                source,
                temp_output,
                streams,
                # Per-stream compatibility decides what to re-encode: a video-only
                # mismatch keeps compatible audio copied instead of re-encoding it.
                force_transcode=False,
                video_encoder=encoder,
            )
            code = run_ffmpeg_pass(cmd)
            if code == 0 and temp_output.is_file() and temp_output.stat().st_size > 0:
                succeeded = True
                break
            try:
                detail = error_log.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                detail = ""
            if detail:
                tail = detail.splitlines()[-1][:200]
            elif code != 0:
                tail = f"exit {code}"
            else:
                tail = "empty output"
            last_detail = tail
            last_code = code
            if encoder:
                mark_hardware_encoder_failed(encoder, longest_side=source_longest)
                logger.warning(
                    "Hardware encoder %s failed (%s); retrying with libx264",
                    encoder,
                    tail,
                )
                continue
            raise TvCompatError(f"FFmpeg couldn't prepare this video for playback: {tail}")
        if not succeeded:
            detail = last_detail or (f"exit {last_code}" if last_code is not None else "conversion failed")
            raise TvCompatError(f"FFmpeg couldn't prepare this video for playback: {detail}")
        _validate_prepared_output(
            ffprobe,
            temp_output,
            streams,
            expected_duration=expected_duration,
        )
        if target.exists():
            target.unlink()
        os.replace(temp_output, target)
        if on_progress is not None:
            report_progress(
                ConversionProgress(
                    percent=100.0,
                    out_time_seconds=duration,
                    eta_seconds=0,
                )
            )
    finally:
        _safe_unlink(temp_output)
        _safe_unlink(error_log)

    if source.resolve() != target.resolve():
        _safe_unlink(source)
    return mode


__all__ = [
    "ConversionProgress",
    "MediaStreams",
    "TvCompatCancelled",
    "TvCompatError",
    "TvCompatPaused",
    "DEFAULT_HARDWARE_ENCODER",
    "UNIVERSAL_EXT",
    "build_ffmpeg_command",
    "conversion_mode",
    "ensure_universal_mp4",
    "ffprobe_command",
    "hardware_encode_bitrate",
    "hardware_encoder_available",
    "hardware_encoder_supports_source",
    "is_universal_mp4",
    "mark_hardware_encoder_failed",
    "mp4_has_faststart",
    "parse_ffmpeg_progress_block",
    "parse_probe_json",
    "probe_media",
    "reset_hardware_encoder_cache",
    "sniff_universal_mp4",
    "video_encode_tuning",
]
