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

port_owners() {
  lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null | sort -u || true
}

require_port_available_or_managed() {
  local port="$1"
  local name="$2"
  local pattern="$3"
  local pidfile="$RUNTIME_DIR/$name.pid"
  local owners owner managed_pid manager_pid owner_command
  owners="$(port_owners "$port")"
  [[ -z "$owners" ]] && return 0

  while IFS= read -r owner; do
    [[ -n "$owner" ]] || continue
    manager_pid="$owner"
    if [[ "$name" == frontend ]]; then
      [[ -f "$pidfile" ]] || manager_pid=""
      if [[ -n "$manager_pid" ]]; then
        read -r manager_pid _ < "$pidfile"
        if ! kill -0 "$manager_pid" 2>/dev/null || ! managed_process_matches "$pidfile" "$manager_pid" "$pattern"; then
          manager_pid=""
        fi
      fi
      owner_command="$(process_command "$owner")"
      if [[ -n "$manager_pid" && "$owner" != "$manager_pid" \
        && "$owner_command" == *"$ROOT_DIR/apps/web/node_modules/.bin/vite --host localhost"* \
        && "$(process_cwd "$owner")" == "$ROOT_DIR/apps/web" ]]; then
        managed_pid="$manager_pid"
      elif [[ -n "$manager_pid" && "$owner" == "$manager_pid" ]]; then
        managed_pid="$manager_pid"
      else
        managed_pid=""
      fi
    else
      managed_pid=""
      if kill -0 "$owner" 2>/dev/null && managed_process_matches "$pidfile" "$owner" "$pattern"; then
        managed_pid="$owner"
      fi
    fi
    if [[ -z "$managed_pid" ]]; then
      echo "Port $port is already in use by PID $owner; stop that process before starting this stack." >&2
      exit 1
    fi
  done <<< "$owners"
}

process_command() {
  ps -p "$1" -o command= 2>/dev/null || true
}

process_cwd() {
  lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1
}

process_start_time() {
  ps -p "$1" -o lstart= 2>/dev/null | sed 's/^ *//; s/ *$//; s/ /_/g'
}

process_matches() {
  local pid="$1"
  local pattern="$2"
  local command
  local expected_cwd="$ROOT_DIR"
  [[ "$pattern" == "npm run dev --host localhost" ]] && expected_cwd="$ROOT_DIR/apps/web"
  command="$(process_command "$pid")"
  [[ -n "$command" && "$command" == *"$pattern"* && "$(process_cwd "$pid")" == "$expected_cwd" ]]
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

find_process() {
  local pattern="$1"
  local expected_cwd="$ROOT_DIR"
  [[ "$pattern" == "npm run dev --host localhost" ]] && expected_cwd="$ROOT_DIR/apps/web"
  ps -axo pid=,command= 2>/dev/null \
    | while read -r pid command; do
        if [[ "$command" == *"$pattern"* && "$(process_cwd "$pid")" == "$expected_cwd" ]]; then
          echo "$pid"
          break
        fi
      done
}

start_process() {
  local name="$1"
  local pattern="$2"
  local logfile="$RUNTIME_DIR/logs/$name.log"
  local pidfile="$RUNTIME_DIR/$name.pid"
  shift 2

  if [[ -f "$pidfile" ]]; then
    local old_pid
    read -r old_pid _ < "$pidfile"
    if kill -0 "$old_pid" 2>/dev/null && managed_process_matches "$pidfile" "$old_pid" "$pattern"; then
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
  nohup bash -c 'cd "$1"; shift; exec "$@"' _ "$ROOT_DIR" "$@" \
    >"$logfile" 2>&1 </dev/null &
  local pid start_time
  pid="$!"
  sleep 1
  if ! kill -0 "$pid" 2>/dev/null || ! process_matches "$pid" "$pattern"; then
    echo "$name failed to start; inspect $logfile" >&2
    exit 1
  fi
  start_time="$(process_start_time "$pid")"
  if [[ -z "$start_time" ]]; then
    echo "$name started but its process identity could not be recorded; inspect $logfile" >&2
    exit 1
  fi
  printf '%s %s\n' "$pid" "$start_time" > "$pidfile"
  echo "$name started (PID $pid); log: $logfile"
}

cd "$ROOT_DIR"

if [[ ! -f "$ROOT_DIR/.env" ]]; then
  echo "Missing $ROOT_DIR/.env; copy .env.example and configure it first." >&2
  exit 1
fi

set -a
# The project .env uses simple KEY=value lines and supplies the same settings
# to Compose and these host processes.
source "$ROOT_DIR/.env"
set +a

require_port_available_or_managed "${RAG_LAB_API_PORT:-8000}" api "uvicorn rag_lab.main:app"
require_port_available_or_managed "${RAG_LAB_WEB_PORT:-5173}" frontend "npm run dev --host localhost"

if ! command -v npm >/dev/null 2>&1; then
  echo "npm is required to start the frontend." >&2
  exit 1
fi

echo "Starting PostgreSQL, Qdrant, MinIO, and Redis..."
docker compose up -d --wait

start_process api "uvicorn rag_lab.main:app" "$PYTHON_BIN" -m uvicorn rag_lab.main:app --host 127.0.0.1 --port "${RAG_LAB_API_PORT:-8000}"
api_url="http://127.0.0.1:${RAG_LAB_API_PORT:-8000}/health/live"
for _ in {1..60}; do
  if curl -fsS --max-time 1 "$api_url" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
if ! curl -fsS --max-time 2 "$api_url" >/dev/null 2>&1; then
  echo "API did not become ready at $api_url; inspect $RUNTIME_DIR/logs/api.log" >&2
  exit 1
fi
start_process dispatcher "rag_lab.cli dispatch --poll" "$PYTHON_BIN" -m rag_lab.cli dispatch --poll
start_process worker "rag_lab.cli worker --poll" "$PYTHON_BIN" -m rag_lab.cli worker --poll

if [[ ! -f "$ROOT_DIR/apps/web/.env.local" ]]; then
  echo "Warning: apps/web/.env.local is missing; frontend Auth0 configuration may be incomplete." >&2
fi

start_process frontend "npm run dev --host localhost" bash -lc 'cd apps/web && exec npm run dev -- --host localhost --port "${RAG_LAB_WEB_PORT:-5173}"'

echo
echo "Local stack is running. Use scripts/status-local.sh to inspect it."
echo "Open http://localhost:${RAG_LAB_WEB_PORT:-5173} for the browser application."
