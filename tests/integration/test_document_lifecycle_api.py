import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from rag_lab import main as main_module
from rag_lab.config import settings
from rag_lab.db import get_session
from rag_lab.documents import DEV_TENANT_ID, store_document_replacement
from rag_lab.embeddings import EmbeddingError
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion.coordinator import (
    IngestionError,
    IngestionPublicationError,
    ingest_document_version,
)
from rag_lab.models import (
    CleanupStatus,
    Document,
    DocumentCleanupTask,
    DocumentVersion,
    IngestionJob,
    JobStatus,
    Tenant,
    VersionStatus,
)
from rag_lab.object_cleanup import DocumentObjectReconciler
from rag_lab.retrieval import search_evidence
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket

pytestmark = pytest.mark.integration


class DeterministicProvider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[0.0, 1.0, 2.0] for _ in texts]


class FailingProvider(DeterministicProvider):
    def embed(self, texts):
        raise EmbeddingError("injected failure")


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
def lifecycle_resources(database_engine, monkeypatch):
    bucket = f"rag-lab-lifecycle-it-{uuid.uuid4().hex}"
    collection = f"rag-lab-lifecycle-it-{uuid.uuid4().hex}"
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

    def override_get_session():
        with Session(database_engine) as request_session:
            yield request_session

    main_module.app.dependency_overrides[get_session] = override_get_session
    with TestClient(main_module.app) as client:
        yield client, database_engine, object_storage, qdrant, config, bucket
    main_module.app.dependency_overrides.clear()
    try:
        for item in object_storage.list_objects_v2(Bucket=bucket).get("Contents", []):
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


def create_document(client: TestClient, content: bytes) -> uuid.UUID:
    response = client.post(
        "/api/v1/documents",
        files={"file": (f"source-{uuid.uuid4()}.pdf", content, "application/pdf")},
    )
    assert response.status_code == 202
    return uuid.UUID(response.json()["document_id"])


def ingest(
    database_engine,
    object_storage,
    qdrant,
    config,
    document_id: uuid.UUID,
    version: int,
    provider=None,
):
    with Session(database_engine) as session:
        return ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=document_id,
            version=version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=provider or DeterministicProvider(),
            config=config,
        )


def test_update_history_and_search_lifecycle(lifecycle_resources) -> None:
    client, database_engine, object_storage, qdrant, config, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("version one"))
    ingest(database_engine, object_storage, qdrant, config, document_id, 1)

    update = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("replacement.pdf", make_pdf("version two"), "application/pdf")},
    )
    assert update.status_code == 202
    assert update.json()["version"] == 2
    assert update.json()["status"] == "pending"

    current = client.get(f"/api/v1/documents/{document_id}")
    assert current.json()["desired_version"] == 2
    assert current.json()["active_version"] == 1
    assert current.json()["update_status"] == "update_pending"

    history = client.get(f"/api/v1/documents/{document_id}/versions?limit=1&offset=0")
    assert history.status_code == 200
    assert history.json()["total"] == 2
    assert [item["version"] for item in history.json()["items"]] == [2]

    before = search_evidence(
        session=Session(database_engine),
        qdrant_client=qdrant,
        query="version",
        tenant_id=DEV_TENANT_ID,
        provider=DeterministicProvider(),
        config=config,
    )
    assert {item.version for item in before.evidence} == {1}

    ingest(database_engine, object_storage, qdrant, config, document_id, 2)
    after = client.get(f"/api/v1/documents/{document_id}")
    assert after.json()["desired_version"] == 2
    assert after.json()["active_version"] == 2
    assert after.json()["update_status"] == "current"

    with Session(database_engine) as session:
        result = search_evidence(
            session=session,
            qdrant_client=qdrant,
            query="version",
            tenant_id=DEV_TENANT_ID,
            provider=DeterministicProvider(),
            config=config,
        )
    assert {item.version for item in result.evidence} == {2}
    assert qdrant.count(collection_name=config.collection_name, exact=True).count == 2


def test_failed_replacement_preserves_previous_active_version(lifecycle_resources) -> None:
    client, database_engine, object_storage, qdrant, config, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("stable version"))
    ingest(database_engine, object_storage, qdrant, config, document_id, 1)
    update = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("replacement.pdf", make_pdf("failed version"), "application/pdf")},
    )
    assert update.status_code == 202

    with pytest.raises(IngestionError):
        ingest(
            database_engine,
            object_storage,
            qdrant,
            config,
            document_id,
            2,
            provider=FailingProvider(),
        )

    current = client.get(f"/api/v1/documents/{document_id}").json()
    assert current["desired_version"] == 2
    assert current["active_version"] == 1
    with Session(database_engine) as session:
        failed = session.get(DocumentVersion, (document_id, 2))
        first = session.get(DocumentVersion, (document_id, 1))
        assert failed is not None and failed.status == VersionStatus.PENDING
        assert first is not None and first.status == VersionStatus.ACTIVE


