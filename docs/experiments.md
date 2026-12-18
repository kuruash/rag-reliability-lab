# Reliability test scenarios

This document describes the lightweight Phase 3 reliability suite. It is test
documentation, not the Phase 5 experiment runner. The suite uses real
PostgreSQL, Redis, MinIO, and Qdrant services and test-scoped stream names,
consumer groups, buckets, collections, and database records.

Run it with:

```bash
make reliability-test
```

The test-only helpers in `tests/reliability_support.py` inject failures by
wrapping real clients or delegating to the production coordinator. They do not
add environment-controlled failure switches to the application.

## Phase 5 scenario registry

Phase 5 begins with an immutable scenario registry. The registry describes the
controlled experiment contract without executing scenarios, changing production
runtime behavior, or persisting experiment runs.

The built-in registry contains F-001 through F-006, matching the failure
scenarios below. Each `ScenarioSpec` includes:

- a stable scenario ID and version;
- description and objective;
- mappings to one or more reliability invariants;
- expected observable outcomes;
- required infrastructure services; and
- deterministic-execution metadata, including whether a seed and fixed
  schedule are required.

The registry is available from `rag_lab.experiments`:

```python
from rag_lab.experiments import get_scenario, list_scenarios

scenario = get_scenario("F-003")
all_scenarios = list_scenarios()
```

`list_scenarios()` returns the six specifications in stable scenario-ID order.
`get_scenario()` raises `UnknownScenarioError` for an unregistered ID. Scenario
specifications and their nested metadata are immutable tuples and frozen data
objects, so callers cannot mutate the registered definitions accidentally.
Registry construction rejects duplicate IDs, unknown invariant IDs, duplicate
infrastructure requirements, and malformed metadata.

This milestone defines metadata only. Scenario execution, repetition, database
persistence, metrics, and report generation remain later Phase 5 milestones.

## Phase 5 experiment persistence

Milestone 2 persists experiment metadata independently from document lifecycle
records. The `experiment_runs` table stores one row per planned or executed
run, including the scenario ID and version, nonnegative seed, repetition index,
status, canonical configuration and SHA-256 configuration hash, dataset and
dependency metadata, Git commit and dirty-tree state, lifecycle timestamps, and
an error summary.

The `experiment_observations` table stores raw observations linked to a run.
Each observation has a UUID, metric name, JSONB metric value, optional
invariant ID, execution phase, timestamp, and structured JSONB detail. The
repository returns observations in deterministic `(observed_at, id)` order.
Observations are separate durable rows, so observations recorded before a
scenario failure remain available after the run becomes `failed` or `aborted`.

Run statuses and transitions are:

```text
planned -> running -> completed
planned -> failed
planned -> aborted
running -> failed
running -> aborted
```

Terminal statuses cannot transition further. The repository validates the
scenario ID and registered scenario version before insertion, normalizes JSON
objects recursively, and computes the configuration hash from canonical JSON.
PostgreSQL check constraints validate field formats and ranges, while a
database trigger rejects invalid status transitions even when a caller bypasses
the repository.

`ExperimentPersistence` is an internal repository API only. It does not expose
HTTP endpoints or execute scenarios. Migration `0012_experiment_persistence`
creates both tables, their indexes, and the status-transition trigger. The
experiment records belong in the isolated experiment/test database during this
milestone; no production RAG tables or runtime lifecycle code are changed.

## Phase 5 single-scenario runner

Milestone 3 adds an internal `ExperimentRunner.run_once()` API and the F-002
duplicate-delivery executor. Execution requires `environment=test` and a
database identity different from the normal development database. The runner
derives run-scoped MinIO bucket, Qdrant collection, Redis stream, and consumer
group identifiers from the persisted run UUID. Experiment resources are never
the normal application resources.

F-002 creates a run-scoped PDF and ingestion job with the existing document,
Redis Streams publisher, worker, coordinator, and Qdrant components. It
publishes only that exact durable outbox event, processes it, republishes the
same event as a controlled duplicate, and processes it again. This avoids
pulling unrelated pending outbox rows from the shared isolated database into
the run stream. Embeddings use a local fixed provider; no paid LLM or embedding
service is contacted. The executor records the duplicate delivery, logical
point count, and INV-03 result, then releases its external resources even when
execution fails. Cleanup failures are returned to the runner, recorded in the
experiment run, and cause a failed run.

