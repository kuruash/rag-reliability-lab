import hashlib
import uuid
from io import BytesIO

import pytest
from botocore.client import BaseClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy.orm import Session

from rag_lab.config import settings
from rag_lab.documents import DEV_TENANT_ID, store_document_upload
from rag_lab.embeddings import EmbeddingError
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion.coordinator import (
    DocumentProcessingError,
    IngestionError,
    IngestionPublicationError,
    SourceIntegrityError,
    SourceStorageError,
    ingest_document_version,
)
from rag_lab.models import Document, DocumentVersion, Tenant, VersionStatus
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket

pytestmark = pytest.mark.integration


class DeterministicProvider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[float(index), 1.0, 2.0] for index, _ in enumerate(texts)]


class FailingEmbeddingProvider(DeterministicProvider):
    def embed(self, texts):
        raise EmbeddingError("injected embedding failure")


class BrokenObjectStorage:
    def get_object(self, **kwargs):
        raise RuntimeError("injected object-storage failure")


class PartialQdrant:
    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        return getattr(self.client, name)

    def upsert(self, **kwargs):
        self.client.upsert(**kwargs)
        raise RuntimeError("injected partial Qdrant failure")


def make_pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture()
def ingestion_resources(session: Session, monkeypatch):
    bucket = f"rag-lab-ingestion-it-{uuid.uuid4().hex}"
    collection = f"rag-lab-ingestion-it-{uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "minio_bucket", bucket)
    object_storage = create_minio_client()
    qdrant = create_qdrant_client()
    ensure_minio_bucket(object_storage, bucket)
    config = IndexConfiguration(
        collection_name=collection,
        embedding_model="test/model",
        model_revision="test-revision",
        embedding_dimension=3,
        distance_metric="Cosine",
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    yield object_storage, qdrant, config, bucket

    try:
        objects = object_storage.list_objects_v2(Bucket=bucket).get("Contents", [])
        for item in objects:
            object_storage.delete_object(Bucket=bucket, Key=item["Key"])
        object_storage.delete_bucket(Bucket=bucket)
    except Exception:
        pass
    try:
        qdrant.delete_collection(collection_name=collection)
    except Exception:
        pass
    object_storage.close()
    qdrant.close()


def upload_pdf(
    session: Session, object_storage: BaseClient, content: bytes
) -> tuple[uuid.UUID, int]:
    stored = store_document_upload(
        content=content,
        filename=f"ingestion-{uuid.uuid4()}.pdf",
        content_type="application/pdf",
        session=session,
        object_storage=object_storage,
    )
    return stored.document_id, stored.version


def test_ingestion_retrieves_indexes_verifies_and_publishes(
    session: Session, ingestion_resources
) -> None:
    object_storage, qdrant, config, _ = ingestion_resources
    document_id, version = upload_pdf(session, object_storage, make_pdf("integration ingestion"))

    result = ingest_document_version(
        session=session,
        object_storage=object_storage,
        qdrant_client=qdrant,
        document_id=document_id,
        version=version,
        tenant_id=DEV_TENANT_ID,
        embedding_provider=DeterministicProvider(),
        config=config,
    )
    repeated = ingest_document_version(
        session=session,
        object_storage=object_storage,
        qdrant_client=qdrant,
        document_id=document_id,
        version=version,
        tenant_id=DEV_TENANT_ID,
        embedding_provider=DeterministicProvider(),
        config=config,
    )

    assert result.status == VersionStatus.ACTIVE
    assert repeated.status == VersionStatus.ACTIVE
    assert repeated.index_config_hash == result.index_config_hash
    assert qdrant.count(collection_name=config.collection_name, exact=True).count == 1

    document = session.get(Document, document_id)
    document_version = session.get(DocumentVersion, (document_id, version))
    assert document is not None and document.active_version == version
    assert document_version is not None and document_version.status == VersionStatus.ACTIVE


def test_processing_and_storage_failures_preserve_pending_state(
    session: Session, ingestion_resources
) -> None:
    object_storage, qdrant, config, _ = ingestion_resources
    document_id, version = upload_pdf(session, object_storage, make_pdf("failure handling"))

    with pytest.raises(SourceStorageError):
        ingest_document_version(
            session=session,
            object_storage=BrokenObjectStorage(),
            qdrant_client=qdrant,
            document_id=document_id,
            version=version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=DeterministicProvider(),
            config=config,
        )

    with pytest.raises(IngestionError, match="embedding generation failed"):
        ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=document_id,
            version=version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=FailingEmbeddingProvider(),
            config=config,
        )

    empty_document_id, empty_version = upload_pdf(session, object_storage, make_pdf(""))
    with pytest.raises(DocumentProcessingError, match="no extractable text"):
        ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=empty_document_id,
            version=empty_version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=DeterministicProvider(),
            config=config,
        )

    document_version = session.get(DocumentVersion, (document_id, version))
    assert document_version is not None and document_version.status == VersionStatus.PENDING


