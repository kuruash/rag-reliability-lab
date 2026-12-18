"""F-006 transactional-outbox publication failure and recovery executor."""

import time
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
from rag_lab.dispatcher import DispatchReport, OutboxDispatcher
from rag_lab.documents import store_document_upload
from rag_lab.experiments.runner import ExperimentContext, ObservationDraft, ScenarioResult
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import Document, IngestionJob, JobStatus, OutboxEvent, Tenant
from rag_lab.redis_streams import (
    RedisStreamConsumer,
    RedisStreamError,
    RedisStreamPublisher,
    create_redis_client,
)
from rag_lab.retrieval import search_evidence
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket
from rag_lab.worker import IngestionWorker


class LocalDeterministicEmbeddingProvider:
    """Fixed local vectors; F-006 never invokes an external embedding service."""

    model_identifier = "phase5-local-deterministic"
    model_revision = "phase5-local-deterministic-v1"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


class FailBeforePublish:
    """Raise once before the real Redis publisher can write the stream event."""

    def __init__(self, publisher: RedisStreamPublisher) -> None:
        self._publisher = publisher
        self.calls = 0

    def publish(self, event: Any) -> str:
        self.calls += 1
        raise RedisStreamError("F-006 injected Redis publish failure")


class FailAfterPublishAck:
    """Inject the publish-then-acknowledge failure at the dispatcher boundary."""

    def __init__(self, publisher: RedisStreamPublisher) -> None:
        self._publisher = publisher
        self.calls = 0

    def publish(self, event: Any) -> str:
        self.calls += 1
        return self._publisher.publish(event)


