import uuid

import pytest
from qdrant_client import models

from rag_lab.chunking import TextChunk
from rag_lab.indexing import (
    IncompatibleCollectionError,
    IndexConfiguration,
    IndexingError,
    IndexVerificationError,
    deterministic_point_id,
    ensure_qdrant_collection,
    index_chunks,
)

DOCUMENT_ID = uuid.UUID("00000000-0000-4000-8000-000000000123")
TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000000456")


class FakeProvider:
    model_identifier = "test/model"
    model_revision = "test-revision"
    dimension = 3

    def embed(self, texts):
        return [[float(index), 1.0, 2.0] for index, _ in enumerate(texts)]


class FakeCollection:
    class Params:
        size = 3
        distance = models.Distance.COSINE

    config = type("Config", (), {"params": Params()})()


class FakeQdrant:
    def __init__(self, *, omit_retrieved=False, fail_upsert=False):
        self.points = {}
        self.created = False
        self.omit_retrieved = omit_retrieved
        self.fail_upsert = fail_upsert

    def get_collection(self, collection_name):
        if not self.created:
            error = RuntimeError("not found")
            error.status_code = 404
            raise error
        return FakeCollection()

    def create_collection(self, **kwargs):
        self.created = True

    def upsert(self, *, points, **kwargs):
        if self.fail_upsert:
            raise RuntimeError("injected failure")
        self.points.update({str(point.id): point for point in points})

    def retrieve(self, *, ids, **kwargs):
        records = [
            models.Record(id=point_id, payload=self.points[point_id].payload)
            for point_id in ids
            if point_id in self.points
        ]
        if self.omit_retrieved and records:
            records.pop()
        return records


def make_config() -> IndexConfiguration:
    return IndexConfiguration(
        collection_name="test-collection",
        embedding_model="test/model",
        model_revision="test-revision",
        embedding_dimension=3,
        distance_metric="Cosine",
        chunk_size=100,
        chunk_overlap=10,
    )


def make_chunks() -> tuple[TextChunk, ...]:
    return tuple(
        TextChunk(
            document_id=DOCUMENT_ID,
            version=1,
            page_number=1,
            chunk_index=index,
            text=f"chunk {index}",
        )
        for index in range(2)
    )


def test_point_ids_are_deterministic_and_configuration_specific() -> None:
    chunk = make_chunks()[0]
    config = make_config()

    first = deterministic_point_id(chunk, config.hash)
    second = deterministic_point_id(chunk, config.hash)
    different = deterministic_point_id(chunk, "different-config")

    assert first == second
    assert first != different
    assert uuid.UUID(first).version == 5


def test_partial_qdrant_upsert_does_not_mark_version_indexed() -> None:
    with pytest.raises(IndexingError, match="upsert failed"):
        index_chunks(
            session=None,
            qdrant_client=FakeQdrant(fail_upsert=True),
            chunks=make_chunks(),
            provider=FakeProvider(),
            tenant_id=TENANT_ID,
            config=make_config(),
        )


def test_manifest_verification_rejects_missing_points() -> None:
    with pytest.raises(IndexVerificationError, match="missing"):
        index_chunks(
            session=None,
            qdrant_client=FakeQdrant(omit_retrieved=True),
            chunks=make_chunks(),
            provider=FakeProvider(),
            tenant_id=TENANT_ID,
            config=make_config(),
        )


def test_existing_collection_with_incompatible_dimension_is_rejected() -> None:
    config = make_config()
    incompatible = IndexConfiguration(
        collection_name=config.collection_name,
        embedding_model=config.embedding_model,
        model_revision=config.model_revision,
        embedding_dimension=4,
        distance_metric=config.distance_metric,
        chunk_size=config.chunk_size,
        chunk_overlap=config.chunk_overlap,
    )
    qdrant = FakeQdrant()
    qdrant.created = True

    with pytest.raises(IncompatibleCollectionError):
        ensure_qdrant_collection(qdrant, incompatible)
