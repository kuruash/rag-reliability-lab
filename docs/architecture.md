# RAG Reliability Lab — System Architecture

**Version:** 1.0  
**Status:** Approved design; implementation pending

## 1. Project overview

RAG Reliability Lab is a production-style, document-based Retrieval-Augmented Generation (RAG) application with a separate reliability testing framework.

Users can upload, update, delete, search, and ask questions about documents. Answers should be grounded in retrieved document evidence and include source citations.

The reliability framework investigates how document ingestion, version publication, retrieval, and deletion behave when failures or concurrent operations occur.

The project has three primary goals:

1. Build a functioning document-based RAG application.
2. Enforce reliable document lifecycle and retrieval behavior.
3. Reproduce, measure, and document failure scenarios.

The initial research focuses on document lifecycle correctness, not maximizing retrieval relevance.

## 2. Technology stack

| Layer | Technology | Responsibility |
|---|---|---|
| Backend API | Python 3.12, FastAPI | HTTP endpoints and application orchestration |
| Database | PostgreSQL | Authoritative document lifecycle state |
| Vector database | Qdrant | Embedding storage and similarity search |
| Object storage | MinIO / S3 | Original document versions |
| Messaging | Redis Streams | Asynchronous indexing delivery |
| Background processing | Python workers | Parsing, chunking, embedding, indexing |
| Embeddings | Sentence Transformers | Local reproducible embeddings |
| Generation | LLM provider adapter | Evidence-grounded answers |
| Frontend | React, TypeScript | Documents, search, chat, version history |
| Testing | pytest | Unit, integration, concurrency, E2E tests |
| Observability | OpenTelemetry | Traces and operational metrics |
| Infrastructure | Docker Compose | Local development environment |

The backend follows a modular monolith architecture with separate API and worker processes.

## 3. System components

### FastAPI application

Responsible for:

- Authentication and tenant-scoped authorization
- Document upload and update requests
- Document status and version history
- Search and chat endpoints
- Query orchestration
- Health and readiness endpoints

Business logic should remain separate from HTTP route handlers.

### Authentication and tenant authorization

Protected API routes resolve a typed `Principal` through one shared FastAPI
dependency. In JWT mode, the dependency validates a bearer access token using
the configured JWKS URL, issuer, audience, expiration, timing skew, and
asymmetric algorithm allowlist. Signing keys are cached for a bounded period
and refreshed once when an unknown key ID indicates rotation. Raw tokens and
credentials are never logged.

The verified `(issuer, subject)` pair is mapped to a `users` row in PostgreSQL;
the related tenant is the only tenant context used by document, job, search,
and chat operations. A client-supplied tenant ID is not an authorization input.
Cross-tenant resources return not-found responses where appropriate to avoid
resource-existence disclosure. Missing or invalid credentials return 401;
verified identities without a local membership return 403.

Local development uses the explicitly configured `RAG_LAB_AUTH_MODE=development`
with `RAG_LAB_ENVIRONMENT=development`. This returns only the fixed seeded
development principal and is not selected from an HTTP header. Production
configuration rejects development mode and requires JWT settings. Workers do
not receive end-user tokens: they authorize jobs by locking the PostgreSQL
job and checking its authoritative tenant, document, version, claim token, and
lease. Redis tenant fields are consistency checks, not a source of trust.

Tenant isolation is enforced again at each storage boundary. Jobs and outbox
events have composite foreign keys tying their tenant to the document tenant.
MinIO source keys are generated from the authorized document ID and version and
are rejected if their stored shape does not match. Qdrant payload filters are
defense in depth only; PostgreSQL validates every candidate before search or
chat evidence is returned. Reconciliation uses the same tenant/document/version
checks and never performs collection-wide deletion. The `(issuer, subject)`
identity pair is unique, so the same subject string from two issuers cannot
collide.

### PostgreSQL

Stores authoritative metadata, including:

- Tenants and users
- Document desired and active versions
- Document version history
- Index manifests
- Ingestion jobs
- Transactional outbox events
- Durable document source-cleanup tasks
- Experiment metadata and observations

PostgreSQL determines whether a document version is valid and eligible for retrieval.

### Qdrant

Stores embeddings and chunk metadata for similarity search.

Qdrant is a derived search index, not the authoritative source of document lifecycle state.

Physically stored chunks are not necessarily eligible to appear in application responses.
Each verified index manifest also records chunk index, page number, and source
content hash metadata. Retrieval compares these authoritative manifest values
with Qdrant payloads, so a corrupted vector payload cannot change source
provenance merely by retaining a valid point ID.

### Object storage

MinIO stores immutable original document versions locally.

The storage abstraction should support an S3-compatible service later.

### Redis Streams and workers

Redis Streams delivers asynchronous indexing jobs to Python worker processes.

Phase 3 Steps 2 and 3 provide the dispatcher and consumer-group worker that
publish and process persisted outbox events on a named Redis stream.

Workers perform parsing, chunking, embedding generation, indexing, and verification.

The system assumes at-least-once delivery. Workers must tolerate duplicate processing.

### Deletion lifecycle

`DELETE /api/v1/documents/{id}` authenticates the request, locks the
tenant-owned document row, and commits `deleted_at` without contacting MinIO,
Qdrant, or Redis. Repeating the request returns the same `204 No Content`; a
cross-tenant or unknown ID returns `404`. The document and version history are
retained internally, while public metadata and version-history reads,
replacement, search, and chat treat the tombstoned document as absent.

Pending, processing, and retry-pending jobs are durably changed to `canceled`.
Delayed or duplicate Redis events are acknowledged only after a worker observes
that terminal state and are not retried as infrastructure failures. A
processing job retains its lease expiry as a bounded grace period for stale
work. Workers recheck deletion before source processing, before indexing, and
through the publication transaction's document lock.

Publication and deletion serialize on the document row. If deletion commits
first, publication fails; if publication commits first, the subsequent delete
immediately revokes retrieval visibility. Already-running Python work is not
forcibly terminated; it exits at safe checkpoints and any Qdrant side effects
remain derived and non-searchable.

Each deleted version creates one durable, tenant-scoped source-cleanup task.
The bounded reconciliation CLI processes these tasks after known leases expire,
derives the object key from PostgreSQL document/version identity, and deletes
only that exact MinIO object. Failures remain retryable or terminal. Neither
cleanup path claims physical erasure from backups, replicas, or object-store
version history.

### Experiment framework

A separate CLI-based framework executes deterministic failure scenarios, checks invariants, collects metrics, and produces reproducible reports.

Fault injection must remain isolated from normal application behavior.

## 4. Document ingestion architecture

### Write path

1. FastAPI authenticates the user and identifies the tenant.
2. The API validates the uploaded file's size and format.
3. The original document is stored in MinIO.
4. PostgreSQL creates a document version and outbox event in one transaction.
5. An outbox dispatcher publishes the indexing job to Redis Streams.
6. A worker parses the document.
7. The worker creates deterministic text chunks.
8. The embedding model produces chunk embeddings.
9. The worker indexes version-specific points in Qdrant.
10. Indexing results are verified against an index manifest.
11. PostgreSQL checks whether the completed version remains the latest desired version.
12. If valid, PostgreSQL atomically publishes it as the active version.
13. Superseded chunks are excluded from retrieval and cleaned up asynchronously.

An uploaded document is not assumed to be immediately searchable.

The Phase 2 storage-only upload slice stores the validated PDF and commits a
pending version with `desired_version = 1` and no active version. Phase 3 Step
1 extends that transaction with one pending `ingestion_jobs` row and one
`document_version_registered` outbox event, then returns HTTP 202 with the
document ID, version, job ID, and pending status. Redis delivery and automatic
processing are not implemented yet.

