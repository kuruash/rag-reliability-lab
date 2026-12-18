"""Redis Streams ingestion worker with PostgreSQL-fenced job ownership."""

import logging
import random
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Literal

from botocore.client import BaseClient
from qdrant_client import QdrantClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings, settings
from rag_lab.db import SessionLocal
from rag_lab.ingestion.coordinator import (
    DocumentProcessingError,
    IngestionCanceledError,
    IngestionPublicationError,
    IngestionResult,
    SourceIntegrityError,
    ingest_document_version,
)
from rag_lab.models import (
    Document,
    DocumentVersion,
    IngestionJob,
    JobStatus,
    OutboxEvent,
    VersionStatus,
)
from rag_lab.observability import elapsed_ms, increment, log_event, observability_context, observe
from rag_lab.redis_streams import (
    InvalidOutboxEventError,
    RedisStreamConsumer,
    RedisStreamError,
    StreamEvent,
    parse_stream_message,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class JobClaim:
    token: uuid.UUID
    event: StreamEvent
    attempt: int


@dataclass(frozen=True, slots=True)
class WorkerReport:
    read: int = 0
    completed: int = 0
    acknowledged: int = 0
    deferred: int = 0
    failed: int = 0
    rejected: int = 0


Coordinator = Callable[..., IngestionResult]
ClaimResult = JobClaim | None | bool | Literal["rejected"]


def retry_delay_seconds(
    attempt: int,
    config: Settings,
    *,
    jitter: Callable[[float, float], float] = random.uniform,
) -> float:
    """Return bounded exponential backoff for a one-based attempt number."""
    delay = min(
        config.worker_retry_max_seconds,
        config.worker_retry_base_seconds * (2 ** max(attempt - 1, 0)),
    )
    return delay + (
        jitter(0.0, config.worker_retry_jitter_seconds)
        if config.worker_retry_jitter_seconds
        else 0.0
    )


def sanitize_failure(exc: Exception) -> str:
    reason = f"{type(exc).__name__}: {exc}"
    reason = re.sub(
        r"(?i)(api[_ -]?key|password|secret|token)\s*[:=]\s*\S+",
        r"\1=<redacted>",
        reason,
    )
    return reason[:2000]


def is_permanent_failure(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            DocumentProcessingError,
            SourceIntegrityError,
            IngestionPublicationError,
            IngestionCanceledError,
        ),
    )


