import logging
import time
import uuid
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, File, HTTPException, Query, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rag_lab.auth import Principal, get_current_principal
from rag_lab.chat import ChatResult, answer_question
from rag_lab.config import settings
from rag_lab.db import SessionLocal, get_session
from rag_lab.documents import (
    DeletedDocumentError,
    DocumentDeletionError,
    DocumentNameConflictError,
    DocumentNotFoundError,
    InvalidDocumentCursor,
    UploadPersistenceError,
    UploadStorageError,
    UploadTooLargeError,
    UploadValidationError,
    delete_document,
    list_documents,
    store_document_replacement,
    store_document_upload,
)
from rag_lab.embeddings import EmbeddingError, create_embedding_provider
from rag_lab.generation import GenerationError, create_llm_provider
from rag_lab.indexing import IndexConfiguration
from rag_lab.models import Document, DocumentVersion, IngestionJob, JobStatus
from rag_lab.observability import (
    configure_logging,
    elapsed_ms,
    increment,
    log_event,
    metrics_snapshot,
    new_trace_id,
    observability_context,
    observe,
)
from rag_lab.redis_streams import create_redis_client
from rag_lab.retrieval import (
    RetrievalConfigurationError,
    RetrievalDatabaseError,
    RetrievalQdrantError,
    search_evidence,
)
from rag_lab.storage_clients import create_minio_client, create_qdrant_client

logger = logging.getLogger(__name__)
configure_logging()


def configure_cors(application: FastAPI, config=settings) -> None:
    application.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_allowed_origins_list,
        allow_methods=config.cors_allowed_methods_list,
        allow_headers=config.cors_allowed_headers_list,
        allow_credentials=False,
    )


app = FastAPI(title=settings.app_name)
configure_cors(app)


@app.middleware("http")
async def observe_request(request, call_next):
    request_id = request.headers.get("x-request-id")
    if not request_id or len(request_id) > 128 or any(char.isspace() for char in request_id):
        request_id = str(uuid.uuid4())
    trace_id = request.headers.get("x-trace-id")
    if not trace_id or len(trace_id) > 128 or any(char.isspace() for char in trace_id):
        trace_id = new_trace_id()
    started = time.monotonic()
    with observability_context(request_id=request_id, trace_id=trace_id):
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Trace-ID"] = trace_id
        status = str(response.status_code)
        route_path = getattr(request.scope.get("route"), "path", "unmatched")
        increment("rag_http_requests_total", operation=route_path, status=status)
        observe("rag_http_request_duration_ms", elapsed_ms(started), operation=request.method)
        log_event(logger, "http.request_completed", status=status)
        return response


@app.get("/health/live")
def health_live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready() -> dict[str, object]:
    """Check required dependencies without returning connection details."""

    checks: dict[str, str] = {}
    try:
        with SessionLocal() as session:
            session.execute(select(1))
        checks["postgres"] = "ok"
    except Exception:
        checks["postgres"] = "unavailable"
    redis_client = create_redis_client()
    try:
        redis_client.ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "unavailable"
    finally:
        redis_client.close()
    qdrant_client = create_qdrant_client()
    try:
        qdrant_client.get_collections()
        checks["qdrant"] = "ok"
    except Exception:
        checks["qdrant"] = "unavailable"
    finally:
        qdrant_client.close()
    object_storage = create_minio_client()
    try:
        if settings.environment == "production":
            object_storage.head_bucket(Bucket=settings.minio_bucket)
        else:
            object_storage.list_buckets()
        checks["minio"] = "ok"
    except Exception:
        checks["minio"] = "unavailable"
    finally:
        object_storage.close()
    if any(value != "ok" for value in checks.values()):
        raise HTTPException(status_code=503, detail={"status": "not_ready", "checks": checks})
    return {"status": "ok", "checks": checks}


@app.get("/health/metrics")
def health_metrics() -> dict[str, object]:
    """Return aggregate, low-cardinality process telemetry only."""

    return metrics_snapshot()


