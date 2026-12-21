#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# VidGrab backend — idempotent background launcher / auto-start
#
#   bash auto-start.sh [--port N] [--no-wake-lock] [--status]
#
# What it does:
#   1. Checks http://127.0.0.1:<port>/api/v1/health. If the API is already
#      running (started manually or by a previous launch), exits 0 immediately.
#   2. Otherwise starts daemon.sh detached in its own session (setsid/nohup).
#      daemon.sh runs the server under a supervisor that restarts it if it
#      ever exits, writes logs, and holds a Termux wake lock so Android is less
#      likely to freeze/kill the backend while the app is in the background.
#   3. Waits briefly for the health endpoint so callers know it came up.
#
# Used by the VidGrab Android app when it opens (via Termux RUN_COMMAND) and
# safe to run from a terminal or another script at any time.
#
# Runtime files (all under backend/data by default):
#   data/run/supervisor.pid   supervisor process id
#   data/run/server.pid       python server process id
#   data/logs/server.log      supervisor + server output (rotated at 2 MB)
#
# Environment overrides:
#   VIDGRAB_PORT / PORT       port (default 8000; .env is read if present)
#   VIDGRAB_RUN_DIR           runtime/pid directory
#   VIDGRAB_LOG_DIR / VIDGRAB_LOG_FILE   log location
#   VIDGRAB_WAKE_LOCK=0       do not call termux-wake-lock
#   VIDGRAB_WATCHDOG=0        disable the unresponsive-server watchdog
#   VIDGRAB_START_TIMEOUT     seconds to wait for health after launching (15)
# ---------------------------------------------------------------------------
set -uo pipefail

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
cd "$SCRIPT_DIR" || exit 1


PORT_OVERRIDE=""
NO_WAKE_LOCK=0
STATUS_ONLY=0
FROM_APP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --port)
      [ $# -ge 2 ] || { echo "auto-start: --port needs a value" >&2; exit 2; }
      PORT_OVERRIDE="$2"; shift 2 ;;
    --port=*)
      PORT_OVERRIDE="${1#--port=}"; shift ;;
    --no-wake-lock)
      NO_WAKE_LOCK=1; shift ;;
    --status)
      STATUS_ONLY=1; shift ;;
    --from-app)
      FROM_APP=1; shift ;;
    -h|--help)
      sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *)
      echo "auto-start: unknown argument: $1" >&2
      exit 2 ;;
  esac
done

if [ -n "$PORT_OVERRIDE" ] && ! [[ "$PORT_OVERRIDE" =~ ^[0-9]+$ ]]; then
  echo "auto-start: --port must be numeric" >&2
  exit 2
fi

