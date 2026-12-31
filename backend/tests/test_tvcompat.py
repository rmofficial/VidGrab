from __future__ import annotations

import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from app import tvcompat
from app.tvcompat import (
    ConversionProgress,
    MediaStreams,
    TvCompatCancelled,
    TvCompatError,
    TvCompatPaused,
    build_ffmpeg_command,
    conversion_mode,
    ensure_universal_mp4,
    is_universal_mp4,
    mp4_has_faststart,
    parse_ffmpeg_progress_block,
    parse_probe_json,
    probe_media,
)


def _box(kind: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def _faststart_mp4_bytes() -> bytes:
    return _box(b"ftyp", b"isom") + _box(b"moov", b"meta") + _box(b"mdat", b"data")


_AVCC_8BIT_420 = bytes.fromhex(
    "014d400cffe10018674d400ceca0a0fd8088000003000800000300a078a14cb0"
    "01000568ebe3cb20"
)
_AVCC_10BIT = bytes.fromhex(
    "016e000cffe10019676e000ca6cd94141fb011000003000100000300140f142996"
    "01000668ebe3cb22c0fdfafa00"
)


def _sample_stsd(entry: bytes) -> bytes:
    return _box(b"stsd", b"\0" * 4 + (1).to_bytes(4, "big") + entry)


def _mp4_trak(handler: bytes, entry: bytes) -> bytes:
    hdlr = _box(b"hdlr", b"\0" * 8 + handler + b"\0" * 12)
    return _box(b"trak", _box(b"mdia", hdlr + _box(b"minf", _box(b"stbl", _sample_stsd(entry)))))


def _universal_mp4_bytes(
    *,
    faststart: bool = True,
    avcc: bytes = _AVCC_8BIT_420,
    channels: int = 2,
    include_audio: bool = True,
) -> bytes:
    visual = (
        b"\0" * 6
        + (1).to_bytes(2, "big")
        + b"\0" * 16
        + (320).to_bytes(2, "big")
        + (240).to_bytes(2, "big")
        + b"\0" * 4
        + b"\0" * 4
        + b"\0" * 4
        + (1).to_bytes(2, "big")
        + b"\0" * 32
        + (24).to_bytes(2, "big")
        + (0xFFFF).to_bytes(2, "big")
    )
    video_entry = _box(b"avc1", visual + _box(b"avcC", avcc))
    tracks = _mp4_trak(b"vide", video_entry)
    if include_audio:
        asc = bytes([0x12, (channels & 0x0F) << 3])
        decoder_config = (
            bytes([0x04, 17, 0x40, 0x15])
            + b"\0" * 3
            + b"\0" * 4
            + b"\0" * 4
            + bytes([0x05, 2]) + asc
        )
        es_content = b"\0\x01\0" + decoder_config
        esds = _box(b"esds", b"\0" * 4 + bytes([0x03, len(es_content)]) + es_content)
        audio_fields = (
            b"\0" * 6
            + (1).to_bytes(2, "big")
            + b"\0" * 2
            + b"\0" * 2
            + b"\0" * 4
            + channels.to_bytes(2, "big")
            + (16).to_bytes(2, "big")
            + b"\0" * 2
            + b"\0" * 2
            + (44100 << 16).to_bytes(4, "big")
        )
        audio_entry = _box(b"mp4a", audio_fields + esds)
        tracks += _mp4_trak(b"soun", audio_entry)
    ftyp = _box(b"ftyp", b"isom\0\0\0\0isom")
    moov = _box(b"moov", tracks)
    mdat = _box(b"mdat", b"\0" * 32)
    return ftyp + moov + mdat if faststart else ftyp + mdat + moov


def _probe_payload(*, video="h264", pix_fmt="yuv420p", audio="aac", profile="LC", channels=2, duration=None):
    streams = [
        {
            "codec_type": "video",
            "codec_name": video,
            "profile": "High",
            "pix_fmt": pix_fmt,
            "width": 1920,
            "height": 1080,
        }
    ]
    if audio:
        streams.append(
            {
                "codec_type": "audio",
                "codec_name": audio,
                "profile": profile,
                "channels": channels,
            }
        )
    payload = {"streams": streams}
    if duration is not None:
        payload["format"] = {"duration": str(duration)}
    return payload


def _write_tool(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _fake_ffprobe(tmp_path: Path, payload: dict) -> str:
    return _write_tool(
        tmp_path / "fake-ffprobe",
        "import json, sys\n"
        f"print(json.dumps({payload!r}))\n",
    )


def _fake_ffmpeg(tmp_path: Path, *, log: Path | None = None, fail: bool = False, sleep: float = 0.0) -> str:
    lines = ["import json, pathlib, sys, time"]
    if log is not None:
        lines += [
            f"pathlib.Path({str(log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')",
        ]
    if sleep:
        lines.append(f"time.sleep({sleep!r})")
    if fail:
        lines += ["sys.stderr.write('encoder exploded\\n')", "raise SystemExit(3)"]
    else:
        lines += ["pathlib.Path(sys.argv[-1]).write_bytes(b'CONVERTED')"]
    return _write_tool(tmp_path / "fake-ffmpeg", "\n".join(lines))


@pytest.fixture(autouse=True)
def _reset_hardware_encoder_cache():
    tvcompat.reset_hardware_encoder_cache()
    yield
    tvcompat.reset_hardware_encoder_cache()


def _hardware_settings(encoder="h264_mediacodec", nice=0):
    return types.SimpleNamespace(hardware_encoder=encoder, ffmpeg_priority_nice=nice)


def test_parse_probe_json_reads_streams_and_skips_cover_art():
    payload = {
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg", "pix_fmt": "yuvj420p", "disposition": {"attached_pic": 1}},
            {"codec_type": "video", "codec_name": "h264", "profile": "High", "pix_fmt": "yuv420p", "width": 1920, "height": 1080},
            {"codec_type": "audio", "codec_name": "aac", "profile": "LC", "channels": 2},
        ]
    }
    streams = parse_probe_json(payload)
    assert streams.video_codec == "h264"
    assert streams.video_ok is True
    assert streams.audio_codec == "aac"
    assert streams.audio_profile == "LC"
    assert streams.audio_ok is True
    assert streams.width == 1920 and streams.height == 1080

    with pytest.raises(TvCompatError, match="video track"):
        parse_probe_json({"streams": [{"codec_type": "audio", "codec_name": "aac"}]})


def test_stream_compatibility_checks():
    assert MediaStreams(video_codec="h264", pix_fmt="yuv420p", audio_codec="aac", audio_profile="LC", audio_channels=2).audio_ok
    assert not MediaStreams(video_codec="h264", pix_fmt="yuv420p", audio_codec="aac", audio_profile="HE-AAC", audio_channels=2).audio_ok
    assert not MediaStreams(video_codec="h264", pix_fmt="yuv420p", audio_codec="aac", audio_profile="LC", audio_channels=6).audio_ok
    assert not MediaStreams(video_codec="h264", pix_fmt="yuv420p", audio_codec="opus", audio_channels=2).audio_ok
    assert not MediaStreams(video_codec="vp9", pix_fmt="yuv420p").video_ok
    assert not MediaStreams(video_codec="h264", pix_fmt="yuv444p").video_ok
    # Full-range 4:2:0 H.264 is still universally decodable and can be remuxed.
    assert MediaStreams(video_codec="h264", pix_fmt="yuvj420p").video_ok
    # Silent videos are still universally playable once the video is H.264.
    assert MediaStreams(video_codec="h264", pix_fmt="yuv420p").audio_ok


def test_mp4_faststart_detection(tmp_path):
    fast = tmp_path / "fast.mp4"
    fast.write_bytes(_faststart_mp4_bytes())
    assert mp4_has_faststart(fast) is True

    trailing = tmp_path / "trailing.mp4"
    trailing.write_bytes(_box(b"ftyp", b"isom") + _box(b"mdat", b"data") + _box(b"moov", b"meta"))
    assert mp4_has_faststart(trailing) is False

    assert mp4_has_faststart(tmp_path / "missing.mp4") is False


def test_conversion_mode_copy_remux_transcode(tmp_path):
    compatible = MediaStreams(video_codec="h264", pix_fmt="yuv420p", audio_codec="aac", audio_profile="LC", audio_channels=2)
    good = tmp_path / "good.mp4"
    good.write_bytes(_faststart_mp4_bytes())
    assert is_universal_mp4(compatible, good) is True
    assert conversion_mode(compatible, good) == "copy"

    non_fast = tmp_path / "slow.mp4"
    non_fast.write_bytes(_box(b"ftyp", b"isom") + _box(b"mdat", b"data") + _box(b"moov", b"meta"))
    assert is_universal_mp4(compatible, non_fast) is False
    assert conversion_mode(compatible, non_fast) == "remux"

    wrong_container = tmp_path / "good.webm"
    wrong_container.write_bytes(_faststart_mp4_bytes())
    assert is_universal_mp4(compatible, wrong_container) is False
    assert conversion_mode(compatible, wrong_container) == "remux"

    vp9 = MediaStreams(video_codec="vp9", pix_fmt="yuv420p", audio_codec="opus", audio_channels=2)
    clip = tmp_path / "clip.webm"
    clip.write_bytes(b"webm")
    assert conversion_mode(vp9, clip) == "transcode"


def test_build_ffmpeg_command_transcode_video_and_audio(tmp_path):
    source = tmp_path / "in.webm"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(video_codec="vp9", pix_fmt="yuv420p", audio_codec="opus", audio_channels=2)
    cmd = build_ffmpeg_command("ffmpeg", source, output, streams, force_transcode=True)
    joined = " ".join(cmd)
    assert "-c:v libx264" in joined
    assert "-preset ultrafast" in joined
    assert "-crf 23" in joined
    assert "-progress pipe:1" in joined
    assert "-pix_fmt yuv420p" in joined
    assert "-profile:v main" in joined
    assert "-tag:v avc1" in joined
    assert "-c:a aac" in joined
    assert "-b:a 192k" in joined
    assert "-ac 2" in joined
    assert "-ar 48000" in joined
    assert "-movflags +faststart" in joined
    assert "-map 0:v:0" in joined
    assert "-map 0:a:0?" in joined
    assert cmd[-3:] == ["-f", "mp4", str(output)]


def test_build_ffmpeg_command_transcode_keeps_compatible_audio_copy(tmp_path):
    source = tmp_path / "in.webm"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(
        video_codec="vp9",
        pix_fmt="yuv420p",
        audio_codec="aac",
        audio_profile="LC",
        audio_channels=2,
        width=3840,
        height=2160,
    )
    cmd = build_ffmpeg_command("ffmpeg", source, output, streams)
    joined = " ".join(cmd)
    assert "-c:v libx264" in joined
    assert "-c:a copy" in joined
    assert "-c:a aac" not in joined
    # 4K sources use the fastest x264 preset with a sensible CRF, and even
    # dimensions skip the scale filter.
    assert "-preset ultrafast" in joined
    assert "-crf 23" in joined
    assert "-vf" not in cmd


def test_build_ffmpeg_command_keeps_scale_filter_for_odd_or_unknown_dimensions(tmp_path):
    source = tmp_path / "in.webm"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(video_codec="vp9", pix_fmt="yuv420p", width=1921, height=1080)
    cmd = build_ffmpeg_command("ffmpeg", source, output, streams)
    assert "-vf" in cmd
    assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in cmd
    assert "-preset" in cmd and cmd[cmd.index("-preset") + 1] == "ultrafast"
    assert "-crf" in cmd and cmd[cmd.index("-crf") + 1] == "23"


def test_hardware_encode_bitrate_ladder():
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=7680, height=4320)) == "30000k"
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=3840, height=2160)) == "16000k"
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=2560, height=1440)) == "10000k"
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=1920, height=1080)) == "6000k"
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=1280, height=720)) == "3500k"
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=640, height=360)) == "2200k"
    # Portrait 4K uses the same ladder as landscape 4K.
    assert tvcompat.hardware_encode_bitrate(MediaStreams(width=2160, height=3840)) == "16000k"


