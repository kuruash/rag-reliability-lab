import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from botocore.client import BaseClient
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_lab.chunking import chunk_pages
from rag_lab.config import Settings, settings
from rag_lab.documents import document_version_object_key
from rag_lab.embeddings import EmbeddingProvider, create_embedding_provider
from rag_lab.indexing import IndexConfiguration, IndexingError, index_chunks
from rag_lab.models import (
    Document,
    DocumentVersion,
    IndexManifest,
    IngestionJob,
    JobStatus,
    VersionStatus,
)
from rag_lab.parsing import PdfProcessingError, parse_pdf
from rag_lab.publication import PublicationError, publish_version


class IngestionError(RuntimeError):
    """Base error for synchronous ingestion failures."""


class SourceStorageError(IngestionError):
    """Raised when the immutable source object cannot be retrieved."""


class SourceIntegrityError(IngestionError):
    """Raised when the retrieved source does not match PostgreSQL metadata."""


class DocumentProcessingError(IngestionError):
    """Raised when parsing or chunking cannot produce ingestible text."""


class IngestionPublicationError(IngestionError):
    """Raised when an indexed version cannot be safely published."""


class IngestionCanceledError(IngestionError):
    """Raised when deletion has revoked this ingestion attempt."""


@dataclass(frozen=True, slots=True)
class IngestionResult:
    document_id: uuid.UUID
    version: int
    chunk_count: int
    index_config_hash: str
    status: VersionStatus


def _require_clean_session(session: Session) -> None:
    if session.in_transaction():
        raise IngestionError("ingestion requires a session without an active transaction")


def _load_version_metadata(
    session: Session,
    document_id: uuid.UUID,
    version: int,
    tenant_id: uuid.UUID,
) -> tuple[str, str]:
    with session.begin():
        row = session.execute(
            select(Document, DocumentVersion)
            .join(
                DocumentVersion,
                (DocumentVersion.document_id == Document.id) & (DocumentVersion.version == version),
            )
            .where(Document.id == document_id, Document.tenant_id == tenant_id)
        ).one_or_none()
        if row is None:
            raise IngestionError("document version does not exist for the requested tenant")
        _, document_version = row
        return document_version.object_key, document_version.sha256


def _retrieve_source(
    object_storage: BaseClient,
    *,
    bucket: str,
    object_key: str,
    expected_sha256: str,
) -> bytes:
    try:
        response = object_storage.get_object(Bucket=bucket, Key=object_key)
        try:
            content = response["Body"].read()
            content_length = response.get("ContentLength")
            content_type = response.get("ContentType")
        finally:
            response["Body"].close()
    except Exception as exc:
        raise SourceStorageError("the document source could not be retrieved") from exc

    if content_length is not None and content_length != len(content):
        raise SourceIntegrityError("the retrieved source length does not match object metadata")
    if content_type is not None and content_type != "application/pdf":
        raise SourceIntegrityError("the stored source is not an application/pdf object")
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise SourceIntegrityError("the retrieved source checksum does not match PostgreSQL")
    return content


def _verify_manifest(
    session: Session,
    *,
    document_id: uuid.UUID,
    version: int,
    tenant_id: uuid.UUID,
    config: IndexConfiguration,
    chunk_count: int,
) -> tuple[str, VersionStatus]:
    with session.begin():
        document = session.scalar(select(Document).where(Document.id == document_id))
        document_version = session.get(DocumentVersion, (document_id, version))
        manifest = session.get(IndexManifest, (document_id, version, config.hash))
        if (
            document is None
            or document_version is None
            or document.tenant_id != tenant_id
            or manifest is None
        ):
            raise IngestionError("verified index manifest is missing")
        if manifest.expected_chunk_count != chunk_count:
            raise IngestionError("verified index manifest has an unexpected chunk count")
        if manifest.collection_name != config.collection_name:
            raise IngestionError("verified index manifest has an unexpected collection")
        if manifest.embedding_model != config.embedding_model:
            raise IngestionError("verified index manifest has an unexpected embedding model")
        if manifest.model_revision != config.model_revision:
            raise IngestionError("verified index manifest has an unexpected model revision")
        if manifest.embedding_dimension != config.embedding_dimension:
            raise IngestionError("verified index manifest has an unexpected dimension")
        if manifest.distance_metric != config.distance_metric:
            raise IngestionError("verified index manifest has an unexpected distance metric")
        return manifest.index_config_hash, document_version.status


def _ensure_ingestion_allowed(
    session: Session,
    *,
    document_id: uuid.UUID,
    version: int,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID | None,
    job_claim_token: uuid.UUID | None,
) -> None:
    with session.begin():
        document = session.scalar(
            select(Document)
            .where(Document.id == document_id, Document.tenant_id == tenant_id)
            .with_for_update()
        )
        if document is None:
            raise IngestionError("document version does not exist for the requested tenant")
        if document.deleted_at is not None:
            raise IngestionCanceledError("document was deleted before ingestion could continue")
        if job_id is not None or job_claim_token is not None:
            job = session.scalar(
                select(IngestionJob).where(
                    IngestionJob.id == job_id,
                    IngestionJob.document_id == document_id,
                    IngestionJob.version == version,
                    IngestionJob.tenant_id == tenant_id,
                    IngestionJob.status == JobStatus.PROCESSING,
                    IngestionJob.claim_token == job_claim_token,
                )
            )
            if job is None:
                raise IngestionCanceledError("ingestion job ownership is no longer valid")


