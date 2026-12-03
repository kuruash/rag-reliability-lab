# RAG Reliability Lab — Design Decisions

**Version:** 1.0  
**Status:** Initial architectural decisions

## Purpose

This document records significant technical decisions made during the development of RAG Reliability Lab.

Each decision should explain:

- The problem being solved.
- The selected approach.
- Why the approach was chosen.
- Important tradeoffs.
- Conditions under which we might reconsider it.

Accepted decisions should not be changed silently during implementation.

## ADR-001 — Modular monolith with separate workers

**Status:** Accepted

**Decision:** Use one Python application codebase with a FastAPI process and separate background worker processes.

**Reasoning:**

- Clear separation of HTTP requests and asynchronous ingestion.
- Shared domain models and business logic.
- Simpler development and deployment than microservices.
- Easier end-to-end testing and debugging.

**Tradeoff:** Components share a repository and release lifecycle.

**Reconsider if:** Independent scaling or deployment requirements justify splitting services.

## ADR-002 — PostgreSQL as source of truth

**Status:** Accepted

**Decision:** Store authoritative document lifecycle, version, deletion, and ingestion state in PostgreSQL.

**Reasoning:**

- Transactional document state updates.
- Strong relational constraints.
- Independently verifiable version history.
- Explicit control over version publication.

**Tradeoff:** Retrieval requires additional validation against PostgreSQL.

**Rejected approach:** Relying entirely on vector database metadata for document lifecycle correctness.

## ADR-003 — Qdrant as derived vector index

**Status:** Accepted

**Decision:** Use Qdrant for vector similarity search and chunk storage, not as the authoritative source of document validity.

**Reasoning:**

- Specialized vector search functionality.
- Version-specific chunk indexing.
- Deterministic point identifiers.
- Ability to independently inspect stored and visible evidence.

**Tradeoff:** Index state and PostgreSQL state must be coordinated.

## ADR-004 — MinIO for local source storage

**Status:** Accepted

**Decision:** Store original document versions in MinIO locally and support S3-compatible storage later.

**Reasoning:**

- Preserve original source files.
- Keep immutable document versions.
- Enable reproducible reprocessing.
- Separate original data from generated vector indexes.

**Tradeoff:** Object storage introduces an additional dependency and requires orphan-object cleanup handling.

## ADR-005 — Redis Streams for background jobs

**Status:** Accepted

**Decision:** Use Redis Streams with consumer groups for asynchronous ingestion.

**Reasoning:**

- Supports consumer groups.
- Supports pending-message recovery.
- Provides opportunities to test duplicate delivery and worker crashes.
- Fits the initial system's operational complexity.

**Tradeoff:** Processing may happen multiple times. We must implement idempotent workers.

**Rejected for v1:** Kafka and a complex distributed messaging architecture.

## ADR-006 — Transactional outbox

**Status:** Accepted

**Decision:** Commit document-version metadata and indexing outbox events in one PostgreSQL transaction.

**Reasoning:**

- Prevents losing a job when database commit succeeds but queue publishing fails.
- Allows dispatcher recovery.
- Makes the dual-write problem explicit and testable.

**Tradeoff:** Requires an additional dispatcher, event tracking, and duplicate-delivery handling.

## ADR-007 — Version-aware publication

**Status:** Accepted

**Decision:** Index new versions separately and publish an active-version pointer only after successful verification.

**Reasoning:**

- Prevents partial versions from becoming visible.
- Protects against out-of-order worker completion.
- Preserves the last successfully indexed version during failed replacements.

**Tradeoff:** Old and new versions may temporarily coexist physically in Qdrant.

## ADR-008 — Read-time evidence validation

**Status:** Accepted

**Decision:** Validate retrieved chunks against current PostgreSQL state before providing them to users or the LLM.

**Reasoning:**

- Prevents stale evidence exposure after replacement.
- Supports logical deletion.
- Provides tenant authorization checks independent of vector payload metadata.

**Tradeoff:** Adds database queries, retrieval latency, and potential candidate shortages.

