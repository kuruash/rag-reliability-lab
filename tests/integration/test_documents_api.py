import hashlib
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

import rag_lab.documents as documents_module
from rag_lab import auth as auth_module
from rag_lab import main as main_module
from rag_lab.config import settings
from rag_lab.db import get_session
from rag_lab.documents import (
    DEV_TENANT_ID,
    DocumentNameConflictError,
    store_document_upload,
)
from rag_lab.models import (
    Document,
    DocumentVersion,
    IngestionJob,
    JobStatus,
    OutboxEvent,
    Tenant,
    User,
    VersionStatus,
)
from rag_lab.storage_clients import create_minio_client

pytestmark = pytest.mark.integration


@pytest.fixture()
def upload_client(database_engine, monkeypatch):
    bucket = f"rag-lab-upload-it-{uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "minio_bucket", bucket)

    def override_get_session():
        with Session(database_engine) as request_session:
            yield request_session

    main_module.app.dependency_overrides[get_session] = override_get_session
    with TestClient(main_module.app) as client:
        yield client, bucket
    main_module.app.dependency_overrides.clear()

    object_storage = create_minio_client()
    try:
        objects = object_storage.list_objects_v2(Bucket=bucket).get("Contents", [])
        for item in objects:
            object_storage.delete_object(Bucket=bucket, Key=item["Key"])
        object_storage.delete_bucket(Bucket=bucket)
    except Exception:
        pass
    finally:
        object_storage.close()


def pdf_bytes() -> bytes:
    return b"%PDF-1.7\nminimal test document\n%%EOF\n"


def test_upload_creates_pending_version_and_stores_source(upload_client, session: Session) -> None:
    client, bucket = upload_client
    content = pdf_bytes()
    filename = f"policy-{uuid.uuid4()}.pdf"

    response = client.post(
        "/api/v1/documents",
        files={"file": (filename, content, "application/pdf")},
    )

    assert response.status_code == 202
    payload = response.json()
    assert payload["version"] == 1
    assert payload["status"] == "pending"
    assert uuid.UUID(payload["job_id"])

    document_id = uuid.UUID(payload["document_id"])
    document = session.get(Document, document_id)
    assert document is not None
    assert document.tenant_id == DEV_TENANT_ID
    assert document.name == filename
    assert document.desired_version == 1
    assert document.active_version is None

    version = session.get(DocumentVersion, (document_id, 1))
    assert version is not None
    assert version.status == VersionStatus.PENDING
    assert version.object_key == f"documents/{document_id}/versions/1/source.pdf"
    assert version.sha256 == hashlib.sha256(content).hexdigest()
    job = session.get(IngestionJob, uuid.UUID(payload["job_id"]))
    assert job is not None
    assert job.document_id == document_id
    assert job.version == 1
    assert job.tenant_id == DEV_TENANT_ID
    assert job.status == JobStatus.PENDING
    event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job.id))
    assert event is not None
    assert event.event_type == "document_version_registered"
    assert event.published_at is None
    assert event.payload["job_id"] == str(job.id)
    job_response = client.get(f"/api/v1/jobs/{job.id}")
    assert job_response.status_code == 200
    assert job_response.json()["status"] == "pending"
    assert session.scalar(select(Tenant).where(Tenant.id == DEV_TENANT_ID)) is not None
    assert session.scalar(select(User).where(User.tenant_id == DEV_TENANT_ID)) is not None

    object_storage = create_minio_client()
    try:
        stored = object_storage.get_object(Bucket=bucket, Key=version.object_key)
        assert stored["Body"].read() == content
    finally:
        object_storage.close()


@pytest.mark.parametrize(
    ("content", "content_type", "expected_status"),
    [(b"%PDF-1.7", "text/plain", 400), (b"not a PDF", "application/pdf", 400)],
)
def test_upload_rejects_invalid_files(
    upload_client, content, content_type, expected_status
) -> None:
    client, _ = upload_client
    response = client.post(
        "/api/v1/documents",
        files={"file": (f"invalid-{uuid.uuid4()}.pdf", content, content_type)},
    )

    assert response.status_code == expected_status
    assert response.json()["detail"]


def test_upload_rejects_files_over_configured_limit(upload_client, monkeypatch) -> None:
    client, _ = upload_client
    monkeypatch.setattr(settings, "max_upload_size_bytes", 10)

    response = client.post(
        "/api/v1/documents",
        files={"file": ("large.pdf", b"%PDF-1.7\nmore bytes", "application/pdf")},
    )

    assert response.status_code == 413


