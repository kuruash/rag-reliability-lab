import uuid

import pytest
from qdrant_client import QdrantClient
from sqlalchemy.orm import Session

from rag_lab.chunking import TextChunk
from rag_lab.config import settings
from rag_lab.indexing import IndexConfiguration, index_chunks
from rag_lab.models import Document, DocumentVersion, IndexManifest, Tenant, VersionStatus
from rag_lab.storage_clients import create_qdrant_client

pytestmark = pytest.mark.integration


class DeterministicProvider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[float(index), 1.0, 2.0] for index, _ in enumerate(texts)]


def test_qdrant_indexing_is_idempotent_and_persists_manifest(session: Session) -> None:
    qdrant: QdrantClient = create_qdrant_client()
    collection_name = f"rag-lab-index-it-{uuid.uuid4().hex}"
    tenant = Tenant(name=f"index-tenant-{uuid.uuid4()}")
    document = Document(tenant=tenant, name=f"index-document-{uuid.uuid4()}", desired_version=1)
    version = DocumentVersion(
        document=document,
        version=1,
        object_key=f"documents/{uuid.uuid4()}",
        sha256="a" * 64,
        status=VersionStatus.PENDING,
    )
    session.add(document)
    session.commit()
    chunks = (
        TextChunk(
            document_id=document.id,
            version=1,
            page_number=1,
            chunk_index=0,
            text="first indexed chunk",
        ),
        TextChunk(
            document_id=document.id,
            version=1,
            page_number=1,
            chunk_index=1,
            text="second indexed chunk",
        ),
    )
    config = IndexConfiguration(
        collection_name=collection_name,
        embedding_model="test/model",
        model_revision="test-revision",
        embedding_dimension=3,
        distance_metric="Cosine",
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )

    try:
        first_manifest = index_chunks(
            session=session,
            qdrant_client=qdrant,
            chunks=chunks,
            provider=DeterministicProvider(),
            tenant_id=tenant.id,
            config=config,
            upsert_batch_size=1,
        )
        second_manifest = index_chunks(
            session=session,
            qdrant_client=qdrant,
            chunks=chunks,
            provider=DeterministicProvider(),
            tenant_id=tenant.id,
            config=config,
            upsert_batch_size=1,
        )

        assert first_manifest.index_config_hash == second_manifest.index_config_hash
        assert qdrant.count(collection_name=collection_name, exact=True).count == 2
        session.refresh(version)
        assert version.status == VersionStatus.INDEXED
        persisted_manifest = session.get(
            IndexManifest,
            (document.id, 1, first_manifest.index_config_hash),
        )
        assert persisted_manifest is not None
        assert persisted_manifest.expected_chunk_count == 2
        assert persisted_manifest.embedding_dimension == 3
    finally:
        qdrant.delete_collection(collection_name=collection_name)
        qdrant.close()