We will measure these costs rather than assume they are negligible.

## ADR-009 — Deterministic fault injection

**Status:** Accepted

**Decision:** Use isolated, deterministic experiments with controlled worker barriers before randomized stress testing.

**Reasoning:**

- Repeatable failure reproduction.
- Precise ordering of concurrent operations.
- Easier debugging and comparison.

- Clearer public evidence.

**Tradeoff:** Deterministic schedules do not cover every possible real-world execution.

Randomized stress testing can be introduced later.

## ADR-025 — Final evidence validation checkpoint

**Status:** Accepted

**Decision:** Search revalidates selected evidence in a fresh batched
PostgreSQL transaction before returning results. Chat revalidates the entire
context after generation and before returning an answer. Chat abstains if any
context item becomes invalid.

**Reasoning:** PostgreSQL is authoritative for tenant ownership, deletion,
active-version state, and approved index manifests. Rechecking only cited chat
items is insufficient because uncited context can influence generation.

**Tradeoff:** The extra query adds latency and cannot close the race after the
checkpoint but before response delivery. We do not hold database locks across
Qdrant or LLM calls and do not claim strict linearizability.

## ADR-026 — Authoritative indexed chunk metadata

**Status:** Accepted

**Decision:** Store each verified chunk's index, page number, and source content
hash in the PostgreSQL index manifest. Retrieval must compare Qdrant payloads
with this metadata in addition to checking the active version and tenant.

**Reasoning:** Qdrant is a derived and independently mutable store. A point ID
alone does not authorize page or text metadata, and a payload can be corrupted
without changing the point ID. The manifest supplies a small authoritative
provenance record without adding a chunk table.

**Tradeoff:** Manifests are larger, and manifests created before this migration
contain no provenance metadata and must be reindexed before their evidence is
eligible. This still does not protect against an attacker who can modify
PostgreSQL itself.

## ADR-010 — Docker Compose first

**Status:** Accepted

**Decision:** Use Docker Compose for the initial local environment.

**Reasoning:**

- Reproducible service setup.
- Lower infrastructure complexity.
- Suitable for local integration and fault testing.

**Tradeoff:** Docker Compose is not a complete production orchestration or high-availability solution.

**Rejected for v1:** Kubernetes and multi-region deployment.

## ADR-011 — Explicit Python interfaces instead of a core RAG framework

**Status:** Accepted

**Decision:** Implement explicit Python interfaces for ingestion, embedding, storage, retrieval, and generation.

**Reasoning:**

- Transparent control over system behavior.
- Easier instrumentation.
- Precise failure injection.
- Reduced dependence on framework-specific abstractions.

**Rejected for v1:** Making LangChain the core architecture.

Adapters can be added later if needed.

## ADR-023 — Defense-in-depth tenant isolation

**Status:** Accepted

**Decision:** Derive tenant context only from a verified principal, enforce
tenant/document relationships in PostgreSQL, derive and validate immutable
MinIO keys, filter Qdrant by tenant, and revalidate Qdrant candidates in
PostgreSQL. Redis events are untrusted delivery data and must match both the
authoritative outbox row and ingestion job before a worker acts.

**Reasoning:** Each system is a separate trust boundary. API checks alone do
not protect internal workers, and vector payloads or queue fields can be
tampered with or become stale.

**Tradeoff:** Composite constraints and read-time validation add schema and
query work. Physical object/vector cleanup remains separate from logical
authorization and can be delayed.

**Reconsider if:** A policy-enforcement layer or database row-level security is
introduced with equivalent coverage and measured operational benefits.

## ADR-024 — PostgreSQL tombstones with durable physical cleanup

**Status:** Accepted

**Decision:** Document deletion is a tenant-authorized PostgreSQL tombstone.
The transaction cancels eligible ingestion jobs and creates one cleanup task per
immutable source object. Qdrant and MinIO cleanup happen later through bounded,
revalidated reconciliation; neither external store participates in the delete
transaction.

