#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# VidGrab backend launcher (foreground)
#
#   bash start.sh
#
# Loads optional settings from .env (see .env.example), picks the local
# virtualenv when present, and starts the API on 0.0.0.0:8000 by default.
# For a detached, self-restarting server that the Android app can start
# automatically on app open, use:
#
#   bash auto-start.sh
#
# Environment overrides:
#   VIDGRAB_HOST              bind address (default 0.0.0.0 — needed for phones on LAN)
#   VIDGRAB_PORT              port (default 8000; falls back to PORT)
#   VIDGRAB_EXTRA_LIB_DIR     extra directory prepended to LD_LIBRARY_PATH
#                             (useful on Termux when ffmpeg needs matching
#                             libssl / libcrypto libraries, e.g. libssl.so.4;
#                             backend/.libs is used automatically when present)
#   VIDGRAB_SKIP_ENV_FILE=1   ignore .env and use the current environment only
# ---------------------------------------------------------------------------
set -euo pipefail

# Make the Termux prefix available even when launched by RUN_COMMAND with a
# minimal PATH/PREFIX environment.
if [ -z "${PREFIX:-}" ] && [ -d /data/data/com.termux/files/usr/bin ]; then
  export PREFIX=/data/data/com.termux/files/usr
fi
if [ -n "${PREFIX:-}" ] && [ -d "$PREFIX/bin" ]; then
  case ":${PATH:-}:" in
    *":$PREFIX/bin:"*) export PATH ;;
    *) export PATH="$PREFIX/bin${PATH:+:$PATH}" ;;
  esac
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

_PORT_OVERRIDE="${VIDGRAB_PORT_OVERRIDE:-}"
if [ -f ".env" ] && [ "${VIDGRAB_SKIP_ENV_FILE:-0}" != "1" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

if [ -n "$_PORT_OVERRIDE" ]; then
  export VIDGRAB_PORT="$_PORT_OVERRIDE"
  unset VIDGRAB_PORT_OVERRIDE || true
fi

if [ -n "${VIDGRAB_EXTRA_LIB_DIR:-}" ]; then
  export LD_LIBRARY_PATH="${VIDGRAB_EXTRA_LIB_DIR}${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
elif [ -d "$SCRIPT_DIR/.libs" ]; then
  # Project-local compatibility libraries (e.g. OpenSSL 4 libs needed by
  # Termux FFmpeg builds when the system still ships OpenSSL 3).
  export LD_LIBRARY_PATH="$SCRIPT_DIR/.libs${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
fi

export VIDGRAB_HOST="${VIDGRAB_HOST:-0.0.0.0}"
export VIDGRAB_PORT="${VIDGRAB_PORT:-${PORT:-8000}}"

if [ -x ".venv/bin/python" ]; then
  PYTHON=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="python3"
else
  echo "VidGrab: python3 was not found. Install Python 3.10+ and run:" >&2
  echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

if ! "$PYTHON" -c "import starlette, uvicorn, yt_dlp" >/dev/null 2>&1; then
  echo "VidGrab: backend dependencies are missing. Install them with:" >&2
  echo "  $PYTHON -m pip install -r requirements.txt" >&2
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "VidGrab: warning — ffmpeg was not found on PATH." >&2
  echo "  Single-file video and M4A audio will still work, but merged HD video," >&2
  echo "  MKV conversion and MP3 output will be unavailable." >&2
elif ! ffmpeg -version >/dev/null 2>&1; then
  echo "VidGrab: warning — ffmpeg is installed but failed to start (missing shared library?)." >&2
  echo "  Merged HD video, MKV conversion and MP3 output will be unavailable." >&2
fi

if ! command -v node >/dev/null 2>&1 && ! command -v deno >/dev/null 2>&1; then
  echo "VidGrab: note — no Node.js or Deno found. YouTube may offer fewer HD formats." >&2
fi

echo "VidGrab API starting on http://${VIDGRAB_HOST}:${VIDGRAB_PORT}  (docs: /docs)"
exec "$PYTHON" -m app
