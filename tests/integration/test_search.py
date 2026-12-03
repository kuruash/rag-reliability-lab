import uuid
from datetime import UTC, datetime

import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.orm import Session

from rag_lab import retrieval as retrieval_module
from rag_lab.chunking import TextChunk
from rag_lab.config import settings
from rag_lab.documents import delete_document
from rag_lab.indexing import IndexConfiguration, _payload, deterministic_point_id, index_chunks
from rag_lab.models import Document, DocumentVersion, Tenant, VersionStatus
from rag_lab.publication import publish_version
from rag_lab.retrieval import (
    RetrievalConfigurationError,
    RetrievalQdrantError,
    SearchResult,
    search_evidence,
)
from rag_lab.storage_clients import create_qdrant_client

pytestmark = pytest.mark.integration


class DeterministicProvider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[0.0, 1.0, 2.0] for _ in texts]


@pytest.fixture()
def search_resources():
    qdrant = create_qdrant_client()
    config = IndexConfiguration(
        collection_name=f"rag-lab-search-it-{uuid.uuid4().hex}",
        embedding_model="test/model",
        model_revision="test-revision",
        embedding_dimension=3,
        distance_metric="Cosine",
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    yield qdrant, config
    try:
        qdrant.delete_collection(collection_name=config.collection_name)
    except Exception:
        pass
    qdrant.close()


def make_active_document(
    session: Session,
    qdrant: QdrantClient,
    config: IndexConfiguration,
    tenant_id: uuid.UUID,
    name: str,
    text: str,
) -> uuid.UUID:
    document = Document(tenant_id=tenant_id, name=name, desired_version=1)
    DocumentVersion(
        document=document,
        version=1,
        object_key=f"documents/{uuid.uuid4()}",
        sha256="a" * 64,
        status=VersionStatus.PENDING,
    )
    session.add(document)
    session.flush()
    document_id = document.id
    document_tenant_id = tenant_id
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
                text=text,
            ),
        ),
        provider=DeterministicProvider(),
        tenant_id=document_tenant_id,
        config=config,
    )
    publish_version(session, document_id, 1, tenant_id=tenant_id, index_config_hash=config.hash)
    return document_id


def add_active_replacement(
    session: Session,
    qdrant: QdrantClient,
    config: IndexConfiguration,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    text: str,
) -> None:
    with session.begin():
        document = session.get(Document, document_id)
        assert document is not None
        document.desired_version = 2
        session.add(
            DocumentVersion(
                document_id=document_id,
                version=2,
                object_key=f"documents/{uuid.uuid4()}",
                sha256="b" * 64,
                status=VersionStatus.PENDING,
            )
        )
    index_chunks(
        session=session,
        qdrant_client=qdrant,
        chunks=(
            TextChunk(
                document_id=document_id,
                version=2,
                page_number=4,
                chunk_index=0,
                text=text,
            ),
        ),
        provider=DeterministicProvider(),
        tenant_id=tenant_id,
        config=config,
    )
    publish_version(session, document_id, 2, tenant_id=tenant_id, index_config_hash=config.hash)


def test_search_validates_active_versions_and_tenants(session: Session, search_resources) -> None:
    qdrant, config = search_resources
    tenant_a = Tenant(name=f"search-tenant-a-{uuid.uuid4()}")
    tenant_b = Tenant(name=f"search-tenant-b-{uuid.uuid4()}")
    session.add_all([tenant_a, tenant_b])
    session.flush()
    tenant_a_id = tenant_a.id
    tenant_b_id = tenant_b.id
    session.commit()

    active_a = make_active_document(
        session, qdrant, config, tenant_a_id, f"active-a-{uuid.uuid4()}", "active tenant A"
    )
    active_b = make_active_document(
        session, qdrant, config, tenant_b_id, f"active-b-{uuid.uuid4()}", "tenant B secret"
    )
    replaceable = make_active_document(
        session, qdrant, config, tenant_a_id, f"replaceable-{uuid.uuid4()}", "old version"
    )
    add_active_replacement(session, qdrant, config, replaceable, tenant_a_id, "new version")

    deleted = make_active_document(
        session, qdrant, config, tenant_a_id, f"deleted-{uuid.uuid4()}", "deleted text"
    )
    with session.begin():
        deleted_document = session.get(Document, deleted)
        assert deleted_document is not None
        deleted_document.deleted_at = datetime.now(UTC)

    pending = Document(tenant_id=tenant_a_id, name=f"pending-{uuid.uuid4()}", desired_version=1)
    DocumentVersion(
        document=pending,
        version=1,
        object_key=f"documents/{uuid.uuid4()}",
        sha256="c" * 64,
        status=VersionStatus.PENDING,
    )
    session.add(pending)
    session.flush()
    pending_id = pending.id
    session.commit()
    pending_chunk = TextChunk(
        document_id=pending_id,
        version=1,
        page_number=1,
        chunk_index=0,
        text="pending text",
    )
    qdrant.upsert(
        collection_name=config.collection_name,
        points=[
            models.PointStruct(
                id=deterministic_point_id(pending_chunk, config.hash),
                vector=[0.0, 1.0, 2.0],
                payload=_payload(pending_chunk, tenant_a_id, config),
            )
        ],
        wait=True,
    )

    result = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="document",
        tenant_id=tenant_a_id,
        provider=DeterministicProvider(),
        config=config,
        top_k=2,
        overfetch_factor=3,
        max_top_k=10,
        max_candidates=20,
    )

    assert isinstance(result, SearchResult)
    assert len(result.evidence) == 2
    assert all(item.document_id != active_b for item in result.evidence)
    assert all(item.document_id != deleted for item in result.evidence)
    assert all(item.document_id != pending_id for item in result.evidence)
    assert any(item.document_id == active_a for item in result.evidence)
    assert any(item.document_id == replaceable and item.version == 2 for item in result.evidence)
    assert all(item.version != 1 for item in result.evidence if item.document_id == replaceable)