The runner does not expose HTTP endpoints, add repetition or aggregate metrics,
or alter normal ingestion, worker, retrieval, publication, authentication, or
configuration behavior.

## Phase 5 repetition and reproducibility

Milestone 4 adds `ExperimentRunner.run_repeated()`. It accepts one normalized
scenario configuration, a nonnegative base seed, and a repetition count. Trial
`i` receives the stable SHA-256-derived seed:

```text
int.from_bytes(
    SHA256(
        "rag-reliability-lab:sha256-v1:{scenario_id}:{scenario_version}:"
        "{base_seed}:{i}"
    ).digest()[:8],
    "big",
) >> 1
```

The resulting nonnegative 63-bit value is stored in `experiment_runs.seed`; the
input is stored in `experiment_runs.base_seed`, added by migration 0013. Each
trial retains its scenario version, repetition index, exact normalized
configuration hash, dependency metadata, and available Git commit/dirty state.
The scenario ID and version are part of the derivation domain, preventing
unwanted cross-scenario seed collisions. The derivation uses no Python process
hash and does not claim to make concurrent scheduling deterministic.

Every trial calls `run_once()`, so it receives a new run UUID and independent
resource identifiers. Repetition is distinct from application worker retries:
the repetition index identifies an experiment trial, while worker attempt
counts remain observations of the application job. `fail_fast=True` stops after
the first failed trial; `fail_fast=False` preserves the failed run and continues
with later trials. No automatic retry or aggregate metric is introduced.

## Phase 5 reliability metrics

Milestone 5 derives metrics from persisted runs and observations without
rerunning experiments or writing aggregate rows. Raw observations are
classified as `injected_fault`, `system_outcome`, `invariant_assertion`,
`recovery_outcome`, `recovery_latency`, or `environment_setup_failure`.
Classification uses an explicit observation detail category when present, then
the stable metric-name conventions used by the experiment adapters.

`ExperimentMetrics.extract_run(run_id)` returns typed per-run metrics.
`ExperimentMetrics.aggregate(run_ids)` first requires one scenario ID, scenario
version, and configuration hash, then orders the runs by run UUID for stable
aggregation. Invariant pass rates use `pass_count / (pass_count + fail_count)`;
unevaluated assertions are reported separately and never enter that denominator.
Scenario completion and execution-failure rates use all selected runs as their
denominator. Environment/setup failures are counted separately and excluded
from the product execution-failure count. Recovery success uses only explicit
boolean recovery outcomes as its denominator; missing recovery measurements
produce `None` rather than zero.

Recovery latency is accepted only from explicit `recovery_latency` observations,
in milliseconds, whose detail explicitly marks the measurement clock as
monotonic (`clock` or `measurement_clock` set to `monotonic`, or
`monotonic: true`). The metrics layer does not subtract unrelated wall-clock
timestamps. Unmarked, negative, non-finite, and boolean values are unavailable.
Latency summaries are deterministically sorted and include minimum, median, and
maximum; p95 is unavailable for fewer than two samples. Empty samples and rates
without an eligible denominator are represented by `None`. F-002 currently emits
no recovery outcome or latency observations, so those metrics remain explicitly
unavailable for F-002.

## Phase 5 reproducible experiment reports

Milestone 6 renders reports from selected persisted `experiment_runs` and
`experiment_observations` rows. `ExperimentReporter` never invokes a scenario
executor, retries a run, or writes experiment data. It validates the selected
runs through `ExperimentMetrics`, so runs with different scenario IDs, scenario
versions, or configuration hashes cannot be presented as one aggregate.

The versioned JSON export has `report_schema_version: 1` and contains scenario
metadata, selected run IDs, base and derived seeds, repetition indices,
normalized configuration and hash, dependency and Git metadata, redacted raw
observations with their classifications, per-run invariant and recovery
metrics, aggregate metrics, sample counts, and known limitations. JSON uses
sorted keys, stable run and observation ordering, and an explicit `null` for
unavailable numeric values.

The Markdown export contains an executive summary, hypothesis and scenario
description, expected fault-injection schedule, reproducibility metadata,
results and invariant tables, recovery metrics, interpretation boundaries, and
the selected run IDs. It uses `Unavailable` for missing metrics and labels
counts and sample sizes so observations are not presented as conclusions or
statistical significance.

