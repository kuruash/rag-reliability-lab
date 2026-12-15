"""F-004 partial-indexing and worker-failure executor."""

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from io import BytesIO
from typing import Any

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.chat import answer_question
from rag_lab.chunking import chunk_pages
from rag_lab.config import Settings
from rag_lab.documents import store_document_upload
from rag_lab.experiments.runner import ExperimentContext, ObservationDraft, ScenarioResult
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import (
    Document,
    DocumentVersion,
    IndexManifest,
    IngestionJob,
    JobStatus,
    OutboxEvent,
    Tenant,
    VersionStatus,
)
from rag_lab.parsing import parse_pdf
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
    """Fixed local vectors so F-004 never invokes an external provider."""

    model_identifier = "phase5-local-deterministic"
    model_revision = "phase5-local-deterministic-v1"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


class LocalGroundedChatProvider:
    """Deterministic provider used only to verify Chat evidence boundaries."""

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        return "The recovered document contains validated evidence [C1]."


class PartialUpsertQdrant:
    """Write one real batch, then raise at the worker processing boundary."""

    def __init__(self, client: QdrantClient) -> None:
        self._client = client
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def upsert(self, **kwargs: Any) -> Any:
        self._client.upsert(**kwargs)
        self.calls += 1
        raise RuntimeError("F-004 injected failure after partial Qdrant upsert")


FAULT_BOUNDARY = "after_first_real_qdrant_batch"
FAULT_TYPE = "controlled_python_exception"
WAIT_TIMEOUT_SECONDS = 30


def _make_pdf(pages: tuple[str, ...]) -> bytes:
    writer = PdfWriter()
    for text in pages:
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


def evaluate_f004(
    *,
    partial_point_count: int,
    expected_chunk_count: int,
    active_before_recovery: int | None,
    version_status_before_recovery: VersionStatus | None,
    manifest_before_recovery: bool,
    pre_recovery_evidence_count: int,
    pre_recovery_chat_status: str,
    failed_job_status: JobStatus | None,
    recovery_job_status: JobStatus | None,
    recovery_attempts: int | None,
    active_after_recovery: int | None,
    version_status_after_recovery: VersionStatus | None,
    manifest_after_recovery: bool,
    recovered_point_count: int,
    duplicate_point_count: int,
    post_recovery_evidence_count: int,
    post_recovery_chat_status: str,
) -> bool:
    """Evaluate F-004's partial-state, recovery, and visibility assertions."""

    return (
        0 < partial_point_count < expected_chunk_count
        and active_before_recovery is None
        and version_status_before_recovery == VersionStatus.PENDING
        and not manifest_before_recovery
        and pre_recovery_evidence_count == 0
        and pre_recovery_chat_status == "insufficient_evidence"
        and failed_job_status == JobStatus.RETRY_PENDING
        and recovery_job_status == JobStatus.COMPLETED
        and recovery_attempts == 2
        and active_after_recovery == 1
        and version_status_after_recovery == VersionStatus.ACTIVE
        and manifest_after_recovery
        and recovered_point_count == expected_chunk_count
        and duplicate_point_count == 0
        and post_recovery_evidence_count > 0
        and post_recovery_chat_status == "grounded"
    )


def evaluate_f004_control(
    *,
    expected_chunk_count: int,
    active_version: int | None,
    version_status: VersionStatus | None,
    manifest_present: bool,
    evidence_count: int,
    chat_status: str,
    job_status: JobStatus | None,
    attempts: int | None,
    indexed_point_count: int,
    duplicate_point_count: int,
) -> bool:
    """Evaluate the same workload without the partial-index fault."""

    return (
        active_version == 1
        and version_status == VersionStatus.ACTIVE
        and manifest_present
        and evidence_count > 0
        and chat_status == "grounded"
        and job_status == JobStatus.COMPLETED
        and attempts == 1
        and indexed_point_count == expected_chunk_count
        and duplicate_point_count == 0
    )


