import json
import logging
import sys
import uuid

from fastapi.testclient import TestClient

from rag_lab import main
from rag_lab.observability import (
    JsonFormatter,
    increment,
    log_event,
    metrics_snapshot,
    observability_context,
    reset_metrics,
    set_gauge,
)
from rag_lab.redis_streams import RedisStreamPublisher, StreamEvent, parse_stream_message


def setup_function() -> None:
    reset_metrics()


def test_json_logs_include_correlation_and_redact_sensitive_values() -> None:
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "completed", (), None)
    record.event_name = "test.completed"
    record.job_id = "job-1"
    record.api_key = "must-not-appear"
    with observability_context(request_id="request-1", trace_id="trace-1"):
        rendered = JsonFormatter().format(record)

    payload = json.loads(rendered)
    assert payload["event_name"] == "test.completed"
    assert payload["request_id"] == "request-1"
    assert payload["trace_id"] == "trace-1"
    assert payload["job_id"] == "job-1"
    assert "must-not-appear" not in rendered


def test_json_logs_redact_nested_values_and_exception_messages() -> None:
    try:
        raise RuntimeError("password=secret-value https://user:pass@example.invalid")
    except RuntimeError:
        record = logging.LogRecord(
            "test",
            logging.ERROR,
            __file__,
            1,
            "provider failed password=secret-value",
            (),
            sys.exc_info(),
        )
    record.failure_category = {"nested": {"api_key": "nested-secret", "safe": "value"}}

    rendered = JsonFormatter().format(record)

    assert "secret-value" not in rendered
    assert "nested-secret" not in rendered
    assert "user:pass" not in rendered
    assert json.loads(rendered)["exception"] == "RuntimeError"


def test_metrics_are_aggregate_and_labels_are_bounded() -> None:
    increment("jobs_total", operation="worker", document_id="raw-id")
    set_gauge("outbox_backlog", 3, operation="dispatch")

    snapshot = metrics_snapshot()
    assert snapshot["counters"] == [
        {"labels": {"operation": "worker"}, "name": "jobs_total", "value": 1}
    ]
    assert snapshot["gauges"] == [
        {"labels": {"operation": "dispatch"}, "name": "outbox_backlog", "value": 3.0}
    ]


def test_http_middleware_returns_correlation_headers() -> None:
    response = TestClient(main.app).get("/health/live", headers={"X-Request-ID": "request-1"})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "request-1"
    assert len(response.headers["X-Trace-ID"]) == 32


def test_ready_health_reports_safe_dependency_status(monkeypatch) -> None:
    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _query):
            return None

    class FakeClient:
        def ping(self):
            return True

        def get_collections(self):
            return object()

        def head_bucket(self, *, Bucket):
            assert Bucket == main.settings.minio_bucket

        def list_buckets(self):
            return {"Buckets": []}

        def close(self):
            return None

    monkeypatch.setattr(main, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(main, "create_redis_client", lambda: FakeClient())
    monkeypatch.setattr(main, "create_qdrant_client", lambda: FakeClient())
    monkeypatch.setattr(main, "create_minio_client", lambda: FakeClient())

    response = TestClient(main.app).get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"postgres": "ok", "redis": "ok", "qdrant": "ok", "minio": "ok"},
    }


def test_log_event_does_not_emit_tenant_or_document_content(caplog) -> None:
    with caplog.at_level(logging.INFO):
        log_event(
            logging.getLogger("test"),
            "retrieval.completed",
            tenant_id="tenant-1",
            document_id="document-1",
            outcome="success",
        )

    record = caplog.records[0]
    assert not hasattr(record, "tenant_id")
    assert record.document_id == "document-1"


def test_trace_id_round_trips_through_stream_fields() -> None:
    class FakeRedis:
        def xadd(self, _stream, fields):
            self.fields = fields
            return "1-0"

    event_id = uuid.uuid4()
    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    event = StreamEvent(
        event_id=event_id,
        job_id=job_id,
        tenant_id=tenant_id,
        document_id=document_id,
        version=1,
        event_type="document_version_registered",
        payload_schema_version=1,
        payload={
            "job_id": str(job_id),
            "tenant_id": str(tenant_id),
            "document_id": str(document_id),
            "version": 1,
            "payload_schema_version": 1,
        },
        trace_id="trace-1",
    )
    redis = FakeRedis()

    RedisStreamPublisher(redis).publish(event)
    restored = parse_stream_message("1-0", redis.fields)

    assert restored.trace_id == "trace-1"