Configuration, dataset, dependency, observation, and error metadata are
recursively redacted for credential-bearing keys; credentials embedded in URI
values are also removed. Reports are written atomically only below the
explicit output directory supplied by the caller. This is output redaction,
not a replacement for rotating a secret that was already persisted.

Use the read-only CLI entry point with one or more persisted run IDs:

```bash
python -m rag_lab.cli report \
  --run-id RUN_UUID_0 \
  --run-id RUN_UUID_1 \
  --output-dir ./reports
```

The command writes `experiment-f-nnn-vVERSION.json` and `.md` in that
directory. Reports describe only the selected observations and cannot prove
causality, exactly-once behavior, general population performance, or
statistical significance. Recovery metrics remain unavailable unless explicit
boolean recovery outcomes or valid monotonic latency observations were
persisted.

## Control versus fault comparisons

Milestone 8 adds explicit `mode="control"` and `mode="fault"` execution
selection to `ExperimentRunner`. Explicit modes are persisted in run
configuration and are passed unchanged to comparison-capable executors. Legacy
callers that omit the mode retain their existing configuration shape and
default behavior.

F-004 and F-006 currently support fair comparisons. F-006's control run uses the same
document uploads, deterministic embedding configuration, dispatcher, Redis
stream, worker, Qdrant collection, and retrieval workload without either
injected dispatcher failure. Its fault run injects the two documented
post-commit publication failures. The comparison requires both modes and
equivalent workload configuration after removing only `execution_mode`.

F-001 through F-003 and F-005 are excluded from comparative conclusions for now. Their
executors encode timing or duplicate/failure schedules without a corresponding
normal executor, so a same-workload control would require additional scenario
design rather than a fabricated baseline. Comparison JSON and Markdown retain
raw persisted runs, per-mode samples, descriptive means/medians, invariant
results, fault confirmation, and explicit missing-data limitations. Small
samples are not treated as statistically significant.

F-004 now supports the same comparison contract. Its control executes the real
worker and Qdrant indexing path with the same four-page workload, deterministic
embedding provider, chunking, batch size, and run-scoped resources, but without
the post-first-batch exception. Its fault mode retains the controlled Python
exception after the first real Qdrant batch. Both modes persist attempts,
retry count, monotonic total completion duration, final point and logical-chunk
counts, active-version and retrieval outcomes, and fault confirmation. Recovery
duration and recovery-only assertions are unavailable for control runs because
no recovery occurs; they are not represented as zero. This remains an
exception-based experiment and does not claim arbitrary process-crash
resilience.

## Reproducible Phase 5 research batches

The batch CLI executes both supported comparisons, F-004 and F-006, with
control and fault modes using the same scenario workload configuration. It
defaults to two repetitions per mode for local runs. Each trial is persisted
through `ExperimentRunner`; the batch report retains raw run IDs, lifecycle
timestamps, configuration, dependency metadata, observations, invariant
outcomes, and fault-confirmation status.

Run it against a fresh test database and an explicitly different normal
development database:

```bash
export RAG_LAB_NORMAL_DATABASE_URL="${RAG_LAB_NORMAL_DATABASE_URL:?Set this to a separate normal development database URL}"
RAG_LAB_ENVIRONMENT=test \
python -m rag_lab.cli batch \
  --normal-database-url "$RAG_LAB_NORMAL_DATABASE_URL" \
  --repetitions 2 \
  --base-seed 42 \
  --output-dir ./reports/phase5-$(date +%Y%m%d%H%M%S)
```

The command requires `RAG_LAB_NORMAL_DATABASE_URL` or the equivalent
`--normal-database-url`, refuses to overwrite `research-results.json` or
`research-report.md` unless `--overwrite` is explicit, and writes both files
below the selected output directory. JSON contains per-mode means, medians,
and observed ranges only for available measurements. Markdown labels missing
measurements `Unavailable` and includes reproduction instructions and raw run
IDs. The measured recovery duration includes deterministic experiment
orchestration and is not a production latency or SLA.

## F-001 stale-vector visibility and reconciliation

Milestone 7 PR 1 provides an executable `F001StaleVectorExecutor` for the
existing `ExperimentRunner`. It uses only the run-scoped PostgreSQL session
factory and Qdrant collection supplied by the experiment environment.

