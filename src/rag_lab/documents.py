import hashlib
import logging
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from botocore.client import BaseClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from rag_lab.config import Settings, settings
from rag_lab.models import (
    CleanupStatus,
    Document,
    DocumentCleanupTask,
    DocumentVersion,
    IngestionJob,
    JobStatus,
    OutboxEvent,
    Tenant,
    User,
    VersionStatus,
)
from rag_lab.storage_clients import StorageConnectionError, ensure_minio_bucket

logger = logging.getLogger(__name__)

DEV_TENANT_ID: Final = uuid.UUID("00000000-0000-4000-8000-000000000001")
DEV_USER_ID: Final = uuid.UUID("00000000-0000-4000-8000-000000000002")


class UploadValidationError(ValueError):
    """Base class for client-correctable upload errors."""


class UploadTooLargeError(UploadValidationError):
    """Raised when an upload exceeds the configured byte limit."""


class UploadStorageError(ConnectionError):
    """Raised when the original bytes cannot be stored."""


class UploadPersistenceError(RuntimeError):
    """Raised when document metadata cannot be persisted."""


class DocumentNameConflictError(UploadPersistenceError):
    """Raised when the tenant already has a document with the same name."""


class DocumentNotFoundError(UploadPersistenceError):
    """Raised when a trusted tenant cannot access a document."""


class DeletedDocumentError(UploadValidationError):
    """Raised when a deleted document cannot accept a replacement."""


class DocumentDeletionError(RuntimeError):
    """Raised when a document tombstone cannot be committed."""


@dataclass(frozen=True)
class StoredDocument:
    document_id: uuid.UUID
    version: int
    status: VersionStatus
    job_id: uuid.UUID


@dataclass(frozen=True)
class StoredDocumentVersion:
    document_id: uuid.UUID
    version: int
    status: VersionStatus
    desired_version: int
    active_version: int | None
    job_id: uuid.UUID


def document_version_object_key(document_id: uuid.UUID, version: int) -> str:
    """Return the only object-key shape accepted for a document version."""
    return f"documents/{document_id}/versions/{version}/source.pdf"