# Load .env once so the port and launcher settings match what start.sh uses.
if [ -f ".env" ] && [ "${VIDGRAB_SKIP_ENV_FILE:-0}" != "1" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

if [ -n "$PORT_OVERRIDE" ]; then
  export VIDGRAB_PORT_OVERRIDE="$PORT_OVERRIDE"
  export VIDGRAB_PORT="$PORT_OVERRIDE"
else
  export VIDGRAB_PORT="${VIDGRAB_PORT:-${PORT:-8000}}"
fi
PORT="$VIDGRAB_PORT"
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "auto-start: invalid port: $PORT" >&2
  exit 2
fi

if [ "$NO_WAKE_LOCK" = "1" ]; then
  export VIDGRAB_WAKE_LOCK=0
fi

RUN_DIR="${VIDGRAB_RUN_DIR:-$SCRIPT_DIR/data/run}"
LOG_DIR="${VIDGRAB_LOG_DIR:-$SCRIPT_DIR/data/logs}"
LOG_FILE="${VIDGRAB_LOG_FILE:-$LOG_DIR/server.log}"
SUP_PID_FILE="$RUN_DIR/supervisor.pid"
SERVER_PID_FILE="$RUN_DIR/server.pid"
LOCK_FILE="$RUN_DIR/launch.lock"
HEALTH_URL="http://127.0.0.1:${PORT}/api/v1/health"

mkdir -p "$RUN_DIR" "$LOG_DIR" 2>/dev/null || true
chmod 700 "$RUN_DIR" "$LOG_DIR" 2>/dev/null || true
export VIDGRAB_RUN_DIR="$RUN_DIR" VIDGRAB_LOG_DIR="$LOG_DIR" VIDGRAB_LOG_FILE="$LOG_FILE"

log() {
  printf '[%s] [auto-start] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
  PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
else
  PYTHON_BIN=""
fi

read_pid() {
  local file="$1" pid=""
  [ -f "$file" ] || return 0
  pid="$(tr -cd '0-9' < "$file" 2>/dev/null || true)"
  [ -n "$pid" ] && printf '%s' "$pid"
}

pid_alive() {
  local pid="$1"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

is_healthy() {
  if command -v curl >/dev/null 2>&1; then
    local code
    code="$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 1 --max-time 2 "$HEALTH_URL" 2>/dev/null || true)"
    [ "$code" = "200" ]
  elif [ -n "$PYTHON_BIN" ]; then
    "$PYTHON_BIN" - "$HEALTH_URL" >/dev/null 2>&1 <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
  else
    return 1
  fi
}

print_status() {
  local sup srv
  sup="$(read_pid "$SUP_PID_FILE")"
  srv="$(read_pid "$SERVER_PID_FILE")"
  echo "port: $PORT"
  echo "supervisor_pid: ${sup:-none}$(pid_alive "$sup" && echo ' (running)' || true)"
  echo "server_pid: ${srv:-none}$(pid_alive "$srv" && echo ' (running)' || true)"
  echo "log: $LOG_FILE"
  if is_healthy; then
    echo "health: online"
    if command -v curl >/dev/null 2>&1; then
      curl -sS --max-time 2 "$HEALTH_URL" || true
      echo
    fi
    return 0
  fi
  echo "health: offline"
  return 1
}

if [ "$STATUS_ONLY" = "1" ]; then
  print_status
  exit $?
fi

# Already serving (started manually, by Docker, or by an earlier run)? Done.
if is_healthy; then
  log "already running at $HEALTH_URL"
  exit 0
fi

if [ -z "$PYTHON_BIN" ]; then
  log "python3 was not found. Install Python 3.10+ and set up backend/.venv."
  exit 1
fi
if ! "$PYTHON_BIN" -c "import starlette, uvicorn, yt_dlp" >/dev/null 2>&1; then
  log "backend dependencies are missing. Run: $PYTHON_BIN -m pip install -r requirements.txt"
  exit 1
fi
if [ ! -f "$SCRIPT_DIR/daemon.sh" ]; then
  log "daemon.sh is missing next to auto-start.sh"
  exit 1
fi

# Serialize concurrent launches (e.g. Activity.onCreate + JS health failure +
# resume all asking at the same moment) with flock when available.
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -w 15 9; then
    log "another auto-start is in progress; waiting a moment"
    ls -l "$LOCK_FILE" >/dev/null 2>&1 || true
    if is_healthy; then exit 0; fi
    exit 1
  fi
fi

# Re-check after taking the lock.
if is_healthy; then
  log "already running at $HEALTH_URL"
  exit 0
fi

existing_sup="$(read_pid "$SUP_PID_FILE")"
if pid_alive "$existing_sup"; then
  log "supervisor pid $existing_sup is already starting the server; waiting for health"
  deadline=$(( $(date +%s) + ${VIDGRAB_ATTACH_TIMEOUT:-8} ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if is_healthy; then
      log "server is online at $HEALTH_URL"
      exit 0
    fi
    if ! pid_alive "$existing_sup"; then break; fi
    sleep 0.3
  done
  if pid_alive "$existing_sup"; then
    log "supervisor pid $existing_sup is still alive but not healthy yet; leaving it in place"
    exit 0
  fi
fi

rm -f "$SUP_PID_FILE" "$SERVER_PID_FILE"

# Keep logs bounded: rotate one previous generation at 2 MB.
if [ -f "$LOG_FILE" ]; then
  log_size="$(wc -c < "$LOG_FILE" 2>/dev/null | tr -d ' ' || echo 0)"
  if [ -n "$log_size" ] && [ "$log_size" -gt 2097152 ] 2>/dev/null; then
    mv -f "$LOG_FILE" "${LOG_FILE}.1" 2>/dev/null || true
  fi
fi

export VIDGRAB_SUPERVISED=1
if [ "$FROM_APP" = "1" ]; then
  log "requested by VidGrab app on port $PORT"
fi

# Detach fully: new session (survives Termux shell/session exit), nohup,
# stdin from /dev/null, output to the log, and close the lock fd so the lock
# is released as soon as this script exits.
if command -v setsid >/dev/null 2>&1; then
  nohup setsid bash "$SCRIPT_DIR/daemon.sh" >>"$LOG_FILE" 2>&1 < /dev/null 9>&- &
else
  nohup bash "$SCRIPT_DIR/daemon.sh" >>"$LOG_FILE" 2>&1 < /dev/null 9>&- &
fi
spawned_pid=$!

timeout_s="${VIDGRAB_START_TIMEOUT:-15}"
deadline=$(( $(date +%s) + timeout_s ))
while [ "$(date +%s)" -lt "$deadline" ]; do
  if is_healthy; then
    sup="$(read_pid "$SUP_PID_FILE")"
    log "server online at $HEALTH_URL${sup:+ (supervisor pid $sup)}"
    exit 0
  fi
  sup="$(read_pid "$SUP_PID_FILE")"
  if [ -n "$sup" ] && ! pid_alive "$sup"; then
    log "supervisor exited before the server became healthy; recent log:"
    tail -n 25 "$LOG_FILE" 2>/dev/null || true
    exit 1
  fi
  if [ -z "$sup" ] && ! pid_alive "$spawned_pid"; then
    # Give daemon.sh a moment to write its pid file; if it died, fail.
    sleep 0.2
    if [ ! -f "$SUP_PID_FILE" ] && ! pid_alive "$spawned_pid"; then
      log "launcher exited before the server became healthy; recent log:"
      tail -n 25 "$LOG_FILE" 2>/dev/null || true
      exit 1
    fi
  fi
  sleep 0.3
done

sup="$(read_pid "$SUP_PID_FILE")"
if pid_alive "$sup" || pid_alive "$spawned_pid"; then
  log "server is still starting in the background (log: $LOG_FILE)"
  exit 0
fi
log "server failed to start within ${timeout_s}s; recent log:"
tail -n 25 "$LOG_FILE" 2>/dev/null || true
exit 1