The executor creates and publishes version 1, creates and publishes version 2,
and deliberately does not invoke obsolete-vector cleanup after version 2 is
published. That omission is the experiment-only injected fault boundary; no
production cleanup or retrieval behavior is changed. The executor proves the
fault is present by retrieving the deterministic version-1 point directly from
the run-scoped Qdrant collection before searching.

It then calls the production `search_evidence` function with PostgreSQL-backed
active-version validation. Persisted observations include the initial and
replacement active versions, physical stale-point count, superseded candidates
not returned as evidence, the INV-02 assertion, and recovery results. The
scenario passes only when version 2 is active, the stale point physically
exists, no version-1 evidence is returned, and reconciliation removes exactly
the stale point.

Reconciliation is run twice. The first run must delete the stale point without
failure; the second run must delete nothing and fail nothing. The second run is
the idempotency observation. Physical Qdrant presence is checked before
reconciliation so the experiment cannot mistake an already-clean index for a
successful visibility check.

The isolated integration test runs two independent repetitions. Each receives
an independent run UUID, Qdrant collection, PostgreSQL data identifiers, and
derived seed. The executor uses a fixed local embedding provider and no timing
delays. It requires the dedicated PostgreSQL integration database and reachable
Qdrant service; it must not target the normal development database.

Focused execution:

```bash
pytest -q tests/unit/test_f001_executor.py tests/integration/test_experiment_f001.py
```

This verifies the named visibility boundary only. It does not prove that
physical cleanup is transactional with PostgreSQL, that arbitrary process
crashes are safe, or that retrieval is linearizable after a commit occurring
after its final validation checkpoint.

## F-003 out-of-order version completion

Milestone 7 provides an executable `F003OutOfOrderCompletionExecutor` for the
existing `ExperimentRunner`. It creates two versions of one document and
publishes only their run-scoped outbox events to Redis. Two real ingestion
workers then process the events concurrently.

The version-1 worker is paused at the deterministic
`pause_version_1_before_publication` boundary, after its Qdrant indexing and
manifest verification but before the production `publish_version` call. The
version-2 worker is allowed to finish first, so version 2 becomes active. The
version-1 worker is then released and invokes the real publication guard. The
guard rejects it because version 1 is no longer the document's desired
version; the worker records a terminal publication failure. Retrieval is
validated through the production PostgreSQL/Qdrant path and must return only
version-2 evidence.

The executor uses a local deterministic embedding provider, synchronization
events rather than sleeps, and run-scoped PostgreSQL, MinIO, Redis, and Qdrant
resources. Cleanup removes the experiment-owned bucket, stream, and
collection. Persisted observations include completion order, the attempted and
rejected stale publication, the active version while the older job is paused,
the final active version, worker outcomes, retrieved versions, and INV-01.

Focused execution:

```bash
pytest -q tests/unit/test_f003_executor.py tests/integration/test_experiment_f003.py
```

This proves the real publication ordering boundary for the tested worker
processes. It does not establish arbitrary process-crash behavior or
transactional cleanup across PostgreSQL, Redis, MinIO, and Qdrant.

## F-004 partial indexing and worker failure

Milestone 7 provides an executable `F004PartialIndexingExecutor` for the
existing `ExperimentRunner`. It creates a run-scoped multi-page PDF and sends
its real outbox event through Redis to an ingestion worker. The experiment
sets a small real Qdrant batch size and wraps the Qdrant client only at the
experiment boundary. The wrapper performs the first real Qdrant upsert and
then raises a controlled Python exception at
`after_first_real_qdrant_batch`.

This is an exception-based fault model, not a worker-process termination. The
production worker catches the failure, leaves the Redis message pending, and
records `RETRY_PENDING` with the failure visible in PostgreSQL. Before
recovery, Qdrant contains a nonzero incomplete subset, but no complete index
manifest exists, the version remains pending and inactive, retrieval returns
no evidence, and Chat returns `insufficient_evidence` without calling its
provider.

Recovery uses the existing worker mechanism: the retry becomes eligible, the
pending Redis message is reclaimed by the consumer group, and a real worker
reruns the production coordinator against the same Qdrant collection. Stable
point IDs make the retry idempotent. The executor verifies the complete
manifest, active version, job attempt count, exact logical point count, and
post-recovery retrieval and grounded Chat result. Cleanup removes only the
run-scoped MinIO bucket, Redis stream, and Qdrant collection.

