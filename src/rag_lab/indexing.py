import hashlib
import json
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from qdrant_client import QdrantClient, models
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from rag_lab.chunking import TextChunk
from rag_lab.config import Settings, settings
from rag_lab.embeddings import EmbeddingError, EmbeddingProvider
from rag_lab.models import Document, DocumentVersion, IndexManifest, VersionStatus

POINT_ID_NAMESPACE = uuid.UUID("7bb3d8dd-4965-4d59-86c7-2a3a7c6a47d7")


class IndexingError(RuntimeError):
    """Raised when an indexing attempt cannot be completed and verified."""


class IncompatibleCollectionError(IndexingError):
    """Raised when an existing collection has incompatible vector settings."""


class IndexVerificationError(IndexingError):
    """Raised when Qdrant does not contain the expected exact points."""


@dataclass(frozen=True, slots=True)
class IndexConfiguration:
    collection_name: str
    embedding_model: str
    model_revision: str
    embedding_dimension: int
    distance_metric: str
    chunk_size: int
    chunk_overlap: int

    @classmethod
    def from_settings(cls, config: Settings = settings) -> "IndexConfiguration":
        return cls(
            collection_name=config.qdrant_collection,
            embedding_model=config.embedding_model,
            model_revision=config.embedding_model_revision,
            embedding_dimension=config.embedding_dimension,
            distance_metric=config.embedding_distance,
            chunk_size=config.chunk_size,
            chunk_overlap=config.chunk_overlap,
        )

    @property
    def hash(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def deterministic_point_id(chunk: TextChunk, index_config_hash: str) -> str:
    identity = f"{chunk.document_id}:{chunk.version}:{index_config_hash}:{chunk.chunk_index}"
    return str(uuid.uuid5(POINT_ID_NAMESPACE, identity))


def chunk_content_hash(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def ensure_qdrant_collection(
    client: QdrantClient,
    config: IndexConfiguration,
) -> None:
    expected_distance = getattr(models.Distance, config.distance_metric.upper())
    try:
        collection = client.get_collection(config.collection_name)
    except Exception as exc:
        if getattr(exc, "status_code", None) != 404:
            raise IndexingError("Qdrant collection could not be inspected") from exc
        try:
            client.create_collection(
                collection_name=config.collection_name,
                vectors_config=models.VectorParams(
                    size=config.embedding_dimension,
                    distance=expected_distance,
                ),
            )
        except Exception as create_exc:
            raise IndexingError("Qdrant collection could not be created") from create_exc
        return

    params = collection.config.params
    vector_params = getattr(params, "vectors", params)
    vector_size = getattr(vector_params, "size", None)
    vector_distance = getattr(vector_params, "distance", None)
    if vector_size != config.embedding_dimension or vector_distance != expected_distance:
        raise IncompatibleCollectionError(
            f"Qdrant collection {config.collection_name!r} has incompatible vector settings"
        )


def _payload(
    chunk: TextChunk,
    tenant_id: uuid.UUID,
    config: IndexConfiguration,
) -> dict[str, Any]:
    return {
        "tenant_id": str(tenant_id),
        "document_id": str(chunk.document_id),
        "version": chunk.version,
        "page_number": chunk.page_number,
        "chunk_index": chunk.chunk_index,
        "text": chunk.text,
        "content_hash": chunk_content_hash(chunk.text),
        "embedding_model": config.embedding_model,
        "model_revision": config.model_revision,
        "index_config_hash": config.hash,
    }


def index_chunks(
    *,
    session: Session,
    qdrant_client: QdrantClient,
    chunks: tuple[TextChunk, ...],
    provider: EmbeddingProvider,
    tenant_id: uuid.UUID,
    config: IndexConfiguration,
    upsert_batch_size: int = 64,
) -> IndexManifest:
    if upsert_batch_size <= 0:
        raise IndexingError("upsert_batch_size must be greater than zero")
    if any(
        chunk.document_id != chunks[0].document_id or chunk.version != chunks[0].version
        for chunk in chunks[1:]
    ):
        raise IndexingError("all chunks in an indexing operation must belong to one version")
    document_id = chunks[0].document_id if chunks else None
    version = chunks[0].version if chunks else None
    if document_id is None or version is None:
        raise IndexingError("an indexing operation requires at least one chunk")
    if provider.dimension != config.embedding_dimension:
        raise IndexingError("embedding provider dimension does not match index configuration")
    if provider.model_identifier != config.embedding_model:
        raise IndexingError("embedding provider model does not match index configuration")
    if provider.model_revision != config.model_revision:
        raise IndexingError("embedding provider revision does not match index configuration")

    ensure_qdrant_collection(qdrant_client, config)
    texts = [chunk.text for chunk in chunks]
    try:
        vectors = provider.embed(texts)
    except EmbeddingError as exc:
        raise IndexingError("embedding generation failed") from exc
    if len(vectors) != len(chunks) or any(
        len(vector) != config.embedding_dimension for vector in vectors
    ):
        raise IndexingError("embedding provider returned incompatible vector dimensions")

    point_ids = [deterministic_point_id(chunk, config.hash) for chunk in chunks]
    payloads = [_payload(chunk, tenant_id, config) for chunk in chunks]
    chunk_metadata = [
        {
            "chunk_index": chunk.chunk_index,
            "page_number": chunk.page_number,
            "content_hash": chunk_content_hash(chunk.text),
        }
        for chunk in chunks
    ]
    try:
        for start in range(0, len(chunks), upsert_batch_size):
            points = [
                models.PointStruct(
                    id=point_ids[index], vector=vectors[index], payload=payloads[index]
                )
                for index in range(start, min(start + upsert_batch_size, len(chunks)))
            ]
            qdrant_client.upsert(
                collection_name=config.collection_name,
                points=points,
                wait=True,
            )
    except Exception as exc:
        raise IndexingError("Qdrant upsert failed; the version was not marked indexed") from exc

    try:
        stored_points = qdrant_client.retrieve(
            collection_name=config.collection_name,
            ids=point_ids,
            with_payload=True,
            with_vectors=False,
        )
    except Exception as exc:
        raise IndexVerificationError("Qdrant completeness verification failed") from exc
    stored_by_id = {str(point.id): point for point in stored_points}
    if set(stored_by_id) != set(point_ids):
        raise IndexVerificationError("Qdrant is missing one or more expected chunk points")
    for point_id, expected_payload in zip(point_ids, payloads, strict=True):
        if stored_by_id[point_id].payload != expected_payload:
            raise IndexVerificationError("Qdrant chunk payload verification failed")

    def persist_manifest() -> IndexManifest:
        document = session.scalar(select(Document).where(Document.id == document_id))
        version_record = session.get(DocumentVersion, (document_id, version))
        if document is None or version_record is None or document.tenant_id != tenant_id:
            raise IndexingError("document version does not exist for the requested tenant")
        if version_record.status == VersionStatus.ACTIVE:
            existing_manifest = session.get(IndexManifest, (document_id, version, config.hash))
            if (
                existing_manifest is None
                or existing_manifest.expected_chunk_count != len(chunks)
                or existing_manifest.chunk_metadata != chunk_metadata
            ):
                raise IndexingError("an active version cannot use a different index configuration")
            return existing_manifest
        manifest = IndexManifest(
            document_id=document_id,
            version=version,
            index_config_hash=config.hash,
            expected_chunk_count=len(chunks),
            collection_name=config.collection_name,
            embedding_model=config.embedding_model,
            model_revision=config.model_revision,
            embedding_dimension=config.embedding_dimension,
            distance_metric=config.distance_metric,
            chunk_metadata=chunk_metadata,
        )
        session.merge(manifest)
        version_record.status = VersionStatus.INDEXED
        session.flush()
        return manifest

    try:
        if session.in_transaction():
            manifest = persist_manifest()
        else:
            with session.begin():
                manifest = persist_manifest()
    except IndexingError:
        raise
    except SQLAlchemyError as exc:
        raise IndexingError("index manifest could not be persisted") from exc
    return manifest
