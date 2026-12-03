import uuid
from dataclasses import dataclass
from typing import Any

from qdrant_client import QdrantClient, models
from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from rag_lab.chunking import TextChunk
from rag_lab.embeddings import EmbeddingError, EmbeddingProvider
from rag_lab.indexing import IndexConfiguration, chunk_content_hash, deterministic_point_id
from rag_lab.models import Document, DocumentVersion, IndexManifest, VersionStatus


class RetrievalError(RuntimeError):
    """Base error for controlled search failures."""


class RetrievalConfigurationError(RetrievalError):
    """Raised when query embedding and index configuration are incompatible."""


class RetrievalQdrantError(RetrievalError):
    """Raised when Qdrant cannot execute or validate a search."""


class RetrievalDatabaseError(RetrievalError):
    """Raised when PostgreSQL validation cannot be completed."""


@dataclass(frozen=True, slots=True)
class Evidence:
    document_id: uuid.UUID
    version: int
    page_number: int
    chunk_index: int
    text: str
    score: float
    point_id: str | None = None
    content_hash: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResult:
    evidence: tuple[Evidence, ...]
    reason: str | None


def _validate_provider(provider: EmbeddingProvider, config: IndexConfiguration) -> None:
    if provider.dimension != config.embedding_dimension:
        raise RetrievalConfigurationError("query embedding dimension does not match the index")
    if provider.model_identifier != config.embedding_model:
        raise RetrievalConfigurationError("query embedding model does not match the index")
    if provider.model_revision != config.model_revision:
        raise RetrievalConfigurationError("query embedding revision does not match the index")


def _validate_collection(client: QdrantClient, config: IndexConfiguration) -> None:
    try:
        collection = client.get_collection(config.collection_name)
    except Exception as exc:
        raise RetrievalQdrantError("Qdrant collection is unavailable") from exc
    params = collection.config.params
    vector_params = getattr(params, "vectors", params)
    expected_distance = getattr(models.Distance, config.distance_metric.upper())
    if (
        getattr(vector_params, "size", None) != config.embedding_dimension
        or getattr(vector_params, "distance", None) != expected_distance
    ):
        raise RetrievalConfigurationError("Qdrant collection is incompatible with the index")


def _candidate_metadata(point: Any) -> tuple[uuid.UUID, int] | None:
    payload = point.payload or {}
    try:
        return uuid.UUID(str(payload["document_id"])), int(payload["version"])
    except (KeyError, TypeError, ValueError):
        return None