The Phase 2 synchronous coordinator can process an explicitly trusted
document/version context by retrieving the immutable MinIO object, verifying
its checksum, parsing and chunking it, generating embeddings, indexing and
verifying Qdrant points, and confirming the matching index manifest. It then
uses the transactional publication operation to transition `indexed` to
`active`. Coordinator-driven publication supplies the expected tenant and
verified index-configuration hash; worker-driven publication additionally
requires the current unexpired PostgreSQL job claim token. Publication still
requires the version to be the latest desired version on a non-deleted
document. Failed processing leaves the version pending; failed publication
leaves a verified replacement indexed while preserving the previous active
version.

For the synchronous Phase 2 local workflow, developers invoke
`python -m rag_lab.cli ingest --document-id UUID --version N` or
`make ingest DOCUMENT_ID=UUID VERSION=N`. The CLI opens the configured
PostgreSQL, MinIO, and Qdrant clients, uses the seeded development tenant, and
delegates all processing to the existing coordinator. It is intentionally not
a public ingestion API; Redis Streams and worker delivery remain Phase 3.

The outbox dispatcher delivers these durable events to Redis Streams. The
consumer-group worker must be started explicitly; Compose does not start it
automatically. The synchronous CLI remains available for local diagnostics.

### Transactional outbox

Document metadata, the document version, its pending ingestion job, and the
corresponding outbox event are committed together in PostgreSQL. The MinIO
object is written before this transaction; if the transaction fails, existing
compensation deletes the object and logs reconciliation if cleanup fails.

This prevents a successful database update from silently losing its indexing request if queue publishing fails.

The dispatcher claims unpublished events with short PostgreSQL transactions,
`FOR UPDATE SKIP LOCKED`, a lease token, and an expiration time. It commits
the claim before making the Redis call, then acknowledges `published_at` in a
second conditional transaction only after `XADD` succeeds. Redis failures clear
the lease and schedule a retry. An expired lease is reclaimable after a
dispatcher crash. A crash after `XADD` but before acknowledgment can publish a
duplicate message; the stable outbox event ID is preserved, so exactly-once
publication is not claimed.

The stream message fields are `event_id`, `job_id`, `tenant_id`,
`document_id`, `version`, `event_type`, `payload_schema_version`, and a
canonical JSON `payload`. Payload identity is validated before `XADD`.

### Derived-index reconciliation

Qdrant is derived state and cannot participate in the PostgreSQL publication
transaction. A partial upsert may therefore leave points for a pending or
failed attempt, and superseded or logically deleted documents may retain
physical points after they become invisible to retrieval. The bounded
reconciler scans only the configured collection and requires complete tenant,
document, version, and index-configuration payload identity.

PostgreSQL is the source of truth for cleanup eligibility. Pending,
processing, and retry-pending jobs are protected. Superseded versions,
terminally failed jobs, deleted documents without in-flight work, and old
configuration points on an active version with an approved current manifest
may be deleted. Current approved active points are never candidates.

For each candidate, the reconciler locks the document, version, and job rows
in PostgreSQL and revalidates eligibility. Execute-mode Qdrant deletion occurs
while those locks are held; publication and job claiming use compatible lock
ordering. A failed delete changes no PostgreSQL state and remains eligible for
a later bounded run. Dry-run uses the same authorization checks without a
Qdrant mutation. Cleanup is physical maintenance only: retrieval becomes
unsafe only if PostgreSQL state changes, and read-time validation remains
mandatory.

### Document version states

The planned version lifecycle includes:

- Pending
- Processing
- Retry pending
- Indexed
- Active
- Superseded
- Failed

A completed indexing attempt is activated only if it remains eligible for publication.

Retryable failures return to processing through a retry-pending state.

Terminal failures are explicitly recorded.

Superseded versions become eligible for asynchronous physical cleanup.

A failed replacement must not destroy the last successfully active version.

