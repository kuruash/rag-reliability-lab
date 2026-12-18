#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT_DIR/.runtime"

process_matches() {
  local pid="$1"
  local pattern="$2"
  local command
  command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  [[ -n "$command" && "$command" == *"$ROOT_DIR"* && "$command" == *"$pattern"* ]]
}

process_pattern() {
  case "$1" in
    api) echo "uvicorn rag_lab.main:app" ;;
    dispatcher) echo "rag_lab.cli dispatch --poll" ;;
    worker) echo "rag_lab.cli worker --poll" ;;
    frontend) echo "vite --host localhost --port 5173" ;;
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
  pid="$(<"$pidfile")"
  local pattern
  pattern="$(process_pattern "$name")"
  if kill -0 "$pid" 2>/dev/null && process_matches "$pid" "$pattern"; then
    echo "Stopping $name (PID $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in {1..20}; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 "$pid" 2>/dev/null; then
      echo "$name did not stop gracefully; sending TERM again." >&2
      kill -TERM "$pid" 2>/dev/null || true
    fi
  elif kill -0 "$pid" 2>/dev/null; then
    echo "Not stopping $name PID $pid because its command does not match the managed process." >&2
  else
    echo "$name PID $pid is no longer running."
  fi
  rm -f "$pidfile"
}

stop_process frontend
stop_process worker
stop_process dispatcher
stop_process api

cd "$ROOT_DIR"
echo "Stopping Compose services while preserving named volumes..."
docker compose stop
