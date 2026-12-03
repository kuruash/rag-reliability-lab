"""Bounded, PostgreSQL-authorized cleanup of derived Qdrant points."""

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from qdrant_client import QdrantClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import Settings, settings
from rag_lab.db import SessionLocal
from rag_lab.indexing import IndexConfiguration
from rag_lab.models import (
    Document,
    DocumentVersion,
    IndexManifest,
    IngestionJob,
    JobStatus,
    VersionStatus,
)

logger = logging.getLogger(__name__)

CleanupReason = Literal[
    "superseded",
    "terminal_failure",
    "deleted_document",
    "abandoned_configuration",
]


class ReconciliationError(RuntimeError):
    """Raised when Qdrant cannot be safely inspected."""


@dataclass(frozen=True, slots=True)
class CleanupCandidate:
    point_id: str
    tenant_id: uuid.UUID
    document_id: uuid.UUID
    version: int
    index_config_hash: str


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    examined: int = 0
    eligible: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0


def candidate_from_payload(
    point_id: Any, payload: dict[str, Any] | None
) -> CleanupCandidate | None:
    """Parse only complete identity metadata; malformed points are never deleted."""
    payload = payload or {}
    try:
        return CleanupCandidate(
            point_id=str(point_id),
            tenant_id=uuid.UUID(str(payload["tenant_id"])),
            document_id=uuid.UUID(str(payload["document_id"])),
            version=int(payload["version"]),
            index_config_hash=str(payload["index_config_hash"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


class QdrantReconciler:
    def __init__(
        self,
        *,
        qdrant_client: QdrantClient,
        session_factory: sessionmaker[Session] = SessionLocal,
        config: Settings = settings,
        index_config: IndexConfiguration | None = None,
        batch_size: int | None = None,
    ):
        self._qdrant = qdrant_client
        self._session_factory = session_factory
        self._config = config
        self._index_config = index_config or IndexConfiguration.from_settings(config)
        self._batch_size = batch_size or config.reconciliation_batch_size
        if self._batch_size <= 0:
            raise ValueError("reconciliation batch size must be greater than zero")

    def _scan(self) -> tuple[int, list[CleanupCandidate]]:
        try:
            records, _ = self._qdrant.scroll(
                collection_name=self._index_config.collection_name,
                limit=self._batch_size,
                with_payload=True,
                with_vectors=False,
            )
        except Exception as exc:
            raise ReconciliationError("Qdrant reconciliation scan failed") from exc
        candidates = [
            candidate
            for record in records
            if (candidate := candidate_from_payload(record.id, record.payload)) is not None
        ]
        return len(records), candidates

    @staticmethod
    def _job_is_in_flight(job: IngestionJob | None, now) -> bool:
        return job is not None and (
            job.status in {JobStatus.PENDING, JobStatus.PROCESSING, JobStatus.RETRY_PENDING}
            or (
                job.status == JobStatus.CANCELED
                and job.claim_expires_at is not None
                and job.claim_expires_at > now
            )
        )

    def _decision(
        self,
        session: Session,
        candidate: CleanupCandidate,
    ) -> CleanupReason | None:
        """Return a reason only when PostgreSQL authorizes physical deletion."""
        document = session.scalar(
            select(Document)
            .where(
                Document.id == candidate.document_id,
                Document.tenant_id == candidate.tenant_id,
            )
            .with_for_update()
        )
        if document is None:
            return None
        version = session.scalar(
            select(DocumentVersion)
            .where(
                DocumentVersion.document_id == candidate.document_id,
                DocumentVersion.version == candidate.version,
            )
            .with_for_update()
        )
        if version is None:
            return None
        job = session.scalar(
            select(IngestionJob)
            .where(
                IngestionJob.document_id == candidate.document_id,
                IngestionJob.version == candidate.version,
            )
            .with_for_update()
        )

        now = session.scalar(select(func.now()))
        if now is None:
            raise ReconciliationError("PostgreSQL did not return the current time")

        if document.deleted_at is not None:
            if self._job_is_in_flight(job, now):
                return None
            return "deleted_document"

        if document.active_version == candidate.version:
            if self._job_is_in_flight(job, now):
                return None
            # The current runtime configuration is the approved retrieval configuration.
            if candidate.index_config_hash == self._index_config.hash:
                return None
            approved_manifest = session.get(
                IndexManifest,
                (candidate.document_id, candidate.version, self._index_config.hash),
            )
            if approved_manifest is not None:
                return "abandoned_configuration"
            return None

        if self._job_is_in_flight(job, now):
            return None
        if version.status == VersionStatus.SUPERSEDED:
            return "superseded"
        if job is not None and job.status == JobStatus.FAILED:
            return "terminal_failure"
        if version.status == VersionStatus.FAILED:
            return "terminal_failure"
        if version.status == VersionStatus.INDEXED and (
            document.desired_version > candidate.version
            or (document.active_version is not None and document.active_version > candidate.version)
        ):
            return "superseded"
        return None

    def _process_candidate(
        self,
        candidate: CleanupCandidate,
        *,
        dry_run: bool,
    ) -> tuple[bool, bool]:
        """Return (eligible, deleted), holding lifecycle locks through deletion."""
        with self._session_factory() as session, session.begin():
            reason = self._decision(session, candidate)
            if reason is None:
                return False, False
            logger.info(
                "reconciliation candidate point_id=%s tenant_id=%s document_id=%s "
                "version=%s config=%s reason=%s dry_run=%s",
                candidate.point_id,
                candidate.tenant_id,
                candidate.document_id,
                candidate.version,
                candidate.index_config_hash,
                reason,
                dry_run,
            )
            if dry_run:
                return True, False
            try:
                self._qdrant.delete(
                    collection_name=self._index_config.collection_name,
                    points_selector=[candidate.point_id],
                    wait=True,
                )
            except Exception as exc:
                logger.error(
                    "reconciliation deletion failed point_id=%s tenant_id=%s "
                    "document_id=%s version=%s reason=%s error=%s",
                    candidate.point_id,
                    candidate.tenant_id,
                    candidate.document_id,
                    candidate.version,
                    reason,
                    type(exc).__name__,
                )
                raise
            return True, True

    def reconcile(self, *, dry_run: bool) -> ReconciliationReport:
        scanned, candidates = self._scan()
        report = ReconciliationReport(examined=scanned, skipped=scanned - len(candidates))
        for candidate in candidates:
            try:
                eligible, deleted = self._process_candidate(candidate, dry_run=dry_run)
            except Exception:
                report = ReconciliationReport(
                    examined=report.examined,
                    eligible=report.eligible + 1,
                    deleted=report.deleted,
                    skipped=report.skipped,
                    failed=report.failed + 1,
                )
                continue
            report = ReconciliationReport(
                examined=report.examined,
                eligible=report.eligible + eligible,
                deleted=report.deleted + deleted,
                skipped=report.skipped + (not eligible),
                failed=report.failed,
            )
        return report