**Reasoning:** Retrieval correctness needs an immediate authoritative state
change, while external deletion is failure-prone and cannot be atomic with
PostgreSQL. Durable tasks make MinIO failures observable and recoverable.

**Concurrency:** Publication and deletion lock the document row. A canceled
processing job retains its lease expiry so stale work is fenced and cleanup does
not immediately race a known worker. Python work is not forcibly terminated.

**Tradeoff:** Objects and vectors can remain physically present after logical
revocation. Backups, replicas, and object-store versioning may retain data
beyond application cleanup. Requests that validated evidence before the delete
commit may finish using that already-authorized context.

## ADR-012 — Document correctness before retrieval optimization

**Status:** Accepted

**Decision:** Prioritize lifecycle correctness, version consistency, authorization, deletion, and recovery over advanced retrieval quality features.

**Deferred:**

- Hybrid search.
- Rerankers.
- Knowledge graphs.
- Agentic retrieval.
- Final-answer caching.

**Reasoning:** These features introduce additional variables that could obscure the initial reliability experiments.

## ADR-013 — Six-phase development sequence

**Status:** Accepted

**Decision:** Implement the system in the following order:

1. Repository and database foundation.
2. Working RAG application.
3. Asynchronous reliability architecture.
4. Security and retrieval correctness.
5. Deterministic reliability experiments.
6. Production hardening and public release.

**Reasoning:** A working application is required before meaningful reliability experiments can be performed.

## ADR-014 — Standalone open-source framework deferred

**Status:** Accepted

**Decision:** Publish the application and its experiment suite as one monorepo.

Do not extract a standalone reliability-testing framework until experiments demonstrate reusable value and external demand.

**Reasoning:** Premature abstraction would increase development cost before the useful general-purpose interfaces are understood.

## ADR-015 — Silo image for local S3-compatible object storage

**Status:** Accepted

**Decision:** Use the publicly pullable, digest-pinned `docker.io/pgsty/silo`
standard image for the local and CI object-storage service. Silo is a
Pigsty-maintained MinIO-compatible fork.

**Reasoning:** The previously pinned `quay.io/minio/minio` image returned
`401 UNAUTHORIZED` during fresh CI pulls. Silo publishes a public multi-
architecture image for Linux amd64 and arm64, preserves the S3 API,
`MINIO_*` environment variables, `/minio/*` health routes, and the MinIO
on-disk format, and is therefore compatible with the existing Compose service
and boto3 integration tests. The image is pinned to an immutable manifest
digest for reproducibility.