For document updates, the previous active version may remain searchable while a replacement is processing. The API must report the pending update.

Phase 2 updates implement this contract synchronously only for durable
version creation: `PUT /api/v1/documents/{id}` validates and stores a new PDF,
locks the document row, allocates the next version number, inserts a pending
`document_versions` row, and advances `desired_version` in the same database
transaction. `active_version` remains unchanged. The MinIO object key and
checksum are version-specific and immutable. If persistence fails after an
object-storage attempt, the implementation attempts to delete the orphaned
object and logs reconciliation when cleanup also fails.

The document-row lock serializes concurrent updates. Each transaction computes
the next number from the locked document and existing versions, so accepted
updates receive distinct monotonically increasing versions. A replacement
failure therefore leaves the prior active version intact. The endpoint does
not perform indexing or return a job identifier; the internal coordinator
performs indexing and uses the existing conditional publication transaction.

## 5. Retrieval and answer generation

### Read path

1. Authenticate the user and determine their tenant.
2. Embed the query using the indexing-compatible embedding model.
3. Search Qdrant using tenant-level filtering.
4. Retrieve more candidates than the final requested number.
5. Batch-check candidates against PostgreSQL and the approved index manifest.
6. Reject deleted, superseded, incomplete, or unauthorized evidence.
7. Build a bounded context using the remaining chunks.
8. Generate an answer through the LLM provider adapter.
9. Return the answer with citations to validated source chunks.

If valid evidence is unavailable, the application returns an insufficient-evidence response.

The LLM must not invent source identifiers or citations.

Read-time validation is required even when Qdrant payload filters are used.

The Phase 2 search endpoint accepts `{query, top_k}` and uses the same model,
revision, dimension, distance, collection, and index configuration hash as the
indexed chunks. It over-fetches by the configured factor, filters Qdrant by
trusted tenant ID, and returns only chunks whose document is not deleted, whose
version is the current active version with `active` status, and whose manifest
matches the approved configuration. No client-supplied tenant identifier is
accepted. Empty or fully rejected candidate sets return an explicit empty
evidence reason.

The Phase 2 chat endpoint accepts `{question, top_k}` and reuses this exact
retrieval path. Only evidence that passed PostgreSQL tenant, deletion,
active-version, status, and manifest checks is placed into the bounded
context. Context entries receive stable citation IDs (`[C1]`, `[C2]`, and so
on) and retain document ID, version, page, and chunk metadata. Source text is
delimited as untrusted document data; instructions inside it are not trusted.

The initial generation adapter targets an OpenAI-compatible chat-completions
endpoint and is configured through environment variables for provider, model,
base URL, API key, timeout, maximum output tokens, temperature, and context
character budget. Provider-specific HTTP handling is isolated from chat
orchestration and deterministic fakes are used in tests. Credentials are not
logged or included in error responses.

The model must cite supplied IDs. Invalid or fabricated IDs and missing
citations produce an `abstained` response with no citations; replacement
citations are never invented. Empty validated retrieval produces an explicit
`insufficient_evidence` response without an LLM call. A structurally valid
citation proves only that the cited item was supplied to the model, not that
the model's statement is entailed by that source. This milestone does not
claim immunity to prompt injection or semantic grounding failure.

### Retrieval consistency checkpoint

Search performs a second, batched PostgreSQL validation checkpoint after it has
selected Qdrant candidates. That checkpoint rechecks tenant ownership, the
non-deleted document, current active version, active status, the approved
manifest, deterministic point identity, and content hash. If the evidence set
changed, search retries at most the configured
`RAG_LAB_SEARCH_CONSISTENCY_RETRIES` times; it never falls back to unchecked
Qdrant results. A retry can return the newer active version, while a fully
invalidated set returns an explicit empty result.