class AcknowledgeFailureDispatcher(OutboxDispatcher):
    """Use production dispatching, failing once immediately after Redis publish."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.ack_failures = 0

    def _acknowledge(self, claimed: Any) -> bool:
        if self.ack_failures == 0:
            self.ack_failures += 1
            raise RuntimeError("F-006 injected outbox acknowledgment failure")
        return super()._acknowledge(claimed)


FAULT_BEFORE = "before_redis_xadd"
FAULT_AFTER = "after_redis_xadd_before_outbox_ack"


def evaluate_f006(
    *,
    before_published: bool,
    before_retryable: bool,
    before_job_preserved: bool,
    before_recovered: bool,
    after_retryable: bool,
    after_duplicate_delivery: bool,
    after_recovered: bool,
    unique_chunks: int,
    evidence_count: int,
    active_versions: tuple[int | None, int | None],
) -> bool:
    """Evaluate durability, recovery, idempotency, and retrieval outcomes."""

    return (
        not before_published
        and before_retryable
        and before_job_preserved
        and before_recovered
        and after_retryable
        and after_duplicate_delivery
        and after_recovered
        and unique_chunks == 2
        and evidence_count > 0
        and active_versions == (1, 1)
    )


class F006OutboxRecoveryExecutor:
    """Run F-006 through the real dispatcher, Redis stream, worker, and indexer."""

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
            raise ValueError("F-006 execution_mode must be control or fault")
        fault_mode = mode == "fault"
        execution_start = time.monotonic()
        ids = context.resource_isolation
        config = self._settings.model_copy(
            update={
                "minio_bucket": ids["bucket"],
                "qdrant_collection": ids["collection"],
                "redis_stream": ids["stream"],
                "redis_consumer_group": ids["consumer_group"],
                "redis_consumer_batch_size": 1,
                "redis_block_timeout_ms": 100,
                "redis_reclaim_idle_seconds": 0.01,
                "outbox_dispatch_batch_size": 1,
                "outbox_retry_backoff_seconds": 0.0,
                "embedding_model": LocalDeterministicEmbeddingProvider.model_identifier,
                "embedding_model_revision": LocalDeterministicEmbeddingProvider.model_revision,
                "chunk_size": 64,
                "chunk_overlap": 0,
            }
        )
        object_storage = create_minio_client(config)
        qdrant = create_qdrant_client(config)
        redis_client = create_redis_client(config)
        self._resources[context.run_id] = [object_storage, qdrant, redis_client]
        ensure_minio_bucket(object_storage, config.minio_bucket)
        redis_client.ping()
        factory = sessionmaker(bind=self._session_bind(), expire_on_commit=False)
        index_config = IndexConfiguration.from_settings(config)
        try:
            tenant_id = self._create_tenant(context)
            before = self._create_document(tenant_id, object_storage, config, "before")
            self._prioritize_outbox(before[2], datetime(1970, 1, 1, tzinfo=UTC))
            after = self._create_document(tenant_id, object_storage, config, "after")
            self._prioritize_outbox(after[2], datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC))
            publisher = RedisStreamPublisher(redis_client, config)

            failed_before = FailBeforePublish(publisher) if fault_mode else None
            before_dispatch = OutboxDispatcher(
                session_factory=factory, publisher=failed_before or publisher, config=config
            ).dispatch_once()
            before_state = self._outbox_job_state(before[2])
            recovery_start = time.monotonic() if fault_mode else None
            if fault_mode:
                self._make_outbox_retryable(before[2])
            recovered_before = (
                OutboxDispatcher(
                    session_factory=factory, publisher=publisher, config=config
                ).dispatch_once()
                if fault_mode
                else DispatchReport(claimed=0, published=0, failed=0)
            )
            before_worker = self._make_worker(config, object_storage, qdrant, redis_client, factory)
            before_worker_report = before_worker.run_once()
            before_recovered = self._job_status(before[2]) == JobStatus.COMPLETED

            after_fault_publisher = FailAfterPublishAck(publisher) if fault_mode else None
            after_dispatcher = (
                AcknowledgeFailureDispatcher(
                    session_factory=factory,
                    publisher=after_fault_publisher,
                    config=config,
                )
                if fault_mode
                else OutboxDispatcher(session_factory=factory, publisher=publisher, config=config)
            )
            failed_after = after_dispatcher.dispatch_once()
            after_state = self._outbox_job_state(after[2])
            if fault_mode:
                self._make_outbox_retryable(after[2])
            recovered_after = OutboxDispatcher(
                session_factory=factory, publisher=publisher, config=config
            ).dispatch_once()
            after_worker = self._make_worker(config, object_storage, qdrant, redis_client, factory)
            after_first_report = after_worker.run_once()
            after_second_report = after_worker.run_once()
            after_recovered = self._job_status(after[2]) == JobStatus.COMPLETED
            recovery_duration_ms = (
                (time.monotonic() - recovery_start) * 1000 if recovery_start is not None else None
            )

            with self._session_factory() as session:
                evidence = search_evidence(
                    session=session,
                    qdrant_client=qdrant,
                    query="outbox recovery evidence",
                    tenant_id=tenant_id,
                    provider=LocalDeterministicEmbeddingProvider(),
                    config=index_config,
                    top_k=5,
                    overfetch_factor=3,
                    max_top_k=10,
                    max_candidates=20,
                    consistency_retries=1,
                )
            points, _ = qdrant.scroll(
                collection_name=config.qdrant_collection,
                limit=100,
                with_payload=True,
                with_vectors=False,
            )
            unique_chunks = len({str(point.id) for point in points})
            active_versions = self._active_versions(before[0], after[0])
            outbox_attempts = self._outbox_attempts(before[2]) + self._outbox_attempts(after[2])
            total_execution_duration_ms = (time.monotonic() - execution_start) * 1000
            before_ok = (
                before_dispatch.failed == 1
                and before_state[0] is None
                and before_state[1] is not None
                and before_state[2] == JobStatus.PENDING
                and recovered_before.published == 1
            )
            after_ok = (
                failed_after.failed == 1
                and after_state[0] is None
                and after_state[1] is not None
                and recovered_after.published == 1
            )
            duplicate_delivery = fault_mode and (
                after_fault_publisher is not None
                and after_fault_publisher.calls == 1
                and after_first_report.completed == 1
                and after_second_report.acknowledged == 1
            )
            if fault_mode:
                passed = evaluate_f006(
                    before_published=before_state[0] is not None,
                    before_retryable=before_state[1] is not None and before_state[3] is not None,
                    before_job_preserved=before_state[2] == JobStatus.PENDING,
                    before_recovered=before_ok and before_recovered,
                    after_retryable=after_state[1] is not None and after_state[3] is not None,
                    after_duplicate_delivery=after_ok and duplicate_delivery,
                    after_recovered=after_recovered,
                    unique_chunks=unique_chunks,
                    evidence_count=len(evidence.evidence),
                    active_versions=active_versions,
                )
            else:
                passed = (
                    before_dispatch.published == 1
                    and recovered_before.published == 0
                    and failed_after.published == 1
                    and after_first_report.completed == 1
                    and after_second_report.read == 0
                    and unique_chunks == 2
                    and len(evidence.evidence) > 0
                    and active_versions == (1, 1)
                )
            fault_confirmed = (
                fault_mode and before_dispatch.failed == 1 and failed_after.failed == 1
            )
            return ScenarioResult(
                passed=passed,
                observations=(
                    ObservationDraft(
                        "case_a_fault",
                        fault_mode,
                        "fault_injection",
                        invariant_id="INV-07" if fault_mode else None,
                        detail={
                            "fault_type": "controlled_exception",
                            "boundary": FAULT_BEFORE,
                            "process_termination": False,
                        },
                    ),
                    ObservationDraft(
                        "case_a_outbox_published_before_retry",
                        before_state[0] is not None,
                        "fault_injection",
                    ),
                    ObservationDraft(
                        "case_a_outbox_last_error", before_state[1], "fault_injection"
                    ),
                    ObservationDraft(
                        "case_a_job_status_before_retry", str(before_state[2]), "fault_injection"
                    ),
                    ObservationDraft(
                        "case_a_dispatch_recovery",
                        before_recovered,
                        "recovery",
                        detail={
                            "report": str(recovered_before),
                            "worker": str(before_worker_report),
                        },
                    ),
                    ObservationDraft(
                        "case_a_retryable",
                        before_state[1] is not None and before_state[3] is not None,
                        "fault_injection",
                    ),
                    ObservationDraft("case_a_recovered", before_recovered, "recovery"),
                    ObservationDraft("execution_mode", mode, "setup"),
                    ObservationDraft(
                        "fault_injection_confirmed",
                        fault_confirmed,
                        "fault_injection",
                        detail={"category": "injected_fault"},
                    ),
                    ObservationDraft(
                        "case_b_fault",
                        fault_mode,
                        "fault_injection",
                        invariant_id="INV-07" if fault_mode else None,
                        detail={
                            "fault_type": "controlled_exception",
                            "boundary": FAULT_AFTER,
                            "process_termination": False,
                        },
                    ),
                    ObservationDraft("case_b_outbox_last_error", after_state[1], "fault_injection"),
                    ObservationDraft(
                        "case_b_duplicate_delivery",
                        duplicate_delivery,
                        "recovery",
                        detail={
                            "first_worker": str(after_first_report),
                            "second_worker": str(after_second_report),
                        },
                    ),
                    ObservationDraft(
                        "case_b_retryable",
                        after_state[1] is not None and after_state[3] is not None,
                        "fault_injection",
                    ),
                    ObservationDraft("case_b_recovered", after_recovered, "recovery"),
                    ObservationDraft(
                        "case_b_dispatch_recovery",
                        recovered_after.published == 1,
                        "recovery",
                        detail={"report": str(recovered_after)},
                    ),
                    ObservationDraft(
                        "case_a_evaluator_inputs",
                        before_ok,
                        "verification",
                        detail={"state": [str(value) for value in before_state]},
                    ),
                    ObservationDraft(
                        "case_b_evaluator_inputs",
                        after_ok and duplicate_delivery,
                        "verification",
                        detail={"state": [str(value) for value in after_state]},
                    ),
                    ObservationDraft(
                        "unique_indexed_chunk_count",
                        unique_chunks,
                        "verification",
                        invariant_id="INV-03",
                    ),
                    ObservationDraft("active_versions", active_versions, "verification"),
                    ObservationDraft(
                        "retrieval_evidence_count", len(evidence.evidence), "verification"
                    ),
                    ObservationDraft(
                        "outbox_recovery_invariant_passed",
                        passed if fault_mode else None,
                        "verification",
                        invariant_id="INV-07",
                    ),
                    ObservationDraft(
                        "duplicate_delivery_invariant_passed",
                        passed if fault_mode else None,
                        "verification",
                        invariant_id="INV-03",
                    ),
                    ObservationDraft(
                        "outbox_dispatch_attempts",
                        outbox_attempts,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "retry_count",
                        max(outbox_attempts - 2, 0),
                        "recovery",
                        detail={"category": "recovery_outcome"},
                    ),
                    ObservationDraft(
                        "total_execution_duration_ms",
                        total_execution_duration_ms,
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
            pass

    def cleanup(self, context: ExperimentContext) -> tuple[str, ...]:
        resources = self._resources.pop(context.run_id, None)
        if resources is None:
            return ()
        object_storage, qdrant, redis_client = resources
        failures: list[str] = []
        try:
            for item in object_storage.list_objects_v2(
                Bucket=context.resource_isolation["bucket"]
            ).get("Contents", []):
                object_storage.delete_object(
                    Bucket=context.resource_isolation["bucket"], Key=item["Key"]
                )
            object_storage.delete_bucket(Bucket=context.resource_isolation["bucket"])
        except Exception as exc:
            failures.append(f"MinIO cleanup: {type(exc).__name__}: {exc}")
        try:
            qdrant.delete_collection(collection_name=context.resource_isolation["collection"])
        except Exception as exc:
            failures.append(f"Qdrant cleanup: {type(exc).__name__}: {exc}")
        try:
            redis_client.delete(context.resource_isolation["stream"])
        except Exception as exc:
            failures.append(f"Redis cleanup: {type(exc).__name__}: {exc}")
        for client in resources:
            try:
                client.close()
            except Exception as exc:
                failures.append(f"client close: {type(exc).__name__}: {exc}")
        return tuple(failures)

    def _create_tenant(self, context: ExperimentContext) -> uuid.UUID:
        tenant_id = uuid.uuid4()
        with self._session_factory() as session, session.begin():
            session.add(Tenant(id=tenant_id, name=f"f006-{context.run_id}"))
        return tenant_id

    def _create_document(
        self, tenant_id: uuid.UUID, storage: Any, config: Settings, label: str
    ) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        content = self._make_pdf(f"outbox recovery evidence {label}")
        with self._session_factory() as session:
            stored = store_document_upload(
                content=content,
                filename=f"f006-{label}-{uuid.uuid4()}.pdf",
                content_type="application/pdf",
                tenant_id=tenant_id,
                session=session,
                object_storage=storage,
                config=config,
            )
        return stored.document_id, stored.version, stored.job_id

    @staticmethod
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
        ref = writer._add_object(font)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): ref})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
        output = BytesIO()
        writer.write(output)
        return output.getvalue()

    def _outbox_job_state(
        self, job_id: uuid.UUID
    ) -> tuple[datetime | None, str | None, JobStatus | None, datetime | None]:
        with self._session_factory() as session:
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
            job = session.get(IngestionJob, job_id)
            return (
                event.published_at if event else None,
                event.last_error if event else None,
                job.status if job else None,
                event.next_attempt_at if event else None,
            )

    def _outbox_attempts(self, job_id: uuid.UUID) -> int:
        with self._session_factory() as session:
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
            return event.attempts if event is not None else 0

    def _make_outbox_retryable(self, job_id: uuid.UUID) -> None:
        with self._session_factory() as session, session.begin():
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
            if event is not None:
                event.next_attempt_at = datetime.now(UTC)

    def _prioritize_outbox(self, job_id: uuid.UUID, created_at: datetime) -> None:
        """Order only this run's event ahead of unrelated pending test rows."""
        with self._session_factory() as session, session.begin():
            event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
            if event is not None:
                event.created_at = created_at

    def _job_status(self, job_id: uuid.UUID) -> JobStatus | None:
        with self._session_factory() as session:
            job = session.get(IngestionJob, job_id)
            return job.status if job else None

    def _active_versions(self, *document_ids: uuid.UUID) -> tuple[int | None, ...]:
        with self._session_factory() as session:
            return tuple(
                session.get(Document, document_id).active_version for document_id in document_ids
            )

    def _make_worker(
        self,
        config: Settings,
        storage: Any,
        qdrant: Any,
        redis_client: Any,
        factory: sessionmaker[Any],
    ) -> IngestionWorker:
        return IngestionWorker(
            redis_consumer=RedisStreamConsumer(redis_client, config),
            object_storage=storage,
            qdrant_client=qdrant,
            session_factory=factory,
            config=config,
            coordinator=lambda **kwargs: ingest_document_version(
                **kwargs,
                embedding_provider=LocalDeterministicEmbeddingProvider(),
                config=IndexConfiguration.from_settings(kwargs["app_settings"]),
            ),
        )

    def _session_bind(self) -> Any:
        with self._session_factory() as session:
            return session.get_bind()
