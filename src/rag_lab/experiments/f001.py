"""F-001 stale-vector visibility and reconciliation executor."""

import uuid
from collections.abc import Callable
from typing import Any

from qdrant_client import QdrantClient
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.chunking import TextChunk
from rag_lab.config import Settings
from rag_lab.experiments.runner import ExperimentContext, ObservationDraft, ScenarioResult
from rag_lab.indexing import IndexConfiguration, deterministic_point_id, index_chunks
from rag_lab.models import Document, DocumentVersion, Tenant, VersionStatus
from rag_lab.publication import publish_version
from rag_lab.reconciliation import QdrantReconciler
from rag_lab.retrieval import search_evidence
from rag_lab.storage_clients import create_qdrant_client


class LocalDeterministicEmbeddingProvider:
    """Fixed local vectors so the experiment does not call an external provider."""

    model_identifier = "phase5-local-deterministic"
    model_revision = "phase5-local-deterministic-v1"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


FAULT_BOUNDARY = "skip_obsolete_vector_cleanup_after_replacement"


def evaluate_f001(
    *,
    initial_active_version: int | None,
    replacement_active_version: int | None,
    physical_stale_points: int,
    returned_superseded_evidence: int,
    reconciliation_deleted: int,
    reconciliation_failed: int,
    second_reconciliation_deleted: int,
    second_reconciliation_failed: int,
    stale_points_after_reconciliation: int,
    active_points_after_reconciliation: int,
) -> bool:
    """Evaluate F-001's persisted, observable assertions."""

    return (
        initial_active_version == 1
        and replacement_active_version == 2
        and physical_stale_points > 0
        and returned_superseded_evidence == 0
        and reconciliation_deleted == physical_stale_points
        and reconciliation_failed == 0
        and second_reconciliation_deleted == 0
        and second_reconciliation_failed == 0
        and stale_points_after_reconciliation == 0
        and active_points_after_reconciliation == 1
    )


