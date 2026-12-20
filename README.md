# RAG Reliability Lab

A reproducible testbed for investigating reliability failures, document lifecycle consistency, and recovery strategies in Retrieval-Augmented Generation (RAG) systems.

> **Project status:** Early development — architecture defined, implementation in progress.

## Overview

RAG Reliability Lab is a document-based RAG application with a reliability testing framework built around it.

Users will be able to upload documents, update them, search their contents, and ask questions with answers grounded in source evidence.

Beyond basic RAG functionality, the project focuses on what happens when things go wrong:

- What happens if a worker crashes halfway through indexing?
- Can an older document version accidentally replace a newer one?
- What happens when the same indexing job runs multiple times?
- Can deleted or outdated content still appear in search results?
- What happens if a database update succeeds but queue publishing fails?

The goal is to build a functioning RAG system, introduce controlled failures, and evaluate whether the architecture preserves its correctness guarantees.

## Architecture

The system follows a modular monolith architecture with separate API and background worker processes.

| Component | Technology | Responsibility |
|---|---|---|
| API | Python, FastAPI | Document management, search, and chat |
| Database | PostgreSQL | Authoritative document and version state |
| Vector database | Qdrant | Embeddings and similarity search |
| Object storage | MinIO / S3 | Original document versions |
| Messaging | Redis Streams | Asynchronous indexing jobs |
| Workers | Python | Parsing, chunking, embedding, and indexing |
| Embeddings | Sentence Transformers | Reproducible local embeddings |
| LLM | Provider adapter | Evidence-grounded answer generation |
| Frontend | React, TypeScript | Document management and chat |
| Testing | pytest | Automated correctness and reliability tests |
| Observability | OpenTelemetry | Tracing and metrics |
| Infrastructure | Docker Compose | Local development environment |

PostgreSQL acts as the source of truth for document lifecycle state. Qdrant provides vector search, but retrieved evidence must be validated against authoritative document state before being exposed to users.

See [System Architecture](docs/architecture.md) for the complete design.

## Operator-only Auth0 identity provisioning

JWT verification maps the exact verified `(issuer, subject)` pair to a local
`users` row. Provisioning is intentionally a local operator CLI operation;
there is no public signup or provisioning API, and the CLI does not use an
Auth0 Management API secret.

The operator must already have PostgreSQL access and know the existing tenant
UUID. The email argument is local display metadata only and is never used as
the authorization identity key. The role must be explicitly `member` or
`admin`; there is no implicit admin default:

```bash
uv run python -m rag_lab.cli provision-user \
  --issuer "https://YOUR_AUTH0_DOMAIN/" \
  --subject "auth0|PROVIDER_SUBJECT" \
  --tenant-id "EXISTING_TENANT_UUID" \
  --email "operator-confirmed-metadata@example.com" \
  --role member
```

The issuer and subject must be copied from a verified Auth0 access token or
trusted Auth0 application diagnostics; do not substitute an email address.
The command requires the tenant to exist, rejects reassignment to another
tenant, and repeats are idempotent only when the tenant, role, and metadata
match exactly. Mismatches fail without changing the mapping.

To revoke the external login while retaining the local user, tenant record,
role, and metadata, run:

```bash
uv run python -m rag_lab.cli revoke-user \
  --issuer "https://YOUR_AUTH0_DOMAIN/" \
  --subject "auth0|PROVIDER_SUBJECT"
```

Revocation changes only the external identity status; repeated revocation is a
safe no-op. The mapping remains durable and is marked revoked,
so the valid JWT receives 403 and ordinary provisioning cannot silently reuse
it. To explicitly reactivate the original user under the original tenant, run:

```bash
uv run python -m rag_lab.cli reactivate-user \
  --issuer "https://YOUR_AUTH0_DOMAIN/" \
  --subject "auth0|PROVIDER_SUBJECT" \
  --tenant-id "ORIGINAL_TENANT_UUID"
```

Reactivation rejects any different tenant and never creates a second user.
Changing ownership requires a separately reviewed administrative migration.
Never run these commands with browser-supplied tenant IDs, roles, tokens, or
credentials.