class DocumentUploadResponse(BaseModel):
    document_id: UUID
    version: int
    status: Literal["pending"]
    job_id: UUID


class DocumentUpdateResponse(BaseModel):
    document_id: UUID
    version: int
    status: Literal["pending"]
    job_id: UUID
    object_key: str
    sha256: str
    created_at: datetime
    updated_at: datetime


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=50)


class SearchEvidenceResponse(BaseModel):
    document_id: UUID
    version: int
    page_number: int
    chunk_index: int
    text: str
    score: float


class SearchResponse(BaseModel):
    evidence: list[SearchEvidenceResponse]
    reason: str | None = None


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=50)


class ChatCitationResponse(BaseModel):
    citation_id: str
    document_id: UUID
    version: int
    page_number: int
    chunk_index: int


class ChatResponse(BaseModel):
    answer: str
    citations: list[ChatCitationResponse]
    status: Literal["grounded", "insufficient_evidence", "abstained"]
    reason: str | None = None


class DocumentResponse(BaseModel):
    document_id: UUID
    desired_version: int
    active_version: int | None
    deleted_at: datetime | None
    update_status: Literal["current", "pending", "update_pending", "deleted"]


class DocumentListItemResponse(BaseModel):
    document_id: UUID
    name: str
    desired_version: int
    active_version: int | None
    update_status: Literal["current", "pending", "update_pending"]
    indexing_status: JobStatus | None
    job_id: UUID | None
    created_at: datetime
    updated_at: datetime


class DocumentListResponse(BaseModel):
    items: list[DocumentListItemResponse]
    next_cursor: str | None


class DocumentVersionResponse(BaseModel):
    document_id: UUID
    version: int
    status: str
    object_key: str
    sha256: str
    created_at: datetime
    updated_at: datetime


class DocumentVersionHistoryResponse(BaseModel):
    document_id: UUID
    items: list[DocumentVersionResponse]
    total: int
    limit: int
    offset: int


class JobResponse(BaseModel):
    job_id: UUID
    document_id: UUID
    version: int
    status: JobStatus
    attempts: int
    last_error: str | None
    next_attempt_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    failed_at: datetime | None
    canceled_at: datetime | None
    created_at: datetime
    updated_at: datetime