def _update_job(
    session: Session,
    *,
    document_id: uuid.UUID,
    version: int,
    status: JobStatus,
    error: str | None = None,
) -> None:
    with session.begin():
        job = session.scalar(
            select(IngestionJob).where(
                IngestionJob.document_id == document_id,
                IngestionJob.version == version,
            )
        )
        if job is None:
            return
        job.status = status
        if status == JobStatus.PROCESSING:
            job.attempts += 1
            job.started_at = datetime.now(UTC)
            job.completed_at = None
            job.last_error = None
        elif status == JobStatus.COMPLETED:
            job.completed_at = datetime.now(UTC)
            job.last_error = None
        else:
            job.last_error = error


def _ingest_document_version(
    *,
    session: Session,
    object_storage: BaseClient,
    qdrant_client: QdrantClient,
    document_id: uuid.UUID,
    version: int,
    tenant_id: uuid.UUID,
    embedding_provider: EmbeddingProvider | None = None,
    config: IndexConfiguration | None = None,
    app_settings: Settings = settings,
    job_id: uuid.UUID | None = None,
    job_claim_token: uuid.UUID | None = None,
) -> IngestionResult:
    """Synchronously ingest, verify, and publish one trusted document version."""
    _require_clean_session(session)
    object_key, expected_sha256 = _load_version_metadata(session, document_id, version, tenant_id)
    if object_key != document_version_object_key(document_id, version):
        raise SourceIntegrityError("the stored source object reference is invalid")
    _ensure_ingestion_allowed(
        session,
        document_id=document_id,
        version=version,
        tenant_id=tenant_id,
        job_id=job_id,
        job_claim_token=job_claim_token,
    )
    source = _retrieve_source(
        object_storage,
        bucket=app_settings.minio_bucket,
        object_key=object_key,
        expected_sha256=expected_sha256,
    )

    try:
        pages = parse_pdf(source)
        chunks = chunk_pages(
            pages,
            document_id=document_id,
            version=version,
            chunk_size=app_settings.chunk_size,
            overlap=app_settings.chunk_overlap,
        )
    except PdfProcessingError as exc:
        raise DocumentProcessingError(str(exc)) from exc
    if not chunks:
        raise DocumentProcessingError("the PDF produced no text chunks")

    _ensure_ingestion_allowed(
        session,
        document_id=document_id,
        version=version,
        tenant_id=tenant_id,
        job_id=job_id,
        job_claim_token=job_claim_token,
    )

    index_config = config or IndexConfiguration.from_settings(app_settings)
    provider = embedding_provider or create_embedding_provider(app_settings)
    try:
        index_chunks(
            session=session,
            qdrant_client=qdrant_client,
            chunks=chunks,
            provider=provider,
            tenant_id=tenant_id,
            config=index_config,
            upsert_batch_size=app_settings.qdrant_upsert_batch_size,
        )
    except IndexingError as exc:
        raise IngestionError(str(exc)) from exc

    index_config_hash, status = _verify_manifest(
        session,
        document_id=document_id,
        version=version,
        tenant_id=tenant_id,
        config=index_config,
        chunk_count=len(chunks),
    )
    if status == VersionStatus.ACTIVE:
        return IngestionResult(
            document_id=document_id,
            version=version,
            chunk_count=len(chunks),
            index_config_hash=index_config_hash,
            status=VersionStatus.ACTIVE,
        )

    try:
        publish_version(
            session,
            document_id,
            version,
            tenant_id=tenant_id,
            index_config_hash=index_config.hash,
            job_id=job_id,
            job_claim_token=job_claim_token,
        )
    except PublicationError as exc:
        raise IngestionPublicationError(str(exc)) from exc

    return IngestionResult(
        document_id=document_id,
        version=version,
        chunk_count=len(chunks),
        index_config_hash=index_config_hash,
        status=VersionStatus.ACTIVE,
    )


def ingest_document_version(
    *,
    session: Session,
    object_storage: BaseClient,
    qdrant_client: QdrantClient,
    document_id: uuid.UUID,
    version: int,
    tenant_id: uuid.UUID,
    embedding_provider: EmbeddingProvider | None = None,
    config: IndexConfiguration | None = None,
    app_settings: Settings = settings,
    job_id: uuid.UUID | None = None,
    job_claim_token: uuid.UUID | None = None,
) -> IngestionResult:
    """Track one durable job while delegating processing to the coordinator."""
    if job_claim_token is None:
        _update_job(
            session,
            document_id=document_id,
            version=version,
            status=JobStatus.PROCESSING,
        )
    try:
        result = _ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant_client,
            document_id=document_id,
            version=version,
            tenant_id=tenant_id,
            embedding_provider=embedding_provider,
            config=config,
            app_settings=app_settings,
            job_id=job_id,
            job_claim_token=job_claim_token,
        )
    except Exception as exc:
        if job_claim_token is None:
            _update_job(
                session,
                document_id=document_id,
                version=version,
                status=JobStatus.RETRY_PENDING,
                error=str(exc),
            )
        raise
    if job_claim_token is None:
        _update_job(
            session,
            document_id=document_id,
            version=version,
            status=JobStatus.COMPLETED,
        )
    return result
