import uuid
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy.orm import Session

from rag_lab import main as main_module
from rag_lab.config import settings
from rag_lab.db import get_session
from rag_lab.documents import DEV_TENANT_ID
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import DocumentVersion, VersionStatus
from rag_lab.storage_clients import (
    create_minio_client,
    create_qdrant_client,
    ensure_minio_bucket,
)

pytestmark = pytest.mark.integration


class DeterministicEmbeddingProvider:
    model_identifier = "sentence-transformers/all-MiniLM-L6-v2"
    model_revision = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    dimension = 384

    def embed(self, texts):
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


class FakeLLMProvider:
    def __init__(self):
        self.calls = 0

    def generate(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        assert "<untrusted_document_text>" in user_prompt
        return "The document provides the answer [C1]."


class NonClosingQdrant:
    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        return getattr(self.client, name)

    def close(self):
        return None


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
def workflow_resources(database_engine, monkeypatch):
    bucket = f"rag-lab-e2e-{uuid.uuid4().hex}"
    collection = f"rag-lab-e2e-{uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "minio_bucket", bucket)
    monkeypatch.setattr(settings, "qdrant_collection", collection)
    object_storage = create_minio_client()
    qdrant = create_qdrant_client()
    ensure_minio_bucket(object_storage, bucket)
    embedding_provider = DeterministicEmbeddingProvider()
    llm_provider = FakeLLMProvider()

    def override_get_session():
        with Session(database_engine) as session:
            yield session

    monkeypatch.setattr(main_module, "create_qdrant_client", lambda: NonClosingQdrant(qdrant))
    monkeypatch.setattr(main_module, "create_embedding_provider", lambda: embedding_provider)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda: llm_provider)
    main_module.app.dependency_overrides[get_session] = override_get_session
    with TestClient(main_module.app) as client:
        yield client, database_engine, object_storage, qdrant, llm_provider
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


def ingest(database_engine, object_storage, qdrant, document_id, version):
    with Session(database_engine) as session:
        return ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=document_id,
            version=version,
            tenant_id=DEV_TENANT_ID,
            embedding_provider=DeterministicEmbeddingProvider(),
            config=IndexConfiguration.from_settings(),
        )


def test_complete_upload_ingest_search_chat_update_workflow(workflow_resources) -> None:
    client, database_engine, object_storage, qdrant, llm_provider = workflow_resources

    upload = client.post(
        "/api/v1/documents",
        files={
            "file": (f"workflow-{uuid.uuid4()}.pdf", make_pdf("version one"), "application/pdf")
        },
    )
    assert upload.status_code == 202
    document_id = uuid.UUID(upload.json()["document_id"])
    job_one_id = uuid.UUID(upload.json()["job_id"])
    with Session(database_engine) as session:
        version_one = session.get(DocumentVersion, (document_id, 1))
        assert version_one is not None and version_one.status == VersionStatus.PENDING
        object_key = version_one.object_key
    object_metadata = object_storage.head_object(Bucket=settings.minio_bucket, Key=object_key)
    assert object_metadata["ContentLength"] > 0

    ingest(database_engine, object_storage, qdrant, document_id, 1)
    assert client.get(f"/api/v1/documents/{document_id}").json()["active_version"] == 1
    assert client.get(f"/api/v1/jobs/{job_one_id}").json()["status"] == "completed"
    search_one = client.post("/api/v1/search", json={"query": "version", "top_k": 5})
    assert {item["version"] for item in search_one.json()["evidence"]} == {1}
    chat_one = client.post("/api/v1/chat", json={"question": "What does it say?"})
    assert chat_one.json()["status"] == "grounded"
    assert {item["version"] for item in chat_one.json()["citations"]} == {1}

    update = client.put(
        f"/api/v1/documents/{document_id}",
        files={"file": ("workflow-v2.pdf", make_pdf("version two"), "application/pdf")},
    )
    assert update.status_code == 202
    job_two_id = uuid.UUID(update.json()["job_id"])
    pending = client.get(f"/api/v1/documents/{document_id}").json()
    assert pending["desired_version"] == 2
    assert pending["active_version"] == 1
    assert pending["update_status"] == "update_pending"
    with Session(database_engine) as session:
        version_two = session.get(DocumentVersion, (document_id, 2))
        assert version_two is not None and version_two.status == VersionStatus.PENDING

    pending_search = client.post("/api/v1/search", json={"query": "version"})
    assert {item["version"] for item in pending_search.json()["evidence"]} == {1}

    ingest(database_engine, object_storage, qdrant, document_id, 2)
    active = client.get(f"/api/v1/documents/{document_id}").json()
    assert active["active_version"] == 2
    assert client.get(f"/api/v1/jobs/{job_two_id}").json()["status"] == "completed"
    search_two = client.post("/api/v1/search", json={"query": "version", "top_k": 5})
    assert {item["version"] for item in search_two.json()["evidence"]} == {2}
    chat_two = client.post("/api/v1/chat", json={"question": "What does it say?"})
    assert chat_two.json()["status"] == "grounded"
    assert {item["version"] for item in chat_two.json()["citations"]} == {2}
    assert llm_provider.calls == 2