### Operator-only tenant bootstrap

Tenant creation is available only through the local operator CLI. It does not
create a user, assign a role, enable signup, or add an HTTP endpoint. The
operator must choose the UUID explicitly and provide a non-blank name:

```bash
uv run python -m rag_lab.cli create-tenant \
  --tenant-id "EXPLICIT_TENANT_UUID" \
  --name "Local E2E Development"
```

The command runs in one PostgreSQL transaction. An existing tenant ID or name
is rejected, and database uniqueness constraints protect concurrent commands.
To verify the result without exposing user credentials:

```bash
psql "$RAG_LAB_DATABASE_URL" \
  -v tenant_id="EXPLICIT_TENANT_UUID" \
  -c "SELECT id, name, created_at FROM tenants WHERE id = :'tenant_id'::uuid;"
```

For the dedicated Auth0 E2E database, set
`RAG_LAB_DATABASE_URL` to the `rag_lab_e2e_dev` database before running the
command. Provisioning an Auth0 identity remains a separate explicit operator
step and is not performed by tenant creation.

## Planned Features

### Document management

- Upload and store original documents.
- Create new document versions.
- Track ingestion progress.
- View document version history.
- Delete documents with logical revocation and asynchronous cleanup.

### Retrieval and answer generation

- Semantic search using vector embeddings.
- Tenant-scoped retrieval.
- Validation of current document versions.
- Grounded LLM answers with source citations.
- Insufficient-evidence responses when appropriate.

### Reliability engineering

- Asynchronous ingestion with Redis Streams.
- Transactional outbox for durable job dispatch.
- Idempotent document indexing.
- Atomic document version publication.
- Worker retry and crash recovery.
- Protection against stale and unauthorized evidence.

### Reliability experiments

- Deterministic fault injection.
- Controlled worker execution ordering.
- Automated invariant verification.
- Baseline versus faulty-variant comparisons.
- Reproducible experiment reports.

These capabilities are planned and will be implemented incrementally.

## Reliability Invariants

The project aims to enforce seven initial guarantees:

| ID | Guarantee |
|---|---|
| INV-01 | Older versions cannot replace newer published versions. |
| INV-02 | Superseded chunks cannot appear through normal retrieval after replacement. |
| INV-03 | Reprocessing cannot create duplicate logical chunks. |
| INV-04 | Partially indexed versions cannot become active. |
| INV-05 | Effective deletion prevents subsequent retrieval. |
| INV-06 | Tenant data remains isolated. |
| INV-07 | Failed ingestion jobs remain observable and recoverable or explicitly terminal. |

See [Reliability Invariants](docs/invariants.md) for definitions and planned verification methods.

## Planned Failure Experiments

| ID | Scenario | What it tests |
|---|---|---|
| F-001 | Skip obsolete-chunk cleanup | Physical storage versus stale evidence visibility |
| F-002 | Repeated job delivery | Idempotency |
| F-003 | Out-of-order indexing completion | Version publication correctness |
| F-004 | Worker crash during indexing | Partial-write recovery |
| F-005 | Deletion during in-flight queries | Deletion visibility and read consistency |
| F-006 | Queue publishing failure after database commit | Transactional outbox recovery |

Faults will be deliberately injected in isolated environments. Experiment reports will clearly distinguish induced failures from independently observed defects.

## Development Roadmap

- [ ] **Phase 1 — Foundation:** Python project, Docker infrastructure, PostgreSQL schema, migrations, and initial tests.
- [ ] **Phase 2 — Core RAG:** Document ingestion, indexing, retrieval, grounded answers, and version updates.
- [ ] **Phase 3 — Reliability:** Background workers, Redis Streams, transactional outbox, retries, and atomic publication.
- [ ] **Phase 4 — Security:** Tenant authorization, retrieval validation, deletion guarantees, and API hardening.
- [ ] **Phase 5 — Experiments:** Deterministic fault injection, invariant testing, and reproducible reports.
- [ ] **Phase 6 — Public Release:** Frontend, observability, CI/CD, documentation, and developer setup.

The first implementation milestone is:

**Create → Index → Search → Update → Search**

