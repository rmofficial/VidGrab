#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# VidGrab backend supervisor (background daemon)
#
# Started detached by auto-start.sh. Runs start.sh as a child, restarts it if
# it exits unexpectedly with capped exponential backoff, holds a Termux wake
# lock when available, and restarts a server that stops answering health
# checks. Stop it with `bash stop.sh`, or kill the PID in data/run/supervisor.pid.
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
export VIDGRAB_PORT="${VIDGRAB_PORT:-${PORT:-8000}}"
export VIDGRAB_SUPERVISED=1

RUN_DIR="${VIDGRAB_RUN_DIR:-$SCRIPT_DIR/data/run}"
LOG_DIR="${VIDGRAB_LOG_DIR:-$SCRIPT_DIR/data/logs}"
mkdir -p "$RUN_DIR" "$LOG_DIR" 2>/dev/null || true
SUP_PID_FILE="$RUN_DIR/supervisor.pid"
SERVER_PID_FILE="$RUN_DIR/server.pid"
HEALTH_URL="http://127.0.0.1:${VIDGRAB_PORT}/api/v1/health"

log() {
  printf '[%s] [supervisor %s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$$" "$*"
}

# Never run two supervisors for the same backend directory.
if [ -f "$SUP_PID_FILE" ]; then
  old_pid="$(tr -cd '0-9' < "$SUP_PID_FILE" 2>/dev/null || true)"
  if [ -n "$old_pid" ] && [ "$old_pid" != "$$" ] && kill -0 "$old_pid" 2>/dev/null; then
    log "another supervisor (pid $old_pid) is already running; exiting"
    exit 0
  fi
fi
printf '%s\n' "$$" > "$SUP_PID_FILE"

child_pid=""
watchdog_pid=""
wake_lock_acquired=0
stopping=0

on_term() {
  stopping=1
  if [ -n "$child_pid" ] && kill -0 "$child_pid" 2>/dev/null; then
    kill -TERM "$child_pid" 2>/dev/null || true
  fi
}

cleanup() {
  [ -n "$watchdog_pid" ] && kill "$watchdog_pid" 2>/dev/null || true
  if [ -n "$child_pid" ] && kill -0 "$child_pid" 2>/dev/null; then
    kill -TERM "$child_pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do
      kill -0 "$child_pid" 2>/dev/null || break
      sleep 0.2
    done
    if kill -0 "$child_pid" 2>/dev/null; then
      kill -KILL "$child_pid" 2>/dev/null || true
    fi
    wait "$child_pid" 2>/dev/null || true
  fi
  rm -f "$SERVER_PID_FILE"
  if [ "$(tr -cd '0-9' < "$SUP_PID_FILE" 2>/dev/null || true)" = "$$" ]; then
    rm -f "$SUP_PID_FILE"
  fi
  if [ "$wake_lock_acquired" = "1" ]; then
    if [ -x "$PREFIX_DIR/bin/termux-wake-unlock" ]; then
      "$PREFIX_DIR/bin/termux-wake-unlock" >/dev/null 2>&1 || true
    fi
  fi
  log "stopped"
}

trap on_term TERM INT
trap cleanup EXIT

# Keep Termux/Android from freezing or evicting the backend while the app is
# in the background. Best-effort: if the add-on/script is missing we continue.
if [ "${VIDGRAB_WAKE_LOCK:-1}" != "0" ] && [ -x "$PREFIX_DIR/bin/termux-wake-lock" ]; then
  if "$PREFIX_DIR/bin/termux-wake-lock" >/dev/null; then
    wake_lock_acquired=1
    log "Termux wake lock acquired"
  else
    log "could not acquire Termux wake lock (continuing)"
  fi
fi

health_ok() {
  [ -x "$(command -v curl 2>/dev/null || true)" ] || return 0
  local code
  code="$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 2 --max-time 4 "$HEALTH_URL" 2>/dev/null || true)"
  [ "$code" = "200" ]
}

watchdog_loop() {
  local interval="${VIDGRAB_WATCHDOG_INTERVAL:-30}"
  local threshold="${VIDGRAB_WATCHDOG_FAILURES:-5}"
  local failures=0 last_pid="" pid=""
  while :; do
    sleep "$interval" 2>/dev/null || exit 0
    pid="$(tr -cd '0-9' < "$SERVER_PID_FILE" 2>/dev/null || true)"
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
      failures=0
      continue
    fi
    if [ "$pid" != "$last_pid" ]; then
      last_pid="$pid"
      failures=0
    fi
    if health_ok; then
      failures=0
      continue
    fi
    failures=$((failures + 1))
    log "[watchdog] health check failed ($failures/$threshold) for pid $pid"
    if [ "$failures" -ge "$threshold" ]; then
      log "[watchdog] server pid $pid is unresponsive; terminating it so supervisor can restart"
      kill -TERM "$pid" 2>/dev/null || true
      sleep 2
      kill -KILL "$pid" 2>/dev/null || true
      failures=0
    fi
  done
}

if [ "${VIDGRAB_WATCHDOG:-1}" != "0" ] && [ -x "$(command -v curl 2>/dev/null || true)" ]; then
  watchdog_loop &
  watchdog_pid=$!
fi

backoff=2
log "supervisor started for port ${VIDGRAB_PORT} (wake_lock=${wake_lock_acquired}, log=${VIDGRAB_LOG_FILE:-$LOG_DIR/server.log})"

while [ "$stopping" = "0" ]; do
  started_at="$(date +%s)"
  bash "$SCRIPT_DIR/start.sh" &
  child_pid=$!
  printf '%s\n' "$child_pid" > "$SERVER_PID_FILE"
  log "started server process (pid $child_pid)"

  wait "$child_pid"
  exit_code=$?

  if [ "$stopping" = "1" ]; then
    # Trap may have interrupted `wait` while the child is still winding down.
    if kill -0 "$child_pid" 2>/dev/null; then
      kill -TERM "$child_pid" 2>/dev/null || true
      wait "$child_pid" 2>/dev/null || true
    fi
    break
  fi

  rm -f "$SERVER_PID_FILE"
  child_pid=""
  elapsed=$(( $(date +%s) - started_at ))
  if [ "$elapsed" -ge 60 ]; then
    backoff=2
  fi
  log "server exited with code $exit_code after ${elapsed}s; restarting in ${backoff}s"
  sleep "$backoff" &
  wait $! 2>/dev/null || true
  if [ "$elapsed" -lt 60 ]; then
    backoff=$(( backoff * 2 ))
    if [ "$backoff" -gt 30 ]; then backoff=30; fi
  fi
done

log "supervisor loop finished"