Chat validates the entire context again after the LLM returns and before the
HTTP response is constructed. It abstains if any context item is no longer
valid, rather than retaining an answer influenced by invalidated uncited text.
The final check uses a fresh PostgreSQL transaction and holds no lock while
Qdrant or the LLM is running. This is a read-time validation contract, not
strict linearizability: deletion or publication can commit after the final
checkpoint and before response bytes reach a client. Evidence already sent to
an external LLM cannot be withdrawn retroactively.

Final-answer caching is excluded from the initial implementation.

## 6. PostgreSQL database architecture

| Table | Important fields | Responsibility |
|---|---|---|
| tenants | id, name | Tenant isolation |
| users | id, tenant_id, role | Identity and authorization |
| documents | id, tenant_id, desired_version, active_version, deleted_at | Current document state |
| document_versions | document_id, version, status, object_key, sha256 | Version metadata and lifecycle |
| index_manifests | document_id, version, expected_chunk_count, index_config_hash | Expected indexed contents |
| ingestion_jobs | id, document_id, version, status, attempts | Ingestion progress |
| outbox_events | id, event_type, payload, published_at | Durable event dispatch |
| experiment_runs | id, scenario, configuration, started_at | Experiment history |
| experiment_observations | run_id, metric, value, timestamp | Experiment measurements |

Additional timestamps, foreign keys, uniqueness constraints, indexes, and recovery metadata will be specified through SQLAlchemy models and Alembic migrations.

Important requirements:

- Every document belongs to a tenant.
- Document versions are uniquely identified by document ID and version number.
- Original version content and checksums are immutable.
- Processing status may change as ingestion progresses.
- Active version updates must use safe transactional conditions.
- Schema changes require migrations.

## 7. Qdrant data model

One Qdrant point represents one indexed document chunk.

Example payload:

```json
{
  "tenant_id": "tenant-001",
  "document_id": "policy-001",
  "version": 2,
  "chunk_index": 0,
  "text": "Employees can work remotely two days.",
  "content_hash": "sha256:...",
  "embedding_model": "model-v1",
  "index_config_hash": "config-hash"
}
```

Point IDs must be deterministic using document identity, version, chunk index, and indexing configuration.

Qdrant upserts with matching point IDs support idempotent processing.

The embedding dimension must match the selected model and collection configuration.

Document-level completeness and publication correctness are enforced separately from Qdrant upserts.

The initial local embedding provider is Sentence Transformers using
`sentence-transformers/all-MiniLM-L6-v2` at a pinned model revision. Its
default output dimension is 384 and the initial collection uses cosine
distance. The indexing configuration hash includes the model identifier,
revision, dimension, distance, collection, chunk size, and overlap. Existing
collections with incompatible dimensions or distance metrics are rejected;
they are never silently recreated.

Indexing verifies the complete expected deterministic point-ID set and payload
identity before recording an `index_manifests` row and transitioning the
version to `indexed`. The manifest records the expected chunk count and the
model, revision, dimension, distance, collection, and configuration hash.

## 8. HTTP API

| Method | Endpoint | Purpose |
|---|---|---|
| POST | /api/v1/documents | Upload document |
| PUT | /api/v1/documents/{id} | Create new version |
| DELETE | /api/v1/documents/{id} | Delete document |
| GET | /api/v1/documents/{id} | Current state |
| GET | /api/v1/documents/{id}/versions | Version history |
| GET | /api/v1/jobs/{id} | Ingestion status |
| POST | /api/v1/search | Retrieve evidence |
| POST | /api/v1/chat | Generate grounded answer |
| GET | /health/live | Process liveness |
| GET | /health/ready | Dependency readiness |

`GET /api/v1/documents/{id}` returns `desired_version`, nullable
`active_version`, `deleted_at`, and an explicit `update_status` of `pending`,
`update_pending`, `current`, or `deleted`. Version history is newest-first and
supports bounded `limit` and `offset` parameters (limit 1–100). After logical
deletion, both endpoints return `404` to external callers; tombstone metadata
remains available to internal reconciliation.

