"""Durable, bounded cleanup of MinIO objects after document tombstoning."""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from botocore.client import BaseClient
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings, settings
from rag_lab.documents import document_version_object_key
from rag_lab.models import (
    CleanupStatus,
    Document,
    DocumentCleanupTask,
    IngestionJob,
    JobStatus,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ObjectCleanupReport:
    examined: int = 0
    eligible: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0


@dataclass(frozen=True, slots=True)
class _ClaimedTask:
    task_id: uuid.UUID
    token: uuid.UUID
    tenant_id: uuid.UUID
    document_id: uuid.UUID
    version: int
    object_key: str


def _retryable_job(job: IngestionJob | None, now: datetime) -> bool:
    if job is None:
        return False
    if job.status == JobStatus.PROCESSING:
        return job.claim_expires_at is None or job.claim_expires_at > now
    return job.status == JobStatus.CANCELED and (
        job.claim_expires_at is not None and job.claim_expires_at > now
    )


class DocumentObjectReconciler:
    def __init__(
        self,
        *,
        object_storage: BaseClient,
        session_factory: sessionmaker[Session],
        config: Settings = settings,
        bucket: str | None = None,
        batch_size: int | None = None,
    ):
        self._storage = object_storage
        self._session_factory = session_factory
        self._config = config
        self._bucket = bucket or config.minio_bucket
        self._batch_size = batch_size or config.reconciliation_batch_size
        if self._batch_size <= 0:
            raise ValueError("object cleanup batch size must be greater than zero")

    def _eligible_task(self, session: Session, task: DocumentCleanupTask) -> bool:
        now = session.scalar(select(func.now()))
        if now is None:
            raise RuntimeError("PostgreSQL did not return the current time")
        if task.next_attempt_at is not None and task.next_attempt_at > now:
            return False
        if (
            task.status == CleanupStatus.FAILED
            and task.attempts >= self._config.worker_max_attempts
        ):
            return False
        document = session.scalar(
            select(Document)
            .where(
                Document.id == task.document_id,
                Document.tenant_id == task.tenant_id,
                Document.deleted_at.is_not(None),
            )
            .with_for_update()
        )
        if document is None or task.object_key != document_version_object_key(
            task.document_id, task.version
        ):
            return False
        jobs = session.scalars(
            select(IngestionJob).where(
                IngestionJob.document_id == task.document_id,
                IngestionJob.version == task.version,
            )
        ).all()
        return not any(_retryable_job(job, now) for job in jobs)

    def _claim(self) -> _ClaimedTask | None:
        with self._session_factory() as session, session.begin():
            now = session.scalar(select(func.now()))
            if now is None:
                raise RuntimeError("PostgreSQL did not return the current time")
            tasks = session.scalars(
                select(DocumentCleanupTask)
                .where(
                    or_(
                        DocumentCleanupTask.status.in_(
                            [CleanupStatus.PENDING, CleanupStatus.RETRY_PENDING]
                        ),
                        (
                            (DocumentCleanupTask.status == CleanupStatus.FAILED)
                            & (DocumentCleanupTask.attempts < self._config.worker_max_attempts)
                        ),
                        (
                            (DocumentCleanupTask.status == CleanupStatus.PROCESSING)
                            & (DocumentCleanupTask.claim_expires_at <= now)
                            & (DocumentCleanupTask.attempts < self._config.worker_max_attempts)
                        ),
                    ),
                    (DocumentCleanupTask.next_attempt_at.is_(None))
                    | (DocumentCleanupTask.next_attempt_at <= now),
                )
                .order_by(DocumentCleanupTask.created_at)
                .limit(self._batch_size)
                .with_for_update(skip_locked=True)
            ).all()
            task = next(
                (candidate for candidate in tasks if self._eligible_task(session, candidate)), None
            )
            if task is None:
                return None
            token = uuid.uuid4()
            task.status = CleanupStatus.PROCESSING
            task.attempts += 1
            task.started_at = now
            task.claim_token = token
            task.claim_expires_at = now + timedelta(seconds=self._config.worker_job_lease_seconds)
            task.last_error = None
            return _ClaimedTask(
                task_id=task.id,
                token=token,
                tenant_id=task.tenant_id,
                document_id=task.document_id,
                version=task.version,
                object_key=task.object_key,
            )

    def _mark_completed(self, claimed: _ClaimedTask) -> bool:
        with self._session_factory() as session, session.begin():
            task = session.scalar(
                select(DocumentCleanupTask)
                .where(
                    DocumentCleanupTask.id == claimed.task_id,
                    DocumentCleanupTask.claim_token == claimed.token,
                    DocumentCleanupTask.status == CleanupStatus.PROCESSING,
                )
                .with_for_update()
            )
            if task is None:
                return False
            task.status = CleanupStatus.COMPLETED
            task.completed_at = datetime.now(UTC)
            task.claim_token = None
            task.claim_expires_at = None
            return True

    def _mark_failed(self, claimed: _ClaimedTask, error: Exception) -> None:
        with self._session_factory() as session, session.begin():
            task = session.scalar(
                select(DocumentCleanupTask).where(
                    DocumentCleanupTask.id == claimed.task_id,
                    DocumentCleanupTask.claim_token == claimed.token,
                    DocumentCleanupTask.status == CleanupStatus.PROCESSING,
                )
            )
            if task is None:
                return
            terminal = task.attempts >= self._config.worker_max_attempts
            task.status = CleanupStatus.FAILED if terminal else CleanupStatus.RETRY_PENDING
            task.last_error = f"{type(error).__name__}: {error}"[:2000]
            task.failed_at = datetime.now(UTC) if terminal else None
            task.next_attempt_at = (
                None
                if terminal
                else datetime.now(UTC) + timedelta(seconds=self._config.worker_retry_base_seconds)
            )
            task.claim_token = None
            task.claim_expires_at = None

    def reconcile(self, *, dry_run: bool) -> ObjectCleanupReport:
        with self._session_factory() as session:
            tasks = session.scalars(
                select(DocumentCleanupTask)
                .where(
                    DocumentCleanupTask.status.in_(
                        [
                            CleanupStatus.PENDING,
                            CleanupStatus.RETRY_PENDING,
                            CleanupStatus.FAILED,
                        ]
                    )
                )
                .order_by(DocumentCleanupTask.created_at)
                .limit(self._batch_size)
            ).all()
            examined = len(tasks)
            eligible = 0
            for task in tasks:
                try:
                    if self._eligible_task(session, task):
                        eligible += 1
                except Exception:
                    logger.exception("object cleanup eligibility check failed task_id=%s", task.id)
            if dry_run:
                return ObjectCleanupReport(
                    examined=examined,
                    eligible=eligible,
                    skipped=examined - eligible,
                )

        report = ObjectCleanupReport(
            examined=examined,
            eligible=eligible,
            skipped=examined - eligible,
        )
        for _ in range(eligible):
            claimed = self._claim()
            if claimed is None:
                break
            try:
                self._storage.delete_object(Bucket=self._bucket, Key=claimed.object_key)
            except Exception as exc:
                self._mark_failed(claimed, exc)
                report = ObjectCleanupReport(
                    examined=report.examined,
                    eligible=report.eligible,
                    deleted=report.deleted,
                    skipped=report.skipped,
                    failed=report.failed + 1,
                )
                continue
            if self._mark_completed(claimed):
                report = ObjectCleanupReport(
                    examined=report.examined,
                    eligible=report.eligible,
                    deleted=report.deleted + 1,
                    skipped=report.skipped,
                    failed=report.failed,
                )
        return report
