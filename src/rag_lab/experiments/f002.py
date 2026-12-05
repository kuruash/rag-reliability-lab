"""F-002 duplicate-delivery executor using the real ingestion components."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from io import BytesIO
from typing import Any

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings
from rag_lab.documents import store_document_upload
from rag_lab.experiments.runner import ExperimentContext, ObservationDraft, ScenarioResult
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import IngestionJob, JobStatus, OutboxEvent, Tenant
from rag_lab.redis_streams import RedisStreamConsumer, RedisStreamPublisher, StreamEvent
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket
from rag_lab.worker import IngestionWorker


class LocalDeterministicEmbeddingProvider:
    """Fixed local vectors so F-002 never invokes a paid embedding provider."""

    model_identifier = "phase5-local-deterministic"
    model_revision = "phase5-local-deterministic-v1"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


def _make_pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class F002DuplicateDeliveryExecutor:
    """Inject duplicate delivery after the first real worker completion."""

    def __init__(
        self,
        *,
        environment_settings: Settings,
        session_factory: Callable[[], Session],
    ) -> None:
        self._settings = environment_settings
        self._session_factory = session_factory
        self._resources: dict[uuid.UUID, list[Any]] = {}

    def execute(self, context: ExperimentContext) -> ScenarioResult:
        resource_ids = context.resource_isolation
        config = self._settings.model_copy(
            update={
                "minio_bucket": resource_ids["bucket"],
                "qdrant_collection": resource_ids["collection"],
                "redis_stream": resource_ids["stream"],
                "redis_consumer_group": resource_ids["consumer_group"],
                "worker_job_lease_seconds": 2.0,
                "worker_lease_heartbeat_seconds": 0.2,
                "redis_block_timeout_ms": 100,
                "redis_reclaim_idle_seconds": 0.05,
                "embedding_model": LocalDeterministicEmbeddingProvider.model_identifier,
                "embedding_model_revision": LocalDeterministicEmbeddingProvider.model_revision,
            }
        )
        object_storage = create_minio_client(config)
        resources: list[Any] = [object_storage]
        self._resources[context.run_id] = resources
        qdrant = create_qdrant_client(config)
        resources.append(qdrant)
        from rag_lab.redis_streams import create_redis_client

        redis_client = create_redis_client(config)
        resources.append(redis_client)
        ensure_minio_bucket(object_storage, config.minio_bucket)
        redis_client.ping()

        tenant_id = uuid.uuid4()
        with self._session_factory() as session, session.begin():
            session.add(Tenant(id=tenant_id, name=f"experiment-{context.run_id}"))

        with self._session_factory() as session:
            stored = store_document_upload(
                content=_make_pdf(str(context.configuration.get("document_text", "F-002"))),
                filename=f"{context.run_id}.pdf",
                content_type="application/pdf",
                tenant_id=tenant_id,
                session=session,
                object_storage=object_storage,
                config=config,
            )

        factory = sessionmaker(bind=session_bind(self._session_factory), expire_on_commit=False)
        with self._session_factory() as session:
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == stored.job_id))
            if event is None:
                raise RuntimeError("F-002 could not load its durable outbox event")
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
        with self._session_factory() as session, session.begin():
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == stored.job_id))
            if event is None:
                raise RuntimeError("F-002 outbox event disappeared before acknowledgment")
            event.published_at = datetime.now(UTC)
        worker = IngestionWorker(
            redis_consumer=RedisStreamConsumer(redis_client, config),
            object_storage=object_storage,
            qdrant_client=qdrant,
            session_factory=factory,
            config=config,
            coordinator=lambda **kwargs: ingest_document_version(
                **kwargs,
                embedding_provider=LocalDeterministicEmbeddingProvider(),
            ),
        )
        first_report = worker.run_once()
        with self._session_factory() as session:
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == stored.job_id))
            job = session.get(IngestionJob, stored.job_id)
            if event is None or job is None:
                raise RuntimeError("F-002 could not load the durable event and job")
            duplicate = StreamEvent(
                event_id=event.id,
                job_id=event.job_id,
                tenant_id=event.tenant_id,
                document_id=event.document_id,
                version=event.version,
                event_type=event.event_type,
                payload_schema_version=1,
                payload=event.payload,
            )
            attempts = job.attempts
        RedisStreamPublisher(redis_client, config).publish(duplicate)
        duplicate_report = worker.run_once()
        point_count = qdrant.count(config.qdrant_collection, exact=True).count
        with self._session_factory() as session:
            job = session.get(IngestionJob, stored.job_id)
            final_status = job.status if job is not None else None
            final_attempts = job.attempts if job is not None else None

        invariant_holds = point_count == 1 and final_status == JobStatus.COMPLETED
        return ScenarioResult(
            passed=(
                first_report.completed == 1
                and duplicate_report.acknowledged == 1
                and attempts == 1
                and final_attempts == 1
                and invariant_holds
            ),
            observations=(
                ObservationDraft(
                    "duplicate_delivery",
                    True,
                    "fault_injection",
                    detail={
                        "delivery_count": 2,
                        "same_event": True,
                        "event_id": str(stream_event.event_id),
                        "job_id": str(stream_event.job_id),
                    },
                ),
                ObservationDraft(
                    "logical_chunk_count",
                    point_count,
                    "verification",
                    invariant_id="INV-03",
                ),
                ObservationDraft(
                    "invariant_passed",
                    invariant_holds,
                    "verification",
                    invariant_id="INV-03",
                    detail={"job_status": str(final_status), "job_attempts": final_attempts},
                ),
            ),
        )

    def cleanup(self, context: ExperimentContext) -> tuple[str, ...]:
        resources = self._resources.pop(context.run_id, None)
        if resources is None:
            return ()
        object_storage = resources[0]
        qdrant = resources[1] if len(resources) > 1 else None
        redis_client = resources[2] if len(resources) > 2 else None
        failures: list[str] = []
        try:
            bucket = context.resource_isolation["bucket"]
            for item in object_storage.list_objects_v2(Bucket=bucket).get("Contents", []):
                object_storage.delete_object(Bucket=bucket, Key=item["Key"])
            object_storage.delete_bucket(Bucket=bucket)
        except Exception as exc:
            failures.append(f"MinIO resource cleanup: {type(exc).__name__}: {exc}")
        if qdrant is not None:
            try:
                qdrant.delete_collection(collection_name=context.resource_isolation["collection"])
            except Exception as exc:
                failures.append(f"Qdrant resource cleanup: {type(exc).__name__}: {exc}")
        if redis_client is not None:
            try:
                redis_client.delete(context.resource_isolation["stream"])
            except Exception as exc:
                failures.append(f"Redis resource cleanup: {type(exc).__name__}: {exc}")
        clients = [("MinIO", object_storage)]
        if qdrant is not None:
            clients.append(("Qdrant", qdrant))
        if redis_client is not None:
            clients.append(("Redis", redis_client))
        for name, client in clients:
            try:
                client.close()
            except Exception as exc:
                failures.append(f"{name} client close: {type(exc).__name__}: {exc}")
        return tuple(failures)


def session_bind(session_factory: Callable[[], Session]) -> Any:
    """Obtain the configured bind without creating a long-lived session."""

    with session_factory() as session:
        return session.get_bind()