def test_search_empty_collection_and_configuration_failures(
    session: Session, search_resources
) -> None:
    qdrant, config = search_resources
    qdrant.create_collection(
        collection_name=config.collection_name,
        vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE),
    )
    tenant_id = uuid.uuid4()

    empty = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="nothing",
        tenant_id=tenant_id,
        provider=DeterministicProvider(),
        config=config,
    )
    assert empty.evidence == ()
    assert empty.reason == "no_matching_chunks"

    incompatible = IndexConfiguration(
        collection_name=config.collection_name,
        embedding_model=config.embedding_model,
        model_revision=config.model_revision,
        embedding_dimension=4,
        distance_metric=config.distance_metric,
        chunk_size=config.chunk_size,
        chunk_overlap=config.chunk_overlap,
    )
    with pytest.raises(RetrievalConfigurationError, match="dimension"):
        search_evidence(
            session=session,
            qdrant_client=qdrant,
            query="nothing",
            tenant_id=tenant_id,
            provider=DeterministicProvider(),
            config=incompatible,
        )


def test_search_qdrant_failure_is_controlled(session: Session, search_resources) -> None:
    _, config = search_resources

    class BrokenQdrant:
        def get_collection(self, collection_name):
            raise RuntimeError("connection refused")

    with pytest.raises(RetrievalQdrantError, match="unavailable"):
        search_evidence(
            session=session,
            qdrant_client=BrokenQdrant(),
            query="nothing",
            tenant_id=uuid.uuid4(),
            provider=DeterministicProvider(),
            config=config,
        )


def test_search_final_checkpoint_excludes_document_deleted_during_search(
    session: Session, search_resources, monkeypatch
) -> None:
    qdrant, config = search_resources
    tenant_id = uuid.uuid4()
    session.add(Tenant(id=tenant_id, name=f"delete-race-tenant-{uuid.uuid4()}"))
    session.commit()
    document_id = make_active_document(
        session, qdrant, config, tenant_id, f"delete-race-{uuid.uuid4()}", "race content"
    )
    original_revalidate = retrieval_module.revalidate_evidence
    deleted = False

    def delete_before_checkpoint(*args, **kwargs):
        nonlocal deleted
        if not deleted:
            deleted = True
            with Session(session.get_bind()) as delete_session:
                delete_document(
                    session=delete_session,
                    document_id=document_id,
                    tenant_id=kwargs["tenant_id"],
                )
        return original_revalidate(*args, **kwargs)

    monkeypatch.setattr(retrieval_module, "revalidate_evidence", delete_before_checkpoint)
    result = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="race content",
        tenant_id=tenant_id,
        provider=DeterministicProvider(),
        config=config,
        consistency_retries=1,
    )

    assert deleted is True
    assert result.evidence == ()
    assert result.reason == "evidence_changed_during_search"


def test_search_retries_after_replacement_and_never_mixes_versions(
    session: Session, search_resources, monkeypatch
) -> None:
    qdrant, config = search_resources
    tenant_id = uuid.uuid4()
    session.add(Tenant(id=tenant_id, name=f"publish-race-tenant-{uuid.uuid4()}"))
    session.commit()
    document_id = make_active_document(
        session, qdrant, config, tenant_id, f"publish-race-{uuid.uuid4()}", "old content"
    )
    add_active_replacement(session, qdrant, config, document_id, tenant_id, "new content")
    with Session(session.get_bind()) as setup_session:
        document = setup_session.get(Document, document_id)
        assert document is not None
        document.active_version = 1
        setup_session.get(DocumentVersion, (document_id, 1)).status = VersionStatus.ACTIVE
        setup_session.get(DocumentVersion, (document_id, 2)).status = VersionStatus.INDEXED
        setup_session.commit()

    original_revalidate = retrieval_module.revalidate_evidence
    published = False

    def publish_before_checkpoint(*args, **kwargs):
        nonlocal published
        if not published:
            published = True
            publish_version(
                session,
                document_id,
                2,
                tenant_id=tenant_id,
                index_config_hash=config.hash,
            )
        return original_revalidate(*args, **kwargs)

    monkeypatch.setattr(retrieval_module, "revalidate_evidence", publish_before_checkpoint)
    result = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="content",
        tenant_id=tenant_id,
        provider=DeterministicProvider(),
        config=config,
        top_k=2,
        overfetch_factor=3,
        consistency_retries=1,
    )

    assert published is True
    assert result.evidence
    assert {item.version for item in result.evidence} == {2}
