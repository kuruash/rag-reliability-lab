import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings
from rag_lab.dispatcher import OutboxDispatcher
from rag_lab.documents import delete_document
from rag_lab.ingestion.coordinator import IngestionResult
from rag_lab.models import (
    Document,
    DocumentVersion,
    IngestionJob,
    JobStatus,
    OutboxEvent,
    Tenant,
    VersionStatus,
)
from rag_lab.publication import PublicationError, publish_version
from rag_lab.redis_streams import (
    RedisStreamConsumer,
    RedisStreamPublisher,
    StreamEvent,
    create_redis_client,
)
from rag_lab.worker import IngestionWorker

pytestmark = pytest.mark.integration


def make_event(session: Session) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    job_id = uuid.uuid4()
    event_id = uuid.uuid4()
    session.add(Tenant(id=tenant_id, name=f"worker-{uuid.uuid4()}"))
    session.add(
        Document(
            id=document_id,
            tenant_id=tenant_id,
            name=f"worker-{uuid.uuid4()}.pdf",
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
            payload={
                "job_id": str(job_id),
                "tenant_id": str(tenant_id),
                "document_id": str(document_id),
                "version": 1,
                "payload_schema_version": 1,
            },
        )
    )
    session.commit()
    return event_id, job_id, document_id


@pytest.fixture()
def worker_resources(database_engine):
    stream = f"rag-lab-worker-it-{uuid.uuid4().hex}"
    config = Settings(
        redis_stream=stream,
        redis_consumer_group=f"group-{uuid.uuid4().hex}",
        redis_consumer_batch_size=5,
        redis_block_timeout_ms=100,
        redis_reclaim_idle_seconds=0.1,
        worker_job_lease_seconds=1,
        worker_lease_heartbeat_seconds=0.1,
        worker_max_attempts=2,
    )
    redis_client = create_redis_client(config)
    try:
        redis_client.ping()
    except Exception as exc:
        redis_client.close()
        pytest.fail(f"Redis is not reachable: {exc}")
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    with Session(database_engine) as session:
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
            .values(published_at=datetime.now(UTC), claim_token=None, claim_expires_at=None)
        )
        session.commit()
    yield factory, config, redis_client
    redis_client.delete(stream)
    redis_client.close()


def test_dispatcher_event_is_consumed_and_completed(database_engine, worker_resources) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        event_id, job_id, document_id = make_event(session)

    publisher = RedisStreamPublisher(redis_client, config)
    assert (
        OutboxDispatcher(session_factory=factory, publisher=publisher, config=config)
        .dispatch_once()
        .published
        == 1
    )
    calls: list[uuid.UUID] = []

    def coordinator(**kwargs):
        calls.append(kwargs["job_claim_token"])
        with kwargs["session"].begin():
            document = kwargs["session"].get(Document, document_id)
            version = kwargs["session"].get(DocumentVersion, (document_id, 1))
            version.status = VersionStatus.ACTIVE
            document.active_version = 1
        return IngestionResult(document_id, 1, 1, "a" * 64, VersionStatus.ACTIVE)

    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=coordinator,
    )
    report = worker.run_once()
    assert report.completed == 1
    assert report.acknowledged == 1
    assert len(calls) == 1
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        document = session.get(Document, document_id)
        assert job is not None and job.status == JobStatus.COMPLETED
        assert document is not None and document.active_version == 1


def test_completed_duplicate_is_acknowledged_without_reprocessing(
    database_engine, worker_resources
) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, document_id = make_event(session)
        session.execute(
            update(IngestionJob)
            .where(IngestionJob.id == job_id)
            .values(status=JobStatus.COMPLETED, completed_at=datetime.now(UTC))
        )
        session.commit()
        job = session.get(IngestionJob, job_id)
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert job is not None and event is not None
        fields = {
            "event_id": str(event.id),
            "job_id": str(job.id),
            "tenant_id": str(job.tenant_id),
            "document_id": str(document_id),
            "version": "1",
            "event_type": event.event_type,
            "payload_schema_version": "1",
            "payload": json.dumps(event.payload),
        }
    message_id = redis_client.xadd(config.redis_stream, fields)
    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=lambda **_: pytest.fail("completed jobs must not be reprocessed"),
    )
    assert worker.run_once().acknowledged == 1
    assert redis_client.xpending(config.redis_stream, config.redis_consumer_group)["pending"] == 0
    assert message_id


