"""F-003 out-of-order version completion executor."""

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import BytesIO
from threading import Event, Lock
from typing import Any
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings
from rag_lab.documents import store_document_replacement, store_document_upload
from rag_lab.experiments.runner import ExperimentContext, ObservationDraft, ScenarioResult
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion import coordinator as coordinator_module
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import Document, IngestionJob, JobStatus, OutboxEvent, Tenant
from rag_lab.publication import PublicationError
from rag_lab.redis_streams import (
    RedisStreamConsumer,
    RedisStreamPublisher,
    StreamEvent,
    create_redis_client,
)
from rag_lab.retrieval import search_evidence
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket
from rag_lab.worker import IngestionWorker


class LocalDeterministicEmbeddingProvider:
    """Fixed local vectors so F-003 never calls an external embedding provider."""

    model_identifier = "phase5-local-deterministic"
    model_revision = "phase5-local-deterministic-v1"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


FAULT_BOUNDARY = "pause_version_1_before_publication"
WAIT_TIMEOUT_SECONDS = 30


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


def evaluate_f003(
    *,
    completion_order: tuple[int, ...],
    version_1_publication_attempted: bool,
    version_1_publication_rejected: bool,
    final_active_version: int | None,
    version_1_job_status: JobStatus | None,
    version_2_job_status: JobStatus | None,
    retrieved_versions: set[int],
) -> bool:
    """Evaluate F-003's durable and retrieval assertions."""

    return (
        completion_order == (2, 1)
        and version_1_publication_attempted
        and version_1_publication_rejected
        and final_active_version == 2
        and version_1_job_status == JobStatus.FAILED
        and version_2_job_status == JobStatus.COMPLETED
        and retrieved_versions == {2}
    )


