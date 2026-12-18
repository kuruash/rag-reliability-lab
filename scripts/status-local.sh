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
  pid="$(<"$pidfile")"
  if kill -0 "$pid" 2>/dev/null && process_matches "$pid" "$(process_pattern "$name")"; then
    echo "$name: running (PID $pid)"
  elif kill -0 "$pid" 2>/dev/null; then
    echo "$name: mismatched PID file ($pid); process not managed"
  else
    echo "$name: stale PID file ($pid)"
  fi
done

echo
echo "== API health =="
curl -fsS http://127.0.0.1:8000/health/live || echo "API is not reachable."
echo