def test_partial_qdrant_failure_does_not_publish_or_mark_indexed(
    session: Session, ingestion_resources
) -> None:
    object_storage, qdrant, config, _ = ingestion_resources
    document_id, version = upload_pdf(session, object_storage, make_pdf("partial qdrant"))

    with pytest.raises(IngestionError, match="Qdrant upsert failed"):
        ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=PartialQdrant(qdrant),
            document_id=document_id,
            version=version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=DeterministicProvider(),
            config=config,
        )

    document = session.get(Document, document_id)
    document_version = session.get(DocumentVersion, (document_id, version))
    assert document is not None and document.active_version is None
    assert document_version is not None and document_version.status == VersionStatus.PENDING
    assert qdrant.count(collection_name=config.collection_name, exact=True).count == 1


def test_invalid_cross_document_object_reference_is_rejected(
    session: Session, ingestion_resources
) -> None:
    object_storage, qdrant, config, _ = ingestion_resources
    tenant = Tenant(name=f"object-owner-{uuid.uuid4()}")
    document = Document(
        tenant=tenant,
        name=f"object-reference-{uuid.uuid4()}.pdf",
        desired_version=1,
    )
    document.versions.append(
        DocumentVersion(
            version=1,
            object_key=f"documents/{uuid.uuid4()}/versions/1/source.pdf",
            sha256="a" * 64,
        )
    )
    session.add(document)
    session.flush()
    document_id = document.id
    tenant_id = tenant.id
    session.commit()

    with pytest.raises(SourceIntegrityError, match="object reference is invalid"):
        ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=document_id,
            version=1,
            tenant_id=tenant_id,
            embedding_provider=DeterministicProvider(),
            config=config,
        )


def test_deleted_replacement_cannot_publish_over_previous_active_version(
    session: Session, ingestion_resources
) -> None:
    object_storage, qdrant, config, bucket = ingestion_resources
    content = make_pdf("replacement version")
    document_id, version = upload_pdf(session, object_storage, make_pdf("active version"))
    ingest_document_version(
        session=session,
        object_storage=object_storage,
        qdrant_client=qdrant,
        document_id=document_id,
        version=version,
        tenant_id=DEV_TENANT_ID,
        embedding_provider=DeterministicProvider(),
        config=config,
    )

    replacement_version = 2
    replacement_key = f"documents/{document_id}/versions/{replacement_version}/source.pdf"
    object_storage.put_object(
        Bucket=bucket,
        Key=replacement_key,
        Body=content,
        ContentType="application/pdf",
    )
    with session.begin():
        document = session.get(Document, document_id)
        assert document is not None
        document.desired_version = replacement_version
        document.deleted_at = document.updated_at
        session.add(
            DocumentVersion(
                document_id=document_id,
                version=replacement_version,
                object_key=replacement_key,
                sha256=hashlib.sha256(content).hexdigest(),
                status=VersionStatus.PENDING,
            )
        )

    with pytest.raises(IngestionPublicationError, match="deleted"):
        ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=document_id,
            version=replacement_version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=DeterministicProvider(),
            config=config,
        )

    document = session.get(Document, document_id)
    replacement = session.get(DocumentVersion, (document_id, replacement_version))
    assert document is not None and document.active_version == version
    assert replacement is not None and replacement.status == VersionStatus.INDEXED