**Provenance and license:** Silo is maintained in the public
[`pgsty/silo`](https://github.com/pgsty/silo) repository and distributed under
AGPLv3. Its published compliance materials preserve MinIO attribution and
third-party notices. Review AGPLv3 obligations before using this runtime in a
public or production deployment.

**Tradeoff:** Silo is not an official MinIO image. It is a downstream fork,
so future compatibility and security updates must be reviewed when the pinned
digest is intentionally advanced. Existing local data is retained, but a
volume migration or rollback must be tested before production use.

**Reconsider if:** The project requires official MinIO support, a different
license, or an object-storage service with a separate support and upgrade
policy.

## ADR-016 — Durable ingestion jobs and transactional outbox

**Status:** Accepted

**Decision:** Register one pending ingestion job and one
`document_version_registered` outbox event in the same PostgreSQL transaction
as every new document version.

**Reasoning:** A committed version must always have durable processing intent.
The job is tenant-scoped and uniquely associated with a document/version. The
outbox event is unpublished until a future dispatcher delivers it to Redis.
This makes database commit and scheduling intent atomic without pretending that
delivery or processing has started.

**Tradeoff:** The system can accumulate pending jobs until the Phase 3
dispatcher exists. The local synchronous CLI remains the deliberate execution
path during this transition.

**Reconsider if:** A later delivery mechanism requires a different event
partitioning or job identity model.

## ADR-017 — Lease-based outbox dispatch to Redis Streams

**Status:** Accepted

**Decision:** Use Redis Streams as the Phase 3 transport and dispatch
unpublished PostgreSQL outbox events through short lease-based claims. Claims
use PostgreSQL row locking with `SKIP LOCKED`; Redis publication occurs outside
the database transaction, followed by conditional acknowledgment.

**Reasoning:** The database remains authoritative for delivery intent and
publication tracking. Leases allow multiple dispatchers to work concurrently
and allow expired claims to recover after a crash without holding database
locks during network calls.

**Tradeoff:** A crash after Redis accepts `XADD` and before acknowledgment can
produce duplicate messages. Stable outbox event IDs make duplicates
identifiable, but exactly-once publication is not promised. Consumers must be
idempotent.

**Reconsider if:** Delivery volume or operational requirements justify a
different transport or a separate durable scheduling service.

## ADR-018 — Lease-fenced Redis consumer-group workers

**Status:** Accepted

**Decision:** Consume the ingestion stream through one configurable Redis
consumer group. Workers claim the authoritative PostgreSQL job with a unique
lease token and expiry before invoking the existing coordinator. Completion and
failure updates require the same token, so a stale worker cannot overwrite a
new owner's job state. `XACK` is issued only after a durable terminal outcome
or after a completed job is observed on redelivery.

**Reasoning:** Redis Streams provide at-least-once delivery, while PostgreSQL
must remain authoritative for job ownership and lifecycle. `XREADGROUP` handles
new messages and `XAUTOCLAIM` recovers idle pending messages after crashes.
Starting the group at `0-0` preserves events already present before the first
worker starts.

**Tradeoff:** A crash after coordinator work or PostgreSQL completion but
before `XACK` can cause duplicate delivery. Deterministic Qdrant point IDs and
publication guards make reprocessing safe, but the system does not promise
exactly-once execution. Retryable failures remain pending and are bounded by a
configurable maximum attempt count; malformed messages are explicitly recorded
as rejected where an outbox identity is available.

**Reconsider if:** A production dead-letter stream, stronger fencing during
long-running coordinator calls, or a different queueing system becomes
necessary.

## ADR-019 — Heartbeat-fenced worker retries

**Status:** Accepted

**Decision:** A worker renews its PostgreSQL job lease from a separate heartbeat
session while the ingestion coordinator is running. Publication, completion,
and failure transitions require the same claim token and an unexpired lease.
Transient failures are scheduled with bounded exponential backoff in
`ingestion_jobs.next_attempt_at`; permanent processing, integrity, and stale
publication failures become terminal failures immediately. Redis pending
message reclamation does not override PostgreSQL retry eligibility.

**Reasoning:** Parsing and local embedding can exceed a one-shot lease. A
heartbeat prevents healthy work from being reclaimed, while PostgreSQL fencing
prevents a stale worker from publishing or overwriting a newer job owner after
lease loss. PostgreSQL remains the sole retry authority and Redis remains the
delivery mechanism.

**Tradeoff:** Qdrant upserts and MinIO reads are external side effects and
cannot be rolled back with the job transaction. Deterministic Qdrant IDs,
manifest verification, and publication fencing make those effects safe to
repeat. A worker crash can still cause duplicate processing.

**Reconsider if:** Long-running jobs require lease renewal with stronger
fencing or an operational dead-letter stream becomes necessary.

## ADR-020 — PostgreSQL-authorized derived-index reconciliation

**Status:** Accepted

**Decision:** Reconcile Qdrant with a bounded scan of the configured shared
collection and delete only individual point IDs whose tenant, document,
version, and index configuration are authorized by PostgreSQL. Pending,
processing, and retry-pending jobs are protected. Superseded versions,
terminal failures, deleted documents without in-flight work, and abandoned
configurations with an approved replacement manifest may be removed.

The reconciler locks document, version, and job rows, revalidates eligibility,
and performs the Qdrant delete before releasing those locks. It supports a
non-mutating dry-run and an explicit execute mode; it is never scheduled by
Compose or the worker.

**Reasoning:** Qdrant cannot participate in PostgreSQL's publication
transaction. Narrow deletion plus lifecycle row locks prevents a reconciler
from deleting newly valid active evidence or data required by a claimed job.
PostgreSQL read-time validation remains the immediate correctness boundary.

**Tradeoff:** A Qdrant mutation can still succeed immediately before a process
crash or database transaction failure. Deletion is idempotent and candidates
remain discoverable on a later run, but cleanup does not provide distributed
exactly-once semantics. Unknown or malformed point metadata is skipped rather
than globally guessed.

**Reconsider if:** Cleanup volume requires durable reconciliation tasks,
partitioned scans, or a separate dead-letter mechanism.

## ADR-021 — Real-service deterministic reliability suite

**Status:** Accepted

**Decision:** Add a focused Phase 3 reliability suite that uses real
PostgreSQL, Redis Streams, MinIO, and Qdrant resources with unique test
identities. Injected failures are implemented as test-only wrappers around
real clients or as deterministic processing delegates; production code has no
test-controlled failure switch. The suite verifies durable outbox recovery,
at-least-once duplicate delivery, lease-fenced publication, partial-index
recovery, and read-time retrieval validation.

**Reasoning:** Reliability claims need to exercise the actual boundaries where
state crosses services. Stable point IDs and PostgreSQL lifecycle checks make
repeated delivery safe without claiming exactly-once processing. Explicit
wrappers make the fault point observable and reproducible without introducing
the Phase 5 experiment framework.

**Tradeoff:** Exception and barrier injection proves the selected recovery
protocol, but not every possible operating-system process crash. A dedicated
test leaves a real Redis message pending after durable job completion and
recovers it with `XAUTOCLAIM`; arbitrary kill-at-instruction tests remain
future work.

**Reconsider if:** The reliability suite grows into a parameterized experiment
runner requiring persisted seeds, reports, metrics, or multi-process control.

## ADR-022 — Verified JWT principals with server-side tenant membership

**Status:** Accepted

**Decision:** Protected HTTP routes use bearer JWT validation against a
configured issuer, audience, JWKS endpoint, required timing claims, and an
allowlist of asymmetric signing algorithms. The verified issuer and subject
are resolved to a PostgreSQL `users` row through the additive external identity
mapping. The user's related tenant becomes the request tenant context.

Local development has an explicit development authentication mode that returns
only the fixed seeded identity. Production settings reject that mode. No
custom password store, login UI, or client-controlled tenant header is added.

**Reasoning:** An identity provider remains responsible for credentials,
signing, and key rotation while the application retains authoritative tenant
membership and resource authorization. This is the smallest design that
replaces the hardcoded production tenant without changing worker trust or
retrieval validation.

**Tradeoff:** Provider integration requires provisioning each external
issuer/subject mapping in `users`. JWKS retrieval is bounded and cached but is
still an availability dependency during key rotation or cache expiry. Local
development mode is intentionally unsuitable for production.

**Reconsider if:** Users require multi-tenant memberships, delegated roles,
or provider-specific group/claim authorization that cannot be represented by
the current single-tenant user relationship.

## Open design questions

The following decisions are not yet finalized:

1. Exact concurrency contract for simultaneous document updates.
2. Exact visibility guarantee for retrieval requests overlapping deletion.
3. Ingestion retry limits, backoff, and timeout budgets.
4. Physical cleanup deadline.
5. Index manifest verification method.
6. Specific Sentence Transformers model and revision.
7. LLM provider and generation configuration.
8. Authentication implementation for publicly accessible deployments (resolved
   by ADR-022; provider provisioning remains deployment-specific).
9. Backup, retention, and recovery objectives.
10. Release deployment environment.

These questions should be resolved when the relevant implementation phase begins.

## Decision change procedure

When a significant change is proposed:

1. Identify the existing architectural decision.
2. Explain the problem or new evidence.
3. Describe the proposed alternative.
4. Evaluate benefits, drawbacks, and migration impact.
5. Obtain project-owner approval.
6. Update this document and other affected specifications.
7. Add or update tests when the change affects correctness.

Implementation code must not silently redefine accepted architectural decisions.