def test_build_ffmpeg_command_hardware_encoder_uses_bitrate_not_crf(tmp_path):
    source = tmp_path / "in.webm"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(
        video_codec="vp9",
        pix_fmt="yuv420p",
        audio_codec="aac",
        audio_profile="LC",
        audio_channels=2,
        width=3840,
        height=2160,
    )
    cmd = build_ffmpeg_command("ffmpeg", source, output, streams, video_encoder="h264_mediacodec")
    assert cmd[cmd.index("-c:v") + 1] == "h264_mediacodec"
    assert cmd[cmd.index("-ndk_codec") + 1] == "1"
    assert cmd[cmd.index("-b:v") + 1] == "16000k"
    assert cmd[cmd.index("-maxrate") + 1] == "16000k"
    assert cmd[cmd.index("-bufsize") + 1] == "32M"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert cmd[cmd.index("-profile:v") + 1] == "main"
    assert cmd[cmd.index("-tag:v") + 1] == "avc1"
    assert "-preset" not in cmd and "-crf" not in cmd
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert cmd[-3:] == ["-f", "mp4", str(output)]


def test_ensure_universal_mp4_prefers_hardware_encoder_and_lowers_priority(tmp_path, monkeypatch):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="aac"))
    log = tmp_path / "args.json"
    ffmpeg = _fake_ffmpeg(tmp_path, log=log)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    nice_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        tvcompat,
        "_apply_process_nice",
        lambda pid, nice: nice_calls.append((pid, nice)),
    )
    mode = ensure_universal_mp4(
        _hardware_settings(nice=10),
        source,
        target,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "transcode"
    assert target.read_bytes() == b"CONVERTED"
    args = json.loads(log.read_text(encoding="utf-8"))
    assert args[args.index("-c:v") + 1] == "h264_mediacodec"
    assert args[args.index("-b:v") + 1] == "6000k"
    assert args[args.index("-c:a") + 1] == "copy"
    assert nice_calls and nice_calls[0][0] > 0 and nice_calls[0][1] == 10


def test_ensure_universal_mp4_hardware_failure_falls_back_to_libx264_and_remembers(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="opus"))
    fallback_log = tmp_path / "calls.json"
    ffmpeg = _write_tool(
        tmp_path / "fallback-ffmpeg",
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        f"log = pathlib.Path({str(fallback_log)!r})\n"
        "calls = json.loads(log.read_text()) if log.is_file() else []\n"
        "calls.append(args)\n"
        "log.write_text(json.dumps(calls))\n"
        "codec = args[args.index('-c:v') + 1] if '-c:v' in args else ''\n"
        "if codec == 'h264_mediacodec':\n"
        "    sys.stderr.write('hardware encoder unavailable\\n')\n"
        "    raise SystemExit(3)\n"
        "pathlib.Path(args[-1]).write_bytes(b'CONVERTED')\n",
    )
    settings = _hardware_settings()
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    mode = ensure_universal_mp4(
        settings,
        source,
        target,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "transcode"
    assert target.read_bytes() == b"CONVERTED"
    calls = json.loads(fallback_log.read_text(encoding="utf-8"))
    assert len(calls) == 2
    assert calls[0][calls[0].index("-c:v") + 1] == "h264_mediacodec"
    assert calls[1][calls[1].index("-c:v") + 1] == "libx264"
    assert calls[1][calls[1].index("-preset") + 1] == "ultrafast"
    assert calls[1][calls[1].index("-crf") + 1] == "23"
    assert tvcompat.hardware_encoder_available("h264_mediacodec") is False
    assert not list(tmp_path.glob("*.tv-tmp*"))

    # The second conversion goes straight to software without retrying the
    # failed hardware encoder.
    source2 = tmp_path / "media2.webm"
    source2.write_bytes(b"webm-data-2")
    target2 = tmp_path / "Final2.mp4"
    ensure_universal_mp4(
        settings,
        source2,
        target2,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    calls = json.loads(fallback_log.read_text(encoding="utf-8"))
    assert len(calls) == 3
    assert calls[2][calls[2].index("-c:v") + 1] == "libx264"


def test_hardware_failure_at_4k_does_not_disable_1440p(tmp_path):
    payload_4k = _probe_payload(video="vp9", audio="opus")
    payload_4k["streams"][0].update(width=3840, height=2160)
    probe4 = tmp_path / "probe4.py"
    probe4.write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps({payload_4k!r}))\n",
        encoding="utf-8",
    )
    probe4.chmod(0o755)
    payload_1440 = _probe_payload(video="vp9", audio="opus")
    payload_1440["streams"][0].update(width=2560, height=1440)
    probe1440 = tmp_path / "probe1440.py"
    probe1440.write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps({payload_1440!r}))\n",
        encoding="utf-8",
    )
    probe1440.chmod(0o755)
    calls_log = tmp_path / "calls.json"
    ffmpeg = _write_tool(
        tmp_path / "res-ffmpeg",
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        f"log = pathlib.Path({str(calls_log)!r})\n"
        "calls = json.loads(log.read_text()) if log.is_file() else []\n"
        "calls.append(args)\n"
        "log.write_text(json.dumps(calls))\n"
        "codec = args[args.index('-c:v') + 1] if '-c:v' in args else ''\n"
        "bitrate = args[args.index('-b:v') + 1] if '-b:v' in args else ''\n"
        "if codec == 'h264_mediacodec' and bitrate == '16000k':\n"
        "    sys.stderr.write('4K encoder limit exceeds config\\n')\n"
        "    raise SystemExit(3)\n"
        "pathlib.Path(args[-1]).write_bytes(b'CONVERTED')\n",
    )
    settings = _hardware_settings()
    source4k = tmp_path / "4k.webm"
    source4k.write_bytes(b"4k-data")
    target4k = tmp_path / "Final4k.mp4"
    ensure_universal_mp4(
        settings,
        source4k,
        target4k,
        ffmpeg_override=ffmpeg,
        ffprobe_override=str(probe4),
    )
    assert target4k.read_bytes() == b"CONVERTED"
    assert tvcompat.hardware_encoder_available("h264_mediacodec", longest_side=3840) is False
    assert tvcompat.hardware_encoder_available("h264_mediacodec", longest_side=2560) is True

    source1440 = tmp_path / "1440.webm"
    source1440.write_bytes(b"1440-data")
    target1440 = tmp_path / "Final1440.mp4"
    ensure_universal_mp4(
        settings,
        source1440,
        target1440,
        ffmpeg_override=ffmpeg,
        ffprobe_override=str(probe1440),
    )
    calls = json.loads(calls_log.read_text(encoding="utf-8"))
    # 4K hardware + 4K software fallback + 1440p hardware (not software).
    assert len(calls) == 3
    assert calls[0][calls[0].index("-c:v") + 1] == "h264_mediacodec"
    assert calls[1][calls[1].index("-c:v") + 1] == "libx264"
    assert calls[2][calls[2].index("-c:v") + 1] == "h264_mediacodec"
    assert calls[2][calls[2].index("-b:v") + 1] == "10000k"
    assert calls[2][calls[2].index("-ndk_codec") + 1] == "1"