def test_upload_uses_trusted_development_tenant(upload_client, session: Session) -> None:
    client, _ = upload_client
    supplied_tenant_id = uuid.uuid4()
    filename = f"tenant-{uuid.uuid4()}.pdf"

    response = client.post(
        "/api/v1/documents",
        data={"tenant_id": str(supplied_tenant_id)},
        files={"file": (filename, pdf_bytes(), "application/pdf")},
    )

    assert response.status_code == 202
    document = session.get(Document, uuid.UUID(response.json()["document_id"]))
    assert document is not None
    assert document.tenant_id == DEV_TENANT_ID
    assert document.tenant_id != supplied_tenant_id


def test_authenticated_upload_ends_principal_lookup_transaction(
    upload_client, session: Session, monkeypatch
) -> None:
    client, _ = upload_client
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = "https://issuer.upload-auth-it.example"
    audience = "rag-lab-api"
    key = {
        **json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key())),
        "kid": "upload-test-key",
        "alg": "RS256",
        "use": "sig",
    }
    monkeypatch.setattr(
        auth_module._jwks_cache,
        "_fetch",
        lambda url, timeout: {"upload-test-key": key},
    )
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "auth_mode", "jwt")
    monkeypatch.setattr(settings, "auth_issuer", issuer)
    monkeypatch.setattr(settings, "auth_audience", audience)
    monkeypatch.setattr(settings, "auth_jwks_url", "https://issuer.upload-auth-it.example/jwks")

    tenant = Tenant(name=f"authenticated-upload-{uuid.uuid4()}")
    subject = f"subject-{uuid.uuid4()}"
    session.add(
        User(
            tenant=tenant,
            email=f"upload-{uuid.uuid4()}@example.invalid",
            role="member",
            external_issuer=issuer,
            external_subject=subject,
            external_identity_status="active",
        )
    )
    session.commit()

    token = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "upload-test-key"},
    )
    filename = f"authenticated-{uuid.uuid4()}.pdf"
    response = client.post(
        "/api/v1/documents",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": (filename, pdf_bytes(), "application/pdf")},
    )

    assert response.status_code == 202
    document = session.get(Document, uuid.UUID(response.json()["document_id"]))
    assert document is not None
    assert document.tenant_id == tenant.id
    assert document.name == filename


def test_deleted_filename_reuse_creates_a_new_document(upload_client, session: Session) -> None:
    client, bucket = upload_client
    filename = f"reusable-{uuid.uuid4()}.pdf"

    first = client.post(
        "/api/v1/documents",
        files={"file": (filename, pdf_bytes(), "application/pdf")},
    )
    assert first.status_code == 202
    first_id = uuid.UUID(first.json()["document_id"])

    assert client.delete(f"/api/v1/documents/{first_id}").status_code == 204

    second = client.post(
        "/api/v1/documents",
        files={"file": (filename, b"%PDF-1.7\nreplacement\n%%EOF", "application/pdf")},
    )
    assert second.status_code == 202
    second_id = uuid.UUID(second.json()["document_id"])
    assert second_id != first_id

    old_document = session.get(Document, first_id)
    new_document = session.get(Document, second_id)
    assert old_document is not None and old_document.deleted_at is not None
    assert new_document is not None and new_document.deleted_at is None
    assert new_document.name == filename
    assert old_document.tenant_id == new_document.tenant_id == DEV_TENANT_ID

    object_storage = create_minio_client()
    try:
        old_object = object_storage.get_object(
            Bucket=bucket, Key=f"documents/{first_id}/versions/1/source.pdf"
        )
        new_object = object_storage.get_object(
            Bucket=bucket, Key=f"documents/{second_id}/versions/1/source.pdf"
        )
        assert old_object["Body"].read() == pdf_bytes()
        assert new_object["Body"].read() == b"%PDF-1.7\nreplacement\n%%EOF"
    finally:
        old_object["Body"].close()
        new_object["Body"].close()


def test_different_tenants_can_use_the_same_filename(upload_client, database_engine) -> None:
    _, bucket = upload_client
    filename = f"shared-{uuid.uuid4()}.pdf"
    with Session(database_engine) as session:
        tenant_a = Tenant(name=f"filename-a-{uuid.uuid4()}")
        tenant_b = Tenant(name=f"filename-b-{uuid.uuid4()}")
        session.add_all([tenant_a, tenant_b])
        session.commit()
        tenant_a_id = tenant_a.id
        tenant_b_id = tenant_b.id

    storage = create_minio_client()
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    try:
        with factory() as first_session, factory() as second_session:
            first = store_document_upload(
                content=pdf_bytes(),
                filename=filename,
                content_type="application/pdf",
                tenant_id=tenant_a_id,
                session=first_session,
                object_storage=storage,
            )
            second = store_document_upload(
                content=pdf_bytes(),
                filename=filename,
                content_type="application/pdf",
                tenant_id=tenant_b_id,
                session=second_session,
                object_storage=storage,
            )
    finally:
        storage.close()

    assert first.document_id != second.document_id


