import threading
import uuid

from rag_lab.config import Settings
from rag_lab.dispatcher import DispatchReport, OutboxDispatcher
from rag_lab.redis_streams import InvalidOutboxEventError, RedisStreamPublisher, StreamEvent


class FakeRedis:
    def __init__(self):
        self.calls = []

    def xadd(self, stream, fields):
        self.calls.append((stream, fields))
        return "1-0"


def make_stream_event() -> StreamEvent:
    event_id = uuid.uuid4()
    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    return StreamEvent(
        event_id=event_id,
        job_id=job_id,
        tenant_id=tenant_id,
        document_id=document_id,
        version=1,
        event_type="document_version_registered",
        payload_schema_version=1,
        payload={
            "event_id": str(event_id),
            "job_id": str(job_id),
            "tenant_id": str(tenant_id),
            "document_id": str(document_id),
            "version": 1,
            "payload_schema_version": 1,
        },
    )


def test_stream_publisher_emits_contract_fields() -> None:
    redis = FakeRedis()
    publisher = RedisStreamPublisher(redis, Settings(redis_stream="test-stream"))

    message_id = publisher.publish(make_stream_event())

    assert message_id == "1-0"
    stream, fields = redis.calls[0]
    assert stream == "test-stream"
    assert fields["event_type"] == "document_version_registered"
    assert fields["payload_schema_version"] == "1"


def test_stream_publisher_rejects_identity_mismatch() -> None:
    event = make_stream_event()
    invalid = event.__class__(
        event_id=event.event_id,
        job_id=event.job_id,
        tenant_id=event.tenant_id,
        document_id=event.document_id,
        version=event.version,
        event_type=event.event_type,
        payload_schema_version=event.payload_schema_version,
        payload={**event.payload, "version": 99},
    )

    try:
        RedisStreamPublisher(FakeRedis(), Settings()).publish(invalid)
    except InvalidOutboxEventError as exc:
        assert "identity" in str(exc)
    else:
        raise AssertionError("invalid event was published")


def test_dispatcher_empty_batch_and_poll_shutdown(monkeypatch) -> None:
    dispatcher = OutboxDispatcher(
        session_factory=lambda: None,
        publisher=object(),
        config=Settings(outbox_dispatch_poll_interval_seconds=0.01),
    )
    monkeypatch.setattr(dispatcher, "_claim_events", lambda: [])

    assert dispatcher.dispatch_once() == DispatchReport(claimed=0, published=0, failed=0)
    stop_event = threading.Event()
    stop_event.set()
    dispatcher.run_poll(stop_event)