def test_ensure_universal_mp4_uses_software_for_8k_and_audio_only_transcode(tmp_path):
    payload = _probe_payload(video="vp9", audio="opus")
    payload["streams"][0].update(width=7680, height=4320)
    ffprobe = _fake_ffprobe(tmp_path, payload)
    log = tmp_path / "args.json"
    ffmpeg = _fake_ffmpeg(tmp_path, log=log)
    source = tmp_path / "8k.webm"
    source.write_bytes(b"8k-data")
    target = tmp_path / "Final8k.mp4"
    ensure_universal_mp4(
        _hardware_settings(),
        source,
        target,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    args = json.loads(log.read_text(encoding="utf-8"))
    assert args[args.index("-c:v") + 1] == "libx264"
    assert "-crf" in args
    # 8K is skipped by MediaCodec without poisoning the cache for 4K jobs.
    assert tvcompat.hardware_encoder_available("h264_mediacodec") is True

    # Video already H.264; only incompatible audio needs transcoding, so the
    # hardware video encoder must not be invoked.
    payload2 = _probe_payload(video="h264", pix_fmt="yuv420p", audio="opus")
    ffprobe2 = _fake_ffprobe(tmp_path, payload2)
    log2 = tmp_path / "args2.json"
    ffmpeg2 = _fake_ffmpeg(tmp_path, log=log2)
    source2 = tmp_path / "audio-fix.mp4"
    source2.write_bytes(b"h264-data")
    target2 = tmp_path / "FinalAudioFix.mp4"
    ensure_universal_mp4(
        _hardware_settings(),
        source2,
        target2,
        ffmpeg_override=ffmpeg2,
        ffprobe_override=ffprobe2,
    )
    args2 = json.loads(log2.read_text(encoding="utf-8"))
    assert args2[args2.index("-c:v") + 1] == "copy"
    assert args2[args2.index("-c:a") + 1] == "aac"


def test_build_ffmpeg_command_remux_copies_streams(tmp_path):
    source = tmp_path / "in.mov"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(video_codec="h264", pix_fmt="yuv420p", audio_codec="aac", audio_profile="LC", audio_channels=2)
    cmd = build_ffmpeg_command("ffmpeg", source, output, streams)
    assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy"
    assert "-c:a" in cmd and cmd[cmd.index("-c:a") + 1] == "copy"
    assert "-movflags" in cmd and cmd[cmd.index("-movflags") + 1] == "+faststart"
    assert "libx264" not in cmd and "aac" not in cmd


def test_build_ffmpeg_command_silent_video_has_no_audio(tmp_path):
    source = tmp_path / "in.mp4"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(video_codec="h264", pix_fmt="yuv420p")
    remux = build_ffmpeg_command("ffmpeg", source, output, streams)
    assert "-an" in remux
    transcode = build_ffmpeg_command("ffmpeg", source, output, streams, force_transcode=True)
    assert "-an" in transcode
    assert "-c:a" not in transcode


def test_probe_media_with_fake_ffprobe(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload())
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"x")
    streams = probe_media(ffprobe, clip, timeout=5)
    assert streams.video_codec == "h264"
    assert streams.audio_codec == "aac"


