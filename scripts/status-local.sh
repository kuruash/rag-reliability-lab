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

echo "== Compose services =="
(cd "$ROOT_DIR" && docker compose ps) || true

echo
echo "== Managed application processes =="
for name in api dispatcher worker frontend; do
  pidfile="$RUNTIME_DIR/$name.pid"
  if [[ ! -f "$pidfile" ]]; then
    echo "$name: stopped"
    continue
  fi
  read -r pid _ < "$pidfile"
  if kill -0 "$pid" 2>/dev/null && process_matches "$pid" "$(process_pattern "$name")"; then
    if managed_process_matches "$pidfile" "$pid" "$(process_pattern "$name")"; then
      echo "$name: running (PID $pid)"
    else
      echo "$name: unverified PID identity ($pid); process not managed"
    fi
  elif kill -0 "$pid" 2>/dev/null; then
    echo "$name: mismatched PID file ($pid); process not managed"
  else
    echo "$name: stale PID file ($pid)"
  fi
done

echo
echo "== API health =="
curl -fsS --max-time 2 "http://127.0.0.1:${RAG_LAB_API_PORT:-8000}/health/live" 2>/dev/null || echo "API is not reachable."
echo
