import uuid
from collections.abc import Callable

import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.orm import Session

from rag_lab.chunking import TextChunk
from rag_lab.config import settings
from rag_lab.indexing import IndexConfiguration, index_chunks
from rag_lab.models import Document, DocumentVersion, IndexManifest, Tenant, VersionStatus
from rag_lab.publication import publish_version
from rag_lab.retrieval import SearchResult, search_evidence
from rag_lab.storage_clients import create_qdrant_client

pytestmark = pytest.mark.integration


class DeterministicProvider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[0.0, 1.0, 2.0] for _ in texts]


@pytest.fixture()
def adversarial_resources():
    qdrant = create_qdrant_client()
    config = IndexConfiguration(
        collection_name=f"rag-lab-security-it-{uuid.uuid4().hex}",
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


def _active_document(
    session: Session,
    qdrant: QdrantClient,
    config: IndexConfiguration,
) -> tuple[uuid.UUID, uuid.UUID, str]:
    tenant = Tenant(name=f"security-tenant-{uuid.uuid4()}")
    document = Document(tenant=tenant, name=f"security-{uuid.uuid4()}.pdf", desired_version=1)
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
    tenant_id = tenant.id
    session.commit()
    chunk = TextChunk(
        document_id=document_id,
        version=1,
        page_number=1,
        chunk_index=0,
        text="authorized source text",
    )
    index_chunks(
        session=session,
        qdrant_client=qdrant,
        chunks=(chunk,),
        provider=DeterministicProvider(),
        tenant_id=tenant_id,
        config=config,
    )
    publish_version(
        session,
        document_id,
        1,
        tenant_id=tenant_id,
        index_config_hash=config.hash,
    )
    records, _ = qdrant.scroll(
        collection_name=config.collection_name,
        limit=10,
        with_payload=True,
        with_vectors=False,
    )
    assert len(records) == 1
    return document_id, tenant_id, str(records[0].id)


def _mutate_payload(field: str) -> Callable[[dict], dict]:
    def mutate(payload: dict) -> dict:
        changed = dict(payload)
        changed[field] = {
            "tenant_id": str(uuid.uuid4()),
            "document_id": str(uuid.uuid4()),
            "version": 99,
            "page_number": 99,
            "chunk_index": 99,
            "text": "tampered source text",
            "content_hash": "0" * 64,
            "index_config_hash": "0" * 64,
        }[field]
        return changed

    return mutate


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "document_id",
        "version",
        "page_number",
        "chunk_index",
        "text",
        "content_hash",
        "index_config_hash",
    ],
)
def test_qdrant_payload_tampering_never_becomes_evidence(
    session: Session,
    adversarial_resources,
    field: str,
) -> None:
    qdrant, config = adversarial_resources
    document_id, tenant_id, point_id = _active_document(session, qdrant, config)
    records, _ = qdrant.scroll(
        collection_name=config.collection_name,
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    payload = dict(records[0].payload or {})
    payload = _mutate_payload(field)(payload)
    qdrant.overwrite_payload(config.collection_name, payload, points=[point_id], wait=True)

    result = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="authorized source",
        tenant_id=tenant_id,
        provider=DeterministicProvider(),
        config=config,
    )

    assert isinstance(result, SearchResult)
    assert result.evidence == ()
    assert document_id


def test_forged_point_id_is_rejected(session: Session, adversarial_resources) -> None:
    qdrant, config = adversarial_resources
    document_id, tenant_id, point_id = _active_document(session, qdrant, config)
    records, _ = qdrant.scroll(
        collection_name=config.collection_name,
        limit=1,
        with_payload=True,
        with_vectors=True,
    )
    record = records[0]
    qdrant.delete(
        config.collection_name, points_selector=models.PointIdsList(points=[point_id]), wait=True
    )
    qdrant.upsert(
        collection_name=config.collection_name,
        points=[
            models.PointStruct(
                id=str(uuid.uuid4()),
                vector=record.vector,
                payload=record.payload,
            )
        ],
        wait=True,
    )

    result = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="authorized source",
        tenant_id=tenant_id,
        provider=DeterministicProvider(),
        config=config,
    )

    assert result.evidence == ()
    assert document_id


def test_missing_manifest_fails_closed(session: Session, adversarial_resources) -> None:
    qdrant, config = adversarial_resources
    document_id, tenant_id, _ = _active_document(session, qdrant, config)
    session.query(IndexManifest).filter_by(
        document_id=document_id,
        version=1,
        index_config_hash=config.hash,
    ).delete()
    session.commit()

    result = search_evidence(
        session=session,
        qdrant_client=qdrant,
        query="authorized source",
        tenant_id=tenant_id,
        provider=DeterministicProvider(),
        config=config,
    )

    assert result.evidence == ()
