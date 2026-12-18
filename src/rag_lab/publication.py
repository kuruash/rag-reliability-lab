import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rag_lab.models import Document, DocumentVersion, IndexManifest, IngestionJob, VersionStatus
from rag_lab.observability import increment, log_event

logger = logging.getLogger(__name__)


class PublicationError(ValueError):
    """Raised when a version is not eligible for publication."""


def publish_version(
    session: Session,
    document_id: uuid.UUID,
    version: int,
    *,
    tenant_id: uuid.UUID,
    index_config_hash: str,
    job_id: uuid.UUID | None = None,
    job_claim_token: uuid.UUID | None = None,
) -> None:
    """Publish an indexed current version in one transaction."""
    with session.begin():
        document_query = select(Document).where(
            Document.id == document_id,
            Document.tenant_id == tenant_id,
        )
        document = session.execute(document_query.with_for_update()).scalar_one_or_none()
        if document is None:
            raise PublicationError("document does not exist for the expected tenant")

        if (job_id is None) != (job_claim_token is None):
            raise PublicationError("job ownership must include both job ID and claim token")
        if job_id is not None and job_claim_token is not None:
            job_query = select(IngestionJob).where(
                IngestionJob.id == job_id,
                IngestionJob.document_id == document_id,
                IngestionJob.version == version,
                IngestionJob.status == "processing",
                IngestionJob.claim_token == job_claim_token,
                IngestionJob.claim_expires_at > func.now(),
            )
            job_query = job_query.where(IngestionJob.tenant_id == tenant_id)
            job = session.execute(job_query.with_for_update()).scalar_one_or_none()
            if job is None:
                raise PublicationError("worker no longer owns the ingestion job")
        if session.get(IndexManifest, (document_id, version, index_config_hash)) is None:
            raise PublicationError("verified index manifest is missing")
        candidate = session.execute(
            select(DocumentVersion)
            .where(
                DocumentVersion.document_id == document_id,
                DocumentVersion.version == version,
            )
            .with_for_update()
        ).scalar_one()

        if document.deleted_at is not None:
            raise PublicationError("cannot publish a deleted document")
        if document.desired_version != version:
            raise PublicationError("version is no longer the latest desired version")
        if candidate.status != VersionStatus.INDEXED:
            raise PublicationError("only an indexed version can be published")
        if document.active_version is not None and version <= document.active_version:
            raise PublicationError("publication must be monotonic")

        if document.active_version is not None:
            previous = session.execute(
                select(DocumentVersion).where(
                    DocumentVersion.document_id == document_id,
                    DocumentVersion.version == document.active_version,
                )
            ).scalar_one()
            previous.status = VersionStatus.SUPERSEDED

        candidate.status = VersionStatus.ACTIVE
        document.active_version = version

    increment("rag_document_publications_total", operation="publication", outcome="active")
    log_event(
        logger,
        "document.version_activated",
        document_id=document_id,
        document_version=version,
    )
