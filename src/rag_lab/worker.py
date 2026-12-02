"""Redis Streams ingestion worker with PostgreSQL-fenced job ownership."""

import logging
import socket
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event

from botocore.client import BaseClient
from qdrant_client import QdrantClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings, settings
from rag_lab.db import SessionLocal
from rag_lab.ingestion.coordinator import IngestionResult, ingest_document_version
from rag_lab.models import IngestionJob, JobStatus, OutboxEvent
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


@dataclass(frozen=True, slots=True)
class WorkerReport:
    read: int = 0
    completed: int = 0
    acknowledged: int = 0
    deferred: int = 0
    failed: int = 0
    rejected: int = 0


Coordinator = Callable[..., IngestionResult]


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

    def _claim(self, event: StreamEvent) -> JobClaim | None | bool:
        now = datetime.now(UTC)
        invalid = False
        with self._session_factory() as session, session.begin():
            job = session.scalar(
                select(IngestionJob).where(IngestionJob.id == event.job_id).with_for_update()
            )
            if (
                job is None
                or job.tenant_id != event.tenant_id
                or job.document_id != event.document_id
                or job.version != event.version
                or event.event_type != "document_version_registered"
            ):
                invalid = True
            if invalid:
                pass
            elif job.status in {JobStatus.COMPLETED, JobStatus.FAILED}:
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
                return JobClaim(token=token, event=event)
        if invalid:
            self._reject(event.event_id, "stream event does not match its durable ingestion job")
        return False

    def _complete(self, claim: JobClaim) -> bool:
        with self._session_factory() as session, session.begin():
            result = session.execute(
                update(IngestionJob)
                .where(
                    IngestionJob.id == claim.event.job_id,
                    IngestionJob.status == JobStatus.PROCESSING,
                    IngestionJob.claim_token == claim.token,
                )
                .values(
                    status=JobStatus.COMPLETED,
                    completed_at=datetime.now(UTC),
                    claim_token=None,
                    claim_expires_at=None,
                    last_error=None,
                )
            )
            return result.rowcount == 1

    def _fail(self, claim: JobClaim, error: str) -> tuple[bool, bool]:
        now = datetime.now(UTC)
        terminal = False
        with self._session_factory() as session, session.begin():
            job = session.scalar(
                select(IngestionJob).where(
                    IngestionJob.id == claim.event.job_id,
                    IngestionJob.claim_token == claim.token,
                    IngestionJob.status == JobStatus.PROCESSING,
                )
            )
            if job is None:
                return False, False
            terminal = job.attempts >= self._config.worker_max_attempts
            job.status = JobStatus.FAILED if terminal else JobStatus.RETRY_PENDING
            job.last_error = error[:2000]
            job.next_attempt_at = (
                None
                if terminal
                else now + timedelta(seconds=self._config.outbox_retry_backoff_seconds)
            )
            job.claim_token = None
            job.claim_expires_at = None
            return True, terminal

    def process_message(self, message_id: str, fields: dict[str, str]) -> str:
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
            return "rejected"

        claim = self._claim(event)
        if claim is False:
            self._consumer.acknowledge(message_id)
            return "acknowledged"
        if claim is None:
            return "deferred"
        assert isinstance(claim, JobClaim)
        worker_session = self._session_factory()
        try:
            self._coordinator(
                session=worker_session,
                object_storage=self._object_storage,
                qdrant_client=self._qdrant_client,
                document_id=event.document_id,
                version=event.version,
                tenant_id=event.tenant_id,
                app_settings=self._config,
                job_claim_token=claim.token,
            )
        except Exception as exc:
            owned, terminal = self._fail(claim, str(exc))
            if owned and terminal:
                self._consumer.acknowledge(message_id)
            logger.exception("ingestion failed job_id=%s event_id=%s", event.job_id, event.event_id)
            return "failed" if owned else "deferred"
        finally:
            worker_session.close()
        if not self._complete(claim):
            return "deferred"
        self._consumer.acknowledge(message_id)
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