This will establish a functioning document RAG application before introducing asynchronous reliability experiments.

## Getting Started

Phase 1 currently provides the Python package, the liveness endpoint, the
PostgreSQL lifecycle schema, the initial migration, and local PostgreSQL,
Qdrant, and MinIO-compatible infrastructure.

Prerequisites:

- Python 3.12
- Docker Desktop or Docker Engine with Compose

The reproducible setup command creates a Python 3.12 virtual environment,
installs development dependencies, starts Compose, provisions the separate
integration-test database, and applies migrations to both databases:

```bash
make setup
```

To customize local credentials or ports, copy `.env.example` to `.env` and
edit it before running `make setup`. The example contains development-only
defaults and no production credentials.

The local infrastructure contains these services:

| Service | Purpose | Host ports |
|---|---|---|
| PostgreSQL 17 | Authoritative document lifecycle state | `127.0.0.1:55433` |
| Qdrant | Derived vector index | `127.0.0.1:6333` HTTP, `127.0.0.1:6334` gRPC |
| MinIO-compatible object storage | Original document versions | `127.0.0.1:19000` API, `127.0.0.1:19001` console |
| Redis 7 | Durable local stream transport | `127.0.0.1:6379` |

The Compose file binds services to localhost only. PostgreSQL uses host port
`55433` so it does not conflict with an existing PostgreSQL server on `5432`.

Start only the infrastructure:

```bash
docker compose up -d
docker compose ps
```

Check service logs or health status:

```bash
docker compose logs -f postgres
docker inspect --format '{{.Name}} {{.State.Health.Status}}' \
  $(docker compose ps -q postgres) \
  $(docker compose ps -q qdrant) \
  $(docker compose ps -q minio)
```

The named volumes `rag_lab_postgres_data`, `rag_lab_qdrant_data`,
`rag_lab_minio_data`, and `rag_lab_redis_data` preserve data across `docker
compose stop`, `docker compose down`, and container restarts. Do not use `docker compose down -v`
unless you intentionally want to remove these local data volumes.

The example environment configures `RAG_LAB_DATABASE_URL` for `rag_lab` and
`RAG_LAB_TEST_DATABASE_URL` for `rag_lab_test`. Integration tests verify that
these URLs target different databases and apply the Alembic migrations to the
test database before running schema checks. `make setup` creates
`rag_lab_test` only when it does not already exist.

The FastAPI application and Alembic use `RAG_LAB_DATABASE_URL` from `.env`:
`postgresql+psycopg://rag_lab:rag_lab_dev@localhost:55433/rag_lab`. From a
future container on the Compose network, the equivalent PostgreSQL URL would
use `postgres:5432` instead of `localhost:55433`.

Qdrant and MinIO connectivity settings are also supplied through `.env`.
Qdrant uses `RAG_LAB_QDRANT_URL` and an optional API key. MinIO uses
`RAG_LAB_MINIO_ENDPOINT`, `RAG_LAB_MINIO_ROOT_USER`, and
`RAG_LAB_MINIO_ROOT_PASSWORD` for this local development environment.

### Authentication and tenant authorization

Protected API routes use a verified bearer JWT in production mode. Configure:

```dotenv
RAG_LAB_ENVIRONMENT=production
RAG_LAB_AUTH_MODE=jwt
RAG_LAB_AUTH_ISSUER=https://identity.example.com/
RAG_LAB_AUTH_AUDIENCE=https://api.rag-reliability-lab.dev
RAG_LAB_AUTH_JWKS_URL=https://identity.example.com/.well-known/jwks.json
RAG_LAB_AUTH_ALLOWED_ALGORITHMS=RS256
RAG_LAB_CORS_ALLOWED_ORIGINS=https://web.example.com
RAG_LAB_CORS_ALLOWED_METHODS=GET,POST,PUT,DELETE,OPTIONS
RAG_LAB_CORS_ALLOWED_HEADERS=Authorization,Content-Type
```

