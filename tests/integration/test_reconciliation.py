import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.config import settings
from rag_lab.indexing import IndexConfiguration
from rag_lab.models import (
    Document,
    DocumentVersion,
    IndexManifest,
    IngestionJob,
    JobStatus,
    Tenant,
    VersionStatus,
)
from rag_lab.publication import publish_version
from rag_lab.reconciliation import QdrantReconciler
from rag_lab.storage_clients import create_qdrant_client

pytestmark = pytest.mark.integration


@pytest.fixture()
def reconciliation_resources():
    qdrant: QdrantClient = create_qdrant_client()
    config = IndexConfiguration(
        collection_name=f"rag-lab-reconcile-it-{uuid.uuid4().hex}",
        embedding_model="test/model",
        model_revision="test-revision",
        embedding_dimension=3,
        distance_metric="Cosine",
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    qdrant.create_collection(
        collection_name=config.collection_name,
        vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE),
    )
    yield qdrant, config
    try:
        qdrant.delete_collection(config.collection_name)
    finally:
        qdrant.close()


def add_state(
    session: Session,
    *,
    config: IndexConfiguration,
    version_status: VersionStatus,
    job_status: JobStatus,
    active_version: int | None = None,
    desired_version: int = 1,
    deleted: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    tenant = Tenant(id=tenant_id, name=f"reconcile-{uuid.uuid4()}")
    document = Document(
        id=document_id,
        tenant=tenant,
        name=f"reconcile-{uuid.uuid4()}",
        desired_version=desired_version,
        active_version=active_version,
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    max_version = max(desired_version, active_version or 0, 1)
    for version_number in range(1, max_version + 1):
        session.add(
            DocumentVersion(
                document_id=document_id,
                version=version_number,
                object_key=f"documents/{uuid.uuid4()}/source.pdf",
                sha256="a" * 64,
                status=(version_status if version_number == 1 else VersionStatus.PENDING),
            )
        )
    job = IngestionJob(
        tenant_id=tenant_id,
        document_id=document_id,
        version=1,
        status=job_status,
        completed_at=datetime.now(UTC) if job_status == JobStatus.COMPLETED else None,
        failed_at=datetime.now(UTC) if job_status == JobStatus.FAILED else None,
    )
    session.add_all([tenant, document, job])
    if active_version == 1:
        session.add(
            IndexManifest(
                document_id=document_id,
                version=1,
                index_config_hash=config.hash,
                expected_chunk_count=1,
                collection_name=config.collection_name,
                embedding_model=config.embedding_model,
                model_revision=config.model_revision,
                embedding_dimension=3,
                distance_metric="Cosine",
            )
        )
    session.commit()
    return tenant_id, document_id, job.id


def add_point(qdrant: QdrantClient, config: IndexConfiguration, tenant_id, document_id) -> str:
    point_id = str(uuid.uuid4())
    qdrant.upsert(
        collection_name=config.collection_name,
        points=[
            models.PointStruct(
                id=point_id,
                vector=[0.1, 0.2, 0.3],
                payload={
                    "tenant_id": str(tenant_id),
                    "document_id": str(document_id),
                    "version": 1,
                    "index_config_hash": config.hash,
                },
            )
        ],
        wait=True,
    )
    return point_id


def make_reconciler(session: Session, qdrant: QdrantClient, config: IndexConfiguration):
    return QdrantReconciler(
        qdrant_client=qdrant,
        session_factory=sessionmaker(bind=session.get_bind(), expire_on_commit=False),
        config=settings,
        index_config=config,
    )


def test_active_points_are_protected_and_dry_run_is_non_mutating(
    session, reconciliation_resources
) -> None:
    qdrant, config = reconciliation_resources
    tenant_id, document_id, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.ACTIVE,
        job_status=JobStatus.COMPLETED,
        active_version=1,
    )
    point_id = add_point(qdrant, config, tenant_id, document_id)
    service = make_reconciler(session, qdrant, config)

    report = service.reconcile(dry_run=True)
    assert report.examined == 1 and report.eligible == 0 and report.skipped == 1
    assert qdrant.retrieve(config.collection_name, [point_id])


def test_superseded_points_are_deleted_idempotently(session, reconciliation_resources) -> None:
    qdrant, config = reconciliation_resources
    tenant_id, document_id, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.SUPERSEDED,
        job_status=JobStatus.COMPLETED,
        active_version=2,
        desired_version=2,
    )
    point_id = add_point(qdrant, config, tenant_id, document_id)
    service = make_reconciler(session, qdrant, config)

    first = service.reconcile(dry_run=False)
    second = service.reconcile(dry_run=False)
    assert first.deleted == 1 and first.failed == 0
    assert second.examined == 0
    assert qdrant.retrieve(config.collection_name, [point_id]) == []