Focused execution:

```bash
pytest -q tests/unit/test_f004_executor.py tests/integration/test_experiment_f004.py
```

The experiment demonstrates safe recovery from a controlled exception after a
partial write. It does not claim arbitrary process-crash recovery; a separate
multi-process termination harness would be required for that fault model.

## F-005 deletion during retrieval and Chat

Milestone 7 provides an executable `F005DeletionRaceExecutor` for the existing
`ExperimentRunner`. It creates three tenant-scoped documents through the real
MinIO upload and ingestion coordinator path, then verifies that each becomes
searchable in a run-scoped Qdrant collection.

Case A deletes one document through the production `delete_document` service and
commits the PostgreSQL tombstone before starting new retrieval and Chat
requests. Retrieval returns no evidence and Chat returns
`insufficient_evidence` without calling its provider. A search using a second
tenant identity also returns no evidence, exercising the tenant filter.

Case B pauses retrieval after candidate evidence has been selected and before
its final PostgreSQL validation checkpoint. The executor commits deletion using
another session, releases the barrier, and verifies that the final retrieval
result contains no evidence. It separately pauses Chat while the deterministic
provider is generating, commits deletion, and releases generation. Chat then
returns `abstained` with no citations because its post-generation validation
rejects the invalidated context.

The experiment records the PostgreSQL commit boundary, candidate visibility,
fresh-request behavior, in-flight behavior, provider calls, and citation
counts. It measures the documented read-time guarantee: deletion is effective
after its PostgreSQL commit, while an external provider may already have
received context before Chat abstains. It does not claim strict
linearizability after the final validation checkpoint or cancellation of an
already-running external LLM request.

Focused execution:

```bash
pytest -q tests/unit/test_f005_executor.py tests/integration/test_experiment_f005.py
```

## F-006 transactional-outbox publication failure and recovery

F-006 executes two deterministic dispatcher faults against run-scoped
PostgreSQL, Redis, MinIO, and Qdrant resources. The document uploads create
their job and outbox rows through `store_document_upload`; the dispatcher and
worker are then exercised without manually fabricating a successful indexed
state.

Case A raises a controlled Python exception before the real Redis `XADD`.
The committed outbox row remains unpublished, retains its failure, and is
made retry-eligible through the existing dispatcher retry state. A normal
dispatcher retry publishes the event, and the real worker indexes and
publishes the version.

Case B allows the real `XADD` to succeed and raises once immediately before
the dispatcher records `published_at`. The retry publishes the same durable
event identity a second time. The worker consumes both deliveries; the first
completes the job and the second is acknowledged as already completed. The
experiment verifies stable job/event identity, one logical point per chunk,
active publication, and authorized retrieval evidence.

These are controlled Python exception injections, not arbitrary process
termination tests. The experiment therefore proves transactional-outbox
durability and at-least-once recovery at these boundaries, but does not claim
resilience to a process being killed at every instruction boundary.

## Failure-point inventory

| Boundary | Injection or observation | Recovery assertion |
|---|---|---|
| API commit before delivery | Upload returns with a pending version, job, and outbox row | The outbox remains discoverable and dispatchable |
| Before Redis `XADD` | Publisher wrapper raises before calling the real publisher | `published_at` remains null and a later dispatch succeeds |
| After `XADD` before outbox acknowledgment | Wrapper publishes, then raises | Retry may duplicate the stream event, but stable event/job IDs remain usable |
| Worker claim and processing | Real consumer group and PostgreSQL claim/lease | Only one job attempt owns the durable claim |
| Partial Qdrant upsert | Real upsert followed by an injected exception | The version remains non-active and a retry safely reuses deterministic point IDs |
| Completion before `XACK` | Consumer wrapper raises after the worker commits completion | The message remains pending and a later reclaim acknowledges it without reprocessing |
| Out-of-order completion | Two real events are read, then processed in reverse order | The newer desired version remains active; the old job becomes terminally failed |
| Retrieval after deletion | Delete state is committed while vectors remain | PostgreSQL read-time validation returns no evidence |
| Obsolete-vector cleanup | Real reconciliation scan and narrow point deletion | Active/in-flight points are protected; obsolete points are idempotently removable |
| Logical deletion | API tombstone while jobs/events and derived data exist | New reads reject the document; jobs cancel and cleanup remains durable |
| Deletion during processing | Barrier around a real worker invocation | Completion is fenced; a delayed event is later acknowledged as canceled |
| MinIO cleanup failure | Failing storage adapter after committed tombstone | Cleanup task records retryable failure and succeeds on a later bounded run |
| Search final validation | Barrier deletes or publishes after initial validation | Stale evidence is removed or a bounded retry selects one current version |
| Chat final validation | Fake LLM commits deletion/publication before returning | The answer is abstained and no stale citations are returned |
| Adversarial Qdrant payload | Mutate tenant, identity, page, chunk, text, hash, or configuration metadata | PostgreSQL manifest and point validation reject the candidate |
| Forged Redis identity | Alter event, job, document, version, or event type fields | Worker durably rejects and acknowledges the poison message |
| Prompt injection and citation forgery | Synthetic document instructions and fabricated model citations | Context remains untrusted and invalid citations abstain |