def _register_ingestion_job(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    version: int,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    session.add(
        IngestionJob(
            id=job_id,
            tenant_id=tenant_id,
            document_id=document_id,
            version=version,
            status=JobStatus.PENDING,
        )
    )
    session.add(
        OutboxEvent(
            id=uuid.uuid4(),
            job_id=job_id,
            tenant_id=tenant_id,
            document_id=document_id,
            version=version,
            event_type="document_version_registered",
            payload={
                "job_id": str(job_id),
                "tenant_id": str(tenant_id),
                "document_id": str(document_id),
                "version": version,
                "payload_schema_version": 1,
            },
        )
    )
    return job_id


def document_name_from_filename(filename: str | None) -> str:
    if not filename:
        raise UploadValidationError("a PDF filename is required")
    document_name = PurePosixPath(filename.replace("\\", "/")).name
    if not document_name:
        raise UploadValidationError("a PDF filename is required")
    return document_name


def validate_pdf_upload(
    content: bytes,
    content_type: str | None,
    max_size_bytes: int = settings.max_upload_size_bytes,
) -> None:
    if content_type != "application/pdf":
        raise UploadValidationError("content type must be application/pdf")
    if len(content) > max_size_bytes:
        raise UploadTooLargeError(f"PDF uploads must be {max_size_bytes} bytes or smaller")
    if not content.startswith(b"%PDF-"):
        raise UploadValidationError("file does not have a valid PDF signature")


def _ensure_development_identity(session: Session) -> Tenant:
    tenant = session.get(Tenant, DEV_TENANT_ID)
    if tenant is None:
        tenant = Tenant(id=DEV_TENANT_ID, name="development-tenant")
        session.add(tenant)

    if session.get(User, DEV_USER_ID) is None:
        session.add(
            User(
                id=DEV_USER_ID,
                tenant_id=DEV_TENANT_ID,
                email="development-user@example.invalid",
                role="member",
            )
        )
    return tenant


def _cleanup_object(client: BaseClient, bucket: str, object_key: str) -> None:
    try:
        client.delete_object(Bucket=bucket, Key=object_key)
    except Exception:
        logger.exception(
            "orphaned uploaded object requires reconciliation",
            extra={"bucket": bucket, "object_key": object_key},
        )


def store_document_upload(
    *,
    content: bytes,
    filename: str | None,
    content_type: str | None,
    session: Session,
    object_storage: BaseClient,
    tenant_id: uuid.UUID | None = None,
    config: Settings = settings,
) -> StoredDocument:
    document_name = document_name_from_filename(filename)
    validate_pdf_upload(content, content_type, config.max_upload_size_bytes)

    document_id = uuid.uuid4()
    version = 1
    object_key = document_version_object_key(document_id, version)
    checksum = hashlib.sha256(content).hexdigest()
    bucket = config.minio_bucket

    try:
        ensure_minio_bucket(object_storage, bucket)
        object_storage.put_object(
            Bucket=bucket,
            Key=object_key,
            Body=content,
            ContentType="application/pdf",
        )
    except StorageConnectionError as exc:
        raise UploadStorageError("unable to store the PDF in object storage") from exc
    except Exception as exc:
        raise UploadStorageError("unable to store the PDF in object storage") from exc

    try:
        with session.begin():
            if tenant_id is None or tenant_id == DEV_TENANT_ID:
                tenant = _ensure_development_identity(session)
            else:
                tenant = session.get(Tenant, tenant_id)
                if tenant is None:
                    raise UploadPersistenceError("the authenticated tenant does not exist")
            document = Document(
                id=document_id,
                tenant_id=tenant.id,
                name=document_name,
                desired_version=version,
                active_version=None,
            )
            document_version = DocumentVersion(
                document_id=document_id,
                version=version,
                object_key=object_key,
                sha256=checksum,
                status=VersionStatus.PENDING,
            )
            session.add_all([document, document_version])
            job_id = _register_ingestion_job(
                session,
                tenant_id=tenant.id,
                document_id=document_id,
                version=version,
            )
            session.flush()
    except IntegrityError as exc:
        _cleanup_object(object_storage, bucket, object_key)
        raise DocumentNameConflictError(
            "a document with this filename already exists for the development tenant"
        ) from exc
    except SQLAlchemyError as exc:
        _cleanup_object(object_storage, bucket, object_key)
        raise UploadPersistenceError(
            "document metadata could not be persisted; the uploaded object was cleaned up"
        ) from exc

    return StoredDocument(
        document_id=document_id,
        version=version,
        status=VersionStatus.PENDING,
        job_id=job_id,
    )


def store_document_replacement(
    *,
    content: bytes,
    content_type: str | None,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    session: Session,
    object_storage: BaseClient,
    config: Settings = settings,
) -> StoredDocumentVersion:
    """Store a pending replacement version under a locked document row."""
    validate_pdf_upload(content, content_type, config.max_upload_size_bytes)
    checksum = hashlib.sha256(content).hexdigest()
    bucket = config.minio_bucket
    object_key: str | None = None
    storage_attempted = False

    try:
        with session.begin():
            document = session.execute(
                select(Document)
                .where(Document.id == document_id, Document.tenant_id == tenant_id)
                .with_for_update()
            ).scalar_one_or_none()
            if document is None:
                raise DocumentNotFoundError("document does not exist for the trusted tenant")
            if document.deleted_at is not None:
                raise DeletedDocumentError("deleted documents cannot be updated")

            latest_version = session.scalar(
                select(func.max(DocumentVersion.version)).where(
                    DocumentVersion.document_id == document_id
                )
            )
            version = max(document.desired_version, latest_version or 0) + 1
            object_key = document_version_object_key(document_id, version)
            storage_attempted = True
            ensure_minio_bucket(object_storage, bucket)
            object_storage.put_object(
                Bucket=bucket,
                Key=object_key,
                Body=content,
                ContentType="application/pdf",
            )

            session.add(
                DocumentVersion(
                    document_id=document_id,
                    version=version,
                    object_key=object_key,
                    sha256=checksum,
                    status=VersionStatus.PENDING,
                )
            )
            document.desired_version = version
            job_id = _register_ingestion_job(
                session,
                tenant_id=tenant_id,
                document_id=document_id,
                version=version,
            )
            session.flush()
            desired_version = document.desired_version
            active_version = document.active_version
    except (DocumentNotFoundError, DeletedDocumentError):
        raise
    except Exception as exc:
        if storage_attempted and object_key is not None:
            _cleanup_object(object_storage, bucket, object_key)
        if isinstance(exc, UploadValidationError):
            raise
        if isinstance(exc, SQLAlchemyError):
            raise UploadPersistenceError(
                "replacement metadata could not be persisted; the uploaded object was cleaned up"
            ) from exc
        raise UploadStorageError("unable to store the replacement PDF") from exc

    return StoredDocumentVersion(
        document_id=document_id,
        version=version,
        status=VersionStatus.PENDING,
        desired_version=desired_version,
        active_version=active_version,
        job_id=job_id,
    )


def delete_document(
    *,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    session: Session,
) -> bool:
    """Commit a tenant-scoped tombstone and durable source cleanup tasks.

    The document row is locked before jobs and versions are canceled. The lock
    is also the serialization point used by publication, so a deletion that
    commits first prevents publication; a publication that commits first is
    immediately hidden by the tombstone.
    """
    try:
        with session.begin():
            document = session.scalar(
                select(Document)
                .where(Document.id == document_id, Document.tenant_id == tenant_id)
                .with_for_update()
            )
            if document is None:
                raise DocumentNotFoundError("document does not exist for the trusted tenant")
            if document.deleted_at is not None:
                return False

            now = session.scalar(select(func.now()))
            if now is None:
                raise DocumentDeletionError("PostgreSQL did not return the deletion timestamp")
            document.deleted_at = now

            jobs = session.scalars(
                select(IngestionJob)
                .where(
                    IngestionJob.document_id == document_id,
                    IngestionJob.status.in_(
                        [JobStatus.PENDING, JobStatus.PROCESSING, JobStatus.RETRY_PENDING]
                    ),
                )
                .with_for_update()
            ).all()
            for job in jobs:
                was_processing = job.status == JobStatus.PROCESSING
                job.status = JobStatus.CANCELED
                job.canceled_at = now
                job.last_error = "document was deleted"
                job.next_attempt_at = None
                # Preserve an active lease until its expiry. Cleanup uses this
                # grace period to avoid racing a stale source reader.
                if not was_processing:
                    job.claim_token = None
                    job.claim_expires_at = None

            versions = session.scalars(
                select(DocumentVersion)
                .where(DocumentVersion.document_id == document_id)
                .with_for_update()
            ).all()
            for version in versions:
                if version.status != VersionStatus.ACTIVE:
                    version.status = VersionStatus.FAILED
                session.add(
                    DocumentCleanupTask(
                        tenant_id=tenant_id,
                        document_id=document_id,
                        version=version.version,
                        object_key=version.object_key,
                        status=CleanupStatus.PENDING,
                    )
                )
    except (DocumentNotFoundError, DocumentDeletionError):
        raise
    except SQLAlchemyError as exc:
        raise DocumentDeletionError("document deletion could not be committed") from exc
    return True