def _validated_pairs(
    session: Session,
    *,
    pairs: set[tuple[uuid.UUID, int]],
    tenant_id: uuid.UUID,
    config: IndexConfiguration,
) -> dict[tuple[uuid.UUID, int], tuple[int, dict[int, dict[str, Any]]]]:
    if not pairs:
        return {}
    document_ids = {document_id for document_id, _ in pairs}
    try:
        with session.begin():
            rows = session.execute(
                select(
                    Document.id,
                    DocumentVersion.version,
                    IndexManifest.expected_chunk_count,
                    IndexManifest.chunk_metadata,
                )
                .join(
                    DocumentVersion,
                    and_(
                        DocumentVersion.document_id == Document.id,
                        DocumentVersion.version == Document.active_version,
                    ),
                )
                .join(
                    IndexManifest,
                    and_(
                        IndexManifest.document_id == DocumentVersion.document_id,
                        IndexManifest.version == DocumentVersion.version,
                        IndexManifest.index_config_hash == config.hash,
                    ),
                )
                .where(
                    Document.id.in_(document_ids),
                    Document.tenant_id == tenant_id,
                    Document.deleted_at.is_(None),
                    DocumentVersion.status == VersionStatus.ACTIVE,
                    IndexManifest.collection_name == config.collection_name,
                    IndexManifest.embedding_model == config.embedding_model,
                    IndexManifest.model_revision == config.model_revision,
                    IndexManifest.embedding_dimension == config.embedding_dimension,
                    IndexManifest.distance_metric == config.distance_metric,
                )
            )
            valid = {}
            for document_id, version, expected_chunk_count, chunk_metadata in rows:
                if not isinstance(chunk_metadata, list):
                    continue
                metadata_by_index: dict[int, dict[str, Any]] = {}
                for item in chunk_metadata:
                    if not isinstance(item, dict):
                        continue
                    try:
                        chunk_index = int(item["chunk_index"])
                        page_number = int(item["page_number"])
                        content_hash = str(item["content_hash"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if chunk_index >= 0 and page_number >= 1:
                        metadata_by_index[chunk_index] = {
                            "page_number": page_number,
                            "content_hash": content_hash,
                        }
                if len(metadata_by_index) == expected_chunk_count:
                    valid[(document_id, version)] = (expected_chunk_count, metadata_by_index)
    except SQLAlchemyError as exc:
        raise RetrievalDatabaseError("PostgreSQL evidence validation failed") from exc
    return {pair: metadata for pair, metadata in valid.items() if pair in pairs}


def revalidate_evidence(
    session: Session,
    evidence: tuple[Evidence, ...] | list[Evidence],
    *,
    tenant_id: uuid.UUID,
    config: IndexConfiguration,
) -> tuple[Evidence, ...]:
    """Validate an already-selected evidence set at a fresh PostgreSQL checkpoint.

    The query is batched by document/version pair. Qdrant is not consulted here:
    its payload was validated when the evidence was selected, and the
    deterministic point ID plus content hash are checked again locally.
    """
    if not evidence:
        return ()
    items = tuple(evidence)
    pairs = {(item.document_id, item.version) for item in items}
    valid_pairs = _validated_pairs(
        session,
        pairs=pairs,
        tenant_id=tenant_id,
        config=config,
    )
    valid: list[Evidence] = []
    for item in items:
        manifest_data = valid_pairs.get((item.document_id, item.version))
        if manifest_data is None:
            continue
        expected_chunk_count, metadata_by_index = manifest_data
        if item.page_number < 1 or item.chunk_index < 0:
            continue
        if item.chunk_index >= expected_chunk_count:
            continue
        if item.content_hash is not None and item.content_hash != chunk_content_hash(item.text):
            continue
        expected_metadata = metadata_by_index.get(item.chunk_index)
        if expected_metadata is None:
            continue
        if expected_metadata["page_number"] != item.page_number:
            continue
        if expected_metadata["content_hash"] != chunk_content_hash(item.text):
            continue
        expected_point_id = deterministic_point_id(
            TextChunk(
                document_id=item.document_id,
                version=item.version,
                page_number=item.page_number,
                chunk_index=item.chunk_index,
                text=item.text,
            ),
            config.hash,
        )
        if item.point_id is not None and item.point_id != expected_point_id:
            continue
        valid.append(item)
    return tuple(valid)


def search_evidence(
    *,
    session: Session,
    qdrant_client: QdrantClient,
    query: str,
    tenant_id: uuid.UUID,
    provider: EmbeddingProvider,
    config: IndexConfiguration,
    top_k: int = 5,
    overfetch_factor: int = 3,
    max_top_k: int = 50,
    max_candidates: int = 200,
    consistency_retries: int = 1,
) -> SearchResult:
    if not query.strip():
        raise RetrievalConfigurationError("query must not be empty")
    if top_k < 1 or top_k > max_top_k:
        raise RetrievalConfigurationError(f"top_k must be between 1 and {max_top_k}")
    if overfetch_factor < 1:
        raise RetrievalConfigurationError("overfetch_factor must be greater than zero")
    if consistency_retries < 0:
        raise RetrievalConfigurationError("consistency_retries must not be negative")
    _validate_provider(provider, config)
    _validate_collection(qdrant_client, config)

    try:
        vectors = provider.embed([query])
    except EmbeddingError as exc:
        raise RetrievalConfigurationError("query embedding generation failed") from exc
    if len(vectors) != 1 or len(vectors[0]) != config.embedding_dimension:
        raise RetrievalConfigurationError("query embedding has an incompatible dimension")

    candidate_limit = min(top_k * overfetch_factor, max_candidates)
    query_filter = models.Filter(
        must=[
            models.FieldCondition(
                key="tenant_id",
                match=models.MatchValue(value=str(tenant_id)),
            )
        ]
    )
    try:
        response = qdrant_client.query_points(
            collection_name=config.collection_name,
            query=vectors[0],
            query_filter=query_filter,
            limit=candidate_limit,
            with_payload=True,
            with_vectors=False,
        )
    except Exception as exc:
        raise RetrievalQdrantError("Qdrant search failed") from exc

    points = response.points
    if not points:
        return SearchResult(evidence=(), reason="no_matching_chunks")

    pair_by_point: dict[str, tuple[uuid.UUID, int]] = {}
    pairs: set[tuple[uuid.UUID, int]] = set()
    for point in points:
        metadata = _candidate_metadata(point)
        if metadata is not None:
            pair_by_point[str(point.id)] = metadata
            pairs.add(metadata)
    valid_pairs = _validated_pairs(
        session,
        pairs=pairs,
        tenant_id=tenant_id,
        config=config,
    )

    evidence: list[Evidence] = []
    for point in points:
        metadata = pair_by_point.get(str(point.id))
        manifest_data = valid_pairs.get(metadata) if metadata is not None else None
        if metadata is None or manifest_data is None:
            continue
        expected_chunk_count, metadata_by_index = manifest_data
        payload = point.payload or {}
        try:
            if payload.get("tenant_id") != str(tenant_id):
                continue
            if payload.get("index_config_hash") != config.hash:
                continue
            page_number = int(payload["page_number"])
            chunk_index = int(payload["chunk_index"])
            text = str(payload["text"])
            if page_number < 1 or chunk_index < 0 or chunk_index >= expected_chunk_count:
                continue
            if payload.get("content_hash") != chunk_content_hash(text):
                continue
            expected_metadata = metadata_by_index.get(chunk_index)
            if expected_metadata is None:
                continue
            if expected_metadata["page_number"] != page_number:
                continue
            if expected_metadata["content_hash"] != payload["content_hash"]:
                continue
            expected_point_id = deterministic_point_id(
                TextChunk(
                    document_id=metadata[0],
                    version=metadata[1],
                    page_number=page_number,
                    chunk_index=chunk_index,
                    text=text,
                ),
                config.hash,
            )
            if str(point.id) != expected_point_id:
                continue
            evidence.append(
                Evidence(
                    document_id=metadata[0],
                    version=metadata[1],
                    page_number=page_number,
                    chunk_index=chunk_index,
                    text=text,
                    score=float(point.score),
                    point_id=str(point.id),
                    content_hash=payload["content_hash"],
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
        if len(evidence) == top_k:
            break

    if not evidence:
        return SearchResult(evidence=(), reason="no_authorized_evidence")
    final_evidence = revalidate_evidence(
        session,
        evidence,
        tenant_id=tenant_id,
        config=config,
    )
    if len(final_evidence) != len(evidence) and consistency_retries:
        retried = search_evidence(
            session=session,
            qdrant_client=qdrant_client,
            query=query,
            tenant_id=tenant_id,
            provider=provider,
            config=config,
            top_k=top_k,
            overfetch_factor=overfetch_factor,
            max_top_k=max_top_k,
            max_candidates=max_candidates,
            consistency_retries=consistency_retries - 1,
        )
        if not retried.evidence:
            return SearchResult(evidence=(), reason="evidence_changed_during_search")
        return retried
    if not final_evidence:
        return SearchResult(evidence=(), reason="evidence_changed_during_search")
    reason = "evidence_changed_during_search" if len(final_evidence) < len(evidence) else None
    return SearchResult(evidence=final_evidence, reason=reason)