The application validates the signature, issuer, audience, required subject,
expiration, and timing claims using bounded JWKS caching. It then maps the
verified `(issuer, subject)` to a PostgreSQL user and uses that user's tenant;
the client cannot select a tenant with a header or request field. Provision
external identity mappings in the `users` table before accepting production
traffic. Missing/invalid credentials return `401`; a verified identity without
a local tenant membership returns `403`; a resource in another tenant is
reported as not found.

For local browser integration with the Auth0 SPA, keep the environment
non-production while using JWT verification and allow only the Vite origin:

```dotenv
RAG_LAB_ENVIRONMENT=development
RAG_LAB_AUTH_MODE=jwt
RAG_LAB_AUTH_ISSUER=https://<your-auth0-domain>/
RAG_LAB_AUTH_AUDIENCE=https://api.rag-reliability-lab.dev
RAG_LAB_AUTH_JWKS_URL=https://<your-auth0-domain>/.well-known/jwks.json
RAG_LAB_AUTH_ALLOWED_ALGORITHMS=RS256
RAG_LAB_CORS_ALLOWED_ORIGINS=http://localhost:5173
RAG_LAB_CORS_ALLOWED_METHODS=GET,POST,PUT,DELETE,OPTIONS
RAG_LAB_CORS_ALLOWED_HEADERS=Authorization,Content-Type
```

CORS never permits wildcard origins or credentials. The bearer token is sent
in the `Authorization` header, and the middleware handles `OPTIONS`
preflight requests for the configured methods and request headers. Production
origins must use HTTPS. The API does not provide public or automatic user
provisioning; each verified `(issuer, subject)` must already have a local
`users` membership.

For local development and the existing isolated integration tests, use the
explicit non-production configuration in `.env.example`:

```dotenv
RAG_LAB_ENVIRONMENT=development
RAG_LAB_AUTH_MODE=development
```

This mode uses only the fixed seeded development identity and does not inspect
ordinary HTTP headers. `RAG_LAB_ENVIRONMENT=production` rejects development
authentication at configuration validation time. Workers do not receive user
tokens; they validate tenant and job identity against PostgreSQL after reading
Redis messages.

Tenant isolation is defense in depth: API principals select the tenant, jobs and
outbox events are constrained to their document tenant, source object keys are
derived from document/version identity, Qdrant searches are tenant-filtered
and PostgreSQL-validated, and workers verify Redis events against PostgreSQL.
The default settings are fail-closed (`production`/JWT); local development must
explicitly copy the development values from `.env.example`.

For the self-hosted container deployment overlay, see
[Deployment and operational hardening](docs/deployment.md). Keep deployment
secrets in a protected, untracked environment file.

Adversarial authentication, tenant-isolation, Qdrant-payload, Redis-message,
prompt-injection, citation, and cleanup tests are documented in
[Security Testing](docs/security-testing.md) and run with:

```bash
make security-test
```

The suite treats Qdrant, Redis, MinIO references, document text, and model
output as untrusted. Citation syntax proves source-identifier validity, not
semantic entailment or immunity to prompt injection.

Migration `0011_manifest_chunk_metadata` adds authoritative page and source
hash metadata to index manifests. Existing manifests created before this
migration have no provenance metadata and are intentionally ineligible for
retrieval until their versions are reindexed.

An authenticated request example is:

```bash
curl http://127.0.0.1:8000/api/v1/search \
  -H "Authorization: Bearer $RAG_LAB_ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query":"remote work","top_k":5}'
```

Run the complete test suite, including PostgreSQL, Qdrant, and MinIO integration
tests:

```bash
make test
```

`make test` fails if any test is skipped. Run the quality checks directly with:

```bash
make lint
make format-check
```

Run the FastAPI development server with Compose services available:

```bash
make dev
```

The external-storage integration tests list Qdrant collections and create a
unique temporary MinIO bucket. They upload, read, and delete one object, then
remove the bucket, so they do not use development buckets or collections.

The Phase 2 storage-only upload endpoint accepts a PDF as multipart form data:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/documents \
  -F 'file=@example.pdf;type=application/pdf'