def test_concurrent_active_filename_uploads_allow_only_one(database_engine, monkeypatch) -> None:
    bucket = f"rag-lab-concurrent-name-{uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "minio_bucket", bucket)
    filename = f"concurrent-{uuid.uuid4()}.pdf"
    with Session(database_engine) as session:
        tenant = Tenant(name=f"concurrent-name-{uuid.uuid4()}")
        session.add(tenant)
        session.commit()
        tenant_id = tenant.id

    factory = sessionmaker(bind=database_engine, expire_on_commit=False)

    def upload() -> str:
        storage = create_minio_client()
        try:
            with factory() as session:
                store_document_upload(
                    content=pdf_bytes(),
                    filename=filename,
                    content_type="application/pdf",
                    tenant_id=tenant_id,
                    session=session,
                    object_storage=storage,
                )
            return "created"
        except DocumentNameConflictError:
            return "conflict"
        finally:
            storage.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: upload(), range(2)))

    assert sorted(outcomes) == ["conflict", "created"]


def test_duplicate_database_write_cleans_up_uploaded_object(upload_client) -> None:
    client, bucket = upload_client
    filename = f"duplicate-{uuid.uuid4()}.pdf"
    first = client.post(
        "/api/v1/documents",
        files={"file": (filename, pdf_bytes(), "application/pdf")},
    )
    assert first.status_code == 202

    object_storage = create_minio_client()
    try:
        before = object_storage.list_objects_v2(Bucket=bucket).get("Contents", [])
        first_keys = {item["Key"] for item in before}
    finally:
        object_storage.close()

    second = client.post(
        "/api/v1/documents",
        files={"file": (filename, b"%PDF-1.7\nreplacement\n%%EOF", "application/pdf")},
    )
    assert second.status_code == 409

    object_storage = create_minio_client()
    try:
        after = object_storage.list_objects_v2(Bucket=bucket).get("Contents", [])
        assert {item["Key"] for item in after} == first_keys
    finally:
        object_storage.close()