def test_deleted_and_cross_tenant_document_access_is_rejected(lifecycle_resources) -> None:
    client, database_engine, object_storage, _, _, bucket = lifecycle_resources
    document_id = create_document(client, make_pdf("protected"))

    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 204
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 204
    with Session(database_engine) as session:
        document = session.get(Document, document_id)
        assert document is not None and document.deleted_at is not None
        version = session.get(DocumentVersion, (document_id, 1))
        assert version is not None and version.status == VersionStatus.FAILED

    assert client.get(f"/api/v1/documents/{document_id}").status_code == 404
    assert client.get(f"/api/v1/documents/{document_id}/versions").status_code == 404
    update = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("replacement.pdf", make_pdf("not accepted"), "application/pdf")},
    )
    assert update.status_code == 409
    other_document_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    with Session(database_engine) as session:
        session.add(Tenant(id=other_tenant_id, name=f"other-tenant-{uuid.uuid4()}"))
        other_document = Document(
            id=other_document_id,
            tenant_id=other_tenant_id,
            name="other-tenant.pdf",
            desired_version=1,
        )
        session.add(other_document)
        session.add(
            DocumentVersion(
                document_id=other_document_id,
                version=1,
                object_key=f"documents/{other_document_id}/versions/1/source.pdf",
                sha256="0" * 64,
                status=VersionStatus.PENDING,
            )
        )
        session.commit()
    assert client.get(f"/api/v1/documents/{other_document_id}").status_code == 404
    assert client.get(f"/api/v1/documents/{uuid.uuid4()}").status_code == 404
    assert (
        client.put(
            f"/api/v1/documents/{other_document_id}",
            files={"file": ("replacement.pdf", make_pdf("not accepted"), "application/pdf")},
        ).status_code
        == 404
    )
    stored = object_storage.get_object(
        Bucket=bucket, Key=f"documents/{document_id}/versions/1/source.pdf"
    )
    stored["Body"].close()


def test_delete_cancels_pending_job_and_preserves_source_for_cleanup(lifecycle_resources) -> None:
    client, database_engine, object_storage, _, _, bucket = lifecycle_resources
    document_id = create_document(client, make_pdf("pending protected"))
    payload = client.get(f"/api/v1/documents/{document_id}")
    assert payload.status_code == 200

    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 204
    with Session(database_engine) as session:
        document = session.get(Document, document_id)
        assert document is not None and document.deleted_at is not None
        job = document.versions[0].ingestion_job
        assert job is not None and job.status == "canceled"

    assert object_storage.list_objects_v2(Bucket=bucket).get("KeyCount") == 1


def test_logical_delete_does_not_require_external_stores(lifecycle_resources, monkeypatch) -> None:
    client, _, _, _, _, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("external stores are not needed"))

    def unavailable():
        raise AssertionError("logical deletion contacted external storage")

    monkeypatch.setattr(main_module, "create_minio_client", unavailable)
    monkeypatch.setattr(main_module, "create_qdrant_client", unavailable)
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 204


def test_delete_cancels_retry_pending_job(lifecycle_resources) -> None:
    client, database_engine, _, _, _, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("retry pending"))
    with Session(database_engine) as session:
        job = session.scalar(
            select(IngestionJob).where(
                IngestionJob.document_id == document_id, IngestionJob.version == 1
            )
        )
        assert job is not None
        job.status = JobStatus.RETRY_PENDING
        job.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
        session.commit()

    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 204
    with Session(database_engine) as session:
        job = session.scalar(
            select(IngestionJob).where(
                IngestionJob.document_id == document_id, IngestionJob.version == 1
            )
        )
        assert job is not None and job.status == JobStatus.CANCELED