def test_ensure_universal_mp4_copy_mode(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload())
    ffmpeg = _fake_ffmpeg(tmp_path)
    source = tmp_path / "media.mp4"
    data = _faststart_mp4_bytes()
    source.write_bytes(data)
    target = tmp_path / "Final.mp4"
    modes: list[str] = []
    mode = ensure_universal_mp4(
        object(),
        source,
        target,
        on_mode=modes.append,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "copy"
    assert modes == ["copy"]
    assert target.read_bytes() == data
    assert not source.exists()


def test_ensure_universal_mp4_remux_mode(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload())
    log = tmp_path / "args.json"
    ffmpeg = _fake_ffmpeg(tmp_path, log=log)
    source = tmp_path / "media.mov"
    source.write_bytes(b"mov-data")
    target = tmp_path / "Final.mp4"
    mode = ensure_universal_mp4(
        object(),
        source,
        target,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "remux"
    assert target.read_bytes() == b"CONVERTED"
    assert not source.exists()
    assert not list(tmp_path.glob("*.tv-tmp*"))
    args = json.loads(log.read_text(encoding="utf-8"))
    assert args[args.index("-c:v") + 1] == "copy"
    assert args[args.index("-c:a") + 1] == "copy"
    assert args[args.index("-movflags") + 1] == "+faststart"


def test_ensure_universal_mp4_transcode_mode(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="opus"))
    log = tmp_path / "args.json"
    ffmpeg = _fake_ffmpeg(tmp_path, log=log)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    modes: list[str] = []
    mode = ensure_universal_mp4(
        object(),
        source,
        target,
        on_mode=modes.append,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "transcode"
    assert modes == ["transcode"]
    assert target.read_bytes() == b"CONVERTED"
    assert not source.exists()
    args = json.loads(log.read_text(encoding="utf-8"))
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-c:a") + 1] == "aac"
    assert args[-1].endswith(".tv-tmp.mp4")


def test_ensure_universal_mp4_transcode_keeps_compatible_audio_copied(tmp_path):
    # Only the video stream is incompatible (VP9); AAC-LC stereo audio is ready
    # for MP4, so it must be stream-copied instead of re-encoded.
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="aac"))
    log = tmp_path / "args.json"
    ffmpeg = _fake_ffmpeg(tmp_path, log=log)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    mode = ensure_universal_mp4(
        object(),
        source,
        target,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "transcode"
    args = json.loads(log.read_text(encoding="utf-8"))
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-c:a") + 1] == "copy"


def test_ensure_universal_mp4_failure_keeps_source_and_cleans_temp(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="opus"))
    ffmpeg = _fake_ffmpeg(tmp_path, fail=True)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    with pytest.raises(TvCompatError, match="encoder exploded"):
        ensure_universal_mp4(
            object(),
            source,
            target,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
        )
    assert source.is_file()
    assert not target.exists()
    assert not list(tmp_path.glob("*.tv-tmp*"))


