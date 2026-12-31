from __future__ import annotations

import copy

import pytest

from app.formats import NoFormatsError, build_format_catalog


def _fmt(
    format_id,
    ext,
    *,
    vcodec="none",
    acodec="none",
    height=None,
    width=None,
    fps=None,
    tbr=None,
    abr=None,
    filesize=None,
    filesize_approx=None,
    protocol="https",
    note=None,
    url=None,
):
    data = {
        "format_id": format_id,
        "ext": ext,
        "vcodec": vcodec,
        "acodec": acodec,
        "height": height,
        "width": width,
        "fps": fps,
        "tbr": tbr,
        "abr": abr,
        "protocol": protocol,
    }
    if filesize is not None:
        data["filesize"] = filesize
    if filesize_approx is not None:
        data["filesize_approx"] = filesize_approx
    if note is not None:
        data["format_note"] = note
    if url is not None:
        data["url"] = url
    return data


def youtube_like_info():
    return {
        "title": "Big Buck Bunny",
        "duration": 240,
        "formats": [
            _fmt("sb0", "mhtml", protocol="mhtml", note="storyboard"),
            _fmt("18", "mp4", vcodec="avc1.42001E", acodec="mp4a.40.2", height=360, width=640, fps=30, tbr=500, filesize=15_000_000),
            _fmt("22", "mp4", vcodec="avc1.64001F", acodec="mp4a.40.2", height=720, width=1280, fps=30, tbr=1500, filesize=45_000_000),
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=4500, filesize=135_000_000, note="1080p"),
            _fmt("299", "mp4", vcodec="avc1.64002A", height=1080, width=1920, fps=60, tbr=6500, filesize=195_000_000, note="1080p60"),
            # HLS duplicate with an inflated bitrate estimate: direct HTTPS must win.
            _fmt("312", "mp4", vcodec="avc1.64002A", height=1080, width=1920, fps=60, tbr=12000, protocol="m3u8_native"),
            _fmt("303", "webm", vcodec="vp9", height=1080, width=1920, fps=60, tbr=5000, filesize=150_000_000),
            _fmt("248", "webm", vcodec="vp9", height=1080, width=1920, fps=30, tbr=2500, filesize=75_000_000),
            _fmt("247", "webm", vcodec="vp9", height=720, width=1280, fps=30, tbr=1200, filesize=36_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=130, tbr=130, filesize=3_900_000),
            _fmt("251", "webm", acodec="opus", abr=150, tbr=150, filesize=4_500_000),
        ],
    }


def _group(catalog, ext):
    return next((g for g in catalog.groups if g["id"] == ext), None)


def test_youtube_like_catalog_has_expected_groups_and_sizes():
    catalog = build_format_catalog(youtube_like_info(), ffmpeg_available=True)
    assert [g["id"] for g in catalog.groups] == ["mp4", "webm", "mkv", "m4a", "mp3"]

    mp4 = _group(catalog, "mp4")
    assert [o["quality"] for o in mp4["options"]] == ["1080p60", "1080p", "720p", "360p"]
    top = mp4["options"][0]
    assert top["codec_text"] == "H.264 + AAC"
    assert top["size_bytes"] == 195_000_000 + 3_900_000
    assert top["size_text"] == "190 MB"
    assert top["size_is_estimate"] is False
    assert top["source"] == "merged" and top["is_merged"] is True
    # 720p/360p come from progressive streams and need no merge.
    assert mp4["options"][2]["source"] == "muxed"
    assert mp4["options"][2]["is_merged"] is False
    # The HLS duplicate must not appear.
    assert catalog.specs[top["id"]].format_selector == "299+140"

    webm = _group(catalog, "webm")
    assert [o["quality"] for o in webm["options"]] == ["1080p60", "1080p", "720p"]
    assert webm["options"][0]["codec_text"] == "VP9 + Opus"
    assert catalog.specs[webm["options"][0]["id"]].format_selector == "303+251"
    assert webm["options"][0]["size_bytes"] == 154_500_000
    assert webm["options"][0]["size_text"] == "147 MB"

    mkv = _group(catalog, "mkv")
    assert [o["quality"] for o in mkv["options"]] == ["1080p60", "1080p", "720p"]
    assert catalog.specs[mkv["options"][0]["id"]].format_selector == "299+251"
    assert mkv["options"][0]["codec_text"] == "H.264 + Opus"

    m4a = _group(catalog, "m4a")
    assert m4a["kind"] == "audio"
    assert len(m4a["options"]) == 1
    assert m4a["options"][0]["size_bytes"] == 3_900_000
    assert m4a["options"][0]["quality"] == "130 kbps"
    assert catalog.specs[m4a["options"][0]["id"]].format_selector == "140"

    mp3 = _group(catalog, "mp3")
    assert mp3["kind"] == "audio"
    mp3_option = mp3["options"][0]
    assert mp3_option["size_bytes"] == 240 * 192 * 125
    assert mp3_option["size_text"].startswith("~")
    assert mp3_option["needs_ffmpeg"] is True
    assert catalog.specs[mp3_option["id"]].format_selector == "251"


