import uuid
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from qdrant_client import models
from sqlalchemy.orm import Session
from tests.reliability_support import (
    DeterministicEmbeddingProvider,
    NonClosingClient,
    make_pdf,
)

from rag_lab import main as main_module
from rag_lab.auth import Principal, get_current_principal
from rag_lab.chunking import TextChunk
from rag_lab.config import settings
from rag_lab.db import get_session
from rag_lab.indexing import IndexConfiguration, _payload, deterministic_point_id
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import Tenant, User
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket

pytestmark = pytest.mark.integration


@dataclass
class FakeTenantLLM:
    def generate(self, *, system_prompt: str, user_prompt: str) -> str:
        return "The requested tenant evidence is available [C1]."


@pytest.fixture()
def tenant_isolation_resources(database_engine, monkeypatch):
    bucket = f"rag-lab-tenant-isolation-{uuid.uuid4().hex}"
    collection = f"rag-lab-tenant-isolation-{uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "minio_bucket", bucket)
    monkeypatch.setattr(settings, "qdrant_collection", collection)
    object_storage = create_minio_client()
    qdrant = create_qdrant_client()
    ensure_minio_bucket(object_storage, bucket)
    provider = DeterministicEmbeddingProvider()
    monkeypatch.setattr(main_module, "create_qdrant_client", lambda: NonClosingClient(qdrant))
    monkeypatch.setattr(main_module, "create_embedding_provider", lambda: provider)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda: FakeTenantLLM())

    with Session(database_engine) as session:
        tenant_a = Tenant(name=f"isolation-a-{uuid.uuid4()}")
        tenant_b = Tenant(name=f"isolation-b-{uuid.uuid4()}")
        session.add_all([tenant_a, tenant_b])
        session.flush()
        user_a = User(
            tenant_id=tenant_a.id,
            email=f"a-{uuid.uuid4()}@example.invalid",
            external_issuer="https://isolation.example",
            external_subject=f"subject-a-{uuid.uuid4()}",
            external_identity_status="active",
        )
        user_b = User(
            tenant_id=tenant_b.id,
            email=f"b-{uuid.uuid4()}@example.invalid",
            external_issuer="https://isolation.example",
            external_subject=f"subject-b-{uuid.uuid4()}",
            external_identity_status="active",
        )
        session.add_all([user_a, user_b])
        session.commit()
        principal_a = Principal(
            subject=user_a.external_subject,
            issuer=user_a.external_issuer,
            user_id=user_a.id,
            tenant_id=tenant_a.id,
            role=user_a.role,
        )
        principal_b = Principal(
            subject=user_b.external_subject,
            issuer=user_b.external_issuer,
            user_id=user_b.id,
            tenant_id=tenant_b.id,
            role=user_b.role,
        )

    current = {"principal": principal_a}

    def override_get_session():
        with Session(database_engine) as session:
            yield session

    def override_principal():
        return current["principal"]

    main_module.app.dependency_overrides[get_session] = override_get_session
    main_module.app.dependency_overrides[get_current_principal] = override_principal
    with TestClient(main_module.app) as client:
        yield (
            client,
            database_engine,
            object_storage,
            qdrant,
            IndexConfiguration.from_settings(),
            principal_a,
            principal_b,
            current,
        )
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


def _index(database_engine, object_storage, qdrant, config, document_id, tenant_id):
    with Session(database_engine) as session:
        return ingest_document_version(
            session=session,
            object_storage=object_storage,
            qdrant_client=qdrant,
            document_id=document_id,
            version=1,
            tenant_id=tenant_id,
            embedding_provider=DeterministicEmbeddingProvider(),
            config=config,
        )


def test_two_tenant_workflow_is_isolated(tenant_isolation_resources):
    client, database_engine, object_storage, qdrant, config, principal_a, principal_b, current = (
        tenant_isolation_resources
    )
    current["principal"] = principal_a
    upload_a = client.post(
        "/api/v1/documents",
        files={
            "file": (
                f"a-{uuid.uuid4()}.pdf",
                make_pdf("tenant A unique evidence"),
                "application/pdf",
            )
        },
    )
    assert upload_a.status_code == 202
    document_a = uuid.UUID(upload_a.json()["document_id"])
    job_a = uuid.UUID(upload_a.json()["job_id"])
    _index(database_engine, object_storage, qdrant, config, document_a, principal_a.tenant_id)

    current["principal"] = principal_b
    upload_b = client.post(
        "/api/v1/documents",
        files={
            "file": (
                f"b-{uuid.uuid4()}.pdf",
                make_pdf("tenant B unique evidence"),
                "application/pdf",
            )
        },
    )
    assert upload_b.status_code == 202
    document_b = uuid.UUID(upload_b.json()["document_id"])
    job_b = uuid.UUID(upload_b.json()["job_id"])
    _index(database_engine, object_storage, qdrant, config, document_b, principal_b.tenant_id)

    current["principal"] = principal_a
    own_search = client.post("/api/v1/search", json={"query": "unique evidence"})
    own_chat = client.post("/api/v1/chat", json={"question": "What is my evidence?"})
    assert own_search.status_code == 200
    assert {item["document_id"] for item in own_search.json()["evidence"]} == {str(document_a)}
    assert {item["document_id"] for item in own_chat.json()["citations"]} == {str(document_a)}
    assert client.get(f"/api/v1/documents/{document_b}").status_code == 404
    assert client.get(f"/api/v1/documents/{document_b}/versions").status_code == 404
    assert client.delete(f"/api/v1/documents/{document_b}").status_code == 404
    assert client.get(f"/api/v1/jobs/{job_b}").status_code == 404
    assert (
        client.put(
            f"/api/v1/documents/{document_b}",
            files={"file": ("cross-tenant.pdf", make_pdf("should fail"), "application/pdf")},
        ).status_code
        == 404
    )

    current["principal"] = principal_b
    other_search = client.post("/api/v1/search", json={"query": "unique evidence"})
    assert {item["document_id"] for item in other_search.json()["evidence"]} == {str(document_b)}
    assert client.get(f"/api/v1/documents/{document_a}").status_code == 404
    assert client.get(f"/api/v1/jobs/{job_a}").status_code == 404

    forged_chunk = TextChunk(
        document_id=document_b,
        version=1,
        page_number=1,
        chunk_index=99,
        text="forged tenant B candidate",
    )
    qdrant.upsert(
        collection_name=config.collection_name,
        points=[
            models.PointStruct(
                id=deterministic_point_id(forged_chunk, config.hash),
                vector=[0.0, 1.0] + [0.0] * 382,
                payload=_payload(forged_chunk, principal_a.tenant_id, config),
            )
        ],
        wait=True,
    )
    current["principal"] = principal_a
    listed_a = client.get("/api/v1/documents?limit=100")
    assert listed_a.status_code == 200
    listed_a_ids = {item["document_id"] for item in listed_a.json()["items"]}
    assert str(document_a) in listed_a_ids
    assert str(document_b) not in listed_a_ids
    spoofed_listing = client.get(f"/api/v1/documents?tenant_id={principal_b.tenant_id}")
    assert spoofed_listing.status_code == 200
    assert {item["document_id"] for item in spoofed_listing.json()["items"]} == listed_a_ids
    forged_search = client.post("/api/v1/search", json={"query": "forged candidate"})
    assert all(item["document_id"] != str(document_b) for item in forged_search.json()["evidence"])