@app.get("/api/v1/documents", response_model=DocumentListResponse)
def list_documents_endpoint(
    limit: int = Query(default=50, ge=1, le=100),  # noqa: B008
    cursor: str | None = Query(default=None),  # noqa: B008
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> DocumentListResponse:
    try:
        items, next_cursor = list_documents(
            session=session,
            tenant_id=principal.tenant_id,
            limit=limit,
            cursor=cursor,
        )
    except InvalidDocumentCursor as exc:
        raise HTTPException(status_code=422, detail="invalid document cursor") from exc
    return DocumentListResponse(
        items=[
            DocumentListItemResponse(
                document_id=item.document_id,
                name=item.name,
                desired_version=item.desired_version,
                active_version=item.active_version,
                update_status=item.update_status,
                indexing_status=item.indexing_status,
                job_id=item.job_id,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
            for item in items
        ],
        next_cursor=next_cursor,
    )


@app.post(
    "/api/v1/documents",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_document(
    file: UploadFile = File(...),  # noqa: B008
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> DocumentUploadResponse:
    started = time.monotonic()
    content = await file.read(settings.max_upload_size_bytes + 1)
    object_storage = None
    try:
        object_storage = create_minio_client()
        stored_document = store_document_upload(
            content=content,
            filename=file.filename,
            content_type=file.content_type,
            tenant_id=principal.tenant_id,
            session=session,
            object_storage=object_storage,
        )
    except UploadTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except UploadValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DocumentNameConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UploadStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except UploadPersistenceError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="object storage is unavailable") from exc
    finally:
        if object_storage is not None:
            object_storage.close()

    log_event(
        logger,
        "ingestion.accepted",
        job_id=stored_document.job_id,
        document_id=stored_document.document_id,
        document_version=stored_document.version,
    )
    observe("rag_ingestion_request_duration_ms", elapsed_ms(started), operation="upload")
    return DocumentUploadResponse(
        document_id=stored_document.document_id,
        version=stored_document.version,
        status="pending",
        job_id=stored_document.job_id,
    )


@app.put(
    "/api/v1/documents/{document_id}",
    response_model=DocumentUpdateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def update_document(
    document_id: UUID,
    file: UploadFile = File(...),  # noqa: B008
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> DocumentVersionResponse:
    content = await file.read(settings.max_upload_size_bytes + 1)
    object_storage = None
    try:
        object_storage = create_minio_client()
        stored_version = store_document_replacement(
            content=content,
            content_type=file.content_type,
            document_id=document_id,
            tenant_id=principal.tenant_id,
            session=session,
            object_storage=object_storage,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeletedDocumentError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UploadTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except UploadValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UploadStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except UploadPersistenceError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        if object_storage is not None:
            object_storage.close()

    version_record = session.get(
        DocumentVersion, (stored_version.document_id, stored_version.version)
    )
    if version_record is None:
        raise HTTPException(status_code=500, detail="replacement version was not persisted")
    response = DocumentUpdateResponse(
        document_id=stored_version.document_id,
        version=version_record.version,
        status=version_record.status,
        job_id=stored_version.job_id,
        object_key=version_record.object_key,
        sha256=version_record.sha256,
        created_at=version_record.created_at,
        updated_at=version_record.updated_at,
    )
    return response


@app.delete("/api/v1/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document_endpoint(
    document_id: UUID,
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> Response:
    try:
        delete_document(document_id=document_id, tenant_id=principal.tenant_id, session=session)
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="document not found") from exc
    except DocumentDeletionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    log_event(
        logger,
        "document.deleted",
        document_id=document_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/api/v1/jobs/{job_id}", response_model=JobResponse)
def get_job(
    job_id: UUID,
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> JobResponse:
    job = session.execute(
        select(IngestionJob).where(
            IngestionJob.id == job_id,
            IngestionJob.tenant_id == principal.tenant_id,
        )
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return JobResponse(
        job_id=job.id,
        document_id=job.document_id,
        version=job.version,
        status=job.status,
        attempts=job.attempts,
        last_error=job.last_error,
        next_attempt_at=job.next_attempt_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        failed_at=job.failed_at,
        canceled_at=job.canceled_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


@app.get("/api/v1/documents/{document_id}", response_model=DocumentResponse)
def get_document(
    document_id: UUID,
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> DocumentResponse:
    document = session.execute(
        select(Document).where(
            Document.id == document_id, Document.tenant_id == principal.tenant_id
        )
    ).scalar_one_or_none()
    if document is None:
        raise HTTPException(status_code=404, detail="document not found")
    if document.deleted_at is not None:
        raise HTTPException(status_code=404, detail="document not found")
    elif document.active_version is None:
        update_status = "pending"
    elif document.desired_version != document.active_version:
        update_status = "update_pending"
    else:
        update_status = "current"
    return DocumentResponse(
        document_id=document.id,
        desired_version=document.desired_version,
        active_version=document.active_version,
        deleted_at=document.deleted_at,
        update_status=update_status,
    )


@app.get(
    "/api/v1/documents/{document_id}/versions",
    response_model=DocumentVersionHistoryResponse,
)
def list_document_versions(
    document_id: UUID,
    limit: int = 50,
    offset: int = 0,
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> DocumentVersionHistoryResponse:
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must not be negative")
    document_exists = session.scalar(
        select(Document.id).where(
            Document.id == document_id, Document.tenant_id == principal.tenant_id
        )
    )
    if document_exists is None:
        raise HTTPException(status_code=404, detail="document not found")
    deleted_at = session.scalar(
        select(Document.deleted_at).where(
            Document.id == document_id, Document.tenant_id == principal.tenant_id
        )
    )
    if deleted_at is not None:
        raise HTTPException(status_code=404, detail="document not found")
    total = session.scalar(
        select(func.count())
        .select_from(DocumentVersion)
        .where(DocumentVersion.document_id == document_id)
    )
    versions = session.scalars(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == document_id)
        .order_by(DocumentVersion.version.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return DocumentVersionHistoryResponse(
        document_id=document_id,
        items=[
            DocumentVersionResponse(
                document_id=version.document_id,
                version=version.version,
                status=version.status,
                object_key=version.object_key,
                sha256=version.sha256,
                created_at=version.created_at,
                updated_at=version.updated_at,
            )
            for version in versions
        ],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@app.post("/api/v1/search", response_model=SearchResponse)
def search_documents(
    request: SearchRequest,
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> SearchResponse:
    started = time.monotonic()
    qdrant_client = None
    try:
        qdrant_client = create_qdrant_client()
        provider = create_embedding_provider()
        result = search_evidence(
            session=session,
            qdrant_client=qdrant_client,
            query=request.query,
            tenant_id=principal.tenant_id,
            provider=provider,
            config=IndexConfiguration.from_settings(),
            top_k=request.top_k,
            overfetch_factor=settings.search_overfetch_factor,
            max_top_k=settings.search_max_top_k,
            max_candidates=settings.search_max_candidates,
            consistency_retries=settings.search_consistency_retries,
        )
    except RetrievalConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RetrievalDatabaseError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RetrievalQdrantError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except EmbeddingError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        if qdrant_client is not None:
            qdrant_client.close()

    increment("rag_retrieval_requests_total", operation="search", outcome="success")
    observe("rag_retrieval_latency_ms", elapsed_ms(started), operation="search")
    log_event(logger, "retrieval.completed", outcome="success")
    return SearchResponse(
        evidence=[
            SearchEvidenceResponse(
                document_id=item.document_id,
                version=item.version,
                page_number=item.page_number,
                chunk_index=item.chunk_index,
                text=item.text,
                score=item.score,
            )
            for item in result.evidence
        ],
        reason=result.reason,
    )


@app.post("/api/v1/chat", response_model=ChatResponse)
def chat_documents(
    request: ChatRequest,
    session: Session = Depends(get_session),  # noqa: B008
    principal: Principal = Depends(get_current_principal),  # noqa: B008
) -> ChatResponse:
    started = time.monotonic()
    qdrant_client = None
    try:
        qdrant_client = create_qdrant_client()
        result: ChatResult = answer_question(
            session=session,
            qdrant_client=qdrant_client,
            question=request.question,
            tenant_id=principal.tenant_id,
            provider=create_llm_provider(),
            embedding_provider=create_embedding_provider(),
            index_config=IndexConfiguration.from_settings(),
            top_k=request.top_k,
        )
    except GenerationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RetrievalConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RetrievalDatabaseError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RetrievalQdrantError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except EmbeddingError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        if qdrant_client is not None:
            qdrant_client.close()

    citations = []
    if result.generation is not None:
        citations = [
            ChatCitationResponse(
                citation_id=item.citation_id,
                document_id=item.evidence.document_id,
                version=item.evidence.version,
                page_number=item.evidence.page_number,
                chunk_index=item.evidence.chunk_index,
            )
            for item in result.generation.citations
        ]
    increment("rag_chat_requests_total", operation="chat", outcome=result.status)
    observe("rag_chat_latency_ms", elapsed_ms(started), operation="chat")
    if result.status in {"insufficient_evidence", "abstained"}:
        increment("rag_chat_abstentions_total", operation="chat", outcome=result.status)
    log_event(logger, "chat.completed", outcome=result.status)
    return ChatResponse(
        answer=result.answer,
        citations=citations,
        status=result.status,
        reason=result.reason,
    )