def test_default_and_best_quality_flags():
    catalog = build_format_catalog(youtube_like_info(), ffmpeg_available=True)
    assert catalog.default_format == "mp4"
    default = catalog.specs[catalog.default_option_id]
    assert default.quality == "1080p60"
    assert default.recommended is True
    all_options = [o for g in catalog.groups for o in g["options"]]
    assert sum(1 for o in all_options if o["recommended"]) == 1
    best = [o for o in all_options if o["best_quality"]]
    assert len(best) == 1
    assert best[0]["id"] == next(
        o["id"] for o in _group(catalog, "mkv")["options"] if o["quality"] == "1080p60"
    )


def test_public_options_do_not_leak_ytdlp_selectors():
    catalog = build_format_catalog(youtube_like_info(), ffmpeg_available=True)
    for group in catalog.groups:
        for option in group["options"]:
            assert "format_selector" not in option
            assert "format_id" not in option
            assert option["id"].startswith("o_")
    # Option IDs are unique across the whole catalog.
    ids = [o["id"] for g in catalog.groups for o in g["options"]]
    assert len(ids) == len(set(ids))


def test_without_ffmpeg_only_muxed_and_m4a_remain():
    catalog = build_format_catalog(youtube_like_info(), ffmpeg_available=False)
    assert [g["id"] for g in catalog.groups] == ["mp4", "m4a"]
    assert [o["quality"] for o in _group(catalog, "mp4")["options"]] == ["720p", "360p"]
    assert _group(catalog, "mp3") is None
    assert catalog.default_format == "mp4"
    assert catalog.specs[catalog.default_option_id].quality == "720p"


def test_adaptive_only_needs_ffmpeg():
    info = {
        "title": "Adaptive only",
        "duration": 60,
        "formats": [
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=4000, filesize=30_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=960_000),
        ],
    }
    # Without FFmpeg the separate video stream can't be used, but the original
    # M4A audio track is still downloadable.
    catalog = build_format_catalog(info, ffmpeg_available=False)
    assert [g["id"] for g in catalog.groups] == ["m4a"]
    assert catalog.default_format == "m4a"

    # A video-only link with no audio track and no FFmpeg has nothing usable.
    with pytest.raises(NoFormatsError, match="built-in converter"):
        build_format_catalog(
            {"title": "Video only", "duration": 60, "formats": [info["formats"][0]]},
            ffmpeg_available=False,
        )

    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert [g["id"] for g in catalog.groups] == ["mp4", "mkv", "m4a", "mp3"]
    assert catalog.specs[catalog.default_option_id].format_selector == "137+140"
    mkv_option = _group(catalog, "mkv")["options"][0]
    assert catalog.specs[mkv_option["id"]].format_selector == "137+140"


