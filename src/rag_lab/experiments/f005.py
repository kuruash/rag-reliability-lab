"""F-005 deletion visibility and in-flight retrieval/Chat executor."""

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event, Lock
from typing import Any
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from qdrant_client import QdrantClient
from sqlalchemy.orm import Session

from rag_lab import retrieval as retrieval_module
from rag_lab.chat import answer_question
from rag_lab.config import Settings
from rag_lab.documents import delete_document, store_document_upload
from rag_lab.experiments.runner import ExperimentContext, ObservationDraft, ScenarioResult
from rag_lab.indexing import IndexConfiguration
from rag_lab.ingestion.coordinator import ingest_document_version
from rag_lab.models import Tenant
from rag_lab.storage_clients import create_minio_client, create_qdrant_client, ensure_minio_bucket


class LocalDeterministicEmbeddingProvider:
    """Fixed local vectors so F-005 never invokes an external embedding provider."""

    model_identifier = "phase5-local-deterministic"
    model_revision = "phase5-local-deterministic-v1"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


class CountingChatProvider:
    """Deterministic provider with a barrier for the in-flight Chat case."""

    def __init__(self, *, block_generation: bool = False) -> None:
        self.calls = 0
        self.generation_started = Event()
        self.release_generation = Event()
        self.block_generation = block_generation

    def generate(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        if self.block_generation:
            self.generation_started.set()
            if not self.release_generation.wait(30):
                raise TimeoutError("F-005 Chat generation barrier timed out")
        return "The document contains deletion-race evidence [C1]."


def _make_pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def evaluate_f005(
    *,
    initial_search_evidence_count: int,
    case_a_deleted: bool,
    case_a_post_delete_evidence_count: int,
    case_a_chat_status: str,
    case_a_chat_calls: int,
    wrong_tenant_evidence_count: int,
    retrieval_candidate_count: int,
    retrieval_delete_committed: bool,
    retrieval_final_evidence_count: int,
    chat_generation_started: bool,
    chat_delete_committed: bool,
    inflight_chat_status: str,
    inflight_chat_calls: int,
    inflight_chat_citation_count: int,
    post_delete_chat_status: str,
    post_delete_chat_calls: int,
) -> bool:
    """Evaluate fresh-request, retrieval-race, Chat-race, and tenant checks."""

    return (
        initial_search_evidence_count > 0
        and case_a_deleted
        and case_a_post_delete_evidence_count == 0
        and case_a_chat_status == "insufficient_evidence"
        and case_a_chat_calls == 0
        and wrong_tenant_evidence_count == 0
        and retrieval_candidate_count > 0
        and retrieval_delete_committed
        and retrieval_final_evidence_count == 0
        and chat_generation_started
        and chat_delete_committed
        and inflight_chat_status == "abstained"
        and inflight_chat_calls == 1
        and inflight_chat_citation_count == 0
        and post_delete_chat_status == "insufficient_evidence"
        and post_delete_chat_calls == 0
    )


class F005DeletionRaceExecutor:
    """Run F-005 with real PostgreSQL deletion and Qdrant read validation."""

    def __init__(
        self,
        *,
        environment_settings: Settings,
        session_factory: Callable[[], Session],
    ) -> None:
        self._settings = environment_settings
        self._session_factory = session_factory
        self._resources: dict[uuid.UUID, list[Any]] = {}

    def execute(self, context: ExperimentContext) -> ScenarioResult:
        resource_ids = context.resource_isolation
        config = self._settings.model_copy(
            update={
                "minio_bucket": resource_ids["bucket"],
                "qdrant_collection": resource_ids["collection"],
                "embedding_model": LocalDeterministicEmbeddingProvider.model_identifier,
                "embedding_model_revision": LocalDeterministicEmbeddingProvider.model_revision,
            }
        )
        index_config = IndexConfiguration.from_settings(config)
        object_storage = create_minio_client(config)
        qdrant = create_qdrant_client(config)
        self._resources[context.run_id] = [object_storage, qdrant]
        ensure_minio_bucket(object_storage, config.minio_bucket)

        try:
            tenant_a_id, tenant_b_id, tenant_c_id, other_tenant_id = self._create_tenants()
            provider = LocalDeterministicEmbeddingProvider()
            document_a = self._create_active_document(
                context=context,
                object_storage=object_storage,
                qdrant=qdrant,
                config=config,
                tenant_id=tenant_a_id,
                label="case-a",
                text="case A deletion evidence",
                provider=provider,
                index_config=index_config,
            )
            document_b = self._create_active_document(
                context=context,
                object_storage=object_storage,
                qdrant=qdrant,
                config=config,
                tenant_id=tenant_b_id,
                label="case-b-retrieval",
                text="case B retrieval deletion evidence",
                provider=provider,
                index_config=index_config,
            )
            document_c = self._create_active_document(
                context=context,
                object_storage=object_storage,
                qdrant=qdrant,
                config=config,
                tenant_id=tenant_c_id,
                label="case-b-chat",
                text="case B Chat deletion evidence",
                provider=provider,
                index_config=index_config,
            )

            initial_search_evidence_count = self._search_count(
                qdrant=qdrant,
                index_config=index_config,
                tenant_id=tenant_a_id,
                query="case A deletion evidence",
            )

            case_a_deleted = self._delete(document_a, tenant_a_id)
            case_a_post_delete_evidence_count = self._search_count(
                qdrant=qdrant,
                index_config=index_config,
                tenant_id=tenant_a_id,
                query="case A deletion evidence",
            )
            case_a_chat_provider = CountingChatProvider()
            case_a_chat = self._chat(
                qdrant=qdrant,
                index_config=index_config,
                config=config,
                tenant_id=tenant_a_id,
                query="What is the case A deletion evidence?",
                provider=case_a_chat_provider,
            )
            wrong_tenant_evidence_count = self._search_count(
                qdrant=qdrant,
                index_config=index_config,
                tenant_id=other_tenant_id,
                query="case B retrieval deletion evidence",
            )

            retrieval_state: dict[str, Any] = {
                "candidate_count": 0,
                "delete_committed": False,
                "entered": False,
            }
            retrieval_ready = Event()
            release_retrieval = Event()
            retrieval_lock = Lock()
            real_revalidate = retrieval_module.revalidate_evidence

            def gated_revalidate(session: Session, evidence: Any, **kwargs: Any) -> Any:
                with retrieval_lock:
                    first_entry = not retrieval_state["entered"]
                    if first_entry:
                        retrieval_state["entered"] = True
                        retrieval_state["candidate_count"] = len(evidence)
                if first_entry:
                    retrieval_ready.set()
                    if not release_retrieval.wait(30):
                        raise TimeoutError("F-005 retrieval barrier timed out")
                return real_revalidate(session, evidence, **kwargs)

            with patch.object(retrieval_module, "revalidate_evidence", gated_revalidate):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    retrieval_future = pool.submit(
                        self._search_count,
                        qdrant=qdrant,
                        index_config=index_config,
                        tenant_id=tenant_b_id,
                        query="case B retrieval deletion evidence",
                    )
                    if not retrieval_ready.wait(30):
                        raise TimeoutError("F-005 retrieval did not reach its validation gate")
                    retrieval_state["delete_committed"] = self._delete(document_b, tenant_b_id)
                    release_retrieval.set()
                    retrieval_final_evidence_count = retrieval_future.result(timeout=30)

            chat_provider = CountingChatProvider(block_generation=True)
            chat_state: dict[str, Any] = {"delete_committed": False}
            with ThreadPoolExecutor(max_workers=1) as pool:
                chat_future = pool.submit(
                    self._chat,
                    qdrant=qdrant,
                    index_config=index_config,
                    config=config,
                    tenant_id=tenant_c_id,
                    query="What is the case B Chat deletion evidence?",
                    provider=chat_provider,
                )
                if not chat_provider.generation_started.wait(30):
                    raise TimeoutError("F-005 Chat did not reach generation")
                chat_state["delete_committed"] = self._delete(document_c, tenant_c_id)
                chat_provider.release_generation.set()
                inflight_chat = chat_future.result(timeout=30)

            post_delete_chat_provider = CountingChatProvider()
            post_delete_chat = self._chat(
                qdrant=qdrant,
                index_config=index_config,
                config=config,
                tenant_id=tenant_c_id,
                query="What is the case B Chat deletion evidence?",
                provider=post_delete_chat_provider,
            )
            inflight_citation_count = (
                len(inflight_chat.generation.citations) if inflight_chat.generation else 0
            )
            invariant_holds = evaluate_f005(
                initial_search_evidence_count=initial_search_evidence_count,
                case_a_deleted=case_a_deleted,
                case_a_post_delete_evidence_count=case_a_post_delete_evidence_count,
                case_a_chat_status=case_a_chat.status,
                case_a_chat_calls=case_a_chat_provider.calls,
                wrong_tenant_evidence_count=wrong_tenant_evidence_count,
                retrieval_candidate_count=retrieval_state["candidate_count"],
                retrieval_delete_committed=retrieval_state["delete_committed"],
                retrieval_final_evidence_count=retrieval_final_evidence_count,
                chat_generation_started=chat_provider.generation_started.is_set(),
                chat_delete_committed=chat_state["delete_committed"],
                inflight_chat_status=inflight_chat.status,
                inflight_chat_calls=chat_provider.calls,
                inflight_chat_citation_count=inflight_citation_count,
                post_delete_chat_status=post_delete_chat.status,
                post_delete_chat_calls=post_delete_chat_provider.calls,
            )
            return ScenarioResult(
                passed=invariant_holds,
                observations=(
                    ObservationDraft(
                        "deletion_boundary",
                        "postgres_commit",
                        "fault_injection",
                        detail={
                            "category": "injected_fault",
                            "boundary": "delete_document_transaction_commit",
                        },
                    ),
                    ObservationDraft(
                        "initial_search_evidence_count",
                        initial_search_evidence_count,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "case_a_deleted",
                        case_a_deleted,
                        "verification",
                        detail={"category": "system_outcome", "request_timing": "after_commit"},
                    ),
                    ObservationDraft(
                        "case_a_post_delete_evidence_count",
                        case_a_post_delete_evidence_count,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "case_a_chat_status",
                        case_a_chat.status,
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "provider_calls": case_a_chat_provider.calls,
                        },
                    ),
                    ObservationDraft(
                        "tenant_isolation_evidence_count",
                        wrong_tenant_evidence_count,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "inflight_retrieval_candidate_count",
                        retrieval_state["candidate_count"],
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "boundary": "after_candidate_selection_before_final_validation",
                        },
                    ),
                    ObservationDraft(
                        "inflight_retrieval_delete_committed",
                        retrieval_state["delete_committed"],
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "inflight_retrieval_final_evidence_count",
                        retrieval_final_evidence_count,
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "inflight_chat_generation_started",
                        chat_provider.generation_started.is_set(),
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "boundary": "during_external_generation_before_final_validation",
                            "external_provider_received_context": True,
                        },
                    ),
                    ObservationDraft(
                        "inflight_chat_delete_committed",
                        chat_state["delete_committed"],
                        "verification",
                        detail={"category": "system_outcome"},
                    ),
                    ObservationDraft(
                        "inflight_chat_status",
                        inflight_chat.status,
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "provider_calls": chat_provider.calls,
                            "citation_count": inflight_citation_count,
                        },
                    ),
                    ObservationDraft(
                        "post_delete_chat_status",
                        post_delete_chat.status,
                        "verification",
                        detail={
                            "category": "system_outcome",
                            "provider_calls": post_delete_chat_provider.calls,
                        },
                    ),
                    ObservationDraft(
                        "invariant_passed",
                        invariant_holds,
                        "verification",
                        invariant_id="INV-05",
                        detail={
                            "category": "invariant_assertion",
                            "fresh_requests_excluded": case_a_post_delete_evidence_count == 0
                            and post_delete_chat.status == "insufficient_evidence",
                            "inflight_retrieval_excluded": retrieval_final_evidence_count == 0,
                            "inflight_chat_abstained": inflight_chat.status == "abstained",
                        },
                    ),
                ),
            )
        finally:
            pass

    def cleanup(self, context: ExperimentContext) -> tuple[str, ...]:
        resources = self._resources.pop(context.run_id, None)
        if resources is None:
            return ()
        object_storage, qdrant = resources
        failures: list[str] = []
        try:
            bucket = context.resource_isolation["bucket"]
            for item in object_storage.list_objects_v2(Bucket=bucket).get("Contents", []):
                object_storage.delete_object(Bucket=bucket, Key=item["Key"])
            object_storage.delete_bucket(Bucket=bucket)
        except Exception as exc:
            failures.append(f"MinIO resource cleanup: {type(exc).__name__}: {exc}")
        try:
            qdrant.delete_collection(collection_name=context.resource_isolation["collection"])
        except Exception as exc:
            failures.append(f"Qdrant resource cleanup: {type(exc).__name__}: {exc}")
        for name, client in (("MinIO", object_storage), ("Qdrant", qdrant)):
            try:
                client.close()
            except Exception as exc:
                failures.append(f"{name} client close: {type(exc).__name__}: {exc}")
        return tuple(failures)

    def _create_tenants(self) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
        tenant_a_id = uuid.uuid4()
        tenant_b_id = uuid.uuid4()
        tenant_c_id = uuid.uuid4()
        other_tenant_id = uuid.uuid4()
        with self._session_factory() as session, session.begin():
            session.add_all(
                [
                    Tenant(id=tenant_a_id, name=f"f005-case-a-{tenant_a_id}"),
                    Tenant(id=tenant_b_id, name=f"f005-case-b-retrieval-{tenant_b_id}"),
                    Tenant(id=tenant_c_id, name=f"f005-case-b-chat-{tenant_c_id}"),
                    Tenant(id=other_tenant_id, name=f"f005-other-{other_tenant_id}"),
                ]
            )
        return tenant_a_id, tenant_b_id, tenant_c_id, other_tenant_id

    def _create_active_document(
        self,
        *,
        context: ExperimentContext,
        object_storage: Any,
        qdrant: QdrantClient,
        config: Settings,
        tenant_id: uuid.UUID,
        label: str,
        text: str,
        provider: LocalDeterministicEmbeddingProvider,
        index_config: IndexConfiguration,
    ) -> uuid.UUID:
        content = _make_pdf(text)
        with self._session_factory() as session:
            stored = store_document_upload(
                content=content,
                filename=f"f005-{label}-{context.run_id}.pdf",
                content_type="application/pdf",
                session=session,
                object_storage=object_storage,
                tenant_id=tenant_id,
                config=config,
            )
        with self._session_factory() as session:
            result = ingest_document_version(
                session=session,
                object_storage=object_storage,
                qdrant_client=qdrant,
                document_id=stored.document_id,
                version=stored.version,
                tenant_id=tenant_id,
                embedding_provider=provider,
                config=index_config,
                app_settings=config,
            )
        if result.status.value != "active":
            raise RuntimeError("F-005 document did not become active")
        return stored.document_id

    def _delete(self, document_id: uuid.UUID, tenant_id: uuid.UUID) -> bool:
        with self._session_factory() as session:
            return delete_document(document_id=document_id, tenant_id=tenant_id, session=session)

    def _search_count(
        self,
        *,
        qdrant: QdrantClient,
        index_config: IndexConfiguration,
        tenant_id: uuid.UUID,
        query: str,
    ) -> int:
        with self._session_factory() as session:
            result = retrieval_module.search_evidence(
                session=session,
                qdrant_client=qdrant,
                query=query,
                tenant_id=tenant_id,
                provider=LocalDeterministicEmbeddingProvider(),
                config=index_config,
                top_k=5,
                overfetch_factor=3,
                max_top_k=10,
                max_candidates=20,
                consistency_retries=1,
            )
            return len(result.evidence)

    def _chat(
        self,
        *,
        qdrant: QdrantClient,
        index_config: IndexConfiguration,
        config: Settings,
        tenant_id: uuid.UUID,
        query: str,
        provider: CountingChatProvider,
    ) -> Any:
        with self._session_factory() as session:
            return answer_question(
                session=session,
                qdrant_client=qdrant,
                question=query,
                tenant_id=tenant_id,
                provider=provider,
                embedding_provider=LocalDeterministicEmbeddingProvider(),
                index_config=index_config,
                config=config,
                top_k=5,
            )