```

It returns `202 Accepted` with `document_id`, `version`, `job_id`, and
`status: "pending"`. The original bytes are stored in the configured MinIO
bucket and the matching PostgreSQL document/version, ingestion job, and
transactional outbox rows are committed atomically with `active_version`
unset. Redis delivery and automatic processing are not implemented yet; the
job remains pending until the local CLI is invoked. The development endpoint
uses the seeded local tenant identity and ignores client-supplied tenant IDs.

Inspect a durable job without claiming that it is running:

```bash
curl http://127.0.0.1:8000/api/v1/jobs/<job-id>
```

Phase 2 Step 2 provides pure PDF parsing and text chunking helpers for the
future ingestion worker. Parsing uses `pypdf` and returns one immutable record
per page with a one-based page number. Chunking normalizes whitespace and uses
Unicode character counts, not tokens or bytes. `RAG_LAB_CHUNK_SIZE` defaults to
1000 characters and `RAG_LAB_CHUNK_OVERLAP` defaults to 100 characters; overlap
must be non-negative and smaller than the chunk size. Chunks retain document
ID, version, page number, and a deterministic zero-based document chunk index.

Malformed, empty, encrypted, and image-only PDFs are rejected explicitly.
Image-only PDFs are not OCR'd in this milestone, and pages with no text inside
an otherwise text-bearing PDF produce no chunks. Parsing and chunking do not
change document status or publish versions.

Phase 2 Step 3 adds local embeddings and synchronous Qdrant indexing helpers.
The default provider is Sentence Transformers with
`sentence-transformers/all-MiniLM-L6-v2`, pinned to the revision configured by
`RAG_LAB_EMBEDDING_MODEL_REVISION`. The first use downloads the model from the
Hugging Face Hub unless it is already cached; network access and sufficient
local disk are required. The configured dimension is 384 and the collection
uses cosine distance. Do not change the model revision, dimension, distance, or
collection configuration for an existing collection without an intentional
new configuration hash.

Indexing verifies every deterministic point ID and its payload before writing
an `index_manifests` row and changing a version to `indexed`. Repeating an
operation upserts the same point IDs and does not create duplicate logical
chunks. A failed or incomplete operation does not mark the version indexed;
the standalone indexing helper does not publish an active version by itself.

The internal synchronous ingestion coordinator now connects these steps for a
trusted document/version context: it retrieves and checksum-verifies the
MinIO object, parses and chunks it, indexes and verifies Qdrant points,
confirms the matching manifest, and calls the existing transactional
publication logic. A successful run changes `pending` to `indexed` and then
`active` only when the version is still the latest desired version and the
document is not deleted. There is no public ingestion trigger yet.

For local development, ingestion is invoked through the developer CLI rather
than an HTTP endpoint:

```bash
make dev
curl -X POST http://127.0.0.1:8000/api/v1/documents \
  -F 'file=@example.pdf;type=application/pdf'
make ingest DOCUMENT_ID=<document-id> VERSION=1
```

The CLI uses the configured PostgreSQL, MinIO, and Qdrant connections and the
trusted seeded development tenant. It delegates to the existing synchronous
coordinator, reports chunk count and active version, and returns a non-zero
exit code on source, parsing, indexing, verification, or publication failure.
It does not expose ingestion publicly or require production credentials.

Semantic search is available at `POST /api/v1/search`:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"remote work policy","top_k":5}'
```

The response contains only PostgreSQL-validated evidence from the trusted
development tenant:

```json
{
  "evidence": [
    {
      "document_id": "00000000-0000-0000-0000-000000000001",
      "version": 1,
      "page_number": 2,
      "chunk_index": 0,
      "text": "...",
      "score": 0.87
    }
  ],
  "reason": null
}
```

Search over-fetches Qdrant candidates, applies a tenant payload filter, and
then validates active version, deletion state, version status, and the exact
index manifest in PostgreSQL. If no candidates or no authorized evidence
remain, `evidence` is empty and `reason` identifies the case. Search does not
cache responses or generate answers.

Before returning, search performs one additional batched PostgreSQL evidence
check. It rechecks tenant ownership, deletion, current active version, the
approved manifest, deterministic point identity, and source content hash. If a
concurrent publication or deletion invalidates the selected set, search makes
at most `RAG_LAB_SEARCH_CONSISTENCY_RETRIES` bounded retry and never returns
unchecked Qdrant payloads. This is a read-time consistency checkpoint, not a
strictly linearizable response guarantee.