@pytest.mark.parametrize(
    "job_status", [JobStatus.PENDING, JobStatus.PROCESSING, JobStatus.RETRY_PENDING]
)
def test_in_flight_points_are_protected(session, reconciliation_resources, job_status) -> None:
    qdrant, config = reconciliation_resources
    tenant_id, document_id, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.PENDING,
        job_status=job_status,
    )
    point_id = add_point(qdrant, config, tenant_id, document_id)
    report = make_reconciler(session, qdrant, config).reconcile(dry_run=False)
    assert report.eligible == 0 and report.skipped == 1
    assert qdrant.retrieve(config.collection_name, [point_id])


def test_terminal_failure_and_deleted_document_points_are_cleaned(
    session, reconciliation_resources
) -> None:
    qdrant, config = reconciliation_resources
    failed_tenant, failed_document, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.PENDING,
        job_status=JobStatus.FAILED,
    )
    deleted_tenant, deleted_document, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.ACTIVE,
        job_status=JobStatus.COMPLETED,
        active_version=1,
        deleted=True,
    )
    failed_point = add_point(qdrant, config, failed_tenant, failed_document)
    deleted_point = add_point(qdrant, config, deleted_tenant, deleted_document)

    report = make_reconciler(session, qdrant, config).reconcile(dry_run=False)
    assert report.deleted == 2
    assert qdrant.retrieve(config.collection_name, [failed_point, deleted_point]) == []


def test_mismatched_tenant_metadata_is_never_deleted(session, reconciliation_resources) -> None:
    qdrant, config = reconciliation_resources
    tenant_id, document_id, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.SUPERSEDED,
        job_status=JobStatus.COMPLETED,
        active_version=2,
        desired_version=2,
    )
    point_id = add_point(qdrant, config, uuid.uuid4(), document_id)
    report = make_reconciler(session, qdrant, config).reconcile(dry_run=False)
    assert report.eligible == 0 and report.skipped == 1
    assert tenant_id and qdrant.retrieve(config.collection_name, [point_id])


def test_qdrant_delete_failure_is_reported_and_retryable(session, reconciliation_resources) -> None:
    qdrant, config = reconciliation_resources
    tenant_id, document_id, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.SUPERSEDED,
        job_status=JobStatus.COMPLETED,
        active_version=2,
        desired_version=2,
    )
    point_id = add_point(qdrant, config, tenant_id, document_id)

    class FailingDeleteClient:
        def scroll(self, **kwargs):
            return qdrant.scroll(**kwargs)

        def delete(self, **kwargs):
            raise RuntimeError("injected Qdrant delete failure")

    failing = QdrantReconciler(
        qdrant_client=FailingDeleteClient(),
        session_factory=sessionmaker(bind=session.get_bind(), expire_on_commit=False),
        config=settings,
        index_config=config,
    )
    report = failing.reconcile(dry_run=False)
    assert report.eligible == 1 and report.deleted == 0 and report.failed == 1
    assert qdrant.retrieve(config.collection_name, [point_id])


def test_publication_waits_for_reconciliation_lock(session, reconciliation_resources) -> None:
    qdrant, config = reconciliation_resources
    tenant_id, document_id, _ = add_state(
        session,
        config=config,
        version_status=VersionStatus.SUPERSEDED,
        job_status=JobStatus.COMPLETED,
        active_version=None,
        desired_version=2,
    )
    version_two = session.get(DocumentVersion, (document_id, 2))
    assert version_two is not None
    version_two.status = VersionStatus.INDEXED
    session.add(
        IndexManifest(
            document_id=document_id,
            version=2,
            index_config_hash=config.hash,
            expected_chunk_count=1,
            collection_name=config.collection_name,
            embedding_model=config.embedding_model,
            model_revision=config.model_revision,
            embedding_dimension=3,
            distance_metric="Cosine",
        )
    )
    session.commit()
    point_id = add_point(qdrant, config, tenant_id, document_id)
    delete_started = Event()
    allow_delete = Event()

    class BlockingDeleteClient:
        def scroll(self, **kwargs):
            return qdrant.scroll(**kwargs)

        def delete(self, **kwargs):
            delete_started.set()
            assert allow_delete.wait(5)
            return qdrant.delete(**kwargs)

    test_session_factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    reconciler = QdrantReconciler(
        qdrant_client=BlockingDeleteClient(),
        session_factory=test_session_factory,
        config=settings,
        index_config=config,
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        cleanup_future = executor.submit(reconciler.reconcile, dry_run=False)
        assert delete_started.wait(5)
        publication_future = executor.submit(
            _publish_for_test,
            test_session_factory,
            document_id,
            tenant_id,
            config.hash,
        )
        time.sleep(0.1)
        assert not publication_future.done()
        allow_delete.set()
        assert cleanup_future.result().deleted == 1
        assert publication_future.result() is True

    with Session(session.get_bind()) as check_session:
        document = check_session.get(Document, document_id)
        assert document is not None and document.active_version == 2
    assert qdrant.retrieve(config.collection_name, [point_id]) == []


def _publish_for_test(session_factory, document_id, tenant_id, index_config_hash) -> bool:
    with session_factory() as publish_session:
        publish_version(
            publish_session,
            document_id,
            2,
            tenant_id=tenant_id,
            index_config_hash=index_config_hash,
        )
    return True