class IngestionWorker:
    def __init__(
        self,
        *,
        redis_consumer: RedisStreamConsumer,
        object_storage: BaseClient,
        qdrant_client: QdrantClient,
        session_factory: sessionmaker[Session] = SessionLocal,
        config: Settings = settings,
        worker_id: str | None = None,
        coordinator: Coordinator = ingest_document_version,
    ):
        self._consumer = redis_consumer
        self._object_storage = object_storage
        self._qdrant_client = qdrant_client
        self._session_factory = session_factory
        self._config = config
        self._worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex}"
        self._coordinator = coordinator

    def _reject(self, event_id: uuid.UUID | None, error: str) -> None:
        if event_id is None:
            return
        with self._session_factory() as session, session.begin():
            event = session.get(OutboxEvent, event_id)
            if event is not None:
                event.rejected_at = datetime.now(UTC)
                event.last_error = error[:2000]

    def _claim(self, event: StreamEvent) -> ClaimResult:
        invalid = False
        with self._session_factory() as session, session.begin():
            now = session.scalar(select(func.now()))
            if now is None:
                raise RuntimeError("PostgreSQL did not return the current time")
            document = session.scalar(
                select(Document)
                .where(Document.id == event.document_id, Document.tenant_id == event.tenant_id)
                .with_for_update()
            )
            job = session.scalar(
                select(IngestionJob).where(IngestionJob.id == event.job_id).with_for_update()
            )
            outbox_event = session.scalar(
                select(OutboxEvent).where(OutboxEvent.id == event.event_id).with_for_update()
            )
            if (
                document is None
                or job is None
                or outbox_event is None
                or job.tenant_id != event.tenant_id
                or job.document_id != event.document_id
                or job.version != event.version
                or outbox_event.job_id != event.job_id
                or outbox_event.tenant_id != event.tenant_id
                or outbox_event.document_id != event.document_id
                or outbox_event.version != event.version
                or outbox_event.event_type != event.event_type
                or event.event_type != "document_version_registered"
            ):
                invalid = True
            if invalid:
                pass
            elif document.deleted_at is not None:
                if job.status in {JobStatus.PENDING, JobStatus.PROCESSING, JobStatus.RETRY_PENDING}:
                    was_processing = job.status == JobStatus.PROCESSING
                    job.status = JobStatus.CANCELED
                    job.canceled_at = now
                    job.last_error = "document was deleted"
                    job.next_attempt_at = None
                    if not was_processing:
                        job.claim_token = None
                        job.claim_expires_at = None
                    version = session.get(DocumentVersion, (event.document_id, event.version))
                    if version is not None and version.status != VersionStatus.ACTIVE:
                        version.status = VersionStatus.FAILED
                return False
            elif job.status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELED}:
                return False
            elif (
                job.status == JobStatus.PROCESSING
                and job.claim_expires_at
                and job.claim_expires_at > now
            ):
                return None
            elif job.next_attempt_at is not None and job.next_attempt_at > now:
                return None
            elif job.attempts >= self._config.worker_max_attempts:
                job.status = JobStatus.FAILED
                job.last_error = "maximum worker attempts exceeded"
                job.claim_token = None
                job.claim_expires_at = None
                job.failed_at = now
                return False
            else:
                token = uuid.uuid4()
                job.status = JobStatus.PROCESSING
                job.attempts += 1
                job.started_at = now
                job.claimed_at = now
                job.claim_token = token
                job.claim_expires_at = now + timedelta(
                    seconds=self._config.worker_job_lease_seconds
                )
                job.last_error = None
                job.failed_at = None
                return JobClaim(token=token, event=event, attempt=job.attempts)
        if invalid:
            self._reject(event.event_id, "stream event does not match its durable ingestion job")
        return "rejected"

    def _renew(self, claim: JobClaim) -> bool:
        with self._session_factory() as session, session.begin():
            now = session.scalar(select(func.now()))
            if now is None:
                raise RuntimeError("PostgreSQL did not return the current time")
            document = session.scalar(
                select(Document)
                .where(
                    Document.id == claim.event.document_id,
                    Document.tenant_id == claim.event.tenant_id,
                )
                .with_for_update()
            )
            if document is None or document.deleted_at is not None:
                return False
            result = session.execute(
                update(IngestionJob)
                .where(
                    IngestionJob.id == claim.event.job_id,
                    IngestionJob.status == JobStatus.PROCESSING,
                    IngestionJob.claim_token == claim.token,
                    IngestionJob.claim_expires_at > now,
                )
                .values(
                    claim_expires_at=now + timedelta(seconds=self._config.worker_job_lease_seconds)
                )
            )
            return result.rowcount == 1

    def _heartbeat(self, claim: JobClaim, stop_event: Event, lease_lost: Event) -> None:
        while not stop_event.wait(self._config.worker_lease_heartbeat_seconds):
            try:
                if not self._renew(claim):
                    lease_lost.set()
                    logger.error(
                        "job lease ownership lost job_id=%s event_id=%s attempt=%s",
                        claim.event.job_id,
                        claim.event.event_id,
                        claim.attempt,
                    )
                    return
            except Exception:
                logger.exception(
                    "job lease heartbeat failed job_id=%s event_id=%s attempt=%s",
                    claim.event.job_id,
                    claim.event.event_id,
                    claim.attempt,
                )

    def _complete(self, claim: JobClaim) -> bool:
        with self._session_factory() as session, session.begin():
            result = session.execute(
                update(IngestionJob)
                .where(
                    IngestionJob.id == claim.event.job_id,
                    IngestionJob.status == JobStatus.PROCESSING,
                    IngestionJob.claim_token == claim.token,
                    IngestionJob.claim_expires_at > func.now(),
                )
                .values(
                    status=JobStatus.COMPLETED,
                    completed_at=func.now(),
                    claim_token=None,
                    claim_expires_at=None,
                    last_error=None,
                    failed_at=None,
                )
            )
            return result.rowcount == 1

    def _fail(self, claim: JobClaim, error: Exception) -> tuple[bool, bool]:
        terminal = False
        with self._session_factory() as session, session.begin():
            now = session.scalar(select(func.now()))
            if now is None:
                raise RuntimeError("PostgreSQL did not return the current time")
            job = session.scalar(
                select(IngestionJob).where(
                    IngestionJob.id == claim.event.job_id,
                    IngestionJob.claim_token == claim.token,
                    IngestionJob.status == JobStatus.PROCESSING,
                    IngestionJob.claim_expires_at > now,
                )
            )
            if job is None:
                return False, False
            terminal = (
                is_permanent_failure(error) or job.attempts >= self._config.worker_max_attempts
            )
            job.status = JobStatus.FAILED if terminal else JobStatus.RETRY_PENDING
            job.last_error = sanitize_failure(error)
            job.next_attempt_at = (
                None
                if terminal
                else now + timedelta(seconds=retry_delay_seconds(job.attempts, self._config))
            )
            job.claim_token = None
            job.claim_expires_at = None
            job.failed_at = now if terminal else None
            return True, terminal

    def process_message(self, message_id: str, fields: dict[str, str]) -> str:
        started = time.monotonic()
        try:
            event = parse_stream_message(message_id, fields)
        except InvalidOutboxEventError as exc:
            event_id = None
            try:
                event_id = uuid.UUID(fields.get("event_id", ""))
            except (AttributeError, ValueError):
                pass
            self._reject(event_id, str(exc))
            self._consumer.acknowledge(message_id)
            increment("rag_worker_jobs_total", operation="worker", outcome="rejected")
            return "rejected"

        claim = self._claim(event)
        if claim == "rejected":
            self._consumer.acknowledge(message_id)
            increment("rag_worker_jobs_total", operation="worker", outcome="rejected")
            return "rejected"
        if claim is False:
            self._consumer.acknowledge(message_id)
            increment("rag_worker_jobs_total", operation="worker", outcome="acknowledged")
            return "acknowledged"
        if claim is None:
            return "deferred"
        assert isinstance(claim, JobClaim)
        worker_session = self._session_factory()
        heartbeat_stop = Event()
        lease_lost = Event()
        heartbeat = threading.Thread(
            target=self._heartbeat,
            args=(claim, heartbeat_stop, lease_lost),
            name=f"ingestion-lease-{claim.event.job_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            with observability_context(
                trace_id=event.trace_id,
                job_id=event.job_id,
                document_id=event.document_id,
                document_version=str(event.version),
                event_id=event.event_id,
            ):
                log_event(logger, "worker.job_started", job_id=event.job_id, attempt=claim.attempt)
                self._coordinator(
                    session=worker_session,
                    object_storage=self._object_storage,
                    qdrant_client=self._qdrant_client,
                    document_id=event.document_id,
                    version=event.version,
                    tenant_id=event.tenant_id,
                    app_settings=self._config,
                    job_id=event.job_id,
                    job_claim_token=claim.token,
                )
        except Exception as exc:
            heartbeat_stop.set()
            heartbeat.join()
            owned, terminal = self._fail(claim, exc)
            if owned and terminal:
                self._consumer.acknowledge(message_id)
            log_event(
                logger,
                "worker.job_failed",
                level=logging.ERROR,
                job_id=event.job_id,
                document_id=event.document_id,
                document_version=event.version,
                event_id=event.event_id,
                attempt=claim.attempt,
                failure_category=type(exc).__name__,
                outcome="failed" if terminal else "retry_pending",
            )
            increment(
                "rag_worker_jobs_total",
                operation="worker",
                outcome="failed" if terminal else "retry_pending",
            )
            if not terminal:
                increment(
                    "rag_ingestion_retries_total", operation="worker", outcome="retry_pending"
                )
            observe(
                "rag_worker_processing_duration_ms",
                elapsed_ms(started),
                operation="worker",
                outcome="failed",
            )
            return "failed" if owned else "deferred"
        finally:
            heartbeat_stop.set()
            heartbeat.join()
            worker_session.close()
        if lease_lost.is_set() or not self._complete(claim):
            logger.warning(
                "job completion deferred after ownership loss job_id=%s event_id=%s attempt=%s",
                event.job_id,
                event.event_id,
                claim.attempt,
            )
            return "deferred"
        self._consumer.acknowledge(message_id)
        log_event(
            logger,
            "worker.job_completed",
            job_id=event.job_id,
            document_id=event.document_id,
            document_version=event.version,
            event_id=event.event_id,
            attempt=claim.attempt,
            outcome="completed",
        )
        increment("rag_worker_jobs_total", operation="worker", outcome="completed")
        observe(
            "rag_worker_processing_duration_ms",
            elapsed_ms(started),
            operation="worker",
            outcome="completed",
        )
        return "completed"

    def run_once(self) -> WorkerReport:
        self._consumer.ensure_group()
        messages = self._consumer.reclaim(
            self._worker_id,
            min_idle_ms=int(self._config.redis_reclaim_idle_seconds * 1000),
            count=self._config.redis_consumer_batch_size,
        )
        if not messages:
            messages = self._consumer.read(
                self._worker_id,
                count=self._config.redis_consumer_batch_size,
                block_ms=self._config.redis_block_timeout_ms,
            )
        report = WorkerReport(read=len(messages))
        for message_id, fields in messages:
            outcome = self.process_message(message_id, fields)
            report = WorkerReport(
                read=report.read,
                completed=report.completed + (outcome == "completed"),
                acknowledged=report.acknowledged
                + (outcome in {"completed", "acknowledged", "rejected"}),
                deferred=report.deferred + (outcome == "deferred"),
                failed=report.failed + (outcome == "failed"),
                rejected=report.rejected + (outcome == "rejected"),
            )
        return report

    def run_poll(self, stop_event: Event) -> None:
        self._consumer.ensure_group()
        while not stop_event.is_set():
            try:
                self.run_once()
            except RedisStreamError:
                logger.exception("worker Redis operation failed")
                stop_event.wait(self._config.outbox_dispatch_poll_interval_seconds)
