import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from rag_lab.config import Settings, settings
from rag_lab.db import SessionLocal
from rag_lab.models import OutboxEvent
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
                )
                row.claim_token = claim_token
                row.claimed_at = now
                row.claim_expires_at = lease_expires_at
                row.next_attempt_at = None
                row.attempts += 1
                claimed.append(ClaimedEvent(row.id, claim_token, event))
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
        claimed = self._claim_events()
        published = 0
        failed = 0
        for item in claimed:
            try:
                self._publisher.publish(item.event)
                if self._acknowledge(item):
                    published += 1
                else:
                    failed += 1
                    logger.warning(
                        "outbox acknowledgement lost", extra={"event_id": str(item.event_id)}
                    )
            except Exception as exc:
                failed += 1
                self._record_failure(item, exc)
                logger.warning(
                    "outbox event publication failed",
                    extra={"event_id": str(item.event_id), "error": str(exc)},
                )
        return DispatchReport(claimed=len(claimed), published=published, failed=failed)

    def run_poll(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            self.dispatch_once()
            stop_event.wait(self._poll_interval_seconds)
