"""Deterministic, real-service coverage for the asynchronous ingestion pipeline."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from tests.reliability_support import (
    BlockingQueryClient,
    DeterministicEmbeddingProvider,
    FailAfterAcknowledgment,
    FailBeforePublish,
    NonClosingClient,
    PartialUpsertQdrant,
    PublishThenRaise,
    coordinator_with_provider,
    make_pdf,
    wait_for_pending_idle,
)

from rag_lab import main as main_module
from rag_lab.config import Settings, settings
from rag_lab.db import get_session
from rag_lab.dispatcher import OutboxDispatcher
from rag_lab.models import (
    Document,
    DocumentVersion,
    IngestionJob,
    JobStatus,
    OutboxEvent,
    VersionStatus,
)
from rag_lab.redis_streams import (
    RedisStreamConsumer,
    RedisStreamPublisher,
    StreamEvent,
    create_redis_client,
)
from rag_lab.storage_clients import (
    create_minio_client,
    create_qdrant_client,
    ensure_minio_bucket,
)
from rag_lab.worker import IngestionWorker

pytestmark = [pytest.mark.integration]


@pytest.fixture()
def async_resources(database_engine, monkeypatch):
    bucket = f"rag-lab-reliability-{uuid.uuid4().hex}"
    collection = f"rag-lab-reliability-{uuid.uuid4().hex}"
    stream = f"rag-lab-reliability-{uuid.uuid4().hex}"
    group = f"group-{uuid.uuid4().hex}"
    config = Settings(
        minio_bucket=bucket,
        qdrant_collection=collection,
        redis_stream=stream,
        redis_consumer_group=group,
        redis_consumer_batch_size=10,
        redis_block_timeout_ms=100,
        redis_reclaim_idle_seconds=0.05,
        worker_job_lease_seconds=2,
        worker_lease_heartbeat_seconds=0.2,
        worker_max_attempts=2,
        worker_retry_base_seconds=0.1,
        worker_retry_max_seconds=0.2,
    )
    monkeypatch.setattr(settings, "minio_bucket", bucket)
    monkeypatch.setattr(settings, "qdrant_collection", collection)
    object_storage = create_minio_client(config)
    qdrant = create_qdrant_client(config)
    redis_client = create_redis_client(config)
    ensure_minio_bucket(object_storage, bucket)
    redis_client.ping()
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    with Session(database_engine) as session:
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
            .values(published_at=datetime.now(UTC), claim_token=None, claim_expires_at=None)
        )
        session.commit()

    def override_get_session():
        with Session(database_engine) as session:
            yield session

    provider = DeterministicEmbeddingProvider()
    monkeypatch.setattr(main_module, "create_embedding_provider", lambda: provider)
    monkeypatch.setattr(main_module, "create_qdrant_client", lambda: NonClosingClient(qdrant))
    main_module.app.dependency_overrides[get_session] = override_get_session
    with TestClient(main_module.app) as client:
        yield client, config, factory, object_storage, qdrant, redis_client
    main_module.app.dependency_overrides.clear()
    try:
        for item in object_storage.list_objects_v2(Bucket=bucket).get("Contents", []):
            object_storage.delete_object(Bucket=bucket, Key=item["Key"])
        object_storage.delete_bucket(Bucket=bucket)
    except Exception:
        pass
    try:
        qdrant.delete_collection(collection_name=collection)
    except Exception:
        pass
    redis_client.delete(stream)
    object_storage.close()
    qdrant.close()
    redis_client.close()


def make_worker(factory, config, object_storage, qdrant, *, consumer=None, coordinator=None):
    return IngestionWorker(
        redis_consumer=consumer or RedisStreamConsumer(create_redis_client(config), config),
        object_storage=object_storage,
        qdrant_client=qdrant,
        session_factory=factory,
        config=config,
        coordinator=coordinator or coordinator_with_provider(DeterministicEmbeddingProvider()),
    )


def dispatch(factory, config, redis_client):
    return OutboxDispatcher(
        session_factory=factory,
        publisher=RedisStreamPublisher(redis_client, config),
        config=config,
    ).dispatch_once()


def test_full_async_lifecycle_and_stale_vector_visibility(async_resources, database_engine):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    worker = make_worker(factory, config, object_storage, qdrant)

    first = client.post(
        "/api/v1/documents",
        files={"file": (f"first-{uuid.uuid4()}.pdf", make_pdf("first policy"), "application/pdf")},
    )
    assert first.status_code == 202
    first_payload = first.json()
    document_id = uuid.UUID(first_payload["document_id"])
    with Session(database_engine) as session:
        version = session.get(DocumentVersion, (document_id, 1))
        job = session.get(IngestionJob, uuid.UUID(first_payload["job_id"]))
        assert version is not None and version.status == VersionStatus.PENDING
        assert job is not None and job.status == JobStatus.PENDING
        assert session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job.id)) is not None
    assert object_storage.list_objects_v2(Bucket=config.minio_bucket)["KeyCount"] == 1
    assert dispatch(factory, config, redis_client).published == 1
    assert worker.run_once().completed == 1
    assert client.get(f"/api/v1/documents/{document_id}").json()["active_version"] == 1
    assert client.post("/api/v1/search", json={"query": "policy"}).json()["evidence"]

    second = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("second.pdf", make_pdf("second policy"), "application/pdf")},
    )
    assert second.status_code == 202
    assert client.get(f"/api/v1/documents/{document_id}").json()["active_version"] == 1
    assert dispatch(factory, config, redis_client).published == 1
    assert worker.run_once().completed == 1
    assert client.get(f"/api/v1/documents/{document_id}").json()["active_version"] == 2
    search = client.post("/api/v1/search", json={"query": "policy"}).json()["evidence"]
    assert {item["version"] for item in search} == {2}
    records, _ = qdrant.scroll(
        collection_name=config.qdrant_collection, limit=100, with_payload=True
    )
    assert {record.payload["version"] for record in records} == {1, 2}


def test_duplicate_event_delivery_has_one_logical_outcome(async_resources, database_engine):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    worker = make_worker(factory, config, object_storage, qdrant)
    response = client.post(
        "/api/v1/documents",
        files={"file": (f"duplicate-{uuid.uuid4()}.pdf", make_pdf("duplicate"), "application/pdf")},
    )
    document_id = uuid.UUID(response.json()["document_id"])
    assert dispatch(factory, config, redis_client).published == 1
    assert worker.run_once().completed == 1
    with Session(database_engine) as session:
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.document_id == document_id))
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
    RedisStreamPublisher(redis_client, config).publish(stream_event)
    assert worker.run_once().acknowledged == 1
    with Session(database_engine) as session:
        job = session.scalar(select(IngestionJob).where(IngestionJob.document_id == document_id))
        assert job is not None and job.attempts == 1 and job.status == JobStatus.COMPLETED
    assert qdrant.count(config.qdrant_collection, exact=True).count == 1


def test_outbox_survives_delivery_failures_after_database_commit(async_resources, database_engine):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    response = client.post(
        "/api/v1/documents",
        files={
            "file": (
                f"outbox-recovery-{uuid.uuid4()}.pdf",
                make_pdf("outbox recovery"),
                "application/pdf",
            )
        },
    )
    job_id = uuid.UUID(response.json()["job_id"])
    real_publisher = RedisStreamPublisher(redis_client, config)

    before_xadd = OutboxDispatcher(
        session_factory=factory,
        publisher=FailBeforePublish(real_publisher),
        config=config,
    )
    assert before_xadd.dispatch_once().failed == 1
    with Session(database_engine) as session:
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None and event.published_at is None
        event.next_attempt_at = datetime.now(UTC)
        session.commit()

    after_xadd = OutboxDispatcher(
        session_factory=factory,
        publisher=PublishThenRaise(real_publisher),
        config=config,
    )
    assert after_xadd.dispatch_once().failed == 1
    with Session(database_engine) as session:
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None and event.published_at is None
        event.next_attempt_at = datetime.now(UTC)
        session.commit()
    assert (
        OutboxDispatcher(session_factory=factory, publisher=real_publisher, config=config)
        .dispatch_once()
        .published
        == 1
    )

    worker = make_worker(factory, config, object_storage, qdrant)
    report = worker.run_once()
    assert report.completed == 1
    with Session(database_engine) as session:
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None and event.attempts == 3 and event.published_at is not None
    assert qdrant.count(config.qdrant_collection, exact=True).count == 1


def test_publish_then_ack_failure_is_recoverable(async_resources, database_engine):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    response = client.post(
        "/api/v1/documents",
        files={"file": (f"ack-crash-{uuid.uuid4()}.pdf", make_pdf("ack crash"), "application/pdf")},
    )
    job_id = uuid.UUID(response.json()["job_id"])
    event_id = None
    with Session(database_engine) as session:
        event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        event_id = event.id
    assert dispatch(factory, config, redis_client).published == 1
    failing_consumer = FailAfterAcknowledgment(RedisStreamConsumer(redis_client, config))
    failing_worker = make_worker(factory, config, object_storage, qdrant, consumer=failing_consumer)
    with pytest.raises(RuntimeError, match="before Redis XACK"):
        failing_worker.run_once()
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        assert job is not None and job.status == JobStatus.COMPLETED
    wait_for_pending_idle(redis_client, config.redis_stream, config.redis_consumer_group, 50)
    recovered = make_worker(factory, config, object_storage, qdrant)
    assert recovered.run_once().acknowledged == 1
    assert redis_client.xpending(config.redis_stream, config.redis_consumer_group)["pending"] == 0
    assert event_id is not None


def test_partial_worker_indexing_recovers_without_activation(async_resources, database_engine):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    response = client.post(
        "/api/v1/documents",
        files={"file": (f"partial-{uuid.uuid4()}.pdf", make_pdf("partial"), "application/pdf")},
    )
    job_id = uuid.UUID(response.json()["job_id"])
    document_id = uuid.UUID(response.json()["document_id"])
    assert dispatch(factory, config, redis_client).published == 1
    failing_qdrant = PartialUpsertQdrant(qdrant)
    failing_worker = make_worker(factory, config, object_storage, failing_qdrant)
    assert failing_worker.run_once().failed == 1
    with Session(database_engine) as session:
        job = session.get(IngestionJob, job_id)
        document = session.get(Document, document_id)
        assert job is not None and job.status == JobStatus.RETRY_PENDING
        assert document is not None and document.active_version is None
        job.next_attempt_at = datetime.now(UTC)
        session.commit()
    wait_for_pending_idle(redis_client, config.redis_stream, config.redis_consumer_group, 50)
    assert make_worker(factory, config, object_storage, qdrant).run_once().completed == 1
    with Session(database_engine) as session:
        version = session.get(DocumentVersion, (document_id, 1))
        assert version is not None and version.status == VersionStatus.ACTIVE
    assert qdrant.count(config.qdrant_collection, exact=True).count == 1


def test_out_of_order_completion_cannot_publish_older_version(async_resources, database_engine):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    first = client.post(
        "/api/v1/documents",
        files={"file": (f"v1-{uuid.uuid4()}.pdf", make_pdf("version one"), "application/pdf")},
    )
    document_id = uuid.UUID(first.json()["document_id"])
    second = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("v2.pdf", make_pdf("version two"), "application/pdf")},
    )
    assert second.status_code == 202
    assert dispatch(factory, config, redis_client).published == 2
    consumer = RedisStreamConsumer(redis_client, config)
    consumer.ensure_group()
    messages = consumer.read("ordered-test", count=2, block_ms=100)
    assert len(messages) == 2
    worker = make_worker(factory, config, object_storage, qdrant, consumer=consumer)
    assert worker.process_message(*messages[1]) == "completed"
    assert worker.process_message(*messages[0]) == "failed"
    with Session(database_engine) as session:
        document = session.get(Document, document_id)
        assert document is not None and document.active_version == 2
        old_job = session.scalar(
            select(IngestionJob).where(
                IngestionJob.document_id == document_id,
                IngestionJob.version == 1,
            )
        )
        assert old_job is not None and old_job.status == JobStatus.FAILED
    search = client.post("/api/v1/search", json={"query": "version"}).json()["evidence"]
    assert {item["version"] for item in search} == {2}


def test_reconciler_and_retrieval_share_deletion_boundary(
    async_resources, database_engine, monkeypatch
):
    client, config, factory, object_storage, qdrant, redis_client = async_resources
    response = client.post(
        "/api/v1/documents",
        files={
            "file": (
                f"delete-{uuid.uuid4()}.pdf",
                make_pdf("deletion boundary"),
                "application/pdf",
            )
        },
    )
    document_id = uuid.UUID(response.json()["document_id"])
    assert dispatch(factory, config, redis_client).published == 1
    assert make_worker(factory, config, object_storage, qdrant).run_once().completed == 1
    started = Event()
    release = Event()
    monkeypatch.setattr(
        main_module,
        "create_qdrant_client",
        lambda: NonClosingClient(BlockingQueryClient(qdrant, started, release)),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        search_future = executor.submit(client.post, "/api/v1/search", json={"query": "deletion"})
        assert started.wait(5)
        with Session(database_engine) as session:
            document = session.get(Document, document_id)
            assert document is not None
            document.deleted_at = datetime.now(UTC)
            session.commit()
        release.set()
        result = search_future.result()
    assert result.status_code == 200
    assert result.json()["evidence"] == []