class F001StaleVectorExecutor:
    """Run F-001 against isolated PostgreSQL and a run-scoped Qdrant collection."""

    def __init__(
        self,
        *,
        environment_settings: Settings,
        session_factory: Callable[[], Session],
    ) -> None:
        self._settings = environment_settings
        self._session_factory = session_factory
        self._resources: dict[uuid.UUID, QdrantClient] = {}

    def execute(self, context: ExperimentContext) -> ScenarioResult:
        resource_ids = context.resource_isolation
        config = self._settings.model_copy(
            update={
                "qdrant_collection": resource_ids["collection"],
                "embedding_model": LocalDeterministicEmbeddingProvider.model_identifier,
                "embedding_model_revision": LocalDeterministicEmbeddingProvider.model_revision,
            }
        )
        index_config = IndexConfiguration.from_settings(config)
        qdrant = create_qdrant_client(config)
        self._resources[context.run_id] = qdrant

        tenant_id, document_id = self._create_initial_version()
        provider = LocalDeterministicEmbeddingProvider()
        self._index_and_publish(
            document_id=document_id,
            tenant_id=tenant_id,
            version=1,
            text="initial active document version",
            provider=provider,
            qdrant=qdrant,
            config=index_config,
        )
        initial_active_version = self._active_version(document_id)

        self._create_replacement(document_id)
        self._index_and_publish(
            document_id=document_id,
            tenant_id=tenant_id,
            version=2,
            text="new active replacement document version",
            provider=provider,
            qdrant=qdrant,
            config=index_config,
        )
        replacement_active_version = self._active_version(document_id)

        stale_chunk = TextChunk(
            document_id=document_id,
            version=1,
            page_number=1,
            chunk_index=0,
            text="initial active document version",
        )
        stale_point_id = deterministic_point_id(stale_chunk, index_config.hash)
        physical_stale_points = len(
            qdrant.retrieve(
                collection_name=index_config.collection_name,
                ids=[stale_point_id],
                with_payload=True,
                with_vectors=False,
            )
        )

        # This is the experiment-only injected fault. No production cleanup is
        # disabled: the executor simply does not invoke reconciliation yet.
        with self._session_factory() as search_session:
            search_result = search_evidence(
                session=search_session,
                qdrant_client=qdrant,
                query="active document version",
                tenant_id=tenant_id,
                provider=provider,
                config=index_config,
                top_k=2,
                overfetch_factor=3,
                max_top_k=10,
                max_candidates=20,
                consistency_retries=1,
            )
        returned_superseded_evidence = sum(
            evidence.version == 1 for evidence in search_result.evidence
        )

        factory = sessionmaker(bind=self._session_bind(), expire_on_commit=False)
        reconciler = QdrantReconciler(
            qdrant_client=qdrant,
            session_factory=factory,
            config=config,
            index_config=index_config,
            batch_size=10,
        )
        first_reconciliation = reconciler.reconcile(dry_run=False)
        replacement_chunk = TextChunk(
            document_id=document_id,
            version=2,
            page_number=1,
            chunk_index=0,
            text="new active replacement document version",
        )
        replacement_point_id = deterministic_point_id(replacement_chunk, index_config.hash)
        stale_points_after_reconciliation = len(
            qdrant.retrieve(
                collection_name=index_config.collection_name,
                ids=[stale_point_id],
                with_payload=False,
                with_vectors=False,
            )
        )
        active_points_after_reconciliation = len(
            qdrant.retrieve(
                collection_name=index_config.collection_name,
                ids=[replacement_point_id],
                with_payload=False,
                with_vectors=False,
            )
        )
        second_reconciliation = reconciler.reconcile(dry_run=False)
        invariant_holds = evaluate_f001(
            initial_active_version=initial_active_version,
            replacement_active_version=replacement_active_version,
            physical_stale_points=physical_stale_points,
            returned_superseded_evidence=returned_superseded_evidence,
            reconciliation_deleted=first_reconciliation.deleted,
            reconciliation_failed=first_reconciliation.failed,
            second_reconciliation_deleted=second_reconciliation.deleted,
            second_reconciliation_failed=second_reconciliation.failed,
            stale_points_after_reconciliation=stale_points_after_reconciliation,
            active_points_after_reconciliation=active_points_after_reconciliation,
        )
        return ScenarioResult(
            passed=invariant_holds,
            observations=(
                ObservationDraft(
                    "stale_vector_retained",
                    True,
                    "fault_injection",
                    detail={"category": "injected_fault", "boundary": FAULT_BOUNDARY},
                ),
                ObservationDraft(
                    "active_version_initial",
                    initial_active_version,
                    "verification",
                    detail={"category": "system_outcome"},
                ),
                ObservationDraft(
                    "active_version_after_replacement",
                    replacement_active_version,
                    "verification",
                    detail={"category": "system_outcome"},
                ),
                ObservationDraft(
                    "physical_stale_point_count",
                    physical_stale_points,
                    "verification",
                    detail={"category": "system_outcome", "point_id": stale_point_id},
                ),
                ObservationDraft(
                    "rejected_superseded_evidence_count",
                    physical_stale_points - returned_superseded_evidence,
                    "verification",
                    detail={"category": "system_outcome"},
                ),
                ObservationDraft(
                    "invariant_passed",
                    invariant_holds,
                    "verification",
                    invariant_id="INV-02",
                    detail={
                        "active_evidence_versions": sorted(
                            {evidence.version for evidence in search_result.evidence}
                        ),
                        "returned_evidence_count": len(search_result.evidence),
                    },
                ),
                ObservationDraft(
                    "reconciliation_recovered",
                    first_reconciliation.deleted == physical_stale_points
                    and first_reconciliation.failed == 0
                    and stale_points_after_reconciliation == 0
                    and active_points_after_reconciliation == 1,
                    "recovery",
                    detail={"category": "recovery_outcome"},
                ),
                ObservationDraft(
                    "stale_point_count_after_reconciliation",
                    stale_points_after_reconciliation,
                    "recovery",
                    detail={"category": "recovery_outcome"},
                ),
                ObservationDraft(
                    "active_point_count_after_reconciliation",
                    active_points_after_reconciliation,
                    "recovery",
                    detail={"category": "recovery_outcome"},
                ),
                ObservationDraft(
                    "reconciliation_idempotent",
                    second_reconciliation.deleted == 0 and second_reconciliation.failed == 0,
                    "recovery",
                    detail={"category": "recovery_outcome"},
                ),
            ),
        )

    def cleanup(self, context: ExperimentContext) -> tuple[str, ...]:
        qdrant = self._resources.pop(context.run_id, None)
        if qdrant is None:
            return ()
        failures: list[str] = []
        try:
            qdrant.delete_collection(collection_name=context.resource_isolation["collection"])
        except Exception as exc:
            failures.append(f"Qdrant resource cleanup: {type(exc).__name__}: {exc}")
        try:
            qdrant.close()
        except Exception as exc:
            failures.append(f"Qdrant client close: {type(exc).__name__}: {exc}")
        return tuple(failures)

    def _create_initial_version(self) -> tuple[uuid.UUID, uuid.UUID]:
        tenant_id = uuid.uuid4()
        document_id = uuid.uuid4()
        with self._session_factory() as session, session.begin():
            session.add(Tenant(id=tenant_id, name=f"experiment-{document_id}"))
            session.add(
                Document(
                    id=document_id,
                    tenant_id=tenant_id,
                    name=f"f001-{document_id}.pdf",
                    desired_version=1,
                    versions=[
                        DocumentVersion(
                            document_id=document_id,
                            version=1,
                            object_key=f"experiment/{document_id}/1",
                            sha256="1" * 64,
                            status=VersionStatus.PENDING,
                        )
                    ],
                )
            )
        return tenant_id, document_id

    def _create_replacement(self, document_id: uuid.UUID) -> None:
        with self._session_factory() as session, session.begin():
            document = session.get(Document, document_id)
            if document is None:
                raise RuntimeError("F-001 document disappeared before replacement")
            document.desired_version = 2
            session.add(
                DocumentVersion(
                    document_id=document_id,
                    version=2,
                    object_key=f"experiment/{document_id}/2",
                    sha256="2" * 64,
                    status=VersionStatus.PENDING,
                )
            )

    def _index_and_publish(
        self,
        *,
        document_id: uuid.UUID,
        tenant_id: uuid.UUID,
        version: int,
        text: str,
        provider: LocalDeterministicEmbeddingProvider,
        qdrant: QdrantClient,
        config: IndexConfiguration,
    ) -> None:
        with self._session_factory() as session:
            index_chunks(
                session=session,
                qdrant_client=qdrant,
                chunks=(
                    TextChunk(
                        document_id=document_id,
                        version=version,
                        page_number=1,
                        chunk_index=0,
                        text=text,
                    ),
                ),
                provider=provider,
                tenant_id=tenant_id,
                config=config,
            )
            session.commit()
            publish_version(
                session,
                document_id,
                version,
                tenant_id=tenant_id,
                index_config_hash=config.hash,
            )

    def _active_version(self, document_id: uuid.UUID) -> int | None:
        with self._session_factory() as session:
            document = session.get(Document, document_id)
            return document.active_version if document is not None else None

    def _session_bind(self) -> Any:
        with self._session_factory() as session:
            return session.get_bind()