def test_storage_failure_returns_clear_error(upload_client, monkeypatch) -> None:
    client, _ = upload_client

    class BrokenStorage:
        def head_bucket(self, **kwargs):
            raise RuntimeError("connection refused")

        def close(self):
            return None

    monkeypatch.setattr(main_module, "create_minio_client", lambda: BrokenStorage())
    response = client.post(
        "/api/v1/documents",
        files={"file": ("unavailable.pdf", pdf_bytes(), "application/pdf")},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "unable to store the PDF in object storage"


def test_database_failure_rolls_back_version_job_and_outbox(upload_client, session, monkeypatch):
    client, bucket = upload_client
    filename = f"atomic-{uuid.uuid4()}.pdf"
    before_documents = session.scalar(select(func.count()).select_from(Document))
    before_jobs = session.scalar(select(func.count()).select_from(IngestionJob))
    before_events = session.scalar(select(func.count()).select_from(OutboxEvent))

    def fail_registration(*args, **kwargs):
        raise SQLAlchemyError("injected registration failure")

    monkeypatch.setattr(documents_module, "_register_ingestion_job", fail_registration)
    response = client.post(
        "/api/v1/documents",
        files={"file": (filename, pdf_bytes(), "application/pdf")},
    )

    assert response.status_code == 500
    assert session.scalar(select(Document).where(Document.name == filename)) is None
    assert session.scalar(select(func.count()).select_from(Document)) == before_documents
    assert session.scalar(select(func.count()).select_from(IngestionJob)) == before_jobs
    assert session.scalar(select(func.count()).select_from(OutboxEvent)) == before_events
    object_storage = create_minio_client()
    try:
        assert object_storage.list_objects_v2(Bucket=bucket).get("Contents", []) == []
    finally:
        object_storage.close()


def test_outbox_event_is_unique_per_job(upload_client, session):
    client, _ = upload_client
    response = client.post(
        "/api/v1/documents",
        files={"file": (f"event-{uuid.uuid4()}.pdf", pdf_bytes(), "application/pdf")},
    )
    job_id = uuid.UUID(response.json()["job_id"])
    event = session.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
    assert event is not None
    duplicate = OutboxEvent(
        id=uuid.uuid4(),
        job_id=event.job_id,
        tenant_id=event.tenant_id,
        document_id=event.document_id,
        version=event.version,
        event_type=event.event_type,
        payload=event.payload,
    )
    session.add(duplicate)
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_job_status_is_tenant_scoped(upload_client, session):
    client, _ = upload_client
    other_tenant_id = uuid.uuid4()
    other_document_id = uuid.uuid4()
    other_job_id = uuid.uuid4()
    session.add(Tenant(id=other_tenant_id, name=f"job-owner-{uuid.uuid4()}"))
    session.add(
        Document(
            id=other_document_id,
            tenant_id=other_tenant_id,
            name=f"other-job-{uuid.uuid4()}.pdf",
            desired_version=1,
        )
    )
    session.add(
        DocumentVersion(
            document_id=other_document_id,
            version=1,
            object_key=f"documents/{other_document_id}/versions/1/source.pdf",
            sha256="0" * 64,
            status=VersionStatus.PENDING,
        )
    )
    session.add(
        IngestionJob(
            id=other_job_id,
            tenant_id=other_tenant_id,
            document_id=other_document_id,
            version=1,
            status=JobStatus.PENDING,
        )
    )
    session.commit()

    assert client.get(f"/api/v1/jobs/{other_job_id}").status_code == 404


def _add_listed_document(
    session: Session,
    *,
    document_id: uuid.UUID,
    name: str,
    created_at: datetime,
    deleted: bool = False,
    desired_version: int = 1,
    active_version: int | None = None,
    job_status: JobStatus = JobStatus.PENDING,
) -> uuid.UUID:
    document = Document(
        id=document_id,
        tenant_id=DEV_TENANT_ID,
        name=name,
        desired_version=desired_version,
        active_version=active_version,
        deleted_at=created_at if deleted else None,
        created_at=created_at,
        updated_at=created_at,
    )
    document.versions.append(
        DocumentVersion(
            version=1,
            object_key=f"documents/{document_id}/versions/1/source.pdf",
            sha256="1" * 64,
            status=VersionStatus.ACTIVE if active_version == 1 else VersionStatus.SUPERSEDED,
        )
    )
    if desired_version == 2:
        document.versions.append(
            DocumentVersion(
                version=2,
                object_key=f"documents/{document_id}/versions/2/source.pdf",
                sha256="2" * 64,
                status=VersionStatus.PROCESSING,
            )
        )
        document.versions[-1].created_at = created_at
        document.versions[-1].updated_at = created_at
        session.add(
            IngestionJob(
                tenant_id=DEV_TENANT_ID,
                document_id=document_id,
                version=2,
                status=job_status,
            )
        )
    session.add(document)
    return document_id


def test_document_listing_returns_safe_metadata_and_desired_job_status(upload_client, session):
    client, _ = upload_client
    now = datetime.now(UTC)
    document_id = _add_listed_document(
        session,
        document_id=uuid.uuid4(),
        name=f"listed-{uuid.uuid4()}.pdf",
        created_at=now,
        desired_version=2,
        active_version=1,
        job_status=JobStatus.PROCESSING,
    )
    deleted_id = _add_listed_document(
        session,
        document_id=uuid.uuid4(),
        name=f"deleted-{uuid.uuid4()}.pdf",
        created_at=now + timedelta(seconds=1),
        deleted=True,
    )
    session.commit()

    response = client.get("/api/v1/documents?limit=100")

    assert response.status_code == 200
    payload = response.json()
    listed = next(item for item in payload["items"] if item["document_id"] == str(document_id))
    listed_name = listed["name"]
    listed_created_at = listed["created_at"]
    listed_updated_at = listed["updated_at"]
    listed_job_id = listed["job_id"]
    assert listed == {
        "document_id": str(document_id),
        "name": listed_name,
        "desired_version": 2,
        "active_version": 1,
        "update_status": "update_pending",
        "indexing_status": "processing",
        "job_id": listed_job_id,
        "created_at": listed_created_at,
        "updated_at": listed_updated_at,
    }
    assert deleted_id not in {item["document_id"] for item in payload["items"]}
    assert all("object_key" not in item and "sha256" not in item for item in payload["items"])


def test_document_listing_uses_bounded_keyset_pagination(upload_client, session):
    client, _ = upload_client
    base_time = datetime.now(UTC)
    document_ids = {
        _add_listed_document(
            session,
            document_id=uuid.uuid4(),
            name=f"page-{index}-{uuid.uuid4()}.pdf",
            created_at=base_time + timedelta(seconds=index),
        )
        for index in range(3)
    }
    session.commit()

    found: list[uuid.UUID] = []
    cursor = None
    for _ in range(10):
        query = "/api/v1/documents?limit=1"
        if cursor is not None:
            query += f"&cursor={cursor}"
        response = client.get(query)
        assert response.status_code == 200
        page = response.json()
        page_ids = [uuid.UUID(item["document_id"]) for item in page["items"]]
        found.extend(document_id for document_id in page_ids if document_id in document_ids)
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert set(found) == document_ids
    assert len(found) == len(set(found))


def test_document_listing_rejects_invalid_limit_and_cursor(upload_client):
    client, _ = upload_client

    assert client.get("/api/v1/documents?limit=0").status_code == 422
    assert client.get("/api/v1/documents?limit=101").status_code == 422
    invalid_cursor = client.get("/api/v1/documents?cursor=not-a-cursor")
    assert invalid_cursor.status_code == 422
    assert invalid_cursor.json()["detail"] == "invalid document cursor"