def test_forged_redis_tenant_cannot_authorize_a_job(database_engine, worker_resources) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        event_id, job_id, document_id = make_event(session)
        event = session.get(OutboxEvent, event_id)
        job = session.get(IngestionJob, job_id)
        assert event is not None and job is not None
        forged_tenant = uuid.uuid4()
        payload = dict(event.payload)
        payload["tenant_id"] = str(forged_tenant)
        fields = {
            "event_id": str(event.id),
            "job_id": str(event.job_id),
            "tenant_id": str(forged_tenant),
            "document_id": str(document_id),
            "version": "1",
            "event_type": event.event_type,
            "payload_schema_version": "1",
            "payload": json.dumps(payload),
        }
    redis_client.xadd(config.redis_stream, fields)
    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=lambda **_: pytest.fail("forged tenant events must not be processed"),
    )

    report = worker.run_once()

    assert report.rejected == 1
    assert redis_client.xpending(config.redis_stream, config.redis_consumer_group)["pending"] == 0

    fields["event_id"] = str(uuid.uuid4())
    fields["tenant_id"] = str(job.tenant_id)
    payload["tenant_id"] = str(job.tenant_id)
    fields["payload"] = json.dumps(payload)
    redis_client.xadd(config.redis_stream, fields)
    assert worker.run_once().rejected == 1
    assert redis_client.xpending(config.redis_stream, config.redis_consumer_group)["pending"] == 0
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        rejected = session.get(OutboxEvent, event_id)
        assert job is not None and job.status == JobStatus.PENDING
        assert rejected is not None and rejected.rejected_at is not None


@pytest.mark.parametrize("field", ["event_id", "job_id", "document_id", "version", "event_type"])
def test_forged_stream_identity_is_rejected(database_engine, worker_resources, field: str) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        event_id, job_id, document_id = make_event(session)
        event = session.get(OutboxEvent, event_id)
        assert event is not None
        fields = {
            "event_id": str(event.id),
            "job_id": str(event.job_id),
            "tenant_id": str(event.tenant_id),
            "document_id": str(event.document_id),
            "version": "1",
            "event_type": event.event_type,
            "payload_schema_version": "1",
            "payload": json.dumps(event.payload),
        }
        payload = dict(event.payload)

    if field == "event_id":
        fields[field] = str(uuid.uuid4())
    elif field == "job_id":
        fields[field] = str(uuid.uuid4())
        payload[field] = fields[field]
    elif field == "document_id":
        fields[field] = str(uuid.uuid4())
        payload[field] = fields[field]
    elif field == "version":
        fields[field] = "2"
        payload[field] = 2
    else:
        fields[field] = "unsupported_event"
    fields["payload"] = json.dumps(payload)
    redis_client.xadd(config.redis_stream, fields)

    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=lambda **_: pytest.fail("forged stream events must not be processed"),
    )

    report = worker.run_once()

    assert report.rejected == 1
    assert report.acknowledged == 1
    assert job_id and document_id


def test_expired_job_lease_is_recovered(database_engine, worker_resources) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, _ = make_event(session)
        session.execute(
            update(IngestionJob)
            .where(IngestionJob.id == job_id)
            .values(
                status=JobStatus.PROCESSING,
                claim_token=uuid.uuid4(),
                claim_expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        fields = {
            "event_id": str(event.id),
            "job_id": str(event.job_id),
            "tenant_id": str(event.tenant_id),
            "document_id": str(event.document_id),
            "version": "1",
            "event_type": event.event_type,
            "payload_schema_version": "1",
            "payload": json.dumps(event.payload),
        }
        session.commit()
    redis_client.xadd(config.redis_stream, fields)
    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=lambda **_: IngestionResult(
            fields["document_id"], 1, 1, "a" * 64, VersionStatus.ACTIVE
        ),
    )
    assert worker.run_once().deferred == 0


def test_two_workers_cannot_claim_the_same_job(database_engine, worker_resources) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, document_id = make_event(session)
        job = session.get(IngestionJob, job_id)
        assert job is not None
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        stream_event = StreamEvent(
            event_id=event.id,
            job_id=job.id,
            tenant_id=job.tenant_id,
            document_id=document_id,
            version=1,
            event_type=event.event_type,
            payload_schema_version=1,
            payload=event.payload,
        )
    workers = [
        IngestionWorker(
            redis_consumer=RedisStreamConsumer(redis_client, config),
            object_storage=None,
            qdrant_client=None,
            session_factory=factory,
            config=config,
            worker_id=f"worker-{index}",
        )
        for index in range(2)
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(lambda worker: worker._claim(stream_event), workers))
    assert sum(claim is not None and claim is not False for claim in claims) == 1
    assert sum(claim is None for claim in claims) == 1


def test_temporary_failure_leaves_message_pending(database_engine, worker_resources) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, _ = make_event(session)
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        fields = {
            "event_id": str(event.id),
            "job_id": str(event.job_id),
            "tenant_id": str(event.tenant_id),
            "document_id": str(event.document_id),
            "version": "1",
            "event_type": event.event_type,
            "payload_schema_version": "1",
            "payload": json.dumps(event.payload),
        }
        session.commit()
    redis_client.xadd(config.redis_stream, fields)

    def failing_coordinator(**_):
        raise RuntimeError("temporary Qdrant failure")

    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=failing_coordinator,
    )
    report = worker.run_once()
    assert report.failed == 1
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        assert job is not None and job.status == JobStatus.RETRY_PENDING
    assert redis_client.xpending(config.redis_stream, config.redis_consumer_group)["pending"] == 1


