# Local observability

The API, dispatcher, and worker emit structured JSON logs. Logs include bounded
correlation fields such as `request_id`, `trace_id`, `job_id`, `document_id`,
and `document_version` when they are available. Tenant IDs, JWTs, credentials,
document text, prompts, and retrieved context are not logged.

## Local inspection

Start the normal local stack, then inspect the JSON lines from the API,
dispatcher, and worker process stdout/log capture:

```bash
docker compose ps
# Pipe the process log capture through jq, for example:
jq 'select(.event_name == "outbox.publication_failed" or .event_name == "worker.job_started")' \
  api.log dispatcher.log worker.log
```

The API exposes liveness, readiness, and aggregate metrics endpoints:

```bash
curl -i http://127.0.0.1:8000/health/live
curl -i http://127.0.0.1:8000/health/ready
curl -s http://127.0.0.1:8000/health/metrics | jq
```

`/health/live` only reports process liveness. `/health/ready` checks
PostgreSQL, Redis, Qdrant, and MinIO and returns only `ok` or `unavailable`
per dependency. `/health/metrics` contains aggregate counters, gauges, and
histograms with bounded operation/outcome labels; it does not include resource
IDs or tenant dimensions.

The existing authenticated `GET /api/v1/jobs/{job_id}` endpoint remains the
tenant-scoped source for diagnosing one job. The outbox backlog gauge and
retry/publication counters help identify dispatcher pressure without exposing
outbox rows publicly.

## Trace correlation

The API accepts a bounded `X-Request-ID` and `X-Trace-ID`, or generates them,
and returns both on the response. A dispatcher-generated trace ID is carried as
an optional Redis Stream field and is restored by the worker. This provides
correlation across the local upload/outbox/worker path without introducing a
new tracing dependency. The current implementation is process-local telemetry;
it does not export OpenTelemetry spans or metrics to a collector.

Metrics are in-memory and reset on process restart. They are intended for local
diagnosis, not durable accounting or alerting. Labels intentionally exclude raw
document, job, user, and tenant identifiers to prevent cardinality growth.