Upload and update acceptance now return HTTP 202 only after the database has
durably committed the version, job, and outbox event. The job status endpoint
is tenant-scoped. A pending job does not mean Redis delivery or processing has
started; those behaviors begin with a later dispatcher/worker milestone.

`DELETE /api/v1/documents/{id}` returns `204 No Content` after the PostgreSQL
tombstone and job cancellation state commit. It does not claim that MinIO or
Qdrant data has already been removed. Run `python -m rag_lab.cli reconcile
--dry-run` to inspect bounded vector and source cleanup, or `--execute` to
perform revalidated cleanup.

The experiment runner is a separate CLI, not a public API.

The current upload contract is `POST /api/v1/documents` with one
`multipart/form-data` field named `file`. The field must have content type
`application/pdf`, begin with the PDF signature, and fit the configured size
limit. Success returns HTTP 202 with `{document_id, version, job_id, status}`
where `status` is `pending`; invalid input returns HTTP 400 or 413, a duplicate
tenant-scoped filename returns HTTP 409, and storage failure returns HTTP 502.
The endpoint uses the seeded development identity until authentication is
implemented. Other request schemas, pagination, concurrency preconditions, and
exact deletion semantics will be finalized during implementation.

Document filenames are unique only among non-deleted documents within a
tenant. A successful upload after soft deletion creates a new document ID and
its own version, job, outbox event, MinIO object key, and Qdrant point IDs; it
does not restore the tombstoned row. PostgreSQL enforces this with the partial
unique index `uq_documents_active_tenant_name` over `deleted_at IS NULL`.

## 9. Reliability invariants

The initial mandatory invariants are:

- INV-01: An older version cannot replace a newer published active version.
- INV-02: Completed replacements cannot expose superseded chunks.
- INV-03: Reprocessing cannot create duplicate logical chunks.
- INV-04: Partially indexed versions cannot become active.
- INV-05: Effective deletion prevents subsequent retrieval.
- INV-06: Tenants cannot retrieve one another's content.
- INV-07: Failed ingestion jobs are observable and recoverable or explicitly terminal.

See `docs/invariants.md` for testable definitions.

Application visibility and physical vector cleanup are different guarantees.

## 10. Reliability experiment architecture

Experiments compare a reliable reference implementation with a controlled faulty variant.

Each experiment specifies:

- Scenario identifier
- Random seed
- Workload and dataset
- System configuration
- Deterministic operation schedule
- Expected behavior
- Invariant assertions
- Repetitions

Initial scenarios:

| ID | Fault | Objective |
|---|---|---|
| F-001 | Skip obsolete-chunk cleanup | Storage vs visibility |
| F-002 | Deliver jobs repeatedly | Idempotency |
| F-003 | Finish older job after newer job | Publication ordering |
| F-004 | Crash worker midway through indexing | Partial-write recovery |
| F-005 | Delete during in-flight queries | Read consistency |
| F-006 | Fail queue publish after database commit | Outbox recovery |

Deterministic worker barriers are preferred before randomized stress tests.

Each experiment begins from a clean known state.

Reports include dependency versions, configuration, dataset, hardware details, and reproduction steps.

Reports must explicitly identify deliberately injected faults.

## 11. Repository architecture

```text
rag-reliability-lab/
├── apps/
│   ├── api/
│   └── web/
├── src/rag_lab/
│   ├── domain/
│   ├── ingestion/
│   ├── retrieval/
│   ├── storage/
│   ├── messaging/
│   └── observability/
├── experiments/
│   ├── faults/
│   ├── scenarios/
│   ├── datasets/
│   └── reports/
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── concurrency/
│   └── end_to_end/
├── migrations/
├── infra/
├── docs/
├── compose.yaml
├── pyproject.toml
├── Makefile
└── README.md
```

This is a target structure. Modules should be created when they have an implementation purpose rather than as empty placeholders.