class F003OutOfOrderCompletionExecutor:
    """Run F-003 with real workers and a deterministic pre-publication gate."""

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
                "redis_consumer_batch_size": 2,
                "redis_block_timeout_ms": 100,
                "worker_job_lease_seconds": 2.0,
                "worker_lease_heartbeat_seconds": 0.2,
                "worker_max_attempts": 2,
                "embedding_model": LocalDeterministicEmbeddingProvider.model_identifier,
                "embedding_model_revision": LocalDeterministicEmbeddingProvider.model_revision,
            }
        )
        index_config = IndexConfiguration.from_settings(config)
        object_storage = create_minio_client(config)
        qdrant = create_qdrant_client(config)
        cleanup_redis = create_redis_client(config)
        cleanup_redis.ping()
        self._resources[context.run_id] = [object_storage, qdrant, cleanup_redis]
        ensure_minio_bucket(object_storage, config.minio_bucket)
        redis_clients: list[Any] = []
        try:
            tenant_id, document_id, job_ids = self._create_versions(
                context=context,
                object_storage=object_storage,
                config=config,
            )
            self._publish_events(job_ids=job_ids, config=config)
            messages = self._read_messages(config=config)
            messages_by_version = {
                int(fields["version"]): (message_id, fields) for message_id, fields in messages
            }
            if set(messages_by_version) != {1, 2}:
                raise RuntimeError("F-003 did not receive exactly one event for each version")

            provider = LocalDeterministicEmbeddingProvider()
            publication_attempted = Event()
            publication_rejected = Event()
            release_version_1 = Event()
            real_publish = coordinator_module.publish_version

            def gated_publish(
                session: Session, published_document_id: uuid.UUID, version: int, **kwargs: Any
            ) -> None:
                if published_document_id == document_id and version == 1:
                    publication_attempted.set()
                    if not release_version_1.wait(WAIT_TIMEOUT_SECONDS):
                        raise TimeoutError("F-003 version-1 publication gate timed out")
                try:
                    real_publish(session, published_document_id, version, **kwargs)
                except PublicationError:
                    if published_document_id == document_id and version == 1:
                        publication_rejected.set()
                    raise

            completion_order: list[int] = []
            completion_lock = Lock()

            def process(worker: IngestionWorker, version: int) -> str:
                outcome = worker.process_message(*messages_by_version[version])
                with completion_lock:
                    completion_order.append(version)
                return outcome

            with patch("rag_lab.ingestion.coordinator.publish_version", gated_publish):
                workers = [self._make_worker(config, object_storage, qdrant, redis_clients)]
                workers.append(self._make_worker(config, object_storage, qdrant, redis_clients))
                with ThreadPoolExecutor(max_workers=2) as pool:
                    version_1_future = pool.submit(process, workers[0], 1)
                    if not publication_attempted.wait(WAIT_TIMEOUT_SECONDS):
                        raise RuntimeError("F-003 version-1 worker did not reach publication gate")
                    version_2_future = pool.submit(process, workers[1], 2)
                    try:
                        version_2_outcome = version_2_future.result(timeout=WAIT_TIMEOUT_SECONDS)
                        active_while_version_1_paused = self._active_version(document_id)
                    finally:
                        release_version_1.set()
                    version_1_outcome = version_1_future.result(timeout=WAIT_TIMEOUT_SECONDS)

            final_active_version, version_1_status, version_2_status = self._job_state(
                document_id=document_id,
                version_1_job_id=job_ids[0],
                version_2_job_id=job_ids[1],
            )
            with self._session_factory() as session:
                search_result = search_evidence(
                    session=session,
                    qdrant_client=qdrant,
                    query="version document",
                    tenant_id=tenant_id,
                    provider=provider,
                    config=index_config,
                    top_k=5,
                    overfetch_factor=3,
                    max_top_k=10,
                    max_candidates=20,
                    consistency_retries=1,
                )
            retrieved_versions = {evidence.version for evidence in search_result.evidence}
            invariant_holds = evaluate_f003(
                completion_order=tuple(completion_order),
                version_1_publication_attempted=publication_attempted.is_set(),
                version_1_publication_rejected=publication_rejected.is_set(),
                final_active_version=final_active_version,
                version_1_job_status=version_1_status,
                version_2_job_status=version_2_status,
                retrieved_versions=retrieved_versions,
            )
            return ScenarioResult(
                passed=invariant_holds,
                observations=(
                    ObservationDraft(
                        "out_of_order_completion",
                        list(completion_order),
                        "fault_injection",
                        detail={"category": "injected_fault", "boundary": FAULT_BOUNDARY},
                    ),
                    ObservationDraft(
                        "version_1_publication_attempted",
                        publication_attempted.is_set(),
                        "fault_injection",
                        detail={"category": "system_outcome", "version": 1},
                    ),
                    ObservationDraft(
                        "version_1_publication_rejected",
                        publication_rejected.is_set(),
                        "verification",
                        detail={"category": "system_outcome", "version": 1},
                    ),
                    ObservationDraft(
                        "active_version_while_version_1_paused",
                        active_while_version_1_paused,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "active_version_final",
                        final_active_version,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "version_1_worker_outcome",
                        version_1_outcome,
                        "recovery",
                        detail={
                            "category": "recovery_outcome",
                            "job_status": str(version_1_status),
                        },
                    ),
                    ObservationDraft(
                        "version_2_worker_outcome",
                        version_2_outcome,
                        "verification",
                        detail={"category": "system_outcome", "job_status": str(version_2_status)},
                    ),
                    ObservationDraft(
                        "retrieved_evidence_versions",
                        sorted(retrieved_versions),
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "evidence_count": len(search_result.evidence),
                        },
                    ),
                    ObservationDraft(
                        "invariant_passed",
                        invariant_holds,
                        "verification",
                        invariant_id="INV-01",
                        detail={
                            "final_active_version": final_active_version,
                            "retrieved_versions": sorted(retrieved_versions),
                        },
                    ),
                ),
            )
        finally:
            for client in redis_clients:
                client.close()

    def cleanup(self, context: ExperimentContext) -> tuple[str, ...]:
        resources = self._resources.pop(context.run_id, None)
        if resources is None:
            return ()
        object_storage, qdrant, redis_client = resources
        failures: list[str] = []
        try:
            bucket = context.resource_isolation["bucket"]
            for item in object_storage.list_objects_v2(Bucket=bucket).get("Contents", []):
                object_storage.delete_object(Bucket=bucket, Key=item["Key"])
            object_storage.delete_bucket(Bucket=bucket)
        except Exception as exc:
            failures.append(f"MinIO resource cleanup: {type(exc).__name__}: {exc}")
        try:
            qdrant.delete_collection(collection_name=context.resource_isolation["collection"])
        except Exception as exc:
            failures.append(f"Qdrant resource cleanup: {type(exc).__name__}: {exc}")
        try:
            redis_client.delete(context.resource_isolation["stream"])
        except Exception as exc:
            failures.append(f"Redis resource cleanup: {type(exc).__name__}: {exc}")
        for name, client in (
            ("MinIO", object_storage),
            ("Qdrant", qdrant),
            ("Redis", redis_client),
        ):
            try:
                client.close()
            except Exception as exc:
                failures.append(f"{name} client close: {type(exc).__name__}: {exc}")
        return tuple(failures)

    def _create_versions(
        self,
        *,
        context: ExperimentContext,
        object_storage: Any,
        config: Settings,
    ) -> tuple[uuid.UUID, uuid.UUID, tuple[uuid.UUID, uuid.UUID]]:
        tenant_id = uuid.uuid4()
        with self._session_factory() as session, session.begin():
            session.add(Tenant(id=tenant_id, name=f"experiment-{context.run_id}"))
        with self._session_factory() as session:
            first = store_document_upload(
                content=_make_pdf("version one delayed document"),
                filename=f"f003-{context.run_id}.pdf",
                content_type="application/pdf",
                tenant_id=tenant_id,
                session=session,
                object_storage=object_storage,
                config=config,
            )
        with self._session_factory() as session:
            second = store_document_replacement(
                content=_make_pdf("version two newer document"),
                content_type="application/pdf",
                document_id=first.document_id,
                tenant_id=tenant_id,
                session=session,
                object_storage=object_storage,
                config=config,
            )
        return tenant_id, first.document_id, (first.job_id, second.job_id)

    def _publish_events(self, *, job_ids: tuple[uuid.UUID, uuid.UUID], config: Settings) -> None:
        client = create_redis_client(config)
        publisher = RedisStreamPublisher(client, config)
        try:
            with self._session_factory() as session:
                events = session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.job_id.in_(job_ids))
                    .order_by(OutboxEvent.version)
                ).all()
                if len(events) != 2:
                    raise RuntimeError("F-003 could not load both run-scoped outbox events")
                for event in events:
                    publisher.publish(
                        StreamEvent(
                            event_id=event.id,
                            job_id=event.job_id,
                            tenant_id=event.tenant_id,
                            document_id=event.document_id,
                            version=event.version,
                            event_type=event.event_type,
                            payload_schema_version=1,
                            payload=event.payload,
                        )
                    )
            with self._session_factory() as session, session.begin():
                for job_id in job_ids:
                    event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
                    if event is not None:
                        event.published_at = datetime.now(UTC)
        finally:
            client.close()

    def _read_messages(self, *, config: Settings) -> list[tuple[str, dict[str, str]]]:
        client = create_redis_client(config)
        try:
            consumer = RedisStreamConsumer(client, config)
            consumer.ensure_group()
            messages = consumer.read(f"f003-reader-{uuid.uuid4().hex}", count=2, block_ms=1000)
            if len(messages) != 2:
                raise RuntimeError("F-003 did not receive two published stream messages")
            return messages
        finally:
            client.close()

    def _make_worker(
        self,
        config: Settings,
        object_storage: Any,
        qdrant: QdrantClient,
        redis_clients: list[Any],
    ) -> IngestionWorker:
        redis_client = create_redis_client(config)
        redis_clients.append(redis_client)
        return IngestionWorker(
            redis_consumer=RedisStreamConsumer(redis_client, config),
            object_storage=object_storage,
            qdrant_client=qdrant,
            session_factory=sessionmaker(bind=self._session_bind(), expire_on_commit=False),
            config=config,
            coordinator=lambda **kwargs: ingest_document_version(
                **kwargs,
                embedding_provider=LocalDeterministicEmbeddingProvider(),
            ),
        )

    def _active_version(self, document_id: uuid.UUID) -> int | None:
        with self._session_factory() as session:
            document = session.get(Document, document_id)
            return document.active_version if document is not None else None

    def _job_state(
        self,
        *,
        document_id: uuid.UUID,
        version_1_job_id: uuid.UUID,
        version_2_job_id: uuid.UUID,
    ) -> tuple[int | None, JobStatus | None, JobStatus | None]:
        with self._session_factory() as session:
            document = session.get(Document, document_id)
            version_1 = session.get(IngestionJob, version_1_job_id)
            version_2 = session.get(IngestionJob, version_2_job_id)
            return (
                document.active_version if document is not None else None,
                version_1.status if version_1 is not None else None,
                version_2.status if version_2 is not None else None,
            )

    def _session_bind(self) -> Any:
        with self._session_factory() as session:
            return session.get_bind()
