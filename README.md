# VidGrab

**A self-contained Android video downloader — pick the exact format, quality and size, then download with pause/resume, multi-connection speed and a built-in offline backend.**

- **Repository:** https://github.com/rmofficial/VidGrab
- **Latest release (APK):** https://github.com/rmofficial/VidGrab/releases/tag/v1.4.26
- **Version:** `1.4.26` (`versionCode 33`) · Package `com.vidgrab.app`
- **Platform:** Android 8.0+ (API 26+) · `arm64-v8a` (64-bit) and `armeabi-v7a` (32-bit)
- **Developer:** Rahul Mandal · [github.com/rmofficial](https://github.com/rmofficial)

---

## Table of Contents

1. [Overview](#1-overview)
2. [Key Features](#2-key-features)
3. [Architecture](#3-architecture)
4. [Project Structure](#4-project-structure)
5. [Download Engine Deep Dive](#5-download-engine-deep-dive)
6. [Backend API Reference](#6-backend-api-reference)
7. [Configuration](#7-configuration)
8. [Installation & First Run](#8-installation--first-run)
9. [How to Use](#9-how-to-use)
10. [Build from Source](#10-build-from-source)
11. [Testing & Verification](#11-testing--verification)
12. [Troubleshooting & FAQ](#12-troubleshooting--faq)
13. [Limitations](#13-limitations)
14. [Legal & Responsible Use](#14-legal--responsible-use)
15. [Privacy](#15-privacy)
16. [Release History](#16-release-history)
17. [Developer & Contact](#17-developer--contact)
18. [Acknowledgements](#18-acknowledgements)
19. [License](#19-license)

---

## 1. Overview

VidGrab is a complete Android video downloader with **no external setup required**. Everything it needs — the Python runtime, the Starlette/Uvicorn API server, yt-dlp, its JavaScript challenge solver package and the **QuickJS-ng 0.19.0** runtime that executes it, and FFmpeg with all required shared libraries — is bundled inside the APK.

When the app launches, its built-in backend starts on `127.0.0.1:8000`. The app's own WebView UI talks only to that local server. There is no Termux dependency, no PC, no terminal, no separate Python or FFmpeg installation, and no account or login required.

The app lets you:

- Paste a link, share one from another app, or reuse a recent link.
- Preview the video's metadata and every available format/quality/size option.
- Pick a format (MP4, WEBM, MKV, M4A, MP3, and others when offered by the source).
- Download with a desktop-style multi-connection engine, live speed and ETA, Pause/Resume/Cancel, automatic retry and automatic resume after network loss or app restarts.
- Save finished files to the public `Downloads/VidGrab/` folder.

> **Version 1.4.26** is the current release, focused on a **faster, smoother cold open**. `MainActivity.onCreate()` now builds only the root window, an empty web container and the pixel-matched native `SplashOverlayView`, so Android presents the first frame immediately; a one-shot pre-draw listener creates the `WebView` on the next animation frame (`root.postOnAnimation`) instead of blocking launch on Chromium initialization. The eagerly pre-warmed Python backend was removed from `VidGrabApplication`; backend autostart and the web layer’s health/sites/background-job probes now run only after the splash reveal has completely finished (`VidGrabOnSplashHidden`, with a safety fallback timer). The Android 12+ system splash layer is removed immediately at handoff to avoid double-exposing the moving logo, the compressed intro settles within ~0.29 s, and the overlay crossfades into the already-painted Home UI in 190 ms (300 ms minimum hold, 2.4 s safety timeout). On a moto G54 5G, five no-recording cold starts measured **281–428 ms** `am start -W TotalTime` (median **319 ms**), down from **568–771 ms** before the deferral. Everything from v1.4.25 and earlier remains: animated branded splash + reduced-motion fallback, 45%-opacity tab fades with no clipping/replays, fetch-error cards scrolled above the nav with immediate tap feedback, YouTube **1080p Premium** HLS (`616+140`, VP9 + AAC, ~124 MB, converted to H.264/AAC MP4), optional opt-in cookies and dual-ABI signed APKs. See [Release History](#16-release-history).

---

## 2. Key Features

### 2.1 Broad site support

VidGrab uses yt-dlp (1,700+ extractors covering 1,000+ sites). Featured platforms shown in the app include:

| Platform | Platform | Platform |
|---|---|---|
| YouTube | Facebook | Instagram |
| TikTok | X (Twitter) | Vimeo |
| Dailymotion | Reddit | Pinterest |
| Snapchat | LinkedIn | Twitch |

In addition, VidGrab has dedicated fast paths for:

- **Instagram public posts/reels** — reads Instagram's public embed and regular desktop post page concurrently (no login/cookies/private API), with browser-like headers and gzip/deflate support, for a direct progressive H.264/AAC MP4 plus every DASH quality tier from the page's `data-sjs` JSON `video_dash_manifest` (preserving `FBQualityLabel` so same-resolution tiers stay selectable) merged with AAC audio as MP4/MKV, plus M4A/MP3 audio. Supports `/p/`, `/reel/`, `/reels/`, `/tv/`, `/username/reel/` and `/share/...` links (redirect/canonical resolution), tries captioned and plain embed paths, then falls back to the regular public page JSON payload (`data-sjs` / `video_versions` / `video_url` for direct MP4 URLs, dimensions, owner, caption and date), the anonymous logged-out web GraphQL public post query used by that page, an alternate embed kind, and the public oEmbed endpoint for existence confirmation. Embed “removed”/“copyright-blocked” shells are never trusted as final on their own: a public reel still succeeds if any later public source has it, an oEmbed 200 never becomes a false “unavailable”, and only confirmed photo/carousel posts stop before yt-dlp fallback. Private/followers-only share links (shortcode plus 28 extra characters) fail fast with `instagram_private`; anonymous extractor failures are reported as Instagram fetch failures instead of a false “Login required”.
- **PornHub public videos** — reads the page from the regional host you pasted (with fallback hosts) and resolves direct progressive MP4 URLs. **Public, non-premium videos only**; premium/paywalled hosts are never handled and no paywall or DRM is bypassed.
- **Generic HTML5/direct-video pages** — yt-dlp's `HTML5MediaEmbed` results with unknown codec/dimension metadata (common on faphouse2.com and its mirrors/other HTML5 tube pages) are now recognized as playable muxed video instead of being dropped as “No downloadable formats”. Resolution is inferred from CDN file names such as `/1080.mp4`, and public preview/trailer streams are clearly labelled `Trailer`. Premium/paywalled full videos are not bypassed; only the publicly available stream is offered.

### 2.2 Fully embedded backend

- Python 3.11 runtime via **Chaquopy 17.2.0**, packaged in the APK (the last Chaquopy runtime supporting both 64-bit and 32-bit ARM).
- **Starlette 1.10.0 + Uvicorn 0.58.0** local API on `127.0.0.1:8000`.
- **yt-dlp 2026.12.12 + yt-dlp-ejs 0.9.0** for extraction and downloading.
- **QuickJS-ng 0.19.0** (`qjs` + `libqjs.so`) bundled for both ABIs so yt-dlp's YouTube JS challenge solver runs on-device without cookies.
- **FFmpeg 7.1.1 + FFprobe** CLI binaries and shared libraries, extracted on first use.
- The embedded server starts as soon as the app process is created (`VidGrabApplication.onCreate()`), before the WebView finishes loading.
- `/api/v1/health` answers immediately; FFmpeg extraction and yt-dlp warm-up run on background threads.

### 2.3 Format, quality and size selection

- Video containers: **MP4, WEBM, MKV** (plus other formats such as MOV, 3GP or FLV when offered by the source).
- Audio: **M4A** (original AAC, no re-encoding) and **MP3** (converted at 192 kbps).
- Resolution options from 144p up to 4K/60 fps, with codec, FPS and file size shown for every option.
- **Every option always displays a numeric size** — exact when the source provides it, or a `~` estimate derived from bitrate × duration or a resolution/fps bitrate ladder. The UI never shows "unknown" size.
- Badges: `Recommended`, `Best quality`, `Merged` (video + audio combined with FFmpeg) and `Converted` (FFmpeg conversion).
- Quick picks: **Best quality**, **Smallest size**, **MP3 audio**.
- Merged/HD downloads are stream-copied whenever the source streams are already compatible (H.264 video, AAC-LC stereo audio); only an incompatible stream is re-encoded to H.264/AAC with FFmpeg (see [section 2.4](#24-universal-mp4-output)).

### 2.4 Universal MP4 output

Every video download is delivered as an MP4 playable on phones, desktop players, and older LED TVs/set-top boxes:

- **H.264 (AVC)** video, 8-bit `yuv420p`, Main profile.
- **AAC-LC** audio, mono/stereo.
- `moov` atom at the front (`-movflags +faststart`).

Compatible streams are stream-copied (remuxed) without re-encoding. Full-range `yuvj420p` H.264 is accepted as compatible and remuxed bit-for-bit instead of being re-encoded. If only one stream is incompatible, only that stream is re-encoded (`backend/app/tvcompat.py`): a VP9/AV1 video can be converted to H.264 while its already-compatible AAC-LC stereo audio is copied untouched. Conversion targets H.264 Main profile with preset **`ultrafast`** and CRF **23** for all software transcodes (below and above 1440p); the pixel-dimension scale filter is only added for odd or unknown dimensions. On Android, up-to-4K video transcodes first try the device's **hardware H.264 encoder (`h264_mediacodec -ndk_codec 1`)** with a resolution-based bitrate ladder (16 Mbps for 4K, 10 Mbps for 1440p, 6 Mbps for 1080p, etc.) and a 2× buffer. The embedded launcher skips/prunes bundled Termux wrapper libraries (`libmediandk.so`, `libandroid.so`, `libOpenSLES.so`, and unversioned `libz`/`liblzma`/`libpng`/`libxml2` aliases) so FFmpeg uses Android's real system libraries; existing extracted payloads are pruned in place without re-extracting. If the device encoder is unavailable or fails, the same job automatically falls back to software `libx264` and the failure is remembered **per resolution** (a 4K failure no longer blocks 1440p/1080p hardware attempts). 8K sources stay on `libx264` because phone MediaCodec encoders rarely support 8K. FFmpeg runs at lower CPU priority (`nice` 10) so the WebView UI stays responsive, and `-progress pipe:1` is parsed live so the job snapshot reports `conversion_percent`, `conversion_speed` and a stage with the percentage; the Downloads card and notification show conversion progress instead of a static 99%.

**Instant download start and FFmpeg fast path:** yt-dlp starts downloading immediately (`Starting download…`) while the bundled FFmpeg payload finishes extracting in the background. FFmpeg is awaited lazily at the postprocessor hook (MP3 extraction/merge) or conversion fallback only. A pure-Python MP4 inspector (`sniff_universal_mp4`) verifies faststart H.264 8-bit 4:2:0 + AAC-LC (mono/stereo/silent) files and copies them into place without spawning ffprobe/FFmpeg at all.

Format selection (`backend/app/formats.py`) is also speed-aware: when the best available source is above 1080p and a 1080p+ H.264 + AAC option exists, that compatible stream is preselected as **Recommended** because it needs no slow video transcode (the 4K/8K option remains **Best Quality** and selectable). At exactly 1080p, a YouTube **1080p Premium** HLS option is preferred as Recommended / Best Quality (it is transcoded to H.264/AAC after download), while the standard 1080p H.264 + AAC option stays selectable with no video transcode. On equal resolution/fps without Premium, codec preference is H.264 > VP9 > HEVC > AV1 so 4K/2K transcodes use faster-decoding VP9 over AV1 when both exist.

### 2.5 Fast analysis, previews and caching

- Preview includes thumbnail, title, uploader, views, duration, upload date and expandable description.
- Preview is valid for **30 minutes** with a countdown and a **Refresh formats** action on expiry.
- Repeated analyses of the same link are served from a **15-minute URL cache** (LRU, up to 512 entries) with a new preview ID and an `Instant` badge.
- Concurrent analyses of the same link are de-duplicated (single-flight).
- YouTube analysis skips the duplicate DASH manifest and translated subtitles but keeps the HLS manifest, because YouTube exposes its enhanced-bitrate 1080p **Premium** stream (`616`, VP9) only through HLS. The catalog deduplicates by container + quality label + fps band, keeping **1080p Premium** separate from standard **1080p**; within a duplicate group a direct HTTPS stream wins over HLS (so the HLS `270` H.264 copy of direct `137` and HLS VP9 `614` are dropped), followed by codec compatibility and bitrate. The HLS URL's `clen` value is used as an approximate size when yt-dlp reports none, avoiding the inflated bitrate estimate (Premium `616` is shown as `~124 MB` instead of `~178 MB`). It tries the fast JS-less `visionos` client first; if YouTube asks for a sign-in/bot check or returns no formats, it automatically retries with yt-dlp's JS-enabled default clients (`tv_samsung` + `visionos`) using the bundled **QuickJS-ng 0.19.0** runtime, so public videos work without cookies.
- Analyze socket timeout 12 s, 1 retry.
- Public DNS answers used for URL validation are cached per host for **5 minutes** (LRU, 256 hosts); blocked/private answers are never cached.

### 2.6 Download manager (FDM-style, v1.4.15)

- **Backend parallel fetch:** up to **16 concurrent HTTP Range connections** per job (configurable 1–32) for direct HTTP(S) streams, 16 parallel fragments for HLS/DASH sources, and a one-byte Range probe so sites that don't report `filesize` also get parallel downloads.
- **Multi-connection segmented engine** for files ≥ 2 MiB when the server supports HTTP Range (device save; 4 segments for small files up to 16 segments for large files).
- **Segment-level resume**: per-segment byte progress is stored atomically in a `.part.segments` sidecar, so pause, cancel, network drops, app swipe-away or process restarts resume each segment exactly where it stopped.
- Automatic **single-stream fallback** if the server ignores Range or returns an inconsistent response.
- **Live speed and ETA** (EWMA-smoothed) in the UI for both the backend download phase and the device save phase.
- **Pause / Resume / Cancel** at any active stage.
- Foreground `DownloadService` keeps running when the activity is swiped away; notification actions include **Pause all** and **Cancel all**.
- Automatic retries with capped exponential backoff; partial files are never lost.

### 2.7 Resilient by design

- **Backend:** transient network errors are retried with short backoff; jobs survive backend restarts (`job.json`), paused/resumable jobs keep their partial files (48-hour resumable TTL), and `POST /api/v1/jobs/wake` immediately resumes jobs sleeping in retry backoff when connectivity returns.
- **Device:** `DownloadService` retries transient errors for up to 6 hours without progress, `WatchWorker` polls backend jobs in the background and auto-resumes resumable failures, and the Android `ConnectivityManager` callback wakes workers and only auto-resumes tasks that were auto-paused (never tasks the user paused manually).
- **Network awareness:** losing connectivity shows a clear "will continue automatically" state; returning online resumes downloads without user action.

### 2.8 Storage, history and sharing

- Files are saved to the public **`Downloads/VidGrab/`** folder.
- Android 10+ uses MediaStore; Android 8–9 uses `WRITE_EXTERNAL_STORAGE`.
- Downloads dashboard with Active / Saved / Total saved stats and History filters (All / Saved / Failed / Cancelled).
- History actions: **Open**, **Share**, **Remove** (removes only the list entry), **Clear history** (does not delete files), **Open folder**.
- Share intent: share a link from any app to VidGrab and analysis starts automatically.
- Optional cookies file for content you own or are authorized to access.

### 2.9 UI and theming

- Three views: **Home**, **Downloads**, **Settings**.
- Dark-first design with Dark / Light / System theme options.
- Edge-to-edge system bars, smooth theme switching, skeleton loading states, elapsed timer, responsive layout.
- Curated English copy with clear, device-friendly error messages.
- Developer card in Settings (Rahul Mandal, avatar, badges, clickable contact links).
- Aurora adaptive launcher icon and splash logo.

### 2.10 Privacy and security

- All API traffic stays on the loopback interface (`127.0.0.1:8000`); nothing is sent to an external VidGrab server.
- The app never sends raw yt-dlp format selectors — it receives opaque option IDs that the backend maps to its own validated `OptionSpec` records.
- URL validation rejects local/private hosts and non-public IP addresses (SSRF protection), including DNS resolution checks.
- Filenames are sanitized; outputs are confined to the jobs directory.
- Optional API key (`X-API-Key`) for standalone server deployments.
- JSON responses are gzip-compressed; file downloads are never re-compressed.
- Android backup is disabled (`allowBackup="false"`).
- No analytics, no advertising SDKs, no tracking.

### 2.11 Intentionally not included

These features were deliberately removed and are not part of the app:

- **No External Download Manager integration** (no FDM/ADM/1DM hand-off, no external buttons, bridge or endpoint). Each option has exactly **one Download button** next to its size.
- **No in-app updater / App updates** — new versions are installed manually (e.g. from GitHub Releases).
- **No DRM, paywall, private-account or login bypass** — public/authorized content only.
- **No playlists or live streams** — single video links only.

---

## 3. Architecture

### 3.1 High-level diagram

```
┌────────────────────────────────────────────────────────────────────────┐
│  VidGrab APK (com.vidgrab.app) — arm64-v8a or armeabi-v7a, Android 8+  │
│                                                                        │
│  VidGrabApplication.onCreate() ──▶ EmbeddedBackend (starts Python)     │
│                                                                        │
│  MainActivity.kt (WebView)                                             │
│    └─ assets/www/ (index.html · styles.css · app.js)                  │
│         │ JavaScriptInterface "VidGrabNative"                         │
│         ├─ autoStartBackend / backend_autostart events                │
│         └─ enqueueDownload / pause / resume / cancel                  │
│                                                                        │
│  EmbeddedBackend.kt ──▶ Chaquopy Python 3.11 (dedicated thread)       │
│    │                     vidgrab_server.py + bundled backend package  │
│    │                     Starlette + Uvicorn on 127.0.0.1:8000        │
│    │                     yt-dlp 2026.12.12 + yt-dlp-ejs 0.9.0         │
│    │                       │                                          │
│    │                       ▼                                          │
│    │                     FFmpeg 7.1.1 / FFprobe (bundled .so)         │
│    │                     extracted to noBackupFilesDir/ffmpeg         │
│    │                                                                  │
│  DownloadService.kt (foreground dataSync · START_STICKY)              │
│    ├─ Multi-connection HTTP Range save → Downloads/VidGrab/           │
│    │   (.part + .part.segments sidecar, 4–16 segments)                │
│    └─ TaskWorker retries/backoff + Range resume; WatchWorker polls    │
│       with backoff, auto-POSTs /resume on resumable backend failures  │
└────────────────────────────────────────────────────────────────────────┘
                           │ 127.0.0.1:8000 (HTTP, loopback only)
                           ▼
       Python API: /api/v1/health · /sites · /analyze · /download
                   /jobs · /jobs/{id} · /file · /pause · /resume
                   /cancel · /wake
```

### 3.2 Download lifecycle

1. The user pastes, types or shares a link. The app calls `POST /api/v1/analyze`.
2. The backend checks its URL cache. On a miss, yt-dlp extracts metadata and format options; the backend returns a preview (`analysis_id`, 30-minute TTL) with format groups and selectable options.
3. The user taps the **Download** button beside a format option. The app sends only `{analysis_id, option_id}` to `POST /api/v1/download`.
4. The backend validates the option, creates a background job (`job_id`), and starts downloading with yt-dlp (parallel multi-connection HTTP Range fetch for direct files with up to 16 connections, 16 fragments for segmented sources, 32 MB fallback chunks, retries, resumable `.part` + `.part.segments`). The app polls job status (stages, progress, conversion progress, speed, ETA).
5. When video processing is needed, `tvcompat.py` verifies streams with FFprobe and remuxes/transcodes to universal H.264/AAC MP4, re-encoding only incompatible streams.
6. When the job is `ready`, the app queues a device-side save via `DownloadService`. The service streams `/api/v1/jobs/{job_id}/file`, which supports HTTP Range.
7. `DownloadService` downloads into a private `.part` file — using the multi-connection segmented engine when possible — with progress persisted by `DownloadStore`.
8. Before publishing a completed file, the embedded backend's copy is deleted to reduce peak storage. The file is then written to `Downloads/VidGrab/` via MediaStore (Android 10+) or legacy storage (Android 8–9).
9. On success, the item appears in History. The backend job is deleted and the watcher is removed. Job files otherwise expire with the TTL.

### 3.3 Runtime files and storage

| Item | Location |
|---|---|
| Python runtime, yt-dlp, backend Python code | APK `lib/<abi>/` (`arm64-v8a` or `armeabi-v7a`) and Chaquopy assets |
| FFmpeg binaries | `nativeLibraryDir/libffmpeg.so`, `libffprobe.so` |
| FFmpeg shared-library payload | `nativeLibraryDir/libffmpeg.zip.so` → extracted on first run to `noBackupFilesDir/ffmpeg/` (~84 MB, 191 entries on 64-bit; ~58 MB, 190 entries on 32-bit) |
| Backend job files and data | `filesDir/vidgrab-backend/` (app-private, cleaned by TTL) |
| Temporary files | `cacheDir/vidgrab-tmp/` |
| Optional cookies | `filesDir/cookies.txt`, `filesDir/vidgrab-backend/cookies.txt`, or `Android/data/com.vidgrab.app/files/cookies.txt` |
| Device save temp files | App-private storage (`DownloadStore` managed) |
| Final downloads | Public `Downloads/VidGrab/` |
| UI settings/history | WebView `localStorage` |
| Native task/watch state | `SharedPreferences` (`vidgrab_downloader`, `vidgrab_native`) |

**Storage planning:** the 64-bit APK is about 58.0 MiB (60.8 MB) and the 32-bit APK about 51.6 MiB (54.1 MB). The first launch extracts FFmpeg (~84 MB on 64-bit, ~58 MB on 32-bit). Keeping **250 MB+ free** is recommended for normal use. During the save phase of a large file, roughly **2× the file size** should be free (the embedded backend copy plus the device `.part` file).

---

## 4. Project Structure

```
VidGrab/
├── README.md                         # This document
├── README.v12.bak                    # Legacy README backup (historical)
├── .gitignore                        # Excludes build outputs, signing keys, secrets
├── VidGrab-1.4.26-arm64-v8a.apk      # Signed 64-bit release APK (download/build output)
├── VidGrab-1.4.26-armeabi-v7a.apk    # Signed 32-bit release APK for older phones
├── android/
│   ├── app/
│   │   ├── build.gradle.kts          # App config, signing, Chaquopy setup
│   │   ├── proguard-rules.pro
│   │   └── src/main/
│   │       ├── AndroidManifest.xml
│   │       ├── assets/www/           # Local web UI (vanilla HTML/CSS/JS)
│   │       │   ├── index.html
│   │       │   ├── css/styles.css
│   │       │   ├── js/app.js
│   │       │   └── img/developer-rahul.jpg
│   │       ├── java/com/vidgrab/app/
│   │       │   ├── MainActivity.kt   # WebView host + native JS bridge
│   │       │   ├── VidGrabApplication.kt
│   │       │   ├── EmbeddedBackend.kt
│   │       │   ├── DownloadService.kt
│   │       │   └── DownloadStore.kt
│   │       ├── jniLibs/arm64-v8a/    # 64-bit libffmpeg.so, libffprobe.so, libffmpeg.zip.so
│   │       ├── jniLibs/armeabi-v7a/  # 32-bit FFmpeg payload for old ARM phones
│   │       ├── python/vidgrab_server.py  # Chaquopy entrypoint
│   │       └── res/                  # Icons, themes, strings, XML configs
│   ├── build.gradle.kts
│   ├── settings.gradle.kts
│   ├── gradle.properties
│   ├── gradlew / gradlew.bat
│   ├── gradle/wrapper/
│   ├── keystore.properties.example   # Template for signing config
│   └── tools/generate_icons.py
└── backend/
    ├── app/
    │   ├── __init__.py
    │   ├── __main__.py               # `python -m app` Uvicorn launcher
    │   ├── main.py                   # Starlette routes, middleware, static docs endpoints
    │   ├── config.py                 # Environment-driven Settings
    │   ├── analyzer.py               # Metadata analysis, caches, concurrency
    │   ├── formats.py                # Format catalog → safe OptionSpec list
    │   ├── jobs.py                   # JobManager, progress, retries, persistence
    │   ├── fast_http.py              # Parallel Range HttpFD for backend fetches
    │   ├── tvcompat.py               # Universal H.264/AAC MP4 preparation
    │   ├── instagram.py              # Public Instagram embed fast path
    │   ├── pornhub.py                # Public PornHub fast path
    │   ├── formatting.py             # Size/duration/text formatting helpers
    │   ├── errors.py                 # Friendly error mapping
    │   ├── security.py               # URL validation, sanitization, API key compare
    │   └── runtime.py                # Runtime paths and hooks
    ├── tests/
    │   ├── conftest.py
    │   ├── test_api.py
    │   ├── test_formats.py
    │   ├── test_formatting_security.py
    │   ├── test_fast_http.py
    │   ├── test_instagram.py
    │   ├── test_pornhub.py
    │   └── test_tvcompat.py
    ├── requirements.txt              # Runtime dependencies
    ├── requirements-dev.txt          # + pytest, httpx
    ├── .env.example                  # Template configuration
    ├── Dockerfile
    ├── start.sh                      # Foreground launcher
    ├── daemon.sh                     # Detached supervisor launcher
    ├── auto-start.sh                 # Idempotent background start/status
    └── stop.sh
```

---

## 5. Download Engine Deep Dive

VidGrab uses a two-stage pipeline: the **backend** fetches and processes the selected format (yt-dlp + FFmpeg), then the **device** saves the finished file to public Downloads with the Android `DownloadService`.

### 5.1 Backend download stage

- **Parallel Range downloader (`backend/app/fast_http.py`)** — a drop-in `HttpFD` subclass selected by the `vidgrab_parallel_http` option for direct HTTP(S) media streams ≥ 2 MiB. If the extractor did not provide an exact `filesize`, a one-byte `Range: bytes=0-0` request reads the total from `Content-Range` first. The file is split into ranges of about 4 MiB (at most 128 chunks) and fetched with up to **16 concurrent HTTP connections** by default (capped at 32; `Range: bytes=start-end`, `Accept-Encoding: identity`). Each worker validates `206 Partial Content` + `Content-Range`, retries transient errors, and writes straight to its byte offset in the preallocated `.part` file with `os.pwrite`.
- Per-chunk progress is stored atomically in a `.part.segments` JSON sidecar (`version`, `total`, `{start, end, done}` list) before the file is preallocated and every ~400 ms afterwards, so pause, cancel, network loss or a backend restart resumes each chunk from its saved offset. The sidecar is removed on completion.
- If the server ignores Range (`200`), returns an inconsistent `Content-Range`, the size probe fails, or the range layout is unknown (live/HLS/DASH fragments, `request_data`, explicit Range/section requests, external downloader), the downloader falls back to yt-dlp's original single-stream path.
- Remaining yt-dlp options:
  - 16 parallel fragments for segmented sources (configurable 1–32),
  - 32 MB ranged HTTP chunks for the single-stream path,
  - 3 download retries and 3 fragment retries,
  - 15 s socket timeout,
  - partial `.part` files preserved for resume.
- Jobs are run in a bounded thread pool (default 3 concurrent downloads).
- Job state is saved atomically to `job.json`; active jobs auto-resume after a backend restart.
- On transient errors, the job enters retrying mode with capped exponential backoff (1 s → 4 s) for up to 24 hours without progress (configurable). `POST /api/v1/jobs/wake` interrupts the backoff immediately.
- After the retry window is exhausted, the job becomes `failed` with `resumable: true`; partial files are kept for the resumable TTL (default 48 hours) so a later `POST /resume` continues from the same bytes.
- Video options are passed through `tvcompat.py` to guarantee H.264/AAC MP4 playback. Up-to-4K transcodes try Android's hardware `h264_mediacodec` encoder first (`-ndk_codec 1` NDK backend, bitrate-based rate control, automatic per-job fallback to `libx264`, and a resolution-aware failure cache), run FFmpeg at low CPU priority, and report live progress. Audio extraction produces M4A (stream copy) or MP3 (192 kbps conversion).
- Progress reporting uses a `_ProgressState` helper with **70/30 EMA speed smoothing** and an ETA computed from the overall remaining bytes. The EMA resets when switching to the second stream of a merged download.

### 5.2 Device-side segmented engine

When saving a completed file from the backend, `DownloadService` first probes Range support:

1. It sends `GET` with `Range: bytes=0-0` and `Accept-Encoding: identity`.
2. If the response is `206 Partial Content` with a valid `Content-Range` starting at byte 0, the total length is read from it.
3. Files **≥ 2 MiB** with valid Range support are downloaded in parallel segments. Everything else uses the single-stream engine.

**Segment sizing:**

| Total file size | Segments |
|---|---|
| < 2 MiB (or no Range support) | 1 (single-stream engine) |
| 2 MiB – < 8 MiB | 4 |
| 8 MiB – < 64 MiB | 8 |
| 64 MiB – < 256 MiB | 12 |
| ≥ 256 MiB | 16 |

Each segment is at least 512 KiB long (the segment count is capped so no segment would be shorter than that). Every segment has a 128 KiB copy buffer, opens its own HTTP connection with `Range: bytes=start-end`, and writes directly at its own offset into a preallocated `.part` file using `RandomAccessFile`. Redirects are followed; pause/cancel closes all active segment connections promptly.

### 5.3 Segment state sidecar (`.part.segments`)

- The segment map is stored as JSON (`version: 1`, total length, array of `{start, end, done}`).
- It is written **before** the `.part` file is preallocated, so a crash can never leave a full-length file without a valid segment map that would be mistaken for complete.
- During transfer it is persisted every ~400 ms with atomic write-then-rename (`tmp` + rename).
- On resume, `DownloadStore` loads the sidecar and validates it against the file; each segment continues from its own stored byte offset.
- On completion, cancel, or successful publish, the sidecar is deleted.

### 5.4 Fallback, retries and resume

- If the Range probe fails, the server answers `200`, or a segment gets an inconsistent Range response, the worker falls back cleanly to the single-stream engine. A single-stream partial resumes with `Range: bytes=N-`.
- Transient I/O and HTTP errors retry with capped exponential backoff: **800 ms → 15 s**, for up to **6 hours without progress**. Any real progress resets the backoff and window.
- If the server answers `416 Range Not Satisfiable`, the worker checks whether the file on disk is already complete.
- Pause and Cancel work during both the backend stage and the device save stage.
- The service is a foreground service (`dataSync`) with `START_STICKY` and wakes on connectivity changes. The `DownloadStore` persists each task (status, bytes, retry count, auto-paused flag, speed, ETA, completion flag) in `SharedPreferences`.

### 5.5 Publishing to Downloads

1. When the `.part` file is complete, the embedded backend's job copy is deleted first to cut peak storage (previously up to three copies, now two).
2. The file is written to `Downloads/VidGrab/`:
   - Android 10+: MediaStore (`Downloads` collection),
   - Android 8–9: direct file write with `WRITE_EXTERNAL_STORAGE`.
3. Publish failures are retried up to 5 times with backoff (700 ms base). A `complete` flag lets a later resume republish the local file instead of re-downloading it.
4. On success the task is marked completed, media is scanned, and the History entry is updated.

### 5.6 Speed and ETA

- **Device engine:** a shared `SpeedMeter` class computes EWMA-smoothed bytes/second and remaining ETA for both single-stream and segmented downloads. Values are exposed through `getDownloadInfo` (`speedBps`, `etaSeconds`), shown in the save-phase UI as e.g. `2.4 MB/s · 12s left`, and reset to zero/unknown when paused, retrying, completed or cancelled.
- **Backend:** `_ProgressState` smooths yt-dlp's reported speed with a 70/30 EMA and calculates ETA from remaining bytes. The parallel HTTP downloader reports aggregated multi-connection speed/ETA every 200 ms. FFmpeg conversion emits `-progress pipe:1` blocks that are converted to `conversion_percent` and `conversion_speed` (reported in the job snapshot and stage text). Download values are included in every job snapshot as `speed_bps` and `eta_seconds`.
- Save-phase polling runs every **600 ms**; conversion polling runs every **1.1 s** while processing.
- **UI responsiveness during conversion:** FFmpeg is lowered to `nice` 10 from the parent process, active-card DOM updates are skipped unless the rendered state actually changed, localStorage persistence of polling ticks is throttled to ~1.2 s, and the progress-bar shimmer uses a compositor-friendly `transform` animation.

---

## 6. Backend API Reference

### 6.1 Conventions

- **Base URL (built-in):** `http://127.0.0.1:8000`
- All responses are JSON unless serving the documentation page or a finished file.
- Errors use the shape: `{"error": {"code": "...", "message": "..."}}`.
- If `VIDGRAB_API_KEY` is set, routes marked with `*` require the header `X-API-Key: <key>`. Missing/invalid keys return `401 unauthorized`.
- Built-in interactive docs page: `GET /docs`.

### 6.2 Endpoints

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/` | Public | Service info and links |
| GET | `/docs` | Public | Human-readable API documentation page |
| GET | `/api/v1/health` | Public | Status, version, PID, uptime, embedded/supervised flags, yt-dlp/FFmpeg/Node/Deno availability, fast-mode, cookies/auth state, and limits/TTL settings |
| GET | `/api/v1/sites` | Public | `total_extractors` and the featured platform list |
| POST | `/api/v1/analyze` | `*` | Body: `{"url": "https://..."}` → video metadata, `analysis_id`, format groups and options, expiry, cache flag, timing |
| POST | `/api/v1/download` | `*` | Body: `{"analysis_id": "...", "option_id": "o_..."}` → starts a job and returns its snapshot |
| GET | `/api/v1/jobs` | `*` | List all jobs |
| GET | `/api/v1/jobs/{job_id}` | `*` | Job status snapshot |
| GET | `/api/v1/jobs/{job_id}/file` | `*` | Finished file with `Content-Disposition` and HTTP Range support (`206 Partial Content`) |
| POST | `/api/v1/jobs/{job_id}/pause` | `*` | Pause a `downloading` job; partial files are kept |
| POST | `/api/v1/jobs/{job_id}/resume` | `*` | Resume a paused job from its saved partial files |
| POST | `/api/v1/jobs/{job_id}/cancel` | `*` | Cancel a queued, downloading or paused job and delete partials |
| POST | `/api/v1/jobs/wake` | `*` | Wake downloading jobs sleeping in retry backoff; returns `{"woken": N}` |
| DELETE | `/api/v1/jobs/{job_id}` | `*` | Delete a finished job and its server-side files (`409 job_active` if still active) |

### 6.3 Example requests

```bash
# Health check
curl -s http://127.0.0.1:8000/api/v1/health

# Analyze a public link
curl -s -X POST http://127.0.0.1:8000/api/v1/analyze \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.youtube.com/watch?v=EXAMPLE"}'

# Start a download using IDs from the analyze response
curl -s -X POST http://127.0.0.1:8000/api/v1/download \
  -H "Content-Type: application/json" \
  -d '{"analysis_id": "ANALYSIS_ID", "option_id": "OPTION_ID"}'

# Poll job status
curl -s http://127.0.0.1:8000/api/v1/jobs/JOB_ID

# When VIDGRAB_API_KEY is configured, add this header to protected calls
curl -s -H "X-API-Key: YOUR_KEY" http://127.0.0.1:8000/api/v1/jobs
```

### 6.4 Job statuses and snapshot fields

**Statuses:** `queued` → `downloading` → `processing` → `ready`, plus `paused`, `failed`, `cancelled`.

A job snapshot contains:

| Field | Meaning |
|---|---|
| `job_id`, `analysis_id` | Job and preview identifiers |
| `status`, `stage` | Lifecycle status and human-readable stage text |
| `progress` | Percentage (0–100) |
| `downloaded_bytes`, `total_bytes` | Byte counters (Python ints) |
| `speed_bps`, `eta_seconds` | Smoothed live speed and remaining time |
| `retrying`, `retry_count` | Transient retry state |
| `paused`, `paused_at`, `resumable` | Pause/resume state |
| `title`, `platform`, `format_id`, `format_label` | Source metadata |
| `filename`, `file_size`, `mime_type` | Output file details |
| `file_url` | `/api/v1/jobs/{job_id}/file` when `ready`, else null |
| `option` | Public representation of the selected option |
| `error`, `error_code` | Friendly error details on failure |
| `created_at`, `started_at`, `completed_at` | Timestamps |

### 6.5 Error codes (selection)

| Category | Codes / examples |
|---|---|
| Request / job state | `invalid_request`, `unauthorized`, `analysis_expired` (410), `invalid_option` (400), `job_not_pausable` (409), `job_cancelling` (409), `job_active` (409), `server_busy` (503) |
| URL / source | `unsupported_url`, `video_unavailable`, `analyze_failed`, `extract_failed`, `format_unavailable` |
| Access restrictions | `drm_protected`, `login_required`, `bot_check`, `age_restricted`, `geo_restricted`, `copyright_blocked` |
| Format limits | `playlist_unsupported`, `live_unsupported` |
| Network / processing | `network_error`, `timeout`, `ffmpeg_error`, `server_storage_full`, `download_failed` |
| Instagram fast path | `instagram_unavailable`, `instagram_blocked`, `instagram_no_video`, `instagram_rate_limited`, `instagram_fetch_failed`, `instagram_private` |
| PornHub fast path | `pornhub_unavailable`, `pornhub_blocked`, `pornhub_fetch_failed` |

Messages are written as clear, device-friendly English guidance (e.g. switch networks, try again, choose another format) rather than server-administration instructions.

### 6.6 Security model

- The client never sends yt-dlp format IDs or format expressions; only opaque `option_id` values from the analysis preview are accepted.
- `analyze` accepts only `http://` or `https://` URLs. Local/private hostnames, `.local`/`.internal`-style suffixes, non-global literal IPs, and DNS resolutions that point to non-public addresses are rejected.
- Filenames are sanitized and Windows-reserved names handled.
- API key comparison is constant-time.
- The built-in app backend is bound to loopback only. Standalone deployments can bind to LAN and enable an API key.

---

## 7. Configuration

### 7.1 Backend environment variables

All settings are optional. Defaults below reflect `backend/app/config.py`; copy `backend/.env.example` to `backend/.env` as a starting template.

| Variable | Default | Description |
|---|---|---|
| `VIDGRAB_DATA_DIR` | `./data` (under `backend/`) | Job files, logs, runtime state |
| `VIDGRAB_API_KEY` | empty (off) | Require `X-API-Key` on protected routes |
| `VIDGRAB_CORS_ORIGINS` | `*` | Comma-separated allowed CORS origins |
| `VIDGRAB_JOB_TTL_SECONDS` | `21600` (6 h) | Retention for finished jobs/files |
| `VIDGRAB_RESUMABLE_JOB_TTL_SECONDS` | `172800` (48 h) | Retention for paused/resumable failed jobs |
| `VIDGRAB_ANALYSIS_TTL_SECONDS` | `1800` (30 min) | Preview validity |
| `VIDGRAB_ANALYSIS_CACHE_SECONDS` | `900` (15 min; max 3600) | URL analysis cache; `0` disables |
| `VIDGRAB_ANALYSIS_CACHE_MAX_ENTRIES` | `512` (8–2048) | LRU cache size |
| `VIDGRAB_MAX_CONCURRENT_DOWNLOADS` | `3` (1–16) | Parallel download jobs |
| `VIDGRAB_MAX_CONCURRENT_ANALYSES` | `4` (1–16) | Parallel analyses |
| `VIDGRAB_FRAGMENT_DOWNLOADS` | `16` (1–32) | Parallel fragments for segmented sources and backend Range connections (capped at 32) |
| `VIDGRAB_PARALLEL_HTTP` | `1` (on) | Backend parallel Range downloader for direct HTTP(S) files; `0` forces yt-dlp's single stream |
| `VIDGRAB_DOWNLOAD_RETRIES` | `3` (0–20) | Download retries |
| `VIDGRAB_DOWNLOAD_FRAGMENT_RETRIES` | `3` (0–20) | Fragment retries |
| `VIDGRAB_DOWNLOAD_SOCKET_TIMEOUT` | `15` s (5–300) | Download socket timeout |
| `VIDGRAB_DOWNLOAD_RETRY_WINDOW` | `86400` s (max 172800) | Max retry window without progress |
| `VIDGRAB_DOWNLOAD_RETRY_BASE_MS` | `1000` ms | Retry backoff base |
| `VIDGRAB_DOWNLOAD_RETRY_MAX_MS` | `4000` ms | Retry backoff cap |
| `VIDGRAB_ANALYZE_SOCKET_TIMEOUT` | `12` s (5–300) | Analysis socket timeout |
| `VIDGRAB_ANALYZE_RETRIES` | `1` (0–10) | Analysis retries |
| `YTDLP_COOKIES_FILE` / `VIDGRAB_COOKIES_FILE` | empty | Netscape cookies file for your own/authorized content |
| `VIDGRAB_PROXY` | empty | Outbound proxy, e.g. `http://127.0.0.1:8080` |
| `VIDGRAB_FFMPEG_LOCATION` | empty | Path or directory containing ffmpeg/ffprobe |
| `VIDGRAB_HARDWARE_ENCODER` | empty (Android app sets `h264_mediacodec`) | Hardware H.264 encoder for up-to-4K transcodes (uses `-ndk_codec 1`); automatically falls back to libx264 |
| `VIDGRAB_FFMPEG_NICE` | `10` (0–19) | Lower FFmpeg CPU priority while converting so the UI stays responsive; `0` disables |
| `VIDGRAB_JS_RUNTIMES` | empty (Android app sets `quickjs`) | `node`, `deno`, `quickjs`, `bun`, comma list, or `auto` |
| `VIDGRAB_JS_RUNTIME_OPTIONS` | `{}` | JSON options per runtime, e.g. `{"node":{"path":"/usr/bin/node"}}` |
| `VIDGRAB_QUICKJS_PATH` | empty (Android app sets bundled path) | Explicit `qjs` executable path used when `quickjs` is selected or with `auto` |
| `VIDGRAB_DEBUG` | off | Enable debug mode |

### 7.2 Server and launcher variables

| Variable | Default | Description |
|---|---|---|
| `VIDGRAB_HOST` | `0.0.0.0` (standalone) | Bind address |
| `VIDGRAB_PORT` / `PORT` | `8000` | Listening port |
| `VIDGRAB_KEEPALIVE_SECONDS` | `30` | Uvicorn keep-alive timeout |
| `VIDGRAB_BACKLOG` | `512` | Accept backlog |
| `VIDGRAB_LIMIT_CONCURRENCY` | `256` | Concurrency limit |
| `VIDGRAB_SHUTDOWN_TIMEOUT` | `10` | Graceful shutdown timeout |
| `VIDGRAB_ACCESS_LOG` | `0` | Set `1` to enable access logs |
| `VIDGRAB_UVICORN_LOG_LEVEL` | `info` | Uvicorn log level |
| `VIDGRAB_EXTRA_LIB_DIR` | auto (`backend/.libs`) | Extra shared library directory |
| `VIDGRAB_SKIP_ENV_FILE` | `0` | Set `1` to ignore `.env` |
| `VIDGRAB_WAKE_LOCK` | `1` | Termux wake lock in background supervisor |
| `VIDGRAB_WATCHDOG` | `1` | Unresponsive-server watchdog |
| `VIDGRAB_START_TIMEOUT` | `15` | Seconds `auto-start.sh` waits for health |

### 7.3 Built-in APK behavior

- The embedded server always listens on `127.0.0.1:8000` and uses the built-in defaults. No server URL, API key or backend configuration UI is exposed in the app.
- For development, a different backend URL can be baked in at build time with `-Pvidgrab.backendUrl=...` (see [Build from Source](#10-build-from-source)).
- The app sets `VIDGRAB_EMBEDDED=1` in the embedded environment. The backend's version is `1.4.26`.

### 7.4 Optional cookies (own/authorized content only)

If content requires your own logged-in session (for example, age-restricted videos you are allowed to view), you can provide a Netscape-format `cookies.txt`:

```bash
adb push cookies.txt /sdcard/Android/data/com.vidgrab.app/files/cookies.txt
```

Then restart the app. VidGrab looks for cookies in:

- `filesDir/cookies.txt`
- `filesDir/vidgrab-backend/cookies.txt`
- `Android/data/com.vidgrab.app/files/cookies.txt`

Never share or commit your cookies file. Only use it for content you own or are authorized to access. VidGrab does not use cookies to bypass DRM, paywalls or private-account restrictions.

---

## 8. Installation & First Run

### 8.1 Release APK details

VidGrab 1.4.26 is published as two signed APKs. Pick the one matching your phone's CPU architecture:

- **`VidGrab-1.4.26-arm64-v8a.apk`** — 64-bit ARM (most phones from ~2016 onward).
- **`VidGrab-1.4.26-armeabi-v7a.apk`** — 32-bit ARM (older phones running 32-bit Android, including Realme C11 variants).

| Property | 64-bit APK | 32-bit APK |
|---|---|---|
| File | `VidGrab-1.4.26-arm64-v8a.apk` | `VidGrab-1.4.26-armeabi-v7a.apk` |
| Size | **60,788,007 bytes** (~58.0 MiB) | **54,127,223 bytes** (~51.6 MiB) |
| SHA-256 | `6d26072789f6e99a3f7d13cb99d1be8f83784b0676d902cd1c84c87e8f9f34d2` | `22b42c382f82d8fc2ec0694d0acb58500f6b2a1111479b6133a0b628245dc81f` |
| ABI | `arm64-v8a` | `armeabi-v7a` |
| Package | `com.vidgrab.app` | `com.vidgrab.app` |
| Version | `1.4.26` (`versionCode 33`) | `1.4.26` (`versionCode 33`) |
| Min / Target SDK | 26 / 36 | 26 / 36 |
| Signature | APK Signature Scheme v2 + v3 | APK Signature Scheme v2 + v3 |
| Signing certificate SHA-256 | `56bfd7d716f10a1f16ca08f85bb2d3be7d21847127bc8d33a83e059ca44d395e` | `56bfd7d716f10a1f16ca08f85bb2d3be7d21847127bc8d33a83e059ca44d395e` |

The older generic asset name `VidGrab-1.4.26-release.apk` is kept as an alias of the 64-bit build for existing links.

Download the APKs from the [v1.4.26 GitHub Release](https://github.com/rmofficial/VidGrab/releases/tag/v1.4.26) or build them yourself. Verify the checksum before installing:

```bash
sha256sum VidGrab-1.4.26-arm64-v8a.apk
# Expected: 6d26072789f6e99a3f7d13cb99d1be8f83784b0676d902cd1c84c87e8f9f34d2

sha256sum VidGrab-1.4.26-armeabi-v7a.apk
# Expected: 22b42c382f82d8fc2ec0694d0acb58500f6b2a1111479b6133a0b628245dc81f
```

An `.idsig` file from a build is not required for installation and can be ignored or deleted.

### 8.2 Requirements

- A 64-bit (`arm64-v8a`) or 32-bit (`armeabi-v7a`) ARM Android phone. Use the 32-bit APK for older phones such as Realme C11.
- Android 8.0 (API 26) or newer.
- Roughly 250 MB+ free storage for normal use (first-run FFmpeg extraction is about 84 MB on 64-bit, about 58 MB on 32-bit).
- The APK is signed with an in-repo development release keystore. If you have an existing install signed with the same certificate, it upgrades in place. Builds signed with a different certificate must be uninstalled first. For production distribution, generate your own keystore.

### 8.3 Installation steps

1. Copy the matching APK (64-bit or 32-bit) to the phone and tap it (or run `adb install -r VidGrab-1.4.26-armeabi-v7a.apk` on a 32-bit phone / `adb install -r VidGrab-1.4.26-arm64-v8a.apk` on a 64-bit phone). Allow "Install unknown apps" if prompted.
2. Open VidGrab. The first launch can take a few seconds while the WebView initializes and FFmpeg is extracted. The health pill shows "Starting server…" and then "Online".
3. Confirm **Settings → About VidGrab** shows Version `1.4.26` and a connected server with FFmpeg ready.
4. Paste or share a public video link, choose a format option, and tap **Download**. The file is saved to `Downloads/VidGrab/`.

### 8.4 Permissions

- `INTERNET` — required for analysis, downloads and loopback API.
- `WRITE_EXTERNAL_STORAGE` — Android 8–9 only (maxSdkVersion 28).
- `FOREGROUND_SERVICE` / `FOREGROUND_SERVICE_DATA_SYNC` — background downloads.
- `POST_NOTIFICATIONS` — Android 13+ notification permission, requested once at the first download. Denying it does not disable downloads or the in-app Pause/Resume/Cancel controls.
- No Termux permissions, no `REQUEST_INSTALL_PACKAGES`, no storage permissions needed on Android 10+.

### 8.5 On-device verification checklist

The build environment has no adb, physical device or emulator. After installing, confirm:

- [ ] The health pill reaches "Online" within a few seconds.
- [ ] **Settings → About** shows Version `1.4.26`; there is no App updates card or updater option.
- [ ] Each result option shows one **Download** button beside its numeric size; no External button exists anywhere.
- [ ] Dark/Light theme switching is instant and the layout remains readable.
- [ ] A public YouTube link analyzes and downloads without cookies (bundled QuickJS runtime enabled; health shows `js_runtimes_enabled: ["quickjs"]`).
- [ ] An Instagram public reel/post analyzes quickly and shows MP4 + MP3 options.
- [ ] A public PornHub regional link shows numeric MP4/MP3 options (public videos only).
- [ ] Downloaded video plays as H.264/AAC MP4 on the phone and on a TV/player.
- [ ] A file ≥ 2 MB from a Range-capable source shows live speed/ETA during saving.
- [ ] Pause → Resume → Cancel works on active cards and in the notification.
- [ ] Toggling airplane mode mid-download shows the retry/auto-continue state and resumes after connectivity returns.
- [ ] Swiping the app away does not stop an active download; reopening restores state.
- [ ] A large (multi-GB) download saves correctly with sufficient free space.
- [ ] Developer card links (email, phone, GitHub, Facebook) open correctly.
- [ ] `adb logcat -s VidGrabBackend VidGrabDl` shows no unexpected errors.

---

## 9. How to Use

1. **Add a link** — paste into the Home field (use the Paste button), tap a Recent link chip, or share a link from another app to VidGrab. Analysis starts automatically when "Auto-fetch on paste & share" is enabled (the default).
2. **Review the preview** — check title, uploader, duration, views and thumbnail. Use **Show description**, **Copy link**, **Open page** and **Share**. The preview is valid for 30 minutes; use **Refresh formats** after it expires.
3. **Choose an option** — pick a format tab (MP4, WEBM, MKV, M4A, MP3, etc.), a quality/size option, or a Quick pick (**Best quality**, **Smallest size**, **MP3 audio**). Check badges (`Recommended`, `Best quality`, `Merged`, `Converted`) and the numeric size.
4. **Tap Download** — the single Download button beside the option starts the download immediately and is disabled while busy.
5. **Follow progress in Downloads** — backend download (stage, progress, speed, ETA) → processing/conversion → device save (speed/ETA) → Saved. Use Pause / Resume / Cancel as needed.
6. **History** — filter All / Saved / Failed / Cancelled. Use **Open**, **Share**, **Remove** (removes the list entry only) or **Clear history** (files remain). **Open folder** opens the device Downloads folder.
7. **Settings** —
   - Appearance: Dark / Light / System.
   - Download preferences: preferred format (Auto / MP4 / WEBM / MKV / M4A / MP3), **Auto-fetch on paste & share** (default on), **Prefer best quality** (default off).
   - Saved files and About (version, server/FFmpeg status), Reset settings.
   - **DEVELOPER** card with Rahul Mandal's profile and contact links.

---

## 10. Build from Source

### 10.1 Prerequisites

- **Android build:** JDK 17 or newer, Android SDK Platform 36 and Build-Tools, `python3` on the build host (Chaquopy uses it as `buildPython("python3")`), and network access (or a warm Gradle/Chaquopy cache) for the first build. The project was built with JDK 21 on Termux in the reference environment.
- **Backend development:** Python 3.11+ (the bundled APK uses Python 3.11 for both 64-bit and 32-bit builds).
- **FFmpeg:** bundled in the APK; for standalone backend use, install `ffmpeg` via your package manager.

Key toolchain versions (see `android/build.gradle.kts`, `android/app/build.gradle.kts`, `gradle-wrapper.properties`):

| Component | Version |
|---|---|
| Gradle | 8.14.3 |
| Android Gradle Plugin | 8.13.0 |
| Kotlin | 2.2.20 |
| Chaquopy | 17.2.0 (Python 3.11) |
| compileSdk / targetSdk | 36 |
| minSdk | 26 |
| Java/Kotlin bytecode target | 17 |

### 10.2 Android APK

```bash
cd android
# 64-bit build (default)
./gradlew clean :app:assembleRelease --console=plain
cp app/build/outputs/apk/release/app-release.apk ../VidGrab-1.4.26-arm64-v8a.apk

# 32-bit build for old ARM phones (Realme C11 etc.)
./gradlew clean :app:assembleRelease -Pvidgrab.targetAbi=armeabi-v7a --console=plain
cp app/build/outputs/apk/release/app-release.apk ../VidGrab-1.4.26-armeabi-v7a.apk
# Output: app/build/outputs/apk/release/app-release.apk (+ .idsig)
```

- `-Pvidgrab.targetAbi=armeabi-v7a` selects the 32-bit Chaquopy Python runtime and the 32-bit FFmpeg payload (`src/main/jniLibs/armeabi-v7a`); the default is `arm64-v8a`. Each APK contains only its own ABI.
- The Gradle task `syncBackendPython` stages `../backend/app/**/*.py` into `build/generated/vidgrab-python/app` and packages it through Chaquopy, so the APK always uses the same backend sources that are tested standalone.
- `app/src/main/python/vidgrab_server.py` is the Chaquopy entrypoint.
- **Debug build:** `./gradlew :app:assembleDebug` produces package `com.vidgrab.app.debug` with version suffix `-debug`.
- **Custom backend URL at build time:**

  ```bash
  ./gradlew :app:assembleRelease -Pvidgrab.backendUrl=https://api.example.com
  ```

  The default is `http://127.0.0.1:8000` (the embedded server).
- **Offline builds:** add `--offline` if Gradle/Chaquopy dependencies are already cached.
- **aapt2 on Termux-like hosts:** if aapt2 fails, add this to `android/local.properties`:

  ```properties
  android.aapt2FromMavenOverride=/absolute/path/to/aapt2
  ```

- Environment used in the reference build:

  ```bash
  export ANDROID_HOME="$HOME/android-sdk"
  export JAVA_HOME="$PREFIX/lib/jvm/java-21-openjdk"
  ```

### 10.3 Signing and custom keystore

- Release signing reads `android/keystore.properties` (git-ignored). Use `android/keystore.properties.example` as a template:

  ```properties
  storeFile=keystore/your-release.jks
  storePassword=your-store-password
  keyAlias=your-key-alias
  keyPassword=your-key-password
  ```

- The Gradle config enables v1/v2/v3/v4 signing schemes; the published v1.4.26 APK verifies with v2 + v3.
- **Never commit** `keystore.properties`, `*.jks` / `*.keystore`, `.env`, cookies files or API keys. They are listed in `.gitignore`.
- The repository's existing keystore is a development key for personal testing/sideloading. For a Play Store or long-term public release, generate your own keystore and keep it backed up securely.

### 10.4 Backend standalone (development / server)

The app does not need any of this — use it for backend development, testing or self-hosting.

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # optional
bash start.sh               # foreground server on 0.0.0.0:8000
```

Background supervisor and helpers:

```bash
bash auto-start.sh          # start detached with watchdog / auto-restart
bash auto-start.sh --status # status + health
bash stop.sh                # stop background server
```

Verification:

```bash
curl http://127.0.0.1:8000/api/v1/health
# Expect version "1.4.26", embedded false (standalone), ffmpeg_available true, etc.
```

API documentation page: `http://127.0.0.1:8000/docs`.

If FFmpeg is missing, the backend still runs (single-file video and M4A audio work), but merged HD, MKV and MP3 options are disabled and health reports `status: "degraded"`, `ffmpeg_available: false`.

### 10.5 Docker

```bash
docker build -t vidgrab-backend ./backend
docker run --rm -p 8000:8000 -v vidgrab-data:/data vidgrab-backend
```

The image is based on `python:3.12-slim`, includes FFmpeg and Node.js, runs as a non-root user, stores data in `/data`, and has a healthcheck against `/api/v1/health`.

### 10.6 Bundled FFmpeg notes

The Android app ships FFmpeg 7.1.1 CLI + shared libraries from youtubedl-android 0.18.1 for both ABIs (`arm64-v8a` and `armeabi-v7a`), repacked with the required Termux base libraries (`libc++_shared.so`, `libcrypto.so.3`, `libexpat.so.1.*` / `libexpat.so.1.11.1` on 64-bit and `libexpat.so.1.14.0` on 32-bit, `libandroid-support.so`, `libandroid-posix-semaphore.so`) into `libffmpeg.zip.so`. `useLegacyPackaging = true` and `extractNativeLibs="true"` keep the `.so` binaries executable from `nativeLibraryDir`. The payload is extracted once to `noBackupFilesDir/ffmpeg/` and its content-hash marker prevents re-extraction after updates that ship the same payload. The 32-bit payload was smoke-tested on-device with `ffmpeg -version`, `ffprobe -version` and an H.264/AAC MP4 conversion.

### 10.7 Bundled QuickJS-ng runtime

yt-dlp 2026.12.12 needs a supported JavaScript runtime to solve YouTube's JS challenges and use its default `tv_samsung` public-video client; without one it falls back to the JS-less `visionos` client, which YouTube frequently challenges with “Sign in to confirm you're not a bot”. The APK therefore bundles **QuickJS-ng 0.19.0** from Termux for both ABIs:

- `jniLibs/<abi>/libqjs-bin.so` — the `qjs` executable (renamed so Android packages/extracts it as a native library);
- `jniLibs/<abi>/libqjs.so` — its shared library dependency.

`useLegacyPackaging = true` extracts both into `nativeLibraryDir`, where Android 10+ allows executing the binary. On startup `_configure_quickjs_runtime()` in `vidgrab_server.py` adds `nativeLibraryDir` to `LD_LIBRARY_PATH` (so `libqjs.so` resolves) and sets `VIDGRAB_JS_RUNTIMES=quickjs` plus `VIDGRAB_JS_RUNTIME_OPTIONS={"quickjs":{"path":".../libqjs-bin.so"}}` unless the user explicitly configured another runtime. The backend then passes `js_runtimes` to yt-dlp, which uses the bundled `yt-dlp-ejs` solver in a temporary script executed by `qjs`. The added size is about 1.2 MB for 64-bit and 0.8 MB for 32-bit. Both the arm64 and arm32 `qjs` binaries were tested on a Termux host to solve YouTube EJS challenges and extract formats; the release workflow also verifies that each APK contains its own ABI's `libqjs.so` and `libqjs-bin.so`.

---

## 11. Testing & Verification

### 11.1 Backend tests

```bash
cd backend
.venv/bin/python -m pytest -q
# 308 passed
```

Test modules:

| File | Coverage |
|---|---|
| `tests/test_api.py` | API contracts, analyze/download flow, pause/resume/cancel, retries/wake, fragment-failure option (`skip_unavailable_fragments=False`), truncated-output retry, restart persistence, cache/single-flight, gzip, auth, Instagram/PornHub fast paths, YouTube visionos-to-JS-client fallback, bundled QuickJS/hardware-encoder env detection, FFmpeg payload wrapper-lib pruning, progress smoothing |
| `tests/test_formats.py` | Format catalog, option IDs, quality/size logic, YouTube 1080p Premium HLS retention/label/`clen` size/default/Best-quality and direct-stream dedup, fast H.264 default selection, VP9-over-AV1 tie-breaking, HTML5 direct-video/trailer handling |
| `tests/test_formatting_security.py` | Text/format helpers, URL validation/SSRF rules, DNS cache, filename sanitization |
| `tests/test_fast_http.py` | Parallel Range fetch correctness, one-byte size probing for missing `filesize`, sidecar resume, Range-ignored fallback, pause persistence, large-file chunking, downloader selection hook |
| `tests/test_instagram.py` | Instagram URL parsing, embed/page/GraphQL parsers, DASH multi-quality manifest, oEmbed-only unavailable confirmation, Instagram error mapping, cache |
| `tests/test_pornhub.py` | PornHub URL/parser, media resolution, cache, error handling |
| `tests/test_tvcompat.py` | Universal MP4 stream checks, remux/transcode decisions, per-stream audio copy, ultrafast/CRF tuning, hardware encoder `-ndk_codec 1` bitrate ladder + fallback/resolution-aware caching, FFmpeg CPU priority, conversion progress parsing, cancellation, truncated/missing-audio/expected-duration validation (including missing ~5 s HLS segment detection) |
| `tests/test_frontend.py` | Static frontend/native regression checks: failed-fetch error card and scroll margins, tab view entrance rules (`viewOpen` starts at `opacity: 0.45`), no static child entrance animations, one-shot `.enter-fade` cleanup, reduced-motion rules, tap feedback, and the native splash/startup contract (`notifyUiReady` after double `requestAnimationFrame`; deferred `startDeferredStartup` via `VidGrabOnSplashHidden`; `WebView` created after `OnPreDraw` via `postOnAnimation`; eager backend prewarm absent; immediate system-splash removal and compressed splash constants) |

Test/dev dependencies are in `backend/requirements-dev.txt`.

### 11.2 Frontend and static checks

- `node --check android/app/src/main/assets/www/js/app.js`
- HTML checks: no duplicate IDs, no nested buttons.
- CSS checks: balanced braces (at v1.4.26), no `backdrop-filter` declarations (removed for smooth rendering on mobile WebView); theme-switch rule suppresses only `transition` (never `animation`).

### 11.3 Release verification (v1.4.26)

- Release build: GitHub Actions `release-build.yml` run `53258652406` → **success** (built from commit `4e63d97`; tag `v1.4.26`).
- `apksigner verify`: signed with certificate SHA-256 `56bfd7d716f10a1f16ca08f85bb2d3be7d21847127bc8d33a83e059ca44d395e` (v2 + v3 schemes enabled).
- Built two signed APKs: `VidGrab-1.4.26-arm64-v8a.apk` (60,788,007 bytes, SHA-256 `6d26072789f6e99a3f7d13cb99d1be8f83784b0676d902cd1c84c87e8f9f34d2`) and `VidGrab-1.4.26-armeabi-v7a.apk` (54,127,223 bytes, SHA-256 `22b42c382f82d8fc2ec0694d0acb58500f6b2a1111479b6133a0b628245dc81f`); `VidGrab-1.4.26-release.apk` aliases the 64-bit build. Downloaded release assets matched both sizes and SHA-256 hashes.
- Package metadata for both: `versionCode 33`, `versionName 1.4.26`, `com.vidgrab.app`, minSdk 26, targetSdk 36; ABI `arm64-v8a` / `armeabi-v7a`.
- Workflow and local APK inspection confirmed the APK contains only its own `lib/<abi>/` native libraries (Chaquopy Python 3.11 runtime + FFmpeg 7.1.1 payload + QuickJS-ng 0.19.0 `libqjs.so`/`libqjs-bin.so`), bundled frontend `version: '1.4.26'`/`versionCode: 33`/`Version 1.4.26` and `VidGrabOnSplashHidden`/`startDeferredStartup`, and `initializeWebView`/`systemSplashHandled`/`SPLASH_MIN_VISIBLE_MS` compiled into `classes.dex`; on-device backend logs reported backend version `1.4.26` ready with yt-dlp `2026.12.12` and FFmpeg available.
- Backend tests: **308 passed** (including 9 static frontend/native regression checks updated for deferred WebView creation, deferred backend/JS startup and immediate system-splash removal). Frontend JS syntax, HTML duplicate-ID/nested-button, CSS brace/theme-rule checks passed.
- On-device verification on a moto G54 5G (Android 15, WebView 159.0.8154.107): five no-recording cold starts measured `am start -W TotalTime` **281, 340, 428, 281, 319 ms** (median **319 ms**) versus 568–771 ms (619 ms in the pre-defer build). Cold-open screen recording (`open-v26d.mp4`, 185 native frames) confirmed immediate first-frame splash, pixel-matched static handoff with no double-exposed logo, smooth branded intro, and a 190 ms crossfade to Home with no blank block screen; warm relaunch brought the existing task forward without replaying the splash. Home reached **Online**, **Settings → About VidGrab → Version 1.4.26** showed **Connected · FFmpeg ready**, and the unsupported-link (`https://example.com/`) **Link not supported / Try again** card appeared above the bottom nav.
- Previous v1.4.25 release was verified in run `53248553183` (commit `efbd397`); v1.4.24 in run `53244913834` (commit `58036a6`); v1.4.23 in run `53239250148` (commit `0f0b786`); v1.4.22 in run `53236730199` (commit `cfcd6f8`); v1.4.21 in run `52903218393` (commit `3de4732`); v1.4.20 in run `52893549526` (commit `e7a9102`); v1.4.19 in run `52888943059` (commit `9018bf9`); v1.4.18 in run `52496178596` (commit `378869d`).

### 11.4 Not verified in the build environment

There is no adb, physical device or emulator in the build environment. The following still need confirmation on a real phone:

- Installation and upgrade behavior,
- Real multi-connection download throughput and segment resume,
- Actual UI rendering and theming,
- On-device Pause/Resume/Cancel and background survival,
- App-sandbox MediaCodec hardware encode behavior (verified locally with the same payload/libs, not yet inside the Chaquopy app sandbox),
- Platform-specific extraction results on live sites.

---

## 12. Troubleshooting & FAQ

**The health pill stays on "Starting server…"**
First launch can take several seconds while FFmpeg is extracted. If it persists, force-stop and reopen the app. Make sure you installed the APK matching your phone (`arm64-v8a` for 64-bit, `armeabi-v7a` for 32-bit phones like Realme C11), the device is Android 8.0+, and it has enough free storage.

**No notification permission**
On Android 13+, allow notifications when asked. If you denied it, enable it later via Android Settings → Apps → VidGrab → Notifications. In-app downloads and controls work without notifications.

**"Couldn't fetch formats" or a site stopped working**
The site may have changed its structure. yt-dlp is bundled into the APK, so a new yt-dlp release requires a new app build. Try switching networks, waiting a moment, or choosing another format.

**Bot-check, age restriction or login required**
Public YouTube videos are fetched with the bundled QuickJS-ng runtime and automatically retry with yt-dlp's JS-enabled default clients if the fast `visionos` client is challenged. If a public video still shows “Sign-in check required”, wait a moment and try again (YouTube's challenge can be intermittent on some networks). For age-restricted or other content you are allowed to access, supply your own `cookies.txt` as described in [section 7.4](#74-optional-cookies-ownauthorized-content-only). VidGrab never bypasses DRM, paid content, private accounts or login walls.

**Playlist or live stream links**
Not supported. Provide a link to a single video.

**Preview expired**
Previews are valid for 30 minutes. Tap **Refresh formats** or analyze the link again.

**Download seems slow or stalls**
VidGrab retries automatically with backoff and resumes from saved bytes. Check your connection; try switching Wi-Fi/mobile data. Speed depends on the source server, CDN and network. If a source doesn't support Range requests, the device engine automatically uses a single connection.

**Storage errors**
Free up space: about 2× the file size is recommended for large downloads. FFmpeg extraction needs about 84 MB once on 64-bit (about 58 MB on 32-bit).

**Updating the app**
There is no in-app updater by design. Install a newer release APK manually. If it is signed with the same keystore, it upgrades in place; otherwise uninstall the old build first.

**Where are logs?**
Use `adb logcat -s VidGrabBackend VidGrabDl` (or filter `adb logcat | grep -i vidgrab`), and note the error message shown in the UI. Standalone backend logs live under `backend/data/logs/`.

---

## 13. Limitations

- **Public, non-DRM content only.** No DRM, paywall, private-account or access-control bypass.
- **Single video links only.** Playlists, carousels and live streams are unsupported.
- **ARM Android 8.0+** with separate `arm64-v8a` (64-bit) and `armeabi-v7a` (32-bit) APKs; no x86 emulator build.
- **No external download manager hand-off** and **no in-app updater** by design.
- The embedded backend runs inside the app process. Force-stopping the app stops it until the app is reopened.
- Background downloads rely on Android's foreground service. Aggressive OEM battery savers may still pause or kill the process; reopening the app restores state and resume.
- Instagram fast path supports public single posts/reels only. PornHub fast path supports public non-premium videos only.
- Public YouTube videos work without cookies via the bundled QuickJS-ng challenge solver; age-gated or login-restricted content may require your own cookies for content you are authorized to access.
- File sizes for sources without size/bitrate metadata are estimates marked with `~`; actual sizes can differ.
- Some formats (merged HD, MKV, MP3) require FFmpeg, which is bundled in the APK but can be unavailable in a standalone server without FFmpeg installed.

---

## 14. Legal & Responsible Use

VidGrab is intended for downloading **publicly accessible content that you own or have permission to download**.

- Do not use VidGrab to download copyrighted material without authorization.
- Do not use it to bypass DRM, paywalls, private accounts or any access controls.
- Respect each platform's Terms of Service and applicable copyright laws.
- You are responsible for how you use the app and any downloaded content.

The software is provided "as is", without warranty of any kind, express or implied. The author is not liable for misuse or for any damages arising from its use.

---

## 15. Privacy

- VidGrab does not operate any remote server and sends no telemetry, analytics or advertising data.
- Analysis and downloads happen directly between your device and the source platform through the local embedded backend.
- Links, history, settings and active job state are stored locally on your device (WebView `localStorage`, app-private storage and `SharedPreferences`).
- Backend job files are stored in app-private storage and removed automatically according to the TTL settings.
- Android cloud backup is disabled for the app.
- Cookies files are optional, stored locally, and never transmitted anywhere except as needed for the source requests you initiate.

---

## 16. Release History

### v1.4.26 — `versionCode 33`
- **Faster, smoother cold open:**
  - `MainActivity.onCreate()` now builds only the root window, empty web container and pixel-matched `SplashOverlayView`; a one-shot `OnPreDrawListener` creates the `WebView` on the next animation frame (`root.postOnAnimation`), so Android presents the first frame before Chromium initializes and launch no longer waits on WebView construction.
  - Removed eager Python pre-warm from `VidGrabApplication`. Backend autostart and JS health/site/background-job probes now wait until the splash reveal ends (`VidGrabOnSplashHidden`, with a 1.4 s safety fallback when native bridge is present), keeping startup CPU/storage work off the critical path. `DownloadService` still starts the backend on demand for restore/watch work.
  - Android 12+ system splash is removed immediately at handoff (no crossfade double-exposing the logo); intro compressed from 560 ms to 260 ms (settles within ~290 ms), reveal 190 ms, minimum hold 300 ms, maximum wait 2.4 s. Intro starts only once Chromium is ready and the system splash has been handled.
  - Measured on moto G54 5G: five no-recording cold starts 281–428 ms `am start -W TotalTime` (median 319 ms) vs 568–771 ms before (619 ms in pre-defer build). Screen recording (`open-v26d.mp4`) confirmed smooth immediate splash → branded intro → Home reveal with no blank frame; warm relaunch returned to Home; Home reached Online, Settings → About showed Version 1.4.26 / Connected · FFmpeg ready, and `https://example.com/` showed the Link not supported / Try again card.
- **Retained:** everything from v1.4.25 and earlier (animated branded splash + reduced-motion fallback, 45%-opacity tab fades, fetch-error card/tap feedback, YouTube 1080p Premium HLS + completeness validation, optional opt-in cookies, dual-ABI signed APKs).
- **Tests:** 308 backend tests passed (9 static frontend/native regression checks updated for deferred WebView/backend startup and immediate system-splash removal); JS syntax, HTML/CSS checks passed; CI release run `53258652406` succeeded.

### v1.4.25 — `versionCode 32`
- **Animated branded app-open splash:**
  - Added native `SplashOverlayView` that sits above the WebView, starts pixel-matched to the Android 12+ system splash (`#08070F` + centred 192 dp logo), then runs an intro animation: ambient violet/pink glow, logo lift (44 dp) with pop/breath, expanding rings, **VidGrab** wordmark, **Your format. Your size.** tagline and a gradient loading track.
  - Web layer calls `notifyNativeUiReady()` → `VidGrabNative.notifyUiReady()` after the first Home frame has been painted (double `requestAnimationFrame` at the end of `init()`). The overlay then fades/scales out (`alpha 1→0`, scale `1→1.035`, 360 ms) over the already-rendered app.
  - Android 12+ platform splash exits through `splashScreen.setOnExitAnimationListener` (150 ms fade), with a 450 ms fallback; pre-31 uses a matching layer-list `windowBackground`. Minimum-visible (620 ms) and maximum-wait (2.8 s) guards keep the animation from cutting short or blocking forever; `ValueAnimator.areAnimatorsEnabled()` provides a static branded splash for reduced-motion devices.
  - System-bar icons stay light during the dark splash and switch to the stored app theme right at reveal; the overlay is edge-to-edge while the WebView keeps system-bar/IME padding. Ticker pauses/resumes with `onStop`/`onStart` and callbacks are cleaned up in `onDestroy`.
- **Retained:** everything from v1.4.24 and earlier (45%-opacity tab fade with no blank frame, no clipped slides or replayed child animations, fetch-error card visibility and tap feedback, YouTube 1080p Premium HLS + completeness validation, theme-switch fix, smooth polling/startup, optional opt-in cookies, dual-ABI signed APKs).
- **Tests:** 308 backend tests passed (9 static frontend regression tests, including the splash readiness contract and system-splash match); JS syntax, HTML duplicate-ID/nested-button and CSS checks passed; CI release build succeeded; APK contents, cold-open recording, warm launch, Settings version and fetch-error flow verified on device.

### v1.4.24 — `versionCode 31`
- **Tab-switch blank-flash fix:**
  - v1.4.23 started the tab view fade from `opacity: 0`; on-device screen recording showed a brief blank white frame before the fade, making switches look like a flash.
  - `viewOpen` now starts at `opacity: 0.45` with the same 4 px vertical settle and 0.2 s fade, so content is visible immediately and finishes smoothly without any blank frame.
  - All v1.4.23 tab fixes remain: no horizontal slide clipping, no replayed child card animations, one-shot `.enter-fade` dynamic reveals, reduced-motion skip and immediate tap feedback.
- **Tests:** 306 backend tests passed (7 static frontend regression tests, now including the partially-visible `viewOpen` start); JS/HTML/CSS checks passed; CI release build succeeded; APK contents and on-device tab/fetch/error flows verified.

### v1.4.23 — `versionCode 30`
- **Home → Downloads clip/jitter fix (smooth tab animations):**
  - v1.4.22's directional 18 px horizontal view slide moved the full-width view past the screen edge, making Downloads look clipped; its temporary `.view.is-tab-entering` child overrides (`animation: none !important`) also restarted `fadeUp` on `.dl-card` and other children the moment the class was removed, so the new tab jumped after its slide finished.
  - Removed the horizontal `viewEnterRight`/`viewEnterLeft` slides and temporary child overrides. `switchTab()` now plays a single 0.2 s vertical `viewOpen` fade (4 px + opacity) only on first open or a real tab change, ends on `animationend` with a 450 ms fallback, and resets cleanly if tabs are tapped quickly.
  - Removed static `fadeUp` animations from `.notice`, `.loading-card`, `.result`, `.dl-card`, `.empty-card` and `.status-box`. Sections revealed dynamically use a one-shot `.enter-fade` class managed by `animateIn()`, which ignores bubbled child events and removes itself on `animationend`/`animationcancel`; unhiding a tab can no longer replay card entrances.
  - Reduced-motion devices skip view and custom entrance animations in both JS (`prefersReducedMotion()`) and CSS; option/nav/switch/chip tap feedback and all v1.4.22 fetch-error visibility/stale-preview fixes remain.
- **Tests:** 306 backend tests passed (7 static frontend regression tests, including no static child entrance animations, view animation cleanup and reduced-motion coverage); JS syntax, HTML duplicate-ID/nested-button, CSS brace/backdrop/theme checks passed; CI release build succeeded; APK contents verified.

### v1.4.22 — `versionCode 29`
- **Fetch-error visibility and stale-preview fix:**
  - When `POST /api/v1/analyze` failed, the analyzer restored the previous successful preview (`state.analysis`) in case the request failed, so the error card for the new URL could sit above the old video's thumbnail, title and Download buttons. The restore path is removed; a failed fetch leaves no analysis, hides the result section, and shows only the error card with its **Try again** action.
  - `renderAnalyzeError()` now scrolls the visible error card into view (`scrollIntoView({behavior: 'smooth', block: 'center'})` after layout); `.notice` gained `scroll-margin-top: 16px` and `scroll-margin-bottom: calc(var(--nav-space) + 16px)` so the card is not hidden behind the fixed bottom navigation or clipped at the top.

- **Smooth opening, tab switching and tap feedback:**
  - `.view` no longer runs `fadeUp` on every unhide. `switchTab()` adds `is-tab-entering` with `from-up` on first open and `from-right`/`from-left` based on tab order (Home 0, Downloads 1, Settings 2), then removes it after 300 ms; switching to the same tab does not animate. Only the incoming view animates using `translate3d` + `opacity` (`viewOpen`/`viewEnterRight`/`viewEnterLeft`, ~0.24–0.26 s), while `.result`, `.dl-card`, `.empty-card`, `.notice`, `.loading-card` and `.status-box` have their entrance animations suppressed for that switch so cards do not replay independently.
  - Option rows now give immediate press feedback (`scale(0.988)` on `.option-row:active`, opacity on the inner `.option`) instead of cancelling the active transform, and the radio check icon fades/scales in. Nav, segmented, switch, filter-chip, chip-btn, icon-btn and text-btn controls get a consistent 0.11 s active response; gradients/shadows stay un-transitioned as in v1.4.12.
  - Added static frontend regression tests for the failed-fetch flow, error-card scroll margins, directional tab classes, child-animation suppression and tap rules.
- **Retained:** everything from v1.4.21 (YouTube 1080p Premium HLS quality fix, fatal fragment failures, prepared-output validation), v1.4.20 (theme-switch animation fix), v1.4.19 and v1.4.18.
- **Tests:** 304 backend tests passed; JS syntax, HTML duplicate-ID/nested-button, CSS brace/backdrop/theme checks passed; CI release build succeeded; APK contents verified.

### v1.4.21 — `versionCode 28`
- **YouTube 1080p Premium HLS quality fix:**
  - YouTube publishes its enhanced-bitrate 1080p stream (`616`, VP9, `format_note="Premium"`, reported ~4.33 Mbps) only in the HLS manifest. Analysis previously skipped HLS (`skip=["dash","hls","translated_subs"]`), so the best 1080p MP4 was the standard direct `137+140` H.264/AAC stream (~106 MB, ~2.53 Mbps) while yt-dlnis could download the Premium stream.
  - Analysis now keeps HLS (`skip=["dash","translated_subs"]`). Premium formats get their own dedup key and label (`1080p Premium`), so they are not dropped against the standard 1080p stream; duplicate HLS copies (`270` = direct H.264 `137`, non-Premium VP9 `614`) still lose to direct HTTPS. Premium appears as `616+140` in MP4 and MKV (not WebM) and is selected as Recommended / Best Quality MP4, with conversion to universal H.264/AAC MP4 after download. Standard `1080p` H.264 + AAC remains selectable without a video transcode.
  - HLS URLs embed the true stream size (`clen`, e.g. 124,642,702 bytes for `616`). The catalog uses it as an approximate size instead of yt-dlp's inflated bitrate estimate, so Premium shows `~124 MB` rather than `~178 MB`. Verified live merged `616+140` output: 130,162,452 bytes, VP9 Profile 0 1920×1080 25 fps + AAC LC stereo, 335.389 s, converted to H.264/AAC MP4 (335.32 s video / 335.389 s audio) with `ftyp`/`moov` faststart.
- **Download completeness hardening:**
  - `skip_unavailable_fragments=False`: a permanently failed HLS/DASH segment is now fatal instead of letting yt-dlp silently skip it and mark a shorter, incomplete file ready. The job enters the existing transient retry/resume path with partial files preserved.
  - Prepared remux/transcode MP4s are probed before delivery; missing audio or a duration shorter than the downloaded source/expected duration (tolerance `min(5 s, max(1 s, 1%))`, enough to catch one missing ~5 s HLS segment) raises a transient `download_failed` error instead of marking the job ready. Copy-mode downloads with the full probe also check expected duration.
  - Added regression tests for Premium retention/label/size/default flags, `skip_unavailable_fragments=False`, truncated-output retry/resume, missing-audio and duration validation.
- **Retained:** everything from v1.4.20 and v1.4.19 (theme-switch animation fix, smooth polling/startup, direct 720p H.264/AAC MP4, `instagram_private` fast-fail, instant download start, hardware/ultrafast conversion, QuickJS-ng, PornHub HLS fix, optional opt-in cookies, dual-ABI signed APKs).
- **Tests:** 299 backend tests passed; JS syntax, HTML duplicate-ID and CSS brace checks passed; live YouTube Premium analysis + download + ffprobe conversion passed; CI release build succeeded; APK contents verified.

### v1.4.20 — `versionCode 27`
- **Dark → Light theme-switch shake fix:**
  - The `html.theme-switching` rule used while switching themes previously applied both `transition: none !important` and `animation: none !important` to every element/pseudo-element. Killing `animation` cancelled and then restarted `fadeUp` entrance animations (`animation-fill-mode: both`) on `.view`, cards, notices, `.result`, `.status-box`, `.empty-card`, `.dl-card` and `.loading-card`, and snapped continuous animations (spinner, pulse, progress shimmer) back to their first keyframe. On the Appearance page this made the whole view drop/fade and jitter — most visibly when switching from Dark to Light.
  - The rule now suppresses **only CSS transitions**; keyframe animations keep their state and continue smoothly. Theme colors still flip instantly with no hundred-element color-transition freeze.
  - Updated the `applyTheme()` comment to match. No other behavior changed.
- **Retained:** everything from v1.4.19 and v1.4.18 (smooth polling/startup, fast public Instagram fetch and full DASH quality ladder, direct 720p H.264/AAC MP4, `instagram_private` fast-fail, instant download start, hardware/ultrafast conversion, QuickJS-ng, PornHub HLS fix, optional opt-in cookies, dual-ABI signed APKs).
- **Tests:** 290 backend tests passed; JS syntax, HTML duplicate-ID and CSS brace checks passed; CI release build succeeded; APK contents verified.

### v1.4.19 — `versionCode 26`
- **Smoothness & stability update:**
  - **UI responsiveness:** polling refreshes are coalesced into one `requestAnimationFrame` pass, skipped while the app is hidden and refreshed on return; active download cards cache their child elements and diff text/classes before writing; loading ticker relaxed from 100 ms to 200 ms; the preview expiry countdown uses a timer only while an active visible preview exists; loading/startup text is diffed before touching the DOM; empty-state orb and skeleton shimmer animations are disabled.
  - **Cold-start analyze wait:** `Fetch formats` now waits for the embedded server with lightweight direct `/api/v1/health` probes (220 ms interval, no health-UI DOM thrash), shows a “Starting the video service…” state, pauses the overlapping background retry timer while waiting, and smoothly hands retry control back on timeout/cancel.
  - **Foreground service & persistence:** progress-only SharedPreferences writes for device tasks (`DownloadStore`) and backend watches (`WatchStore`) are throttled to ~1.2–1.5 s while status/error/pause/completion transitions still save immediately; segment sidecars save ~1 s (pause/finish force-save); notifications are keyed to content changes and throttled to ~0.9 s; watcher polling relaxed from 400 ms to 650 ms; duplicate watcher guard removed; service shutdown flushes dirty progress.
  - **Startup & WebView lifecycle:** native backend auto-start probes start at 150 ms and back off to 500 ms (~2/s) instead of a fixed 120 ms loop; embedded Python startup poll relaxed to 50 ms; WebView `onWindowFocusChanged` no longer replays the full JS resume path, focus/invalidate happen only when needed, and duplicate resume notifications within 500 ms are coalesced.
  - **Retained:** everything from v1.4.18 (fast public Instagram fetch and full DASH quality ladder, direct 720p H.264/AAC MP4, `instagram_private` fast-fail, instant download start, conversion/hardware fixes, QuickJS-ng, PornHub HLS fix, HTML5 support, 16-connection parallel downloads, 4–16 save segments, dual-ABI signed APKs).
- **Tests:** 290 backend tests passed; JS syntax, HTML duplicate-ID and CSS brace checks passed; live Instagram smoke + ffprobe passed; CI release build succeeded.

### v1.4.18 — `versionCode 25`
- **Instant download start & public Instagram fixes (latest build):**
  - Video jobs no longer block on bundled FFmpeg extraction before downloading; the transfer starts immediately with stage `Starting download…` and FFmpeg is awaited only at the postprocessor hook (MP3/merge) or conversion fallback.
  - Already-universal H.264/AAC faststart MP4s are recognized by a pure-Python MP4 inspector (`sniff_universal_mp4`) and copied into place without spawning ffprobe/FFmpeg.
  - Public Instagram URLs no longer show “Login required” or false “post unavailable/blocked” errors: ambiguous anonymous extractor messages map to Instagram-specific fetch/rate-limit errors, the duplicated cookie sentence is removed, and extraction now uses layered public-only fallbacks — captioned embed → regular public page JSON (`video_versions`/`video_url`, owner, caption, dimensions, direct MP4) → anonymous logged-out web GraphQL public post query (same query the public page uses) → alternate embed kind → public oEmbed existence check. Embed removed/copyright-blocked shells are non-permanent hints, page JSON is parsed before generic removed text, oEmbed 200 prevents a false “unavailable”, and removed/blocked fast-path errors always get a yt-dlp retry; only confirmed photo/carousel errors are final.
  - Foreground notification now shows **Downloading** (`Downloading · X%` / `Starting download…`) instead of “Server is preparing”, with faster polling and notification refresh.
  - **Multi-quality Instagram downloads restored:** the public post's `video_dash_manifest` (read from the regular desktop page's `data-sjs` JSON) is parsed into video-only reps and the matching AAC m4a track, and the existing format catalog merges them into selectable MP4/MKV options alongside the direct progressive H.264/AAC MP4, plus M4A and MP3 audio — so a reel no longer collapses to a single MP4 + MP3 option. `FBQualityLabel` is preserved as a quality hint so every tier stays selectable even when several tiers share the same encoded pixel dimensions (e.g. 240p through 720p at 720x1280 plus 1080p at 1080x1920), and the progressive MP4 is labelled from the manifest's real ≤720p rendition (typically 720x1280 / 720p) rather than upload metadata that may claim 1080p. DASH/merged/audio synthetic selectors reuse the cached fast info in JobManager and fall back safely to yt-dlp's best stream if the public info is unreachable at job time.
  - **Faster Instagram fetch & private share errors:** the public desktop page and embed are fetched concurrently with browser-like headers and gzip/deflate compression (live analysis typically ~1.3–3 s instead of 5–15 s), and GraphQL + alternate embed fallbacks run in parallel with bounded timeouts. Private/followers-only `/share/...` links (resolved shortcodes longer than 11 characters) fail fast with a clear `instagram_private` message and skip the slow yt-dlp fallback when no optional cookies are configured.
  - **No false login/unavailable errors (refined):** GraphQL "media absent" and opaque login/removed shells are no longer treated as proof of deletion — only an explicit public oEmbed 400/404 confirms "post unavailable"; everything else stays transient. Residual `login_required`/`bot_check` errors on Instagram URLs are converted to Instagram fetch/rate-limit messages at analyze and job time, without changing other platforms.
  - Added regression tests for all of the above.
- **Super-fast conversion update:**
  - **Instant default for high-res videos:** when the source's best option is above 1080p and a 1080p+ H.264 + AAC option exists, that ready-to-play stream is preselected as Recommended — download/remux only, no slow video transcode. The 4K/8K/VP9/AV1 options stay selectable and Best Quality is still marked.
  - **Software conversion ~2× faster:** all libx264 software transcodes now use **`ultrafast`** with CRF **23** (including 4K/8K fallbacks); output remains universal H.264 Main / yuv420p / AAC MP4.
  - **Hardware conversion actually works:** FFmpeg now receives **`h264_mediacodec -ndk_codec 1`** (NDK backend, no JVM needed in the subprocess). The embedded launcher skips/prunes bundled Termux wrapper libs (`libmediandk.so`, `libandroid.so`, `libOpenSLES.so`, unversioned `libz`/`liblzma`/`libpng`/`libxml2` aliases) so they no longer shadow Android's system libraries; existing extracted payloads are pruned in place.
  - **Resolution-aware hardware failure cache:** a 4K hardware encode failure no longer disables hardware acceleration for subsequent 1440p/1080p jobs.
  - **VP9 preferred over AV1** on quality ties (H.264 > VP9 > HEVC > AV1) because VP9 software decode is much faster on phones without AV1 hardware decode.
- **Download/UI performance (earlier v1.4.18 build):** default parallel connections raised from 8 to **16** (up to 32) for yt-dlp fragments and the Range downloader, 128 chunks, one-byte Range size probe for direct links without `filesize`, device save up to **16 parallel segments** (8/12/16 by file size), live conversion progress, FFmpeg `nice` 10, throttled polling/localStorage, active-card DOM diffing and transform-based shimmer.
- **YouTube public-video fetching:** bundled **QuickJS-ng 0.19.0** (`libqjs-bin.so` + `libqjs.so`) for both ABIs, auto-configured into yt-dlp's `js_runtimes.quickjs`; fast JS-less `visionos` client first with automatic JS-enabled default-client retry on sign-in/bot checks. Public videos work without cookies; cookies remain optional for authorized use.
- **32-bit + 64-bit builds:** separate signed `armeabi-v7a` APK for older 32-bit phones such as Realme C11 alongside the `arm64-v8a` APK, each with matching Chaquopy Python 3.11 and FFmpeg 7.1.1 payload; release workflow builds, signs and verifies both.
- Fixed PornHub HLS-only downloads by resolving `master.m3u8` to variant media playlists, and `www.pornhub.com` fallback to `fr.pornhub.org`.
- Added live conversion progress fields (`conversion_percent`, `conversion_speed`); accepted `yuvj420p` H.264 as compatible so it is remuxed bit-for-bit; per-stream copying for compatible audio/video.
- Fixed generic HTML5/direct-video pages (e.g., faphouse2.com and mirrors) showing “No downloadable formats”; public trailers are labelled `Trailer`; premium/paywalled content is never bypassed.
- Added regression tests for ultrafast/CRF tuning, `-ndk_codec 1`, resolution-aware hardware fallback, FFmpeg wrapper-lib pruning, fast H.264 default and VP9-over-AV1 selection, plus all prior v1.4.18 coverage.
- Tests: **290 passed**.

### v1.4.17 — `versionCode 24`
- Fixed active format-tab text being invisible in the light theme: the light-theme white background override now applies only to inactive tabs/quick picks, while active ones keep the accent gradient and white text.
- Active quick picks also retain their selected background in the light theme.
- Retained everything from v1.4.16 and earlier.

### v1.4.16 — `versionCode 23`
- Added **backend parallel Range downloader** (`backend/app/fast_http.py`): direct HTTP(S) files with known exact size ≥ 2 MiB are fetched with up to 8 concurrent connections in ~4 MiB ranges (max 64 chunks), written in place with `os.pwrite`, with a resumable `.part.segments` sidecar, aggregated speed/ETA reporting, retries and automatic single-stream fallback when Range is unsupported or inconsistent.
- **Faster conversion:** `ensure_universal_mp4` now re-encodes only the incompatible stream (compatible AAC audio is stream-copied even on the transcode path); 1440p+ sources use `superfast` preset + CRF 23, smaller sources keep `veryfast` + CRF 22; the even-dimension scale filter is omitted for known even dimensions.
- **Faster URL checks:** public DNS answers used in SSRF validation are cached per host for 5 minutes (LRU 256, public-only, thread-safe); blocked answers are never cached.
- Readme clarified that merged/HD files are stream-copied when compatible and only incompatible streams are re-encoded.
- Retained everything from v1.4.15 and earlier (device segmented engine, no external manager, no updater, one Download button per option, universal MP4, developer card, public-content-only policy).
- Tests: **213 passed** (new `test_fast_http.py` plus updated security and tvcompat tests).

### v1.4.15 — `versionCode 22`
- Added FDM-style **multi-connection segmented download engine** (4–8 parallel HTTP Range segments for files ≥ 2 MiB, 512 KiB minimum per segment) with a `.part.segments` sidecar and segment-level resume.
- Added device-side EWMA **live speed and ETA** (`speedBps`, `etaSeconds`) for single and segmented downloads, surfaced in the saving UI.
- Added backend `_ProgressState` **70/30 EMA speed smoothing** and stable overall remaining-bytes ETA.
- Save-phase polling increased to 500 ms.
- Fixed segmented pause/retry byte accounting, Range-probe null-connection edge, speed/ETA resets, segmented partial byte counting on reuse, and sidecar cleanup.
- Retained everything from v1.4.14 and earlier (no external manager, no updater, single Download button per option, universal MP4, developer card, public-content-only policy).
- Tests: **203 passed** including a new speed-EMA/ETA test.

### v1.4.14 — `versionCode 21`
- Removed all External Download Manager options, UI, JS state, Android share-chooser bridge and the backend `/api/v1/external-link` endpoint.
- Each option now has exactly one **Download** button beside its size.

### v1.4.13
- Removed the in-app updater / App updates feature and its permissions/UI.

### v1.4.12
- Smooth theme switching (one-frame transition suppression), removed `backdrop-filter`, memoized quick picks/format tabs and improved scrolling.
- Added `tvcompat.py` to guarantee universal H.264/AAC MP4 playback.

### v1.4.11 — `versionCode 18`
- Added public PornHub/regional fast path with fresh signed media URLs per job attempt, specific error codes and graceful yt-dlp fallback.
- Device-friendly error messages and a redesigned premium result page with a separate Download button beside each option's size.

### v1.4.10 — `versionCode 17`
- Updated the Developer card's Facebook profile link to `https://www.facebook.com/rahulmandal.official`.

### v1.4.9 — `versionCode 16`
- Added the public Instagram embed fast path (no login/cookies/private API) with a 240 s LRU cache and fast downloads via `process_ie_result`.
- Added clear Instagram error codes (`instagram_unavailable`, `instagram_blocked`, `instagram_no_video`, `instagram_rate_limited`, `instagram_fetch_failed`).

### v1.4.8
- Higher quality and speed defaults: 8 parallel fragments, 32 MB ranged chunks, 3 retries, 15 s socket timeout.
- Every format option always shows a numeric size; default/Quick "Best quality" picks the highest resolution → fps → bitrate across all containers.
- Deletes the backend copy before device publishing to reduce peak storage to two copies; persists a `complete` flag to avoid re-downloading after publish failure.
- 15-minute URL cache with 512 LRU entries, 48 h resumable TTL, 6 h job TTL, 256 KB device copy buffers and 3 download workers.

### v1.4.7 — `versionCode 14`
- Fixed WebView remaining paused after returning from external players/gallery/share choosers (pause only in `onStop()`, resume from `onStart()`/`onResume()`/focus, plus a JS visibility hook).

### v1.4.6 — `versionCode 13`
- Added the Developer card in Settings (Rahul Mandal, avatar, badges, contact links, copyright) with dark/light variants.

### v1.4.4 — `versionCode 11`
- Added `POST /api/v1/jobs/wake` and network-return auto-resume on both backend and device, shortened retry backoff, explicit retry states, and persisted/resumable failures.

### v1.4.3 — `versionCode 10`
- Faster embedded backend startup (server started from `Application.onCreate()`, `/health` no longer waits for FFmpeg extraction), background FFmpeg extraction with content-hash marker, and network-proof job retries with partial-file preservation.

### v1.4.x series
- Introduced the fully embedded backend (Python, Starlette/Uvicorn, yt-dlp, FFmpeg) so the app no longer requires Termux or a PC.

---

## 17. Developer & Contact

**Rahul Mandal** — Creator, App Developer & Maintainer, Founder

- GitHub: [github.com/rmofficial](https://github.com/rmofficial)
- Facebook: [facebook.com/rahulmandal.official](https://www.facebook.com/rahulmandal.official)
- Email: [rahulmandal.official@zohomail.in](mailto:rahulmandal.official@zohomail.in)
- Phone: [7430852038](tel:7430852038)

© 2026 Rahul Mandal · All rights reserved.

---

## 18. Acknowledgements

- [yt-dlp](https://github.com/yt-dlp/yt-dlp) and [yt-dlp-ejs](https://github.com/yt-dlp/yt-dlp-ejs)
- [Chaquopy](https://chaquo.com/chaquopy/)
- [Starlette](https://www.starlette.io/) and [Uvicorn](https://www.uvicorn.org/)
- [FFmpeg](https://ffmpeg.org/)
- [youtubedl-android](https://github.com/yausername/youtubedl-android)
- [AndroidX WebKit](https://developer.android.com/jetpack/androidx/releases/webkit)

---

## 19. License

Copyright © 2026 Rahul Mandal. All rights reserved.

No open-source license file is currently included in this repository. The source is published for transparency and reference; please contact the author for permission before redistributing or reusing substantial portions of the project. Third-party components remain under their respective licenses.