def test_long_running_job_is_kept_owned_by_heartbeat(database_engine, worker_resources) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, _ = make_event(session)
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        fields = {
            "event_id": str(event.id),
            "job_id": str(event.job_id),
            "tenant_id": str(event.tenant_id),
            "document_id": str(event.document_id),
            "version": "1",
            "event_type": event.event_type,
            "payload_schema_version": "1",
            "payload": json.dumps(event.payload),
        }
        session.commit()
    redis_client.xadd(config.redis_stream, fields)

    def slow_coordinator(**_):
        time.sleep(1.3)
        return IngestionResult(
            uuid.UUID(fields["document_id"]), 1, 1, "a" * 64, VersionStatus.ACTIVE
        )

    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=slow_coordinator,
    )
    assert worker.run_once().completed == 1
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        assert job is not None and job.status == JobStatus.COMPLETED


def test_heartbeat_rejects_a_claim_owned_by_another_worker(
    database_engine, worker_resources
) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, document_id = make_event(session)
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        stream_event = StreamEvent(
            event_id=event.id,
            job_id=job_id,
            tenant_id=event.tenant_id,
            document_id=document_id,
            version=1,
            event_type=event.event_type,
            payload_schema_version=1,
            payload=event.payload,
        )
    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
    )
    claim = worker._claim(stream_event)
    assert claim is not None and claim is not False
    with Session(database_engine) as session:
        session.execute(
            update(IngestionJob).where(IngestionJob.id == job_id).values(claim_token=uuid.uuid4())
        )
        session.commit()
    assert not worker._renew(claim)


def test_stale_worker_cannot_publish_after_claim_replacement(
    database_engine, worker_resources
) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        _, job_id, document_id = make_event(session)
        version = session.get(DocumentVersion, (document_id, 1))
        job = session.get(IngestionJob, job_id)
        assert version is not None and job is not None
        version.status = VersionStatus.INDEXED
        job.status = JobStatus.PROCESSING
        job.claim_token = uuid.uuid4()
        job.claim_expires_at = datetime.now(UTC) + timedelta(seconds=30)
        stale_token = uuid.uuid4()
        tenant_id = job.tenant_id
        session.commit()

        with pytest.raises(PublicationError, match="no longer owns"):
            publish_version(
                session,
                document_id,
                1,
                tenant_id=tenant_id,
                index_config_hash="a" * 64,
                job_id=job_id,
                job_claim_token=stale_token,
            )
        session.rollback()
        document = session.get(Document, document_id)
        assert document is not None and document.active_version is None


def test_deleted_document_event_is_canceled_and_acknowledged(
    database_engine, worker_resources
) -> None:
    factory, config, redis_client = worker_resources
    with Session(database_engine) as session:
        event_id, job_id, document_id = make_event(session)
        event = session.get(OutboxEvent, event_id)
        document = session.get(Document, document_id)
        assert event is not None and document is not None
        document.deleted_at = datetime.now(UTC)
        session.commit()
        stream_event = StreamEvent(
            event_id=event.id,
            job_id=event.job_id,
            tenant_id=event.tenant_id,
            document_id=event.document_id,
            version=event.version,
            event_type=event.event_type,
            payload_schema_version=1,
            payload=event.payload,
        )
    RedisStreamPublisher(redis_client, config).publish(stream_event)

    def must_not_run(**_):
        raise AssertionError("deleted document reached the ingestion coordinator")

    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=must_not_run,
    )
    report = worker.run_once()

    assert report.acknowledged == 1
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        assert job is not None and job.status == JobStatus.CANCELED


def test_deletion_during_processing_fences_completion_and_later_acknowledges(
    database_engine, worker_resources
) -> None:
    factory, config, redis_client = worker_resources
    started = threading.Event()
    release = threading.Event()
    with Session(database_engine) as session:
        event_id, job_id, document_id = make_event(session)
        event = session.get(OutboxEvent, event_id)
        assert event is not None
        stream_event = StreamEvent(
            event_id=event.id,
            job_id=event.job_id,
            tenant_id=event.tenant_id,
            document_id=event.document_id,
            version=event.version,
            event_type=event.event_type,
            payload_schema_version=1,
            payload=event.payload,
        )
        tenant_id = event.tenant_id
    RedisStreamPublisher(redis_client, config).publish(stream_event)

    def blocked_coordinator(**_):
        started.set()
        assert release.wait(5)
        return IngestionResult(document_id, 1, 1, "a" * 64, VersionStatus.ACTIVE)

    worker = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=blocked_coordinator,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(worker.run_once)
        assert started.wait(5)
        with Session(database_engine) as session:
            assert delete_document(document_id=document_id, tenant_id=tenant_id, session=session)
        release.set()
        report = future.result()

    assert report.deferred == 1
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        assert job is not None and job.status == JobStatus.CANCELED

    config.redis_reclaim_idle_seconds = 0
    recovery = IngestionWorker(
        redis_consumer=RedisStreamConsumer(redis_client, config),
        object_storage=None,
        qdrant_client=None,
        session_factory=factory,
        config=config,
        coordinator=blocked_coordinator,
    ).run_once()
    assert recovery.acknowledged == 1
