#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT_DIR/.runtime"
PYTHON_BIN="${PYTHON_BIN:-$ROOT_DIR/.venv/bin/python}"

mkdir -p "$RUNTIME_DIR/logs"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Python environment not found: $PYTHON_BIN" >&2
  echo "Run 'make setup' first." >&2
  exit 1
fi

port_owner() {
  lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null | head -n 1 || true
}

require_free_port() {
  local port="$1"
  local owner
  owner="$(port_owner "$port")"
  if [[ -n "$owner" ]]; then
    echo "Port $port is already in use by PID $owner; stop that process before starting this stack." >&2
    exit 1
  fi
}

process_command() {
  ps -p "$1" -o command= 2>/dev/null || true
}

process_matches() {
  local pid="$1"
  local pattern="$2"
  local command
  command="$(process_command "$pid")"
  [[ -n "$command" && "$command" == *"$ROOT_DIR"* && "$command" == *"$pattern"* ]]
}

find_process() {
  local pattern="$1"
  ps -axo pid=,command= 2>/dev/null \
    | awk -v current="$$" -v root="$ROOT_DIR" -v expected="$pattern" \
      '$1 != current && index($0, root) && index($0, expected) { print $1; exit }'
}

start_process() {
  local name="$1"
  local pattern="$2"
  local logfile="$RUNTIME_DIR/logs/$name.log"
  local pidfile="$RUNTIME_DIR/$name.pid"
  shift 2

  if [[ -f "$pidfile" ]]; then
    local old_pid
    old_pid="$(<"$pidfile")"
    if kill -0 "$old_pid" 2>/dev/null && process_matches "$old_pid" "$pattern"; then
      echo "$name is already running (PID $old_pid)."
      return
    fi
    echo "Removing stale or mismatched $name PID file (PID $old_pid)." >&2
    rm -f "$pidfile"
  fi

  local existing_pid
  existing_pid="$(find_process "$pattern")"
  if [[ -n "$existing_pid" ]]; then
    echo "$name is already running as PID $existing_pid; refusing to start a duplicate." >&2
    exit 1
  fi

  echo "Starting $name..."
  (
    cd "$ROOT_DIR"
    exec "$@"
  ) >"$logfile" 2>&1 &
  echo $! >"$pidfile"
  sleep 1
  if ! kill -0 "$(<"$pidfile")" 2>/dev/null || ! process_matches "$(<"$pidfile")" "$pattern"; then
    echo "$name failed to start; inspect $logfile" >&2
    exit 1
  fi
  echo "$name started (PID $(<"$pidfile")); log: $logfile"
}

cd "$ROOT_DIR"

if [[ ! -f "$ROOT_DIR/.env" ]]; then
  echo "Missing $ROOT_DIR/.env; copy .env.example and configure it first." >&2
  exit 1
fi

require_free_port 8000
require_free_port 5173

if ! command -v npm >/dev/null 2>&1; then
  echo "npm is required to start the frontend." >&2
  exit 1
fi

echo "Starting PostgreSQL, Qdrant, MinIO, and Redis..."
docker compose up -d --wait

start_process api "uvicorn rag_lab.main:app" "$PYTHON_BIN" -m uvicorn rag_lab.main:app --host 127.0.0.1 --port 8000
start_process dispatcher "rag_lab.cli dispatch --poll" "$PYTHON_BIN" -m rag_lab.cli dispatch --poll
start_process worker "rag_lab.cli worker --poll" "$PYTHON_BIN" -m rag_lab.cli worker --poll

if [[ ! -f "$ROOT_DIR/apps/web/.env.local" ]]; then
  echo "Warning: apps/web/.env.local is missing; frontend Auth0 configuration may be incomplete." >&2
fi

start_process frontend "vite --host localhost --port 5173" bash -lc 'cd apps/web && exec npm run dev -- --host localhost --port 5173'

echo
echo "Local stack is running. Use scripts/status-local.sh to inspect it."
echo "Open http://localhost:5173 for the browser application."