## 12. Implementation phases

### Phase 1 — Foundation and database

Create the Python project, local Docker infrastructure, database models, migrations, application configuration, and initial tests.

### Phase 2 — Core RAG

Implement document storage, parsing, chunking, embeddings, indexing, retrieval, grounded generation, and document updates.

The first complete workflow is:

Create → Index → Search → Update → Search.

Synchronous indexing is acceptable temporarily while building this vertical slice.

### Phase 3 — Reliability architecture

Introduce Redis Streams, workers, transactional outbox, retries, idempotent indexing, atomic version publication, and recovery.

The current Phase 3 worker consumes `rag-lab-ingestion` through the configured
Redis consumer group. It creates the group at stream ID `0-0`, reads new
messages with `XREADGROUP`, and reclaims idle pending messages with
`XAUTOCLAIM`. Each valid event is matched to its PostgreSQL job and claimed
with a lease token. A separate heartbeat session renews the lease while the
coordinator parses, embeds, and indexes. Completion, retry, and publication
updates require the active token and an unexpired lease.

Temporary failures use PostgreSQL `next_attempt_at` with bounded exponential
backoff, optional jitter, and a maximum attempt count. Redis pending-message
recovery never bypasses that timestamp. Permanent processing, integrity, and
stale-publication failures become terminal `failed` jobs. `XACK` follows a
durable completed or terminal outcome, never the start of processing. A crash
before acknowledgment may cause duplicate delivery; deterministic indexing and
version publication make the duplicate safe, but processing is at-least-once,
not exactly-once. Malformed events that can be associated with an outbox row
are recorded with `rejected_at`; unassociated malformed messages are bounded
poison messages acknowledged after validation failure.

Phase 3 Step 6 adds a focused reliability suite in
`tests/integration/test_reliability_async.py`. It drives the real API,
transactional outbox, Redis dispatcher, consumer-group worker, coordinator,
Qdrant, MinIO, publication, retrieval, and reconciliation components with
isolated resources. Test-only wrappers inject failures before and after Redis
publication, after partial Qdrant writes, and before acknowledgment. The
suite records durable state and recovery outcomes rather than replacing any
production component. It intentionally distinguishes deterministic exception
injection from true process-kill testing.

### Phase 4 — Security and retrieval correctness

Complete tenant authorization, read-time validation, deletion guarantees, API hardening, and citation verification.

Phase 4 security verification treats JWTs, Redis fields, Qdrant payloads,
MinIO references, retrieved text, and LLM output as untrusted. The focused
`make security-test` suite verifies these trust boundaries with isolated real
services where relevant. It does not claim semantic prompt-injection immunity
or exactly-once behavior.

### Phase 5 — Reliability experiments

Implement deterministic fault injection, invariant checking, experiment repetition, metrics collection, and reproducible reports.

### Phase 6 — Production hardening and public release

Add the user interface, OpenTelemetry, CI, deployment improvements, operational documentation, and release-quality developer workflows.

## 13. v1 exclusions

The initial release deliberately excludes:

- Hybrid retrieval
- Rerankers
- Agentic workflows
- Knowledge graphs
- Kubernetes
- Multi-region replication
- Final-answer caching
- LangChain as a core architectural dependency

These may be revisited only when supported by an explicit engineering or research need.

## 14. Implementation principles

1. Build a working application before introducing distributed failure experiments.
2. Keep PostgreSQL authoritative for document lifecycle state.
3. Treat Qdrant as a derived index.
4. Validate evidence before exposing it.
5. Enforce correctness with transactions, constraints, and tests.
6. Separate experimental faults from normal application behavior.
7. Prefer small, independently testable changes.
8. Measure claimed guarantees instead of assuming them.
9. Document implementation decisions and limitations.
10. Maintain reproducibility throughout development.

This document describes the intended architecture, not a claim that all components or guarantees have already been implemented.