Document updates and history are available through:

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/documents/<document-id> \
  -F 'file=@replacement.pdf;type=application/pdf'

curl http://127.0.0.1:8000/api/v1/documents/<document-id>
curl 'http://127.0.0.1:8000/api/v1/documents/<document-id>/versions?limit=50&offset=0'
```

An update stores a new immutable `pending` version and advances
`desired_version`; it does not change `active_version` or search results. The
previous active version remains visible while the replacement is processed.
The update endpoint returns HTTP 202 with version metadata and a `job_id`; it
does not run indexing or claim that asynchronous processing has started. The
internal synchronous coordinator can later index and publish the version. Updates are
serialized by a PostgreSQL row lock, and history responses are bounded to a
maximum page size of 100.

After updating, re-index the new version and inspect authoritative state:

```bash
make ingest DOCUMENT_ID=<document-id> VERSION=2
curl http://127.0.0.1:8000/api/v1/documents/<document-id>
curl -X POST http://127.0.0.1:8000/api/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"remote work policy","top_k":5}'
curl -X POST http://127.0.0.1:8000/api/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"question":"How many days can employees work remotely?","top_k":5}'
```

Phase 3 Step 2 adds explicit outbox dispatch commands:

```bash
make dispatch-once
make dispatch-poll  # stop with Ctrl-C
```

The dispatcher publishes durable PostgreSQL outbox events to the configured
Redis stream. It does not run ingestion and does not start consumers. Use
`GET /api/v1/jobs/<job-id>` to inspect the durable job state separately.
Redis failures leave events retryable. A crash after Redis accepts an event but
before PostgreSQL records `published_at` can produce a duplicate stream
message; duplicate messages retain the same `event_id` for future idempotent
consumers. Run the consumer-group worker with:

```bash
make worker-once
make worker-poll  # stop with Ctrl-C
```

The worker claims jobs with a PostgreSQL lease token, invokes the existing
synchronous ingestion coordinator, and acknowledges a stream message only
after a durable completed or terminal-failure state exists. It reclaims stale
Redis pending messages with `XAUTOCLAIM`. A crash after indexing but before
acknowledgment can repeat coordinator execution; deterministic Qdrant point
IDs and publication checks make that repetition safe, but exactly-once
execution is not claimed. A heartbeat renews leases during parsing and
embedding. Temporary failures are classified and scheduled with bounded
exponential backoff using `next_attempt_at`; they remain pending until that
time and are bounded by `RAG_LAB_WORKER_MAX_ATTEMPTS`. Permanent processing,
source-integrity, and stale-publication failures become visible terminal
`failed` jobs through `GET /api/v1/jobs/<job-id>`.

Qdrant cleanup is deliberately explicit and bounded. PostgreSQL remains the
source of truth: pending, processing, and retryable jobs are protected, while
superseded, terminally failed, deleted, and abandoned-configuration points
may be eligible after row-lock revalidation. Inspect candidates without
mutating Qdrant:

```bash
python -m rag_lab.cli reconcile --dry-run
```

Delete only revalidated candidates from the configured collection:

```bash
python -m rag_lab.cli reconcile --execute
```

The reconciler deletes individual point IDs, never an entire collection. It
holds document/version/job locks through the Qdrant delete to prevent a
publication or new job claim from racing the decision. Qdrant failures are
reported and remain retryable. Physical cleanup is separate from immediate
retrieval invisibility, which continues to come from PostgreSQL validation.

Delete a document through the authenticated API:

```bash
curl -i -X DELETE http://127.0.0.1:8000/api/v1/documents/<document-id>
```

The endpoint returns `204` after the PostgreSQL tombstone commits. Repeated
deletion is idempotent. Public document metadata, version history, replacement,
search, and chat return no document content after that commit. Pending or
processing jobs become `canceled`; delayed Redis events are acknowledged by a
worker without retrying them. MinIO originals and Qdrant points remain subject
to bounded reconciliation and are not claimed to be physically erased.

The same reconciliation command also processes durable MinIO source-cleanup
tasks using exact tenant/document/version object keys:

```bash
python -m rag_lab.cli reconcile --dry-run
python -m rag_lab.cli reconcile --execute
```

Grounded chat is available at `POST /api/v1/chat`:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"question":"How many days can employees work remotely?","top_k":5}'
```