def test_adaptive_webm_without_matching_audio_falls_back_to_mkv():
    info = {
        "title": "No Opus",
        "duration": 30,
        "formats": [
            _fmt("248", "webm", vcodec="vp9", height=1080, width=1920, fps=30, tbr=3000, filesize=11_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=480_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert _group(catalog, "webm") is None
    assert [g["id"] for g in catalog.groups] == ["mkv", "m4a", "mp3"]
    assert catalog.specs[_group(catalog, "mkv")["options"][0]["id"]].format_selector == "248+140"


def test_progressive_only_platform():
    info = {
        "title": "Social video",
        "duration": 42,
        "formats": [
            _fmt("hd", "mp4", vcodec="avc1", acodec="mp4a", height=720, width=1280, fps=30, tbr=1200, filesize_approx=5_200_000, note="720p"),
            _fmt("sd", "mp4", vcodec="avc1", acodec="mp4a", height=360, width=640, fps=30, tbr=500, filesize=1_200_000, note="360p"),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert [g["id"] for g in catalog.groups] == ["mp4", "mp3"]
    mp4 = _group(catalog, "mp4")["options"]
    assert [o["quality"] for o in mp4] == ["720p", "360p"]
    assert mp4[0]["size_is_estimate"] is True
    assert mp4[0]["size_text"].startswith("~")
    assert mp4[1]["size_text"] == "1.14 MB"
    mp3 = _group(catalog, "mp3")["options"][0]
    assert catalog.specs[mp3["id"]].format_selector == "bestaudio/best"
    assert mp3["size_bytes"] == 42 * 192 * 125


def test_vertical_video_uses_short_side_for_quality():
    info = {
        "title": "Short",
        "duration": 15,
        "formats": [
            _fmt("137", "mp4", vcodec="avc1.640028", height=1920, width=1080, fps=30, tbr=3000, filesize=5_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=240_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    option = _group(catalog, "mp4")["options"][0]
    assert option["quality"] == "1080p"
    assert option["quality_label"] == "1080p"
    assert option["resolution"] == "1080 × 1920"
    assert option["file_tag"] == "1080p"
    assert option["fps"] == 30


def test_missing_sizes_are_estimated_from_bitrate_and_duration():
    info = {
        "title": "No sizes",
        "duration": 100,
        "formats": [
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=2000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128),
            _fmt("18", "mp4", vcodec="avc1", acodec="mp4a", height=360, width=640, fps=30, tbr=500),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4 = _group(catalog, "mp4")["options"]
    by_quality = {o["quality"]: o for o in mp4}
    # Adaptive 1080p: 25,000,000 + 1,600,000 bytes estimated from bitrate.
    assert by_quality["1080p"]["size_bytes"] == 26_600_000
    assert by_quality["1080p"]["size_is_estimate"] is True
    assert by_quality["1080p"]["size_text"].startswith("~")
    assert by_quality["360p"]["size_bytes"] == 6_250_000
    assert by_quality["360p"]["size_is_estimate"] is True


def test_unknown_height_and_missing_codecs_are_handled():
    info = {
        "title": "Generic file",
        "duration": 20,
        "formats": [
            {
                "format_id": "0",
                "ext": "mp4",
                "vcodec": None,
                "acodec": None,
                "filesize": 3_000_000,
                "format_note": "HD",
                "protocol": "https",
            }
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    option = _group(catalog, "mp4")["options"][0]
    assert option["quality"] == "HD"
    assert option["quality_label"] == "HD"
    assert option["resolution"] == ""
    assert option["codec_text"] == "Video + Audio"
    assert option["size_text"] == "2.86 MB"
    assert option["recommended"] is True
    assert catalog.specs[option["id"]].format_selector == "0"


def test_top_level_single_format_fallback():
    info = {
        "title": "Direct file",
        "ext": "mp4",
        "url": "https://cdn.example.com/file.mp4",
        "vcodec": "avc1",
        "acodec": "mp4a",
        "height": 720,
        "width": 1280,
        "filesize": 2_000_000,
        "duration": 10,
    }
    catalog = build_format_catalog(info, ffmpeg_available=False)
    option = _group(catalog, "mp4")["options"][0]
    assert option["quality"] == "720p"
    assert catalog.specs[option["id"]].format_selector == "best"


def test_default_uses_best_available_quality_in_default_container():
    base = {
        "title": "No 1080",
        "duration": 10,
        "formats": [
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=4000, filesize=5_000_000),
            _fmt("248", "webm", vcodec="vp9", height=1080, width=1920, fps=30, tbr=3000, filesize=4_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=160_000),
        ],
    }
    catalog = build_format_catalog(base, ffmpeg_available=True)
    assert catalog.specs[catalog.default_option_id].quality == "1080p"

    # Higher-than-1080p MP4 options are kept and become the default instead
    # of being downgraded to a "safe" 720p/1080p choice.
    info = {
        "title": "Only 1440 and 720",
        "duration": 10,
        "formats": [
            _fmt("400", "mp4", vcodec="av01", height=1440, width=2560, fps=30, tbr=6000, filesize=7_000_000),
            _fmt("22", "mp4", vcodec="avc1", acodec="mp4a", height=720, width=1280, fps=30, tbr=1500, filesize=2_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=160_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    assert _group(catalog, "mp4")["options"][0]["quality"] == "1440p"
    assert catalog.specs[catalog.default_option_id].quality == "1440p"


def test_default_keeps_4k_source_quality():
    info = {
        "title": "4K clip",
        "duration": 20,
        "formats": [
            _fmt("401", "mp4", vcodec="av01", acodec="mp4a", height=2160, width=3840, fps=60, tbr=18000, filesize=45_000_000),
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=4500, filesize=11_250_000),
            _fmt("18", "mp4", vcodec="avc1", acodec="mp4a", height=360, width=640, fps=30, tbr=600, filesize=1_500_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    default = catalog.specs[catalog.default_option_id]
    assert default.quality == "2160p60"
    assert default.output_ext == "mp4"
    assert catalog.specs[default.id].format_selector == "401"
    assert catalog.specs[default.id].needs_ffmpeg is False


def test_default_prefers_instant_h264_1080p_over_slower_4k_transcode():
    info = {
        "title": "4K video with a 1080p H.264 stream",
        "duration": 30,
        "formats": [
            _fmt("313", "webm", vcodec="vp9", height=2160, width=3840, fps=30, tbr=12000, filesize=45_000_000),
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=4500, filesize=16_875_000),
            _fmt("251", "webm", acodec="opus", abr=160, filesize=600_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=480_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    default = catalog.specs[catalog.default_option_id]
    # H.264 + AAC needs no conversion, so it is the fast default even though a
    # 4K VP9 source exists. The 4K option stays selectable and best-quality.
    assert default.quality == "1080p"
    assert default.output_ext == "mp4"
    assert catalog.default_format == "mp4"
    assert catalog.specs[default.id].format_selector == "137+140"
    assert default.recommended is True
    best = [o for g in catalog.groups for o in g["options"] if o["best_quality"]]
    assert len(best) == 1 and best[0]["quality"] == "2160p"


def test_default_prefers_faster_vp9_over_av1_when_transcode_is_required():
    info = {
        "title": "4K without H.264",
        "duration": 30,
        "formats": [
            _fmt("401", "mp4", vcodec="av01.0.16M.08", height=2160, width=3840, fps=60, tbr=18000, filesize=67_500_000),
            _fmt("315", "webm", vcodec="vp9", height=2160, width=3840, fps=60, tbr=14000, filesize=52_500_000),
            _fmt("251", "webm", acodec="opus", abr=160, filesize=600_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=480_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    default = catalog.specs[catalog.default_option_id]
    # VP9 decodes much faster than AV1 on phones without AV1 hardware decode.
    assert default.quality == "2160p60"
    assert default.output_ext == "webm"
    assert catalog.specs[default.id].format_selector == "315+251"
    assert default.recommended is True


def test_instagram_like_missing_sizes_are_never_unknown():
    info = {
        "title": "Reel",
        "duration": 18.5,
        "formats": [
            {"format_id": "v720", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "width": 720, "height": 1280, "fps": 30, "protocol": "https"},
            {"format_id": "v1080", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "width": 1080, "height": 1920, "fps": 30, "protocol": "https"},
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    options = _group(catalog, "mp4")["options"]
    assert options
    for option in options:
        assert option["size_bytes"] and option["size_bytes"] > 0
        assert option["size_is_estimate"] is True
        assert option["size_text"].startswith("~")
        assert "unknown" not in option["size_text"].lower()
        assert "unknown" not in option["size_text"].lower()
    # The highest available resolution is preselected.
    assert catalog.specs[catalog.default_option_id].quality == "1080p"
    assert options[0]["size_bytes"] > options[1]["size_bytes"]


def test_missing_duration_and_bitrate_still_gives_a_numeric_estimate():
    info = {
        "title": "Mystery file",
        "formats": [
            {"format_id": "x", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "protocol": "https"},
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    option = _group(catalog, "mp4")["options"][0]
    assert option["size_bytes"] > 0
    assert option["size_is_estimate"] is True
    assert option["size_text"].startswith("~")
    assert "unknown" not in option["size_text"].lower()
    assert _group(catalog, "mp3")["options"][0]["size_bytes"] > 0


def test_equal_quality_prefers_h264_and_aac_sources():
    info = {
        "title": "Codec tie",
        "duration": 60,
        "formats": [
            _fmt("399", "mp4", vcodec="av01.0.08M.08", height=1080, width=1920, fps=30, tbr=2700, filesize=20_000_000),
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=30, tbr=2600, filesize=19_500_000),
            _fmt("251", "webm", acodec="opus", abr=160, filesize=1_200_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=160, filesize=1_200_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4 = _group(catalog, "mp4")["options"]
    assert len(mp4) == 1
    assert catalog.specs[mp4[0]["id"]].format_selector == "137+140"
    assert catalog.specs[mp4[0]["id"]].codec_text == "H.264 + AAC"


def test_empty_or_unusable_info_raises():
    with pytest.raises(NoFormatsError):
        build_format_catalog({"title": "Nothing", "formats": []}, ffmpeg_available=True)
    storyboards_only = {"title": "Storyboards", "formats": [_fmt("sb0", "mhtml", protocol="mhtml", note="storyboard")]}
    with pytest.raises(NoFormatsError):
        build_format_catalog(storyboards_only, ffmpeg_available=True)


def test_catalog_builder_does_not_mutate_input():
    info = youtube_like_info()
    original = copy.deepcopy(info)
    build_format_catalog(info, ffmpeg_available=True)
    assert info == original


def test_progressive_and_adaptive_dedupe_keeps_better_stream():
    info = {
        "title": "Dedupe",
        "duration": 60,
        "formats": [
            _fmt("22", "mp4", vcodec="avc1", acodec="mp4a", height=720, width=1280, fps=30, tbr=800, filesize=6_000_000),
            _fmt("136", "mp4", vcodec="avc1.64001F", height=720, width=1280, fps=30, tbr=1800, filesize=13_000_000),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=960_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4 = _group(catalog, "mp4")["options"]
    assert len(mp4) == 1
    assert mp4[0]["source"] == "merged"
    assert catalog.specs[mp4[0]["id"]].format_selector == "136+140"

    # With FFmpeg unavailable the progressive stream is still usable.
    catalog = build_format_catalog(info, ffmpeg_available=False)
    mp4 = _group(catalog, "mp4")["options"]
    assert len(mp4) == 1
    assert mp4[0]["source"] == "muxed"
    assert catalog.specs[mp4[0]["id"]].format_selector == "22"


def test_html5_media_embed_direct_video_is_offered_with_inferred_quality():
    info = {
        "title": "Direct HTML5 page",
        "extractor": "html5",
        "extractor_key": "HTML5MediaEmbed",
        "duration": None,
        "formats": [
            {
                "format_id": "0",
                "ext": "mp4",
                "video_ext": "mp4",
                "audio_ext": "none",
                "vcodec": None,
                "acodec": "none",
                "width": None,
                "height": None,
                "url": "https://video-nss.fhcdnmedia.online/token/hV/hV5npB/trailer/1080.mp4",
                "protocol": "https",
            }
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    mp4 = _group(catalog, "mp4")
    assert mp4 is not None
    assert len(mp4["options"]) == 1
    option = mp4["options"][0]
    assert option["quality_label"] == "1080p Trailer"
    assert option["height"] == 1080
    assert option["kind"] == "video"
    spec = catalog.specs[option["id"]]
    assert spec.format_selector == "0"
    assert spec.note == "Preview trailer"
    # Also offer a single 1080p option for a regular direct video without a /trailer/ path.
    regular = copy.deepcopy(info)
    regular["formats"][0]["url"] = "https://cdn.example.com/hV/hV5npB/1080.mp4"
    regular_catalog = build_format_catalog(regular, ffmpeg_available=True)
    regular_option = _group(regular_catalog, "mp4")["options"][0]
    assert regular_option["quality_label"] == "1080p"
    assert regular_catalog.specs[regular_option["id"]].note == "Video + Audio"


def youtube_premium_info():
    """YouTube-like info with HLS-only 1080p Premium plus direct H.264."""
    return {
        "title": "Premium vs standard",
        "duration": 335,
        "formats": [
            _fmt("137", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=25, tbr=2525.177, filesize=105_842_795, note="1080p"),
            # HLS AVC duplicate of 137 with an inflated bitrate: must be dropped.
            _fmt("270", "mp4", vcodec="avc1.640028", height=1080, width=1920, fps=25, tbr=4798.055, protocol="m3u8_native"),
            # HLS VP9 standard stream: deduped in favour of direct H.264 137.
            _fmt("614", "mp4", vcodec="vp09.00.40.08", height=1080, width=1920, fps=25, tbr=2809.857, protocol="m3u8_native"),
            # HLS-only enhanced-bitrate stream (yt-dlp format_note="Premium").
            _fmt(
                "616",
                "mp4",
                vcodec="vp09.00.40.08",
                height=1080,
                width=1920,
                fps=25,
                tbr=4330.954,
                protocol="m3u8_native",
                note="Premium",
                url="https://manifest.googlevideo.com/api/manifest/hls_playlist/itag/616/sgovp/clen%3D124642702%3Bdur%3D335.320/file/index.m3u8",
            ),
            _fmt("248", "webm", vcodec="vp9", height=1080, width=1920, fps=25, tbr=1553.822, filesize=65_128_474, note="1080p"),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=129.49, tbr=129.49, filesize=5_428_699),
            _fmt("251", "webm", acodec="opus", abr=114.786, tbr=114.786, filesize=4_811_563),
        ],
    }


def test_youtube_premium_hls_stream_is_retained_labelled_and_default():
    info = youtube_premium_info()
    catalog = build_format_catalog(info, ffmpeg_available=True)

    mp4 = _group(catalog, "mp4")
    assert [o["quality"] for o in mp4["options"]] == ["1080p Premium", "1080p"]
    premium_option, standard_option = mp4["options"]
    premium_spec = catalog.specs[premium_option["id"]]
    standard_spec = catalog.specs[standard_option["id"]]

    # Premium is kept as its own option and paired with AAC for clean MP4 output.
    assert premium_option["quality_label"] == "1080p Premium"
    assert premium_option["codec_text"] == "VP9 + AAC"
    assert premium_option["source"] == "merged"
    assert premium_option["needs_ffmpeg"] is True
    # The HLS URL's clen is used as an approximate size instead of the
    # inflated yt-dlp bitrate estimate.
    assert premium_option["size_bytes"] == 124_642_702 + 5_428_699
    assert premium_option["size_is_estimate"] is True
    assert premium_option["size_text"] == "~124 MB"
    assert premium_spec.premium is True
    assert premium_spec.format_selector == "616+140"

    # Standard direct H.264 remains selectable and chrome-free (no HLS 270/614).
    assert standard_option["quality_label"] == "1080p"
    assert standard_option["codec_text"] == "H.264 + AAC"
    assert standard_spec.premium is False
    assert standard_spec.format_selector == "137+140"
    assert all(catalog.specs[o["id"]].format_selector not in {"270+140", "614+140"} for o in mp4["options"])

    # WebM has no Premium (616 is an MP4 stream); MKV keeps it too.
    webm = _group(catalog, "webm")
    assert "1080p Premium" not in [o["quality"] for o in webm["options"]]
    mkv_premium = next(o for o in _group(catalog, "mkv")["options"] if o["quality"] == "1080p Premium")
    assert catalog.specs[mkv_premium["id"]].format_selector == "616+140"

    # Premium is Recommended (default) and Best quality; H.264 stays available.
    default = catalog.specs[catalog.default_option_id]
    assert catalog.default_format == "mp4"
    assert default.quality == "1080p Premium"
    assert default.format_selector == "616+140"
    assert default.recommended is True
    all_options = [o for g in catalog.groups for o in g["options"]]
    assert sum(1 for o in all_options if o["recommended"]) == 1
    best = [o for o in all_options if o["best_quality"]]
    assert len(best) == 1
    assert best[0]["quality"] == "1080p Premium"
    assert catalog.specs[best[0]["id"]].format_selector == "616+140"
    assert standard_option["recommended"] is False


def test_premium_note_is_case_insensitive_and_does_not_duplicate_label():
    info = {
        "title": "Premium label",
        "duration": 60,
        "formats": [
            _fmt("616", "mp4", vcodec="vp09.00.40.08", height=1080, width=1920, fps=30, tbr=4000, protocol="m3u8_native", note="premium"),
            _fmt("140", "m4a", acodec="mp4a.40.2", abr=128, filesize=960_000),
        ],
    }
    catalog = build_format_catalog(info, ffmpeg_available=True)
    option = _group(catalog, "mp4")["options"][0]
    assert option["quality"] == "1080p Premium"
    assert option["quality_label"] == "1080p Premium"
    assert catalog.specs[option["id"]].premium is True