def test_deleted_source_cleanup_is_durable_idempotent_and_retryable(lifecycle_resources) -> None:
    client, database_engine, object_storage, _, _, bucket = lifecycle_resources
    document_id = create_document(client, make_pdf("cleanup me"))
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 204
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    with Session(database_engine) as session:
        task = session.scalar(
            select(DocumentCleanupTask).where(DocumentCleanupTask.document_id == document_id)
        )
        assert task is not None
        task_id = task.id
        job = session.scalar(
            select(IngestionJob).where(
                IngestionJob.document_id == document_id,
                IngestionJob.version == task.version,
            )
        )
        if job is not None:
            job.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()

    dry_run = DocumentObjectReconciler(
        object_storage=object_storage, session_factory=factory, batch_size=1000
    ).reconcile(dry_run=True)
    assert dry_run.eligible >= 1 and dry_run.deleted == 0

    class FailingStorage:
        def delete_object(self, **_):
            raise RuntimeError("injected MinIO outage")

    failed = DocumentObjectReconciler(
        object_storage=FailingStorage(), session_factory=factory, batch_size=1000
    ).reconcile(dry_run=False)
    assert failed.failed >= 1
    with Session(database_engine) as session:
        task = session.get(DocumentCleanupTask, task_id)
        assert task is not None and task.status == CleanupStatus.RETRY_PENDING
        task.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()

    cleaned = DocumentObjectReconciler(
        object_storage=object_storage, session_factory=factory, batch_size=1000
    ).reconcile(dry_run=False)
    assert cleaned.deleted >= 1 and cleaned.failed == 0
    assert object_storage.list_objects_v2(Bucket=bucket).get("KeyCount") == 0
    repeated = DocumentObjectReconciler(
        object_storage=object_storage, session_factory=factory, batch_size=1000
    ).reconcile(dry_run=False)
    with Session(database_engine) as session:
        task = session.get(DocumentCleanupTask, task_id)
        assert task is not None and task.status == CleanupStatus.COMPLETED
    assert repeated.failed == 0


def test_concurrent_replacements_receive_distinct_versions(lifecycle_resources) -> None:
    client, database_engine, object_storage, _, _, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("base"))

    def create_replacement(text: str):
        with Session(database_engine) as session:
            storage = create_minio_client()
            try:
                result = store_document_replacement(
                    content=make_pdf(text),
                    content_type="application/pdf",
                    document_id=document_id,
                    tenant_id=DEV_TENANT_ID,
                    session=session,
                    object_storage=storage,
                )
                return result.version
            finally:
                storage.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        versions = sorted(executor.map(create_replacement, ["parallel one", "parallel two"]))

    assert versions == [2, 3]
    with Session(database_engine) as session:
        document = session.get(Document, document_id)
        rows = session.query(DocumentVersion).filter_by(document_id=document_id).all()
        assert document is not None and document.desired_version == 3
        assert {row.version for row in rows} == {1, 2, 3}


def test_replacement_metadata_remains_immutable(lifecycle_resources) -> None:
    client, database_engine, object_storage, _, _, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("original"))
    update = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("replacement.pdf", make_pdf("replacement"), "application/pdf")},
    )
    assert update.status_code == 202
    with Session(database_engine) as session:
        version = session.get(DocumentVersion, (document_id, 2))
        assert version is not None
        original_key = version.object_key
        original_sha = version.sha256
        version.status = VersionStatus.PROCESSING
        session.commit()
        version.object_key = "documents/tampered"
        with pytest.raises(ProgrammingError, match="immutable"):
            session.flush()
        session.rollback()
        persisted = session.get(DocumentVersion, (document_id, 2))
        assert persisted is not None
        assert persisted.object_key == original_key
        assert persisted.sha256 == original_sha


def test_older_completed_version_cannot_overwrite_newer_active_version(lifecycle_resources) -> None:
    client, database_engine, object_storage, qdrant, config, _ = lifecycle_resources
    document_id = create_document(client, make_pdf("version one"))
    ingest(database_engine, object_storage, qdrant, config, document_id, 1)
    assert (
        client.put(
            f"/api/v1/documents/{document_id}",
            files={"file": ("v2.pdf", make_pdf("version two"), "application/pdf")},
        ).status_code
        == 202
    )
    assert (
        client.put(
            f"/api/v1/documents/{document_id}",
            files={"file": ("v3.pdf", make_pdf("version three"), "application/pdf")},
        ).status_code
        == 202
    )

    ingest(database_engine, object_storage, qdrant, config, document_id, 3)
    with pytest.raises(IngestionPublicationError):
        ingest(database_engine, object_storage, qdrant, config, document_id, 2)

    current = client.get(f"/api/v1/documents/{document_id}").json()
    assert current["desired_version"] == 3
    assert current["active_version"] == 3
