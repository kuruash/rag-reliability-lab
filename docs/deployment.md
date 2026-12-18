# Self-hosted deployment

The repository has separate development infrastructure and deployment
application configuration. `compose.yaml` provides the persistent local
PostgreSQL, Qdrant, MinIO-compatible storage, and Redis services. The
`compose.deploy.yaml` overlay builds and runs the API, dispatcher, worker, and
frontend images without publishing infrastructure ports beyond the existing
localhost development bindings.

## Configuration

Create a protected environment file from
`deploy/.env.production.example`; do not commit the populated file:

```bash
cp deploy/.env.production.example .env.production
chmod 600 .env.production
```

The deployment overlay requires production Auth0 issuer, audience, JWKS URL,
HTTPS CORS origin, database URL, MinIO credentials, LLM configuration, and
public Auth0 SPA values. The backend startup entrypoint rejects development
authentication, development database credentials, the default MinIO password,
and a missing OpenAI-compatible API key.

Provision the verified Auth0 `(issuer, subject)` membership in PostgreSQL
through the existing operator workflow before the user signs in. The SPA
client ID and Auth0 domain are public browser configuration; no client secret
or bearer token belongs in the frontend build arguments.

## Build and start

Run from the repository root with Docker Desktop or Docker Engine available:

```bash
docker compose --env-file .env.production \
  -f compose.yaml -f compose.deploy.yaml config
docker compose --env-file .env.production \
  -f compose.yaml -f compose.deploy.yaml up -d --build
docker compose --env-file .env.production \
  -f compose.yaml -f compose.deploy.yaml ps
```

The API, dispatcher, and worker run as a non-root `app` user. All application
services restart unless stopped. The dispatcher claims outbox rows before
publishing and acknowledges only after Redis succeeds; the worker retains the
existing PostgreSQL lease fencing and at-least-once recovery behavior.

The API and frontend bind to localhost by default in this self-hosted profile.
Put a separately managed TLS reverse proxy in front of them for remote access;
do not publish PostgreSQL, Redis, MinIO, Qdrant, or aggregate metrics directly
to the internet. The frontend uses the public API base URL compiled into its
browser bundle, while backend service-to-service traffic uses Compose DNS.

## Checks and recovery

```bash
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
docker compose --env-file .env.production \
  -f compose.yaml -f compose.deploy.yaml logs --tail=100 api dispatcher worker
```

Restarting only application services preserves the named database, Qdrant,
MinIO, and Redis volumes:

```bash
docker compose --env-file .env.production \
  -f compose.yaml -f compose.deploy.yaml restart api dispatcher worker frontend
```

Never use `down -v` for routine recovery. A deployment does not claim
high-availability or zero-downtime upgrades; take a database/volume backup and
test rollback before exposing it beyond a trusted network.