It returns an answer, status, and source citations such as:

```json
{
  "answer": "Employees may work remotely two days [C1].",
  "citations": [{
    "citation_id": "C1",
    "document_id": "...",
    "version": 1,
    "page_number": 2,
    "chunk_index": 0
  }],
  "status": "grounded",
  "reason": null
}
```

Chat reuses PostgreSQL-validated retrieval and never sends deleted,
superseded, pending, incomplete, or unauthorized evidence to the LLM. Empty
validated retrieval returns `insufficient_evidence` without calling the LLM.
Missing or fabricated citation IDs return `abstained` with no citations; the
application never invents replacement citations.

After generation, chat revalidates the entire context in a fresh PostgreSQL
transaction. If deletion or replacement invalidated any context item, the
generated answer is discarded and the response is `abstained` with reason
`evidence_changed_during_generation`. The whole context is checked, not only
the cited chunks, because uncited text may have influenced the answer. An
external provider may already have received the text before this checkpoint;
the application cannot retract that request.

The configured provider is an OpenAI-compatible HTTP endpoint. Set
`RAG_LAB_LLM_API_KEY` locally and configure `RAG_LAB_LLM_BASE_URL`,
`RAG_LAB_LLM_MODEL`, `RAG_LAB_LLM_TIMEOUT_SECONDS`,
`RAG_LAB_LLM_MAX_OUTPUT_TOKENS`, `RAG_LAB_LLM_TEMPERATURE`, and
`RAG_LAB_LLM_CONTEXT_MAX_CHARACTERS`. The example environment leaves the key
blank and contains no real credential. Citation structure verifies provenance
mapping, but does not prove that a model claim is semantically supported;
prompt-injection resistance is not guaranteed.

Stop services while retaining their data:

```bash
docker compose stop
```

Stop and remove the containers and network while retaining named volumes:

```bash
docker compose down
```

Redis stream delivery and the consumer-group worker are implemented as Phase 3
steps. Redis consumers do not run unless `make worker-poll` (or the CLI) is
started explicitly; the Compose stack does not start application workers.

Run the focused asynchronous reliability suite with real local services:

```bash
make reliability-test
```

It uses isolated PostgreSQL records, Redis streams/groups, MinIO buckets, and
Qdrant collections. The suite exercises the complete upload → outbox → Redis
→ worker → publication → retrieval path and injects deterministic failures at
delivery, partial indexing, and acknowledgment boundaries. It verifies that
failed delivery remains recoverable, duplicate events remain idempotent, and
stale or partially indexed versions never become visible. Most faults are
controlled exceptions, not process kills; see [Reliability test scenarios](docs/experiments.md)
for the exact coverage and remaining crash limitations.

GitHub Actions runs the same setup, lint, formatting, and test commands on
pull requests and pushes to `main`. CI uses disposable development credentials
and fresh service containers; it does not use local Docker volumes.

## Documentation

- [System Architecture](docs/architecture.md) — Components, data flows, database schema, and APIs.
- [Reliability Invariants](docs/invariants.md) — Correctness guarantees and testing requirements.
- [Design Decisions](docs/design-decisions.md) — Architectural decisions, tradeoffs, and deferred features.

## Project Philosophy

A RAG system should do more than retrieve relevant text and generate plausible answers. It should behave predictably when documents change, workers fail, jobs repeat, or requests arrive concurrently.

This project treats reliability as a measurable engineering property.

The objective is not to claim that any particular vector database or framework is defective. It is to understand failure modes, reproduce them under controlled conditions, and evaluate the effectiveness of different recovery strategies.

## Contributing

The project is in early development. Contribution guidelines and development workflows will be added as the implementation matures.

Issues and technical feedback are welcome.

## License

Licensed under the [Apache License 2.0](LICENSE).
