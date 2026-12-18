import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from rag_lab.config import Settings, settings
from rag_lab.db import SessionLocal
from rag_lab.models import OutboxEvent
from rag_lab.observability import elapsed_ms, increment, log_event, new_trace_id, observe, set_gauge
from rag_lab.redis_streams import (
    RedisStreamPublisher,
    StreamEvent,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DispatchReport:
    claimed: int
    published: int
    failed: int


@dataclass(frozen=True, slots=True)
class ClaimedEvent:
    event_id: uuid.UUID
    claim_token: uuid.UUID
    event: StreamEvent
    attempt: int


class OutboxDispatcher:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] = SessionLocal,
        publisher: RedisStreamPublisher,
        config: Settings = settings,
    ):
        self._session_factory = session_factory
        self._publisher = publisher
        self._batch_size = config.outbox_dispatch_batch_size
        self._lease_seconds = config.outbox_claim_lease_seconds
        self._retry_backoff_seconds = config.outbox_retry_backoff_seconds
        self._poll_interval_seconds = config.outbox_dispatch_poll_interval_seconds

    def _claim_events(self) -> list[ClaimedEvent]:
        now = datetime.now(UTC)
        lease_expires_at = now + timedelta(seconds=self._lease_seconds)
        claimed: list[ClaimedEvent] = []
        with self._session_factory() as session, session.begin():
            rows = session.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.published_at.is_(None),
                    OutboxEvent.rejected_at.is_(None),
                    or_(
                        OutboxEvent.next_attempt_at.is_(None),
                        OutboxEvent.next_attempt_at <= now,
                    ),
                    or_(
                        OutboxEvent.claim_expires_at.is_(None),
                        OutboxEvent.claim_expires_at <= now,
                    ),
                )
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
                .limit(self._batch_size)
                .with_for_update(skip_locked=True)
            ).all()
            for row in rows:
                claim_token = uuid.uuid4()
                payload = dict(row.payload)
                payload.setdefault("payload_schema_version", 1)
                try:
                    payload_schema_version = int(payload["payload_schema_version"])
                except (KeyError, TypeError, ValueError):
                    payload_schema_version = 0
                event = StreamEvent(
                    event_id=row.id,
                    job_id=row.job_id,
                    tenant_id=row.tenant_id,
                    document_id=row.document_id,
                    version=row.version,
                    event_type=row.event_type,
                    payload_schema_version=payload_schema_version,
                    payload=payload,
                    trace_id=new_trace_id(),
                )
                row.claim_token = claim_token
                row.claimed_at = now
                row.claim_expires_at = lease_expires_at
                row.next_attempt_at = None
                row.attempts += 1
                claimed.append(ClaimedEvent(row.id, claim_token, event, row.attempts))
        return claimed

    def _acknowledge(self, claimed: ClaimedEvent) -> bool:
        with self._session_factory() as session, session.begin():
            row = session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.id == claimed.event_id,
                    OutboxEvent.claim_token == claimed.claim_token,
                    OutboxEvent.published_at.is_(None),
                )
            )
            if row is None:
                return False
            row.published_at = datetime.now(UTC)
            row.claim_token = None
            row.claimed_at = None
            row.claim_expires_at = None
            row.last_error = None
            return True

    def _record_failure(self, claimed: ClaimedEvent, error: Exception) -> None:
        retry_at = datetime.now(UTC) + timedelta(seconds=self._retry_backoff_seconds)
        with self._session_factory() as session, session.begin():
            row = session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.id == claimed.event_id,
                    OutboxEvent.claim_token == claimed.claim_token,
                    OutboxEvent.published_at.is_(None),
                )
            )
            if row is None:
                return
            row.last_error = str(error)
            row.next_attempt_at = retry_at
            row.claim_token = None
            row.claimed_at = None
            row.claim_expires_at = None

    def dispatch_once(self) -> DispatchReport:
        started = time.monotonic()
        claimed = self._claim_events()
        increment("rag_outbox_claimed_total", len(claimed), operation="dispatch")
        try:
            with self._session_factory() as session:
                backlog = session.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.published_at.is_(None), OutboxEvent.rejected_at.is_(None))
                )
            set_gauge("rag_outbox_backlog", backlog or 0, operation="dispatch")
        except Exception:
            logger.debug("outbox backlog telemetry unavailable", exc_info=True)
        published = 0
        failed = 0
        for item in claimed:
            try:
                self._publisher.publish(item.event)
                if self._acknowledge(item):
                    published += 1
                    increment(
                        "rag_outbox_publications_total", operation="dispatch", outcome="success"
                    )
                    log_event(
                        logger,
                        "outbox.published",
                        event_id=item.event_id,
                        job_id=item.event.job_id,
                        document_id=item.event.document_id,
                        document_version=item.event.version,
                    )
                else:
                    failed += 1
                    increment(
                        "rag_outbox_publications_total", operation="dispatch", outcome="ack_failed"
                    )
                    log_event(
                        logger,
                        "outbox.acknowledgement_lost",
                        level=logging.WARNING,
                        event_id=item.event_id,
                        job_id=item.event.job_id,
                        document_id=item.event.document_id,
                        document_version=item.event.version,
                    )
            except Exception as exc:
                failed += 1
                self._record_failure(item, exc)
                increment("rag_outbox_publications_total", operation="dispatch", outcome="failed")
                log_event(
                    logger,
                    "outbox.publication_failed",
                    level=logging.WARNING,
                    event_id=item.event_id,
                    job_id=item.event.job_id,
                    document_id=item.event.document_id,
                    document_version=item.event.version,
                    failure_category=type(exc).__name__,
                    retry_attempt=item.attempt,
                )
        observe("rag_outbox_dispatch_duration_ms", elapsed_ms(started), operation="dispatch")
        return DispatchReport(claimed=len(claimed), published=published, failed=failed)

    def run_poll(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            self.dispatch_once()
            stop_event.wait(self._poll_interval_seconds)