def test_ensure_universal_mp4_cancel_and_pause(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="opus"))
    ffmpeg = _fake_ffmpeg(tmp_path, sleep=10.0)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"

    cancel = threading.Event()
    timer = threading.Timer(0.35, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(TvCompatCancelled):
            ensure_universal_mp4(
                object(),
                source,
                target,
                cancel_event=cancel,
                ffmpeg_override=ffmpeg,
                ffprobe_override=ffprobe,
            )
    finally:
        timer.cancel()
    assert time.monotonic() - started < 5
    assert source.is_file() and not target.exists()

    pause = threading.Event()
    pause.set()
    with pytest.raises(TvCompatPaused):
        ensure_universal_mp4(
            object(),
            source,
            target,
            pause_event=pause,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
        )
    assert source.is_file() and not target.exists()


def test_parse_probe_json_reads_duration_for_conversion_progress():
    streams = parse_probe_json(_probe_payload(duration=12.5))
    assert streams.duration == 12.5
    streams_without = parse_probe_json(_probe_payload())
    assert streams_without.duration is None


def test_parse_ffmpeg_progress_block_computes_percent_speed_and_eta():
    progress = parse_ffmpeg_progress_block(
        {
            "frame": "300",
            "fps": "60.0",
            "out_time_us": "5000000",
            "speed": "2.50x",
        },
        duration=10.0,
    )
    assert progress.percent == 50.0
    assert progress.speed == 2.5
    assert progress.frame == 300
    assert progress.fps == 60.0
    assert progress.out_time_seconds == 5.0
    assert progress.eta_seconds == 2

    # FFmpeg's legacy out_time_ms field is also microseconds, and out_time is accepted.
    legacy = parse_ffmpeg_progress_block({"out_time_ms": "2000000", "speed": "N/A"}, 10.0)
    assert legacy.percent == 20.0
    assert legacy.speed is None
    timecode = parse_ffmpeg_progress_block({"out_time": "00:00:05.000000"}, 10.0)
    assert timecode.percent == 50.0
    no_duration = parse_ffmpeg_progress_block({"out_time_us": "5000000", "speed": "1.0x"}, None)
    assert no_duration.percent is None


def test_ensure_universal_mp4_reports_live_conversion_progress(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(video="vp9", audio="opus", duration=10.0))
    log = tmp_path / "args.json"
    ffmpeg = _write_tool(
        tmp_path / "progress-ffmpeg",
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "for frame, seconds, speed in ((30, 2.5, '2.00x'), (60, 5.0, '2.50x'), (120, 10.0, '3.00x')):\n"
        "    print(f'frame={frame}')\n"
        "    print('fps=30.0')\n"
        "    print(f'out_time_us={int(seconds * 1_000_000)}')\n"
        "    print(f'speed={speed}')\n"
        "    print('progress=continue')\n"
        "print('progress=end')\n"
        "pathlib.Path(sys.argv[-1]).write_bytes(b'CONVERTED')\n",
    )
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    seen: list[ConversionProgress] = []
    mode = ensure_universal_mp4(
        object(),
        source,
        target,
        on_progress=seen.append,
        ffmpeg_override=ffmpeg,
        ffprobe_override=ffprobe,
    )
    assert mode == "transcode"
    assert target.read_bytes() == b"CONVERTED"
    percents = [item.percent for item in seen if item.percent is not None]
    assert percents[0] == 0.0
    assert 25.0 in percents and 50.0 in percents
    assert percents[-1] == 100.0
    assert any(item.speed == 2.5 for item in seen)
    args = json.loads(log.read_text(encoding="utf-8"))
    assert args[args.index("-progress") + 1] == "pipe:1"


def test_sniff_universal_mp4_recognises_compatible_faststart_files(tmp_path):
    good = tmp_path / "good.mp4"
    good.write_bytes(_universal_mp4_bytes())
    streams = tvcompat.sniff_universal_mp4(good)
    assert streams is not None
    assert (streams.video_codec, streams.pix_fmt) == ("h264", "yuv420p")
    assert (streams.audio_codec, streams.audio_profile, streams.audio_channels) == ("aac", "LC", 2)
    assert (streams.width, streams.height) == (320, 240)

    mono = tmp_path / "mono.mp4"
    mono.write_bytes(_universal_mp4_bytes(channels=1))
    assert tvcompat.sniff_universal_mp4(mono) is not None

    silent = tmp_path / "silent.mp4"
    silent.write_bytes(_universal_mp4_bytes(include_audio=False))
    assert tvcompat.sniff_universal_mp4(silent) is not None

    # Incompatible or uncertain files must fall back to FFmpeg/ffprobe.
    slow = tmp_path / "slow.mp4"
    slow.write_bytes(_universal_mp4_bytes(faststart=False))
    assert tvcompat.sniff_universal_mp4(slow) is None
    deep = tmp_path / "deep.mp4"
    deep.write_bytes(_universal_mp4_bytes(avcc=_AVCC_10BIT))
    assert tvcompat.sniff_universal_mp4(deep) is None
    surround = tmp_path / "surround.mp4"
    surround.write_bytes(_universal_mp4_bytes(channels=6))
    assert tvcompat.sniff_universal_mp4(surround) is None
    not_mp4 = tmp_path / "good.webm"
    not_mp4.write_bytes(_universal_mp4_bytes())
    assert tvcompat.sniff_universal_mp4(not_mp4) is None


def test_ensure_universal_mp4_fast_copy_never_spawns_ffmpeg(tmp_path, monkeypatch):
    payload = _universal_mp4_bytes()
    source = tmp_path / "media.mp4"
    source.write_bytes(payload)
    target = tmp_path / "Final.mp4"

    def fail(*args, **kwargs):
        raise AssertionError("FFmpeg/ffprobe must not be resolved for compatible MP4s")

    monkeypatch.setattr(tvcompat, "_resolve_tools", fail)
    monkeypatch.setattr(tvcompat, "probe_media", fail)
    modes = []
    mode = ensure_universal_mp4(
        _hardware_settings(),
        source,
        target,
        on_mode=modes.append,
    )
    assert mode == "copy"
    assert modes == ["copy"]
    assert target.read_bytes() == payload
    assert not source.exists()

def _path_dependent_ffprobe(tmp_path: Path, source_payload: dict, output_payload: dict) -> str:
    return _write_tool(
        tmp_path / "path-ffprobe",
        "import json, sys\n"
        f"source = {source_payload!r}\n"
        f"output = {output_payload!r}\n"
        "is_output = any(part.endswith('.tv-tmp.mp4') for part in sys.argv[1:])\n"
        "print(json.dumps(output if is_output else source))\n",
    )


def test_ensure_universal_mp4_rejects_truncated_output(tmp_path):
    source_payload = _probe_payload(video="vp9", audio="opus", duration=10.0)
    output_payload = _probe_payload(video="h264", audio="aac", duration=3.0)
    ffprobe = _path_dependent_ffprobe(tmp_path, source_payload, output_payload)
    ffmpeg = _fake_ffmpeg(tmp_path)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    with pytest.raises(TvCompatError, match="incomplete or truncated"):
        ensure_universal_mp4(
            object(),
            source,
            target,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
        )
    # The bad output is discarded and the downloaded source is preserved for retry.
    assert source.is_file()
    assert not target.exists()
    assert not list(tmp_path.glob("*.tv-tmp*"))


def test_ensure_universal_mp4_rejects_output_missing_audio(tmp_path):
    source_payload = _probe_payload(video="vp9", audio="aac", duration=10.0)
    output_payload = _probe_payload(video="h264", audio=None, duration=10.0)
    ffprobe = _path_dependent_ffprobe(tmp_path, source_payload, output_payload)
    ffmpeg = _fake_ffmpeg(tmp_path)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    with pytest.raises(TvCompatError, match="audio track is missing"):
        ensure_universal_mp4(
            object(),
            source,
            target,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
        )
    assert source.is_file()
    assert not target.exists()


def test_ensure_universal_mp4_checks_expected_duration(tmp_path):
    source_payload = _probe_payload(video="vp9", audio="aac", duration=10.0)
    output_payload = _probe_payload(video="h264", audio="aac", duration=10.0)
    ffprobe = _path_dependent_ffprobe(tmp_path, source_payload, output_payload)
    ffmpeg = _fake_ffmpeg(tmp_path)
    source = tmp_path / "media.webm"
    source.write_bytes(b"webm-data")
    target = tmp_path / "Final.mp4"
    with pytest.raises(TvCompatError, match="incomplete or truncated"):
        ensure_universal_mp4(
            object(),
            source,
            target,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
            expected_duration=30.0,
        )
    assert source.is_file()
    assert not target.exists()


def test_ensure_universal_mp4_copy_mode_rejects_truncated_download(tmp_path):
    ffprobe = _fake_ffprobe(tmp_path, _probe_payload(duration=3.0))
    ffmpeg = _fake_ffmpeg(tmp_path)
    source = tmp_path / "media.mp4"
    data = _faststart_mp4_bytes()
    source.write_bytes(data)
    target = tmp_path / "Final.mp4"
    with pytest.raises(TvCompatError, match="incomplete or truncated"):
        ensure_universal_mp4(
            object(),
            source,
            target,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
            expected_duration=10.0,
        )
    # Keep the downloaded source so the transient retry can resume/retry.
    assert source.is_file()
    assert not target.exists()


def test_ensure_universal_mp4_catches_missing_hls_segment_duration(tmp_path):
    # 335 s video missing one ~5 s segment (330 s) must not pass validation.
    source_payload = _probe_payload(video="vp9", audio="aac", duration=330.0)
    output_payload = _probe_payload(video="h264", audio="aac", duration=330.0)
    ffprobe = _path_dependent_ffprobe(tmp_path, source_payload, output_payload)
    ffmpeg = _fake_ffmpeg(tmp_path)
    source = tmp_path / "media.mp4"
    source.write_bytes(b"mp4-data")
    target = tmp_path / "Final.mp4"
    with pytest.raises(TvCompatError, match="incomplete or truncated"):
        ensure_universal_mp4(
            object(),
            source,
            target,
            ffmpeg_override=ffmpeg,
            ffprobe_override=ffprobe,
            expected_duration=335.0,
        )
    assert source.is_file()