class F004PartialIndexingExecutor:
    """Run F-004 with real storage, Redis worker recovery, and Qdrant writes."""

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
        mode = context.configuration.get("execution_mode", "fault")
        if mode not in {"control", "fault"}:
            raise ValueError("F-004 execution_mode must be control or fault")
        fault_mode = mode == "fault"
        resource_ids = context.resource_isolation
        config = self._settings.model_copy(
            update={
                "minio_bucket": resource_ids["bucket"],
                "qdrant_collection": resource_ids["collection"],
                "redis_stream": resource_ids["stream"],
                "redis_consumer_group": resource_ids["consumer_group"],
                "redis_consumer_batch_size": 1,
                "redis_block_timeout_ms": 100,
                "redis_reclaim_idle_seconds": 0.01,
                "worker_job_lease_seconds": 2.0,
                "worker_lease_heartbeat_seconds": 0.2,
                "worker_max_attempts": 3,
                "worker_retry_base_seconds": 0.01,
                "worker_retry_max_seconds": 0.05,
                "worker_retry_jitter_seconds": 0.0,
                "qdrant_upsert_batch_size": 2,
                "chunk_size": 64,
                "chunk_overlap": 0,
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
        worker_clients: list[Any] = []
        try:
            tenant_id, document_id, job_id, expected_chunk_count = self._create_document(
                context=context,
                object_storage=object_storage,
                config=config,
            )
            message = self._publish_and_read_event(job_id=job_id, config=config)
            provider = LocalDeterministicEmbeddingProvider()
            chat_provider = LocalGroundedChatProvider()

            worker_start = time.monotonic()
            worker = self._make_worker(
                config,
                object_storage,
                PartialUpsertQdrant(qdrant) if fault_mode else qdrant,
                worker_clients,
            )
            first_worker_outcome = worker.process_message(*message)
            partial_point_count = qdrant.count(config.qdrant_collection, exact=True).count
            (
                active_before_recovery,
                version_status_before_recovery,
                manifest_before_recovery,
                failed_job_status,
            ) = self._state(document_id=document_id, job_id=job_id, config=config)
            with self._session_factory() as session:
                pre_recovery_search = search_evidence(
                    session=session,
                    qdrant_client=qdrant,
                    query="recovered validated evidence",
                    tenant_id=tenant_id,
                    provider=provider,
                    config=index_config,
                    top_k=5,
                    overfetch_factor=3,
                    max_top_k=10,
                    max_candidates=20,
                    consistency_retries=1,
                )
                pre_recovery_chat = answer_question(
                    session=session,
                    qdrant_client=qdrant,
                    question="What evidence was recovered?",
                    tenant_id=tenant_id,
                    provider=chat_provider,
                    embedding_provider=provider,
                    index_config=index_config,
                    config=config,
                    top_k=5,
                )
            pre_recovery_chat_calls = chat_provider.calls

            recovery_duration_ms: float | None = None
            if fault_mode:
                recovery_start = time.monotonic()
                self._make_retry_eligible(job_id)
                self._wait_for_pending_idle(config)
                recovery_worker = self._make_worker(config, object_storage, qdrant, worker_clients)
                recovery_outcome = recovery_worker.run_once()
                recovery_duration_ms = (time.monotonic() - recovery_start) * 1000
                (
                    active_after_recovery,
                    version_status_after_recovery,
                    manifest_after_recovery,
                    recovery_job_status,
                ) = self._state(document_id=document_id, job_id=job_id, config=config)
                with self._session_factory() as session:
                    post_recovery_search = search_evidence(
                        session=session,
                        qdrant_client=qdrant,
                        query="recovered validated evidence",
                        tenant_id=tenant_id,
                        provider=provider,
                        config=index_config,
                        top_k=5,
                        overfetch_factor=3,
                        max_top_k=10,
                        max_candidates=20,
                        consistency_retries=1,
                    )
                    post_recovery_chat = answer_question(
                        session=session,
                        qdrant_client=qdrant,
                        question="What evidence was recovered?",
                        tenant_id=tenant_id,
                        provider=chat_provider,
                        embedding_provider=provider,
                        index_config=index_config,
                        config=config,
                        top_k=5,
                    )
                recovered_point_count = qdrant.count(config.qdrant_collection, exact=True).count
            else:
                recovery_outcome = None
                active_after_recovery = active_before_recovery
                version_status_after_recovery = version_status_before_recovery
                manifest_after_recovery = manifest_before_recovery
                recovery_job_status = failed_job_status
                post_recovery_search = pre_recovery_search
                post_recovery_chat = pre_recovery_chat
                recovered_point_count = partial_point_count
            point_records, _ = qdrant.scroll(
                collection_name=config.qdrant_collection,
                limit=1000,
                with_payload=True,
                with_vectors=False,
            )
            point_ids = [str(record.id) for record in point_records]
            duplicate_point_count = len(point_ids) - len(set(point_ids))
            recovery_attempts = self._job_attempts(job_id)
            invariant_holds = (
                evaluate_f004(
                    partial_point_count=partial_point_count,
                    expected_chunk_count=expected_chunk_count,
                    active_before_recovery=active_before_recovery,
                    version_status_before_recovery=version_status_before_recovery,
                    manifest_before_recovery=manifest_before_recovery,
                    pre_recovery_evidence_count=len(pre_recovery_search.evidence),
                    pre_recovery_chat_status=pre_recovery_chat.status,
                    failed_job_status=failed_job_status,
                    recovery_job_status=recovery_job_status,
                    recovery_attempts=recovery_attempts,
                    active_after_recovery=active_after_recovery,
                    version_status_after_recovery=version_status_after_recovery,
                    manifest_after_recovery=manifest_after_recovery,
                    recovered_point_count=recovered_point_count,
                    duplicate_point_count=duplicate_point_count,
                    post_recovery_evidence_count=len(post_recovery_search.evidence),
                    post_recovery_chat_status=post_recovery_chat.status,
                )
                if fault_mode
                else evaluate_f004_control(
                    expected_chunk_count=expected_chunk_count,
                    active_version=active_after_recovery,
                    version_status=version_status_after_recovery,
                    manifest_present=manifest_after_recovery,
                    evidence_count=len(post_recovery_search.evidence),
                    chat_status=post_recovery_chat.status,
                    job_status=recovery_job_status,
                    attempts=recovery_attempts,
                    indexed_point_count=recovered_point_count,
                    duplicate_point_count=duplicate_point_count,
                )
            )
            total_completion_duration_ms = (time.monotonic() - worker_start) * 1000
            return ScenarioResult(
                passed=invariant_holds,
                observations=(
                    ObservationDraft(
                        "partial_indexing_fault",
                        fault_mode,
                        "fault_injection",
                        detail={
                            "category": "injected_fault" if fault_mode else "system_outcome",
                            "boundary": FAULT_BOUNDARY,
                            "fault_type": FAULT_TYPE,
                            "process_termination": False,
                        },
                    ),
                    ObservationDraft(
                        "partial_qdrant_point_count",
                        partial_point_count,
                        "fault_injection",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "expected_chunk_count",
                        expected_chunk_count,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "failing_worker_outcome",
                        first_worker_outcome,
                        "fault_injection",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "active_version_before_recovery",
                        active_before_recovery,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "pre_recovery_version_status",
                        str(version_status_before_recovery),
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "pre_recovery_manifest_present",
                        manifest_before_recovery,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "pre_recovery_evidence_count",
                        len(pre_recovery_search.evidence),
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "pre_recovery_chat_status",
                        pre_recovery_chat.status,
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "provider_calls": pre_recovery_chat_calls,
                        },
                    ),
                    ObservationDraft(
                        "failed_job_status",
                        str(failed_job_status),
                        "verification",
                        invariant_id="INV-07",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "recovery_worker_outcome",
                        recovery_outcome.completed if recovery_outcome is not None else None,
                        "recovery",
                        detail={
                            "category": "recovery_outcome",
                            "report": str(recovery_outcome)
                            if recovery_outcome is not None
                            else None,
                        },
                    ),
                    ObservationDraft(
                        "recovery_attempts",
                        recovery_attempts if fault_mode else None,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "active_version_after_recovery",
                        active_after_recovery,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "recovery_manifest_present",
                        manifest_after_recovery,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "recovered_qdrant_point_count",
                        recovered_point_count,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "duplicate_logical_point_count",
                        duplicate_point_count,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "post_recovery_evidence_count",
                        len(post_recovery_search.evidence),
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "post_recovery_chat_status",
                        post_recovery_chat.status,
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "citation_count": len(post_recovery_chat.generation.citations)
                            if post_recovery_chat.generation
                            else 0,
                        },
                    ),
                    ObservationDraft(
                        "recovery_succeeded",
                        invariant_holds if fault_mode else None,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "invariant_passed",
                        invariant_holds if fault_mode else None,
                        "verification",
                        invariant_id="INV-04",
                        detail={
                            "category": "invariant_assertion",
                            "failed_job_status": str(failed_job_status),
                            "active_after_recovery": active_after_recovery,
                        },
                    ),
                    ObservationDraft(
                        "job_recovery_invariant_passed",
                        invariant_holds if fault_mode else None,
                        "verification",
                        invariant_id="INV-07",
                        detail={
                            "category": "invariant_assertion",
                            "failed_job_status": str(failed_job_status),
                            "recovery_job_status": str(recovery_job_status),
                            "recovery_attempts": recovery_attempts if fault_mode else None,
                        },
                    ),
                    ObservationDraft("execution_mode", mode, "setup"),
                    ObservationDraft(
                        "fault_injection_confirmed",
                        fault_mode,
                        "fault_injection",
                        detail={"category": "injected_fault"},
                    ),
                    ObservationDraft(
                        "ingestion_attempts",
                        recovery_attempts,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "retry_count",
                        max(recovery_attempts - 1, 0) if recovery_attempts is not None else None,
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "total_completion_duration_ms",
                        total_completion_duration_ms,
                        "verification",
                        detail={"category": "system_outcome", "clock": "monotonic"},
                    ),
                    ObservationDraft(
                        "recovery_duration_ms",
                        recovery_duration_ms,
                        "recovery",
                        detail={"category": "recovery_latency", "clock": "monotonic"},
                    ),
                ),
            )
        finally:
            for client in worker_clients:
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

    def _create_document(
        self,
        *,
        context: ExperimentContext,
        object_storage: Any,
        config: Settings,
    ) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, int]:
        tenant_id = uuid.uuid4()
        with self._session_factory() as session, session.begin():
            session.add(Tenant(id=tenant_id, name=f"experiment-{context.run_id}"))
        pages = tuple(f"recovery evidence page {index} " * 12 for index in range(1, 5))
        content = _make_pdf(pages)
        expected_chunk_count = len(
            chunk_pages(
                parse_pdf(content),
                document_id=uuid.uuid4(),
                version=1,
                chunk_size=config.chunk_size,
                overlap=config.chunk_overlap,
            )
        )
        with self._session_factory() as session:
            stored = store_document_upload(
                content=content,
                filename=f"f004-{context.run_id}.pdf",
                content_type="application/pdf",
                tenant_id=tenant_id,
                session=session,
                object_storage=object_storage,
                config=config,
            )
        return tenant_id, stored.document_id, stored.job_id, expected_chunk_count

    def _publish_and_read_event(
        self, *, job_id: uuid.UUID, config: Settings
    ) -> tuple[str, dict[str, str]]:
        client = create_redis_client(config)
        try:
            with self._session_factory() as session:
                event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
                if event is None:
                    raise RuntimeError("F-004 durable outbox event was not found")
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
            RedisStreamPublisher(client, config).publish(stream_event)
            with self._session_factory() as session, session.begin():
                event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
                if event is not None:
                    event.published_at = datetime.now(UTC)
            consumer = RedisStreamConsumer(client, config)
            consumer.ensure_group()
            messages = consumer.read(f"f004-reader-{uuid.uuid4().hex}", count=1, block_ms=1000)
            if len(messages) != 1:
                raise RuntimeError("F-004 did not receive its published stream event")
            return messages[0]
        finally:
            client.close()

    def _make_worker(
        self,
        config: Settings,
        object_storage: Any,
        qdrant: Any,
        clients: list[Any],
    ) -> IngestionWorker:
        client = create_redis_client(config)
        clients.append(client)
        return IngestionWorker(
            redis_consumer=RedisStreamConsumer(client, config),
            object_storage=object_storage,
            qdrant_client=qdrant,
            session_factory=sessionmaker(bind=self._session_bind(), expire_on_commit=False),
            config=config,
            coordinator=lambda **kwargs: ingest_document_version(
                **kwargs,
                embedding_provider=LocalDeterministicEmbeddingProvider(),
                config=IndexConfiguration.from_settings(kwargs["app_settings"]),
            ),
        )

    def _state(
        self,
        *,
        document_id: uuid.UUID,
        job_id: uuid.UUID,
        config: Settings,
    ) -> tuple[int | None, VersionStatus | None, bool, JobStatus | None]:
        with self._session_factory() as session:
            document = session.get(Document, document_id)
            version = session.get(DocumentVersion, (document_id, 1))
            job = session.get(IngestionJob, job_id)
            manifest = session.scalar(
                select(IndexManifest).where(
                    IndexManifest.document_id == document_id,
                    IndexManifest.version == 1,
                    IndexManifest.index_config_hash
                    == IndexConfiguration.from_settings(config).hash,
                )
            )
            return (
                document.active_version if document is not None else None,
                version.status if version is not None else None,
                manifest is not None,
                job.status if job is not None else None,
            )

    def _make_retry_eligible(self, job_id: uuid.UUID) -> None:
        with self._session_factory() as session, session.begin():
            job = session.get(IngestionJob, job_id)
            if job is None:
                raise RuntimeError("F-004 job disappeared before recovery")
            job.next_attempt_at = datetime.now(UTC)

    def _wait_for_pending_idle(self, config: Settings) -> None:
        client = create_redis_client(config)
        deadline = time.monotonic() + WAIT_TIMEOUT_SECONDS
        try:
            while time.monotonic() < deadline:
                pending = client.xpending_range(
                    config.redis_stream, config.redis_consumer_group, "-", "+", 10
                )
                if pending and all(
                    int(item["time_since_delivered"])
                    >= int(config.redis_reclaim_idle_seconds * 1000)
                    for item in pending
                ):
                    return
                time.sleep(0.01)
        finally:
            client.close()
        raise RuntimeError("F-004 pending message did not become reclaimable")

    def _job_attempts(self, job_id: uuid.UUID) -> int | None:
        with self._session_factory() as session:
            job = session.get(IngestionJob, job_id)
            return job.attempts if job is not None else None

    def _session_bind(self) -> Any:
        with self._session_factory() as session:
            return session.get_bind()
