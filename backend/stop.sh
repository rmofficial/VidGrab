#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# VidGrab backend — stop a background server started by auto-start.sh
#
#   bash stop.sh
#
# Sends SIGTERM to the supervisor, which stops the Python server, removes the
# pid files and releases the Termux wake lock. Falls back to SIGKILL after a
# few seconds. Safe to run when nothing is running.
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

PREFIX_DIR="${PREFIX:-/data/data/com.termux/files/usr}"

if [ -f ".env" ] && [ "${VIDGRAB_SKIP_ENV_FILE:-0}" != "1" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

RUN_DIR="${VIDGRAB_RUN_DIR:-$SCRIPT_DIR/data/run}"
SUP_PID_FILE="$RUN_DIR/supervisor.pid"
SERVER_PID_FILE="$RUN_DIR/server.pid"

read_pid() {
  local file="$1" pid=""
  [ -f "$file" ] || return 0
  pid="$(tr -cd '0-9' < "$file" 2>/dev/null || true)"
  [ -n "$pid" ] && printf '%s' "$pid"
}

stop_one() {
  local pid="$1" label="$2"
  if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  echo "Stopping $label (pid $pid)…"
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 50); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.2
  done
  echo "$label did not stop in time; forcing."
  kill -KILL "$pid" 2>/dev/null || true
}

sup_pid="$(read_pid "$SUP_PID_FILE")"
srv_pid="$(read_pid "$SERVER_PID_FILE")"

stop_one "$sup_pid" "supervisor"
# If the supervisor was already gone, make sure an orphaned server is stopped too.
if [ -n "$srv_pid" ] && kill -0 "$srv_pid" 2>/dev/null; then
  stop_one "$srv_pid" "server"
fi

rm -f "$SUP_PID_FILE" "$SERVER_PID_FILE"
if [ -x "$PREFIX_DIR/bin/termux-wake-unlock" ]; then
  "$PREFIX_DIR/bin/termux-wake-unlock" >/dev/null 2>&1 || true
fi
echo "VidGrab backend stopped."
