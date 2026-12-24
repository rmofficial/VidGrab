from __future__ import annotations

import json
import sys
import threading
import time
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
    assert "-preset superfast" in joined
    assert "-crf 21" in joined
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
    # 4K sources keep the fast x264 preset with a quality-preserving CRF, and
    # even dimensions skip the scale filter.
    assert "-preset superfast" in joined
    assert "-crf 22" in joined
    assert "-vf" not in cmd


def test_build_ffmpeg_command_keeps_scale_filter_for_odd_or_unknown_dimensions(tmp_path):
    source = tmp_path / "in.webm"
    output = tmp_path / "out.mp4"
    streams = MediaStreams(video_codec="vp9", pix_fmt="yuv420p", width=1921, height=1080)
    cmd = build_ffmpeg_command("ffmpeg", source, output, streams)
    assert "-vf" in cmd
    assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in cmd
    assert "-preset" in cmd and cmd[cmd.index("-preset") + 1] == "superfast"
    assert "-crf" in cmd and cmd[cmd.index("-crf") + 1] == "21"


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
