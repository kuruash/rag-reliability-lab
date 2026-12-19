#!/usr/bin/env bash
# Render only, using synthetic values. No daemon or running services required.
set -euo pipefail
cd "$(dirname "$0")/../.."
export RAG_LAB_POSTGRES_PASSWORD=fixture RAG_LAB_MINIO_ROOT_PASSWORD=fixture
export RAG_LAB_MINIO_ROOT_USER=bootstrap RAG_LAB_LLM_API_KEY=fixture
export RAG_LAB_S3_ACCESS_KEY=limited RAG_LAB_S3_SECRET_KEY=fixture
export RAG_LAB_DATABASE_URL=postgresql+psycopg://limited:fixture@postgres/rag_lab
export RAG_LAB_MIGRATION_DATABASE_URL=postgresql+psycopg://rag_owner:fixture@postgres/rag_lab
compose=(docker compose --env-file deploy/.env.production.example -f compose.yaml -f compose.deploy.yaml --profile maintenance)
"${compose[@]}" config --format json | python3 -c '
import json, sys
s = json.load(sys.stdin)["services"]
for name in ("postgres", "redis", "qdrant", "minio"):
    assert not s[name].get("ports"), name
for name in ("api", "frontend"):
    assert all(p["host_ip"] == "127.0.0.1" for p in s[name]["ports"])
for name in ("api", "dispatcher", "worker"):
    env = s[name]["environment"]
    assert "rag_lab" in s[name]["networks"]
    assert env["RAG_LAB_DATABASE_URL"] != s["migrate"]["environment"]["RAG_LAB_DATABASE_URL"]
    assert ("RAG_LAB_LLM_API_KEY" in env) == (name == "api")
    if name != "dispatcher":
        assert env["RAG_LAB_MINIO_ROOT_USER"] == "limited"
        assert any(v["source"] == "model_cache" for v in s[name]["volumes"])
    else:
        assert "RAG_LAB_MINIO_ROOT_PASSWORD" not in env
'
for required in RAG_LAB_POSTGRES_PASSWORD RAG_LAB_DATABASE_URL RAG_LAB_MIGRATION_DATABASE_URL RAG_LAB_S3_SECRET_KEY RAG_LAB_LLM_API_KEY; do
  if env "$required=" "${compose[@]}" config --quiet >/dev/null 2>&1; then
    echo "Missing $required was accepted" >&2
    exit 1
  fi
done
