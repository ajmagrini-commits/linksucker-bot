#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
LOG="$DIR/bot.log"
PIDFILE="$DIR/bot.pid"
LOCKFILE="$DIR/supervisor.lock"
HEARTBEAT="$DIR/heartbeat"
ENVFILE="${TELEGRAM_DESCARGAS_ENV:-$HOME/.config/telegram-descargas/env}"
STALE_SECS=300
WATCH_SECS=30
BOT_PID=""

if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] && [ -f "$ENVFILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENVFILE"
  set +a
fi

if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_TOKEN:-}" ]; then
  TELEGRAM_BOT_TOKEN="$TELEGRAM_TOKEN"
  export TELEGRAM_BOT_TOKEN
fi

if [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
  echo "Falta TELEGRAM_TOKEN o TELEGRAM_BOT_TOKEN en el entorno." >&2
  exit 1
fi

# Un solo supervisor: el lock se mantiene abierto durante toda la vida del proceso.
exec 8>"$LOCKFILE"
if ! flock -n 8; then
  echo "Ya hay un supervisor en marcha."
  exit 0
fi

ensure_venv() {
  if [ -x "$DIR/venv/bin/python" ]; then
    return 0
  fi
  echo "$(date '+%Y-%m-%d %H:%M:%S %z') reconstruyendo venv"
  python3 -m venv "$DIR/venv"
  "$DIR/venv/bin/pip" install -U pip
  "$DIR/venv/bin/pip" install -r "$DIR/requirements.txt"
}

kill_stray_bots() {
  local p
  for p in $(pgrep -f "$DIR/bot.py" || true); do
    if [ -n "$p" ] && [ "$p" != "$$" ] && [ "$p" != "${BOT_PID:-}" ]; then
      echo "$(date '+%Y-%m-%d %H:%M:%S %z') cerrando instancia previa (pid $p)"
      kill "$p" 2>/dev/null || true
    fi
  done
  sleep 1
  for p in $(pgrep -f "$DIR/bot.py" || true); do
    if [ -n "$p" ] && [ "$p" != "$$" ] && [ "$p" != "${BOT_PID:-}" ]; then
      kill -9 "$p" 2>/dev/null || true
    fi
  done
}

cleanup() {
  if [ -n "${BOT_PID:-}" ] && kill -0 "$BOT_PID" 2>/dev/null; then
    kill "$BOT_PID" 2>/dev/null || true
    sleep 1
    kill -9 "$BOT_PID" 2>/dev/null || true
  fi
  rm -f "$PIDFILE"
}
trap cleanup EXIT INT TERM

ensure_venv

exec >>"$LOG" 2>&1
echo "$(date '+%Y-%m-%d %H:%M:%S %z') arrancando supervisor"
echo $$ > "$PIDFILE"

heartbeat_age() {
  local now hb started_at="$1"
  now="$(date +%s)"
  if [ -f "$HEARTBEAT" ]; then
    hb="$(tr -dc '0-9' < "$HEARTBEAT" 2>/dev/null || true)"
  else
    hb="$started_at"
  fi
  if [ -z "$hb" ]; then
    hb="$started_at"
  fi
  echo $((now - hb))
}

while true; do
  kill_stray_bots
  rm -f "$HEARTBEAT"
  echo "$(date '+%Y-%m-%d %H:%M:%S %z') iniciando bot"
  set +e
  "$DIR/venv/bin/python" "$DIR/bot.py" &
  BOT_PID=$!
  started_at="$(date +%s)"
  while kill -0 "$BOT_PID" 2>/dev/null; do
    sleep "$WATCH_SECS"
    age="$(heartbeat_age "$started_at")"
    if [ "$age" -gt "$STALE_SECS" ]; then
      echo "$(date '+%Y-%m-%d %H:%M:%S %z') heartbeat caducado (${age}s); reinicio el bot"
      kill "$BOT_PID" 2>/dev/null || true
      sleep 2
      kill -9 "$BOT_PID" 2>/dev/null || true
      break
    fi
  done
  wait "$BOT_PID" 2>/dev/null
  code=$?
  set -e
  BOT_PID=""
  echo "$(date '+%Y-%m-%d %H:%M:%S %z') el bot se detuvo (código $code); reintento en 5 s"
  sleep 5
done
