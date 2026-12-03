import uuid
from types import SimpleNamespace

import pytest
from qdrant_client import models
from sqlalchemy.exc import SQLAlchemyError

from rag_lab.chunking import TextChunk
from rag_lab.indexing import IndexConfiguration, chunk_content_hash, deterministic_point_id
from rag_lab.retrieval import (
    Evidence,
    RetrievalConfigurationError,
    RetrievalDatabaseError,
    SearchResult,
    revalidate_evidence,
    search_evidence,
)

DOCUMENT_ID = uuid.UUID("00000000-0000-4000-8000-000000000123")
TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000000456")


class Provider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[0.0, 1.0, 2.0] for _ in texts]


class FakeSession:
    def begin(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, statement):
        return [
            (
                DOCUMENT_ID,
                1,
                1,
                [
                    {
                        "chunk_index": 0,
                        "page_number": 2,
                        "content_hash": chunk_content_hash("validated source"),
                    }
                ],
            )
        ]


class FailingSession(FakeSession):
    def execute(self, statement):
        raise SQLAlchemyError("database unavailable")


class FakeQdrant:
    def __init__(self, points):
        params = SimpleNamespace(vectors=SimpleNamespace(size=3, distance=models.Distance.COSINE))
        self.collection = SimpleNamespace(config=SimpleNamespace(params=params))
        self.points = points
        self.limit = None
        self.query_filter = None

    def get_collection(self, collection_name):
        return self.collection

    def query_points(self, **kwargs):
        self.limit = kwargs["limit"]
        self.query_filter = kwargs["query_filter"]
        return SimpleNamespace(points=self.points)


def config() -> IndexConfiguration:
    return IndexConfiguration(
        collection_name="test-collection",
        embedding_model="test/model",
        model_revision="test-revision",
        embedding_dimension=3,
        distance_metric="Cosine",
        chunk_size=100,
        chunk_overlap=10,
    )


def point(index_config_hash: str) -> models.ScoredPoint:
    chunk = TextChunk(
        document_id=DOCUMENT_ID,
        version=1,
        page_number=2,
        chunk_index=0,
        text="validated source",
    )
    return models.ScoredPoint(
        id=deterministic_point_id(chunk, index_config_hash),
        version=1,
        score=0.91,
        payload={
            "tenant_id": str(TENANT_ID),
            "document_id": str(DOCUMENT_ID),
            "version": 1,
            "page_number": 2,
            "chunk_index": 0,
            "text": "validated source",
            "content_hash": chunk_content_hash("validated source"),
            "embedding_model": "test/model",
            "model_revision": "test-revision",
            "index_config_hash": index_config_hash,
        },
    )


def test_search_overfetches_and_returns_validated_evidence() -> None:
    index_config = config()
    qdrant = FakeQdrant([point(index_config.hash)])

    result = search_evidence(
        session=FakeSession(),
        qdrant_client=qdrant,
        query="policy",
        tenant_id=TENANT_ID,
        provider=Provider(),
        config=index_config,
        top_k=2,
        overfetch_factor=3,
        max_top_k=10,
        max_candidates=20,
    )

    assert isinstance(result, SearchResult)
    assert len(result.evidence) == 1
    assert result.evidence[0].page_number == 2
    assert qdrant.limit == 6
    assert qdrant.query_filter.must[0].key == "tenant_id"


def test_empty_qdrant_results_have_an_explicit_reason() -> None:
    result = search_evidence(
        session=FakeSession(),
        qdrant_client=FakeQdrant([]),
        query="missing",
        tenant_id=TENANT_ID,
        provider=Provider(),
        config=config(),
    )

    assert result.evidence == ()
    assert result.reason == "no_matching_chunks"


def test_incompatible_query_embedding_is_rejected() -> None:
    class WrongDimensionProvider(Provider):
        dimension = 2

    with pytest.raises(RetrievalConfigurationError, match="dimension"):
        search_evidence(
            session=FakeSession(),
            qdrant_client=FakeQdrant([]),
            query="policy",
            tenant_id=TENANT_ID,
            provider=WrongDimensionProvider(),
            config=config(),
        )


def test_final_revalidation_preserves_valid_evidence() -> None:
    item = Evidence(
        document_id=DOCUMENT_ID,
        version=1,
        page_number=2,
        chunk_index=0,
        text="validated source",
        score=0.91,
        point_id=deterministic_point_id(
            TextChunk(
                document_id=DOCUMENT_ID,
                version=1,
                page_number=2,
                chunk_index=0,
                text="validated source",
            ),
            config().hash,
        ),
        content_hash=chunk_content_hash("validated source"),
    )

    assert revalidate_evidence(
        FakeSession(),
        (item,),
        tenant_id=TENANT_ID,
        config=config(),
    ) == (item,)


def test_final_revalidation_fails_closed_for_database_errors() -> None:
    item = Evidence(DOCUMENT_ID, 1, 2, 0, "validated source", 0.91)

    with pytest.raises(RetrievalDatabaseError, match="validation failed"):
        revalidate_evidence(
            FailingSession(),
            (item,),
            tenant_id=TENANT_ID,
            config=config(),
        )
