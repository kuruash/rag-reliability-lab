import uuid

import pytest
from fastapi.testclient import TestClient
from qdrant_client import models
from sqlalchemy.orm import Session

from rag_lab import main as main_module
from rag_lab.chunking import TextChunk
from rag_lab.config import settings
from rag_lab.db import get_session
from rag_lab.documents import DEV_TENANT_ID, delete_document
from rag_lab.indexing import IndexConfiguration, index_chunks
from rag_lab.models import Document, DocumentVersion, Tenant, VersionStatus
from rag_lab.publication import publish_version
from rag_lab.storage_clients import create_qdrant_client

pytestmark = pytest.mark.integration


class DeterministicEmbeddingProvider:
    model_identifier = "sentence-transformers/all-MiniLM-L6-v2"
    model_revision = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    dimension = 384

    def embed(self, texts):
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


class FakeLLMProvider:
    def __init__(self, answer: str):
        self.answer = answer
        self.calls = 0
        self.before_return = None

    def generate(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        assert "<untrusted_document_text>" in user_prompt
        if self.before_return is not None:
            self.before_return()
        return self.answer


class NonClosingQdrant:
    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        return getattr(self.client, name)

    def close(self):
        return None


@pytest.fixture()
def chat_resources(database_engine, monkeypatch):
    collection = f"rag-lab-chat-it-{uuid.uuid4().hex}"
    monkeypatch.setattr(settings, "qdrant_collection", collection)
    qdrant = create_qdrant_client()
    embedding_provider = DeterministicEmbeddingProvider()
    llm_provider = FakeLLMProvider("Employees may work remotely two days [C1].")
    config = IndexConfiguration.from_settings()

    def override_get_session():
        with Session(database_engine) as session:
            yield session

    monkeypatch.setattr(main_module, "create_qdrant_client", lambda: NonClosingQdrant(qdrant))
    monkeypatch.setattr(main_module, "create_embedding_provider", lambda: embedding_provider)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda: llm_provider)
    main_module.app.dependency_overrides[get_session] = override_get_session
    with TestClient(main_module.app) as client:
        yield client, database_engine, qdrant, config, llm_provider
    main_module.app.dependency_overrides.clear()
    try:
        qdrant.delete_collection(collection_name=collection)
    except Exception:
        pass
    qdrant.close()


def create_active_document(database_engine, qdrant, config) -> uuid.UUID:
    with Session(database_engine) as session:
        tenant = session.get(Tenant, DEV_TENANT_ID)
        if tenant is None:
            session.add(Tenant(id=DEV_TENANT_ID, name=f"chat-dev-{uuid.uuid4()}"))
        document = Document(
            tenant_id=DEV_TENANT_ID,
            name=f"chat-{uuid.uuid4()}.pdf",
            desired_version=1,
        )
        document.versions.append(
            DocumentVersion(
                version=1,
                object_key=f"documents/{uuid.uuid4()}/source.pdf",
                sha256="a" * 64,
                status=VersionStatus.PENDING,
            )
        )
        session.add(document)
        session.flush()
        document_id = document.id
        session.commit()
        index_chunks(
            session=session,
            qdrant_client=qdrant,
            chunks=(
                TextChunk(
                    document_id=document_id,
                    version=1,
                    page_number=2,
                    chunk_index=0,
                    text="Employees may work remotely two days.",
                ),
            ),
            provider=DeterministicEmbeddingProvider(),
            tenant_id=DEV_TENANT_ID,
            config=config,
        )
        publish_version(
            session,
            document_id,
            1,
            tenant_id=DEV_TENANT_ID,
            index_config_hash=config.hash,
        )
        return document_id


def create_indexed_replacement(database_engine, qdrant, config, document_id: uuid.UUID) -> None:
    with Session(database_engine) as session:
        document = session.get(Document, document_id)
        assert document is not None
        document.desired_version = 2
        session.add(
            DocumentVersion(
                document_id=document_id,
                version=2,
                object_key=f"documents/{uuid.uuid4()}/source.pdf",
                sha256="b" * 64,
                status=VersionStatus.PENDING,
            )
        )
        session.commit()
        index_chunks(
            session=session,
            qdrant_client=qdrant,
            chunks=(
                TextChunk(
                    document_id=document_id,
                    version=2,
                    page_number=3,
                    chunk_index=0,
                    text="Employees may work remotely three days.",
                ),
            ),
            provider=DeterministicEmbeddingProvider(),
            tenant_id=DEV_TENANT_ID,
            config=config,
        )


def test_chat_returns_grounded_answer_and_source_metadata(chat_resources) -> None:
    client, database_engine, qdrant, config, llm_provider = chat_resources
    document_id = create_active_document(database_engine, qdrant, config)

    response = client.post(
        "/api/v1/chat",
        json={"question": "How many remote days?", "top_k": 5},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "grounded"
    assert response.json()["citations"] == [
        {
            "citation_id": "C1",
            "document_id": str(document_id),
            "version": 1,
            "page_number": 2,
            "chunk_index": 0,
        }
    ]
    assert llm_provider.calls == 1


def test_chat_excludes_deleted_document_after_tombstone(chat_resources) -> None:
    client, database_engine, qdrant, config, llm_provider = chat_resources
    document_id = create_active_document(database_engine, qdrant, config)

    response = client.delete(f"/api/v1/documents/{document_id}")
    assert response.status_code == 204

    response = client.post("/api/v1/chat", json={"question": "How many remote days?", "top_k": 5})

    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_evidence"
    assert response.json()["citations"] == []
    assert llm_provider.calls == 0


def test_chat_returns_insufficient_evidence_without_calling_llm(chat_resources) -> None:
    client, _, qdrant, config, llm_provider = chat_resources
    qdrant.create_collection(
        collection_name=config.collection_name,
        vectors_config=models.VectorParams(size=384, distance=models.Distance.COSINE),
    )

    response = client.post("/api/v1/chat", json={"question": "unavailable fact"})

    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_evidence"
    assert response.json()["citations"] == []
    assert llm_provider.calls == 0


def test_chat_abstains_when_deletion_commits_during_generation(chat_resources) -> None:
    client, database_engine, qdrant, config, llm_provider = chat_resources
    document_id = create_active_document(database_engine, qdrant, config)

    def delete_document_before_return() -> None:
        with Session(database_engine) as delete_session:
            delete_document(
                session=delete_session,
                document_id=document_id,
                tenant_id=DEV_TENANT_ID,
            )

    llm_provider.before_return = delete_document_before_return
    response = client.post("/api/v1/chat", json={"question": "How many remote days?"})

    assert response.status_code == 200
    assert response.json()["status"] == "abstained"
    assert response.json()["reason"] == "evidence_changed_during_generation"
    assert response.json()["citations"] == []
    assert llm_provider.calls == 1


def test_chat_abstains_when_replacement_publishes_during_generation(chat_resources) -> None:
    client, database_engine, qdrant, config, llm_provider = chat_resources
    document_id = create_active_document(database_engine, qdrant, config)
    create_indexed_replacement(database_engine, qdrant, config, document_id)

    def publish_replacement_before_return() -> None:
        with Session(database_engine) as publish_session:
            publish_version(
                publish_session,
                document_id,
                2,
                tenant_id=DEV_TENANT_ID,
                index_config_hash=config.hash,
            )

    llm_provider.before_return = publish_replacement_before_return
    response = client.post("/api/v1/chat", json={"question": "How many remote days?"})

    assert response.status_code == 200
    assert response.json()["status"] == "abstained"
    assert response.json()["reason"] == "evidence_changed_during_generation"
    assert response.json()["citations"] == []
    assert llm_provider.calls == 1
