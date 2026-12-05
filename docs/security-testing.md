# Adversarial Security Testing

This document records the Phase 4 security test contract. Tests use synthetic
identities, documents, and credentials. They do not call paid LLM providers or
use live authentication credentials.

## Threat model

The following inputs are untrusted:

- HTTP bearer tokens and request fields.
- Redis stream fields and event payloads.
- Qdrant point IDs and payload metadata.
- MinIO object references supplied by external systems.
- Original document text and instructions embedded in documents.
- LLM output, including citation identifiers and factual claims.

PostgreSQL is authoritative for tenant membership, document ownership,
deletion, version state, ingestion jobs, and approved index manifests. JWT
verification establishes the HTTP principal; it does not establish arbitrary
tenant membership. Qdrant filtering, Redis fields, and citation syntax are
defense-in-depth checks, not authorization authorities.

## Coverage matrix

| Threat ID | Attack surface and trust boundary | Test | Expected and observed protection | Limitation / invariant |
|---|---|---|---|---|
| SEC-001 | Missing or malformed bearer token at HTTP routes | `test_missing_bearer_token_returns_401`; auth API tests | Requests fail with 401; no development identity is selected by a header | JWT provider availability is not tested against a real provider |
| SEC-002 | Expired, wrong-issuer, wrong-audience, future, or bad-signature JWT | `test_invalid_claims_are_rejected`; `test_invalid_signature_is_rejected` | Verification fails closed | Key rotation is tested through the local JWKS stub |
| SEC-003 | Unsupported algorithm or unknown `kid` | `test_unsupported_algorithm_and_malformed_token_are_rejected`; `test_unknown_signing_key_id_is_rejected` | Tokens are rejected before database authorization | JWKS cache behavior under provider outage remains bounded but not exhaustively load-tested |
| SEC-004 | Same subject string under different issuers | `test_same_subject_from_different_issuers_maps_to_distinct_users` | `(issuer, subject)` maps to distinct users and tenants | Multi-tenant membership is intentionally unsupported |
| SEC-005 | Known cross-tenant document/job/version UUIDs | `test_two_tenant_workflow_is_isolated`; lifecycle API isolation tests | Resource access returns not-found and search/chat evidence remains tenant-scoped | Database administrators can bypass application authorization |
| SEC-006 | Client tenant spoofing | `test_upload_uses_trusted_development_tenant`; tenant workflow tests | Client fields and headers do not select tenant context | Development identity is only for explicitly configured non-production mode |
| SEC-007 | Forged Qdrant tenant, document, version, page, chunk, text, hash, or config metadata | `test_qdrant_payload_tampering_never_becomes_evidence` | Candidate is rejected by payload integrity plus PostgreSQL manifest validation | An attacker with direct PostgreSQL access is outside this application threat model |
| SEC-008 | Forged Qdrant point ID or missing manifest | `test_forged_point_id_is_rejected`; `test_missing_manifest_fails_closed` | Evidence is empty; no unchecked point reaches the API or LLM | Old manifests created before metadata migration require reindexing |
| SEC-009 | Prompt injection in retrieved text and fabricated citations | `test_document_instructions_are_delimited_and_cannot_fabricate_citations`; generation unit tests | Text is delimited as untrusted; invalid citations abstain | Structural defenses do not prove semantic prompt-injection resistance |
| SEC-010 | Citation syntax and grounding confusion | `test_structurally_valid_citation_does_not_claim_semantic_grounding`; generation tests | Citation identity and source mapping are checked; semantic entailment is not asserted | Semantic support requires a separate evaluation rubric or human/LLM judge |
| SEC-011 | Forged Redis event identity | `test_forged_redis_tenant_cannot_authorize_a_job`; `test_forged_stream_identity_is_rejected` | Worker validates event, job, document, version, and event type against PostgreSQL, then durably rejects and acknowledges poison messages | Redis remains at-least-once and untrusted as a transport |
| SEC-012 | Deleted, canceled, terminal, stale, or duplicate worker events | Worker deletion, duplicate, lease, and publication tests | No unauthorized ingestion or publication occurs; acknowledgment follows existing durable rejection policy | Physical Qdrant/MinIO cleanup is asynchronous |
| SEC-013 | Cross-tenant object and reconciliation references | `test_invalid_cross_document_object_reference_is_rejected`; reconciliation tenant-metadata tests | Source reads and point deletion require authoritative tenant/document/version matches | Storage-provider administrator access is outside the service boundary |
| SEC-014 | Concurrent deletion/publication/retrieval | Search/chat final-checkpoint tests and reliability suite | Stale evidence is removed or chat abstains; stale publication is fenced | A commit after final validation can race response delivery |
| SEC-015 | Tenant-scoped document discovery and cursor tampering | Document discovery API tests and `test_two_tenant_workflow_is_isolated` | Listing filters only the trusted principal tenant, excludes tombstones, bounds page size, and rejects malformed cursors | Keyset pagination does not provide a snapshot across concurrent writes |

## Citation and grounding claims

The implementation can deterministically verify:

1. A citation identifier was supplied to the model.
2. The identifier maps to evidence authorized for the request's tenant,
   document version, manifest, and final validation checkpoint.
3. A citation has the source metadata returned by the validated evidence.

It cannot deterministically prove that the generated claim is semantically
entailed by the cited text. A structurally valid citation is therefore not a
claim of factual grounding. Prompt-injection tests verify delimiters,
instruction hierarchy, and fail-closed citation handling, not immunity to all
adversarial language.

## Worker rejection policy

Malformed messages are rejected without invoking the coordinator. Messages
that can be associated with an outbox row receive durable rejection metadata;
unassociated poison messages are acknowledged after validation failure so they
cannot create an uncontrolled retry loop. This is safe because the message
cannot be authorized against a PostgreSQL job. Valid temporary dependency
failures remain pending or retryable according to the existing job state
machine.

## Verification boundary

The security suite is intentionally separate from the Phase 5 experiment
runner. It uses isolated PostgreSQL records, Qdrant collections, Redis streams,
and MinIO buckets. It verifies the reference implementation under deterministic
adversarial inputs, not arbitrary compromise of PostgreSQL, Redis, Qdrant,
MinIO administrators, the JWT issuer, or an external LLM provider.

Run it with:

```bash
make security-test
```