Existing focused tests also cover dispatcher claims and retries
(`tests/integration/test_dispatcher.py`), worker claims and heartbeats
(`tests/integration/test_worker.py`), isolated coordinator faults
(`tests/integration/test_ingestion.py`), API transaction compensation
(`tests/integration/test_documents_api.py`), and reconciliation locking and
deletion failures (`tests/integration/test_reconciliation.py`).

## Invariant coverage

| Invariant | Reliability test coverage |
|---|---|
| INV-01 | `test_out_of_order_completion_cannot_publish_older_version`; reconciliation publication-lock test |
| INV-02 | `test_full_async_lifecycle_and_stale_vector_visibility` |
| INV-03 | `test_duplicate_event_delivery_has_one_logical_outcome`; outbox-delivery recovery test |
| INV-04 | `test_partial_worker_indexing_recovers_without_activation`; `test_f004_repeated_partial_indexing_recovers_safely`; coordinator partial-index test |
| INV-05 | `test_f005_repeated_deletion_race_preserves_visibility_boundary`; `test_reconciler_and_retrieval_share_deletion_boundary`; search/chat final-checkpoint race tests |
| INV-06 | Existing tenant-filter and authorization integration tests |
| INV-07 | `test_outbox_survives_delivery_failures_after_database_commit`; `test_publish_then_ack_failure_is_recoverable`; `test_f004_repeated_partial_indexing_recovers_safely`; `test_f006_repeated_outbox_failure_recovers_and_is_idempotent` |

The dedicated adversarial matrix and limitations are maintained in
`docs/security-testing.md` and exercised by `make security-test`.

These tests verify the reference implementation under the named faults. They
do not establish exactly-once execution or eliminate external side effects
that cannot participate in a PostgreSQL transaction.

## Crash versus exception injection

The suite uses deterministic exception/barrier injection for most boundaries.
Those tests prove the durable state transition and recovery protocol, but they
are not proof of arbitrary process-crash behavior. The completion-before-XACK
test leaves a real Redis pending message and reclaims it with `XAUTOCLAIM`;
process termination between arbitrary instructions remains unverified.

Physical Qdrant points may remain after partial or superseded indexing. They
cannot be returned through authorized retrieval once PostgreSQL state changes,
and the bounded reconciler can remove safe candidates later.

## Known limitations

- Deletion consistency is read-time validation: a request that validates before
  deletion commits may observe the old evidence.
- Qdrant and MinIO side effects are not transactionally fenced with PostgreSQL;
  deterministic IDs, manifests, leases, and read validation limit their impact.
- The suite does not yet measure a production-scale cleanup deadline or run a
  multi-process kill-at-checkpoint matrix.
- Redis remains at-least-once delivery. It is not an exactly-once queue.
- Logical deletion does not forcibly stop an already-running Python call or an
  already-started LLM request. The tested boundary is PostgreSQL commit plus
  safe worker checkpoints. Chat now discards the generated answer if the whole
  supplied context fails its post-generation checkpoint, but an external LLM
  may already have received the deleted text.
- The final retrieval checkpoint does not provide strict response-time
  linearizability; a commit can still occur after validation and before the
  client receives response bytes.
- Application cleanup cannot guarantee removal from backups, replicas, or
  object-store version history.
