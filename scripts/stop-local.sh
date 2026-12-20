#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT_DIR/.runtime"

if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  source "$ROOT_DIR/.env"
  set +a
fi

process_matches() {
  local pid="$1"
  local pattern="$2"
  local command
  local expected_cwd="$ROOT_DIR"
  [[ "$pattern" == "npm run dev --host localhost" ]] && expected_cwd="$ROOT_DIR/apps/web"
  command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  local cwd
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1)"
  [[ -n "$command" && "$command" == *"$pattern"* && "$cwd" == "$expected_cwd" ]]
}

process_start_time() {
  ps -p "$1" -o lstart= 2>/dev/null | sed 's/^ *//; s/ *$//; s/ /_/g'
}

managed_process_matches() {
  local pidfile="$1"
  local pid="$2"
  local pattern="$3"
  local recorded_pid recorded_start
  [[ -f "$pidfile" ]] || return 1
  read -r recorded_pid recorded_start < "$pidfile"
  [[ "$recorded_pid" == "$pid" && -n "$recorded_start" ]] \
    && [[ "$(process_start_time "$pid")" == "$recorded_start" ]] \
    && process_matches "$pid" "$pattern"
}

process_pattern() {
  case "$1" in
    api) echo "uvicorn rag_lab.main:app" ;;
    dispatcher) echo "rag_lab.cli dispatch --poll" ;;
    worker) echo "rag_lab.cli worker --poll" ;;
    frontend) echo "npm run dev --host localhost" ;;
    *) return 1 ;;
  esac
}

stop_process() {
  local name="$1"
  local pidfile="$RUNTIME_DIR/$name.pid"

  if [[ ! -f "$pidfile" ]]; then
    echo "$name is not tracked as running."
    return
  fi

  local pid
  read -r pid _ < "$pidfile"
  local pattern
  pattern="$(process_pattern "$name")"
  if kill -0 "$pid" 2>/dev/null && managed_process_matches "$pidfile" "$pid" "$pattern"; then
    echo "Stopping $name (PID $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in {1..20}; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 "$pid" 2>/dev/null; then
      if managed_process_matches "$pidfile" "$pid" "$pattern"; then
        echo "$name did not stop gracefully; sending TERM again." >&2
        kill -TERM "$pid" 2>/dev/null || true
      else
        echo "$name process identity changed while stopping; leaving the current process untouched." >&2
      fi
    fi
  elif kill -0 "$pid" 2>/dev/null; then
    echo "Not stopping $name PID $pid because its recorded identity does not match the managed process." >&2
  else
    echo "$name PID $pid is no longer running."
  fi
  if ! kill -0 "$pid" 2>/dev/null || ! process_matches "$pid" "$pattern"; then
    rm -f "$pidfile"
  fi
}

stop_process frontend || true
stop_process worker || true
stop_process dispatcher || true
stop_process api || true

cd "$ROOT_DIR"
echo "Stopping Compose services while preserving named volumes..."
docker compose stop
