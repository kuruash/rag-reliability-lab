import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings
from rag_lab.dispatcher import OutboxDispatcher
from rag_lab.models import Document, DocumentVersion, IngestionJob, JobStatus, OutboxEvent, Tenant
from rag_lab.redis_streams import RedisStreamError, RedisStreamPublisher, create_redis_client

pytestmark = pytest.mark.integration


class FailingPublisher:
    def publish(self, event):
        raise RedisStreamError("Redis unavailable")


def make_event(session: Session, *, payload: dict | None = None) -> tuple[uuid.UUID, uuid.UUID]:
    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    job_id = uuid.uuid4()
    event_id = uuid.uuid4()
    session.add(Tenant(id=tenant_id, name=f"dispatcher-{uuid.uuid4()}"))
    session.add(
        Document(
            id=document_id,
            tenant_id=tenant_id,
            name=f"dispatcher-{uuid.uuid4()}.pdf",
            desired_version=1,
        )
    )
    session.add(
        DocumentVersion(
            document_id=document_id,
            version=1,
            object_key=f"documents/{document_id}/versions/1/source.pdf",
            sha256="a" * 64,
        )
    )
    session.add(
        IngestionJob(
            id=job_id,
            tenant_id=tenant_id,
            document_id=document_id,
            version=1,
            status=JobStatus.PENDING,
        )
    )
    session.add(
        OutboxEvent(
            id=event_id,
            job_id=job_id,
            tenant_id=tenant_id,
            document_id=document_id,
            version=1,
            event_type="document_version_registered",
            payload=payload
            or {
                "job_id": str(job_id),
                "tenant_id": str(tenant_id),
                "document_id": str(document_id),
                "version": 1,
                "payload_schema_version": 1,
            },
        )
    )
    session.commit()
    return event_id, job_id


@pytest.fixture()
def dispatcher_resources(database_engine):
    stream = f"rag-lab-dispatch-it-{uuid.uuid4().hex}"
    config = Settings(
        redis_stream=stream,
        outbox_dispatch_batch_size=10,
        outbox_claim_lease_seconds=1,
        outbox_retry_backoff_seconds=0,
    )
    redis_client = create_redis_client(config)
    try:
        redis_client.ping()
    except Exception as exc:
        redis_client.close()
        pytest.fail(f"Redis is not reachable: {exc}")
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    publisher = RedisStreamPublisher(redis_client, config)
    with Session(database_engine) as session:
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
            .values(
                published_at=datetime.now(UTC),
                claim_token=None,
                claim_expires_at=None,
                claimed_at=None,
            )
        )
        session.commit()
    yield factory, config, redis_client, publisher
    redis_client.delete(stream)
    redis_client.close()


def test_dispatcher_publishes_and_acknowledges_event(database_engine, dispatcher_resources) -> None:
    factory, config, redis_client, publisher = dispatcher_resources
    with Session(database_engine) as session:
        event_id, job_id = make_event(session)

    report = OutboxDispatcher(
        session_factory=factory, publisher=publisher, config=config
    ).dispatch_once()

    assert report == report.__class__(claimed=1, published=1, failed=0)
    with Session(database_engine) as session:
        event = session.get(OutboxEvent, event_id)
        assert event is not None and event.published_at is not None
        assert event.claim_token is None
    messages = redis_client.xread({config.redis_stream: "0-0"})[0][1]
    fields = messages[-1][1]
    assert fields["event_id"] == str(event_id)
    assert fields["job_id"] == str(job_id)


def test_failed_publish_is_retryable(database_engine, dispatcher_resources) -> None:
    factory, config, _, publisher = dispatcher_resources
    with Session(database_engine) as session:
        event_id, _ = make_event(session)

    dispatcher = OutboxDispatcher(
        session_factory=factory, publisher=FailingPublisher(), config=config
    )
    assert dispatcher.dispatch_once().failed == 1
    with Session(database_engine) as session:
        event = session.get(OutboxEvent, event_id)
        assert event is not None
        assert event.published_at is None
        assert event.last_error == "Redis unavailable"
        assert event.claim_token is None

    assert (
        OutboxDispatcher(session_factory=factory, publisher=publisher, config=config)
        .dispatch_once()
        .published
        == 1
    )


def test_concurrent_dispatchers_claim_an_event_once(database_engine, dispatcher_resources) -> None:
    factory, config, _, publisher = dispatcher_resources
    with Session(database_engine) as session:
        event_id, _ = make_event(session)

    def claim():
        return OutboxDispatcher(
            session_factory=factory, publisher=publisher, config=config
        )._claim_events()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: claim(), range(2)))
    claimed_ids = [item.event_id for result in results for item in result]
    assert claimed_ids.count(event_id) == 1


def test_expired_claim_is_recovered(database_engine, dispatcher_resources) -> None:
    factory, config, _, publisher = dispatcher_resources
    with Session(database_engine) as session:
        event_id, _ = make_event(session)
    dispatcher = OutboxDispatcher(session_factory=factory, publisher=publisher, config=config)
    dispatcher._claim_events()[0]
    with Session(database_engine) as session:
        event = session.get(OutboxEvent, event_id)
        assert event is not None
        event.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert dispatcher.dispatch_once().published == 1


def test_publish_before_ack_can_duplicate_but_preserves_event_id(
    database_engine, dispatcher_resources
) -> None:
    factory, config, redis_client, publisher = dispatcher_resources
    with Session(database_engine) as session:
        event_id, _ = make_event(session)
    dispatcher = OutboxDispatcher(session_factory=factory, publisher=publisher, config=config)
    claimed = dispatcher._claim_events()[0]
    publisher.publish(claimed.event)
    with Session(database_engine) as session:
        event = session.get(OutboxEvent, event_id)
        assert event is not None
        event.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert dispatcher.dispatch_once().published == 1
    messages = redis_client.xread({config.redis_stream: "0-0"})[0][1]
    assert [fields["event_id"] for _, fields in messages[-2:]] == [str(event_id), str(event_id)]


def test_invalid_payload_is_recorded_as_failure(database_engine, dispatcher_resources) -> None:
    factory, config, _, publisher = dispatcher_resources
    with Session(database_engine) as session:
        event_id, _ = make_event(session, payload={"payload_schema_version": 1})

    report = OutboxDispatcher(
        session_factory=factory, publisher=publisher, config=config
    ).dispatch_once()
    assert report.failed == 1
    with Session(database_engine) as session:
        event = session.get(OutboxEvent, event_id)
        assert event is not None and "identity" in event.last_error
