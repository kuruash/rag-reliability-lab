import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class VersionStatus(enum.StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    RETRY_PENDING = "retry_pending"
    INDEXED = "indexed"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    FAILED = "failed"


class JobStatus(enum.StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    RETRY_PENDING = "retry_pending"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class CleanupStatus(enum.StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    RETRY_PENDING = "retry_pending"
    COMPLETED = "completed"
    FAILED = "failed"


class ExternalIdentityStatus(enum.StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


class ExperimentRunStatus(enum.StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Tenant(TimestampMixin, Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)

    users: Mapped[list["User"]] = relationship(back_populates="tenant")
    documents: Mapped[list["Document"]] = relationship(back_populates="tenant")


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),
        UniqueConstraint("external_issuer", "external_subject", name="uq_users_external_identity"),
        CheckConstraint(
            "(external_issuer IS NULL) = (external_subject IS NULL)",
            name="ck_users_external_identity_pair",
        ),
        CheckConstraint(
            "external_identity_status IS NULL OR external_identity_status IN ('active', 'revoked')",
            name="ck_users_external_identity_status",
        ),
        CheckConstraint(
            "((external_identity_status IS NULL AND external_issuer IS NULL "
            "AND external_subject IS NULL) "
            "OR (external_identity_status = 'active' AND external_issuer IS NOT NULL "
            "AND external_subject IS NOT NULL) "
            "OR (external_identity_status = 'revoked' AND external_issuer IS NOT NULL "
            "AND external_subject IS NOT NULL)) IS TRUE",
            name="ck_users_external_identity_status_mapping",
        ),
        CheckConstraint("role IN ('member', 'admin')", name="ck_users_role"),
        Index("ix_users_tenant_id", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member")
    external_issuer: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    external_subject: Mapped[str | None] = mapped_column(String(512), nullable=True)
    external_identity_status: Mapped[str | None] = mapped_column(String(16), nullable=True)

    tenant: Mapped[Tenant] = relationship(back_populates="users")


class Document(TimestampMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_documents_id_tenant"),
        ForeignKeyConstraint(
            ["id", "desired_version"],
            ["document_versions.document_id", "document_versions.version"],
            name="fk_documents_desired_version",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["id", "active_version"],
            ["document_versions.document_id", "document_versions.version"],
            name="fk_documents_active_version",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("desired_version >= 1", name="ck_documents_desired_version_positive"),
        CheckConstraint(
            "active_version IS NULL OR active_version >= 1",
            name="ck_documents_active_version_positive",
        ),
        Index(
            "uq_documents_active_tenant_name",
            "tenant_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_documents_tenant_id", "tenant_id"),
        Index("ix_documents_tenant_deleted_at", "tenant_id", "deleted_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    desired_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    active_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    tenant: Mapped[Tenant] = relationship(back_populates="documents")
    versions: Mapped[list["DocumentVersion"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        foreign_keys=lambda: [DocumentVersion.document_id],
    )


class DocumentVersion(TimestampMixin, Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        CheckConstraint("version >= 1", name="ck_document_versions_version_positive"),
        CheckConstraint(
            "status IN ("
            "'pending', 'processing', 'retry_pending', 'indexed', "
            "'active', 'superseded', 'failed'"
            ")",
            name="ck_document_versions_status",
        ),
        Index("ix_document_versions_status", "status"),
        Index("ix_document_versions_document_status", "document_id", "status"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[VersionStatus] = mapped_column(
        String(32), nullable=False, default=VersionStatus.PENDING
    )

    document: Mapped[Document] = relationship(back_populates="versions", foreign_keys=[document_id])
    index_manifests: Mapped[list["IndexManifest"]] = relationship(
        back_populates="document_version",
        cascade="all, delete-orphan",
    )
    ingestion_job: Mapped["IngestionJob | None"] = relationship(
        back_populates="document_version",
        uselist=False,
        foreign_keys=lambda: [IngestionJob.document_id, IngestionJob.version],
    )


class IngestionJob(TimestampMixin, Base):
    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "version"],
            ["document_versions.document_id", "document_versions.version"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["document_id", "tenant_id"],
            ["documents.id", "documents.tenant_id"],
            name="fk_ingestion_jobs_document_tenant",
        ),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        UniqueConstraint("document_id", "version", name="uq_ingestion_jobs_document_version"),
        CheckConstraint(
            "status IN ("
            "'pending', 'processing', 'retry_pending', 'completed', 'failed', 'canceled'"
            ")",
            name="ck_ingestion_jobs_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_ingestion_jobs_attempts_nonnegative"),
        Index("ix_ingestion_jobs_tenant_id", "tenant_id"),
        Index("ix_ingestion_jobs_status_created_at", "status", "created_at"),
        Index("ix_ingestion_jobs_claim_expiry", "status", "claim_expires_at"),
        Index("ix_ingestion_jobs_document_version", "document_id", "version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[JobStatus] = mapped_column(String(32), nullable=False, default=JobStatus.PENDING)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    document_version: Mapped[DocumentVersion] = relationship(
        back_populates="ingestion_job",
        foreign_keys=[document_id, version],
    )
    outbox_event: Mapped["OutboxEvent"] = relationship(
        back_populates="job", uselist=False, cascade="all, delete-orphan"
    )


class OutboxEvent(TimestampMixin, Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "version"],
            ["document_versions.document_id", "document_versions.version"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["document_id", "tenant_id"],
            ["documents.id", "documents.tenant_id"],
            name="fk_outbox_events_document_tenant",
        ),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        ForeignKeyConstraint(["job_id"], ["ingestion_jobs.id"], ondelete="CASCADE"),
        UniqueConstraint("job_id", name="uq_outbox_events_job_id"),
        UniqueConstraint(
            "event_type",
            "document_id",
            "version",
            name="uq_outbox_events_type_document_version",
        ),
        CheckConstraint("attempts >= 0", name="ck_outbox_events_attempts_nonnegative"),
        Index("ix_outbox_events_unpublished_created_at", "published_at", "created_at"),
        Index("ix_outbox_events_document_version", "document_id", "version"),
        Index("ix_outbox_events_rejected", "rejected_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    job: Mapped[IngestionJob] = relationship(back_populates="outbox_event")


class IndexManifest(TimestampMixin, Base):
    __tablename__ = "index_manifests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "version"],
            ["document_versions.document_id", "document_versions.version"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "expected_chunk_count >= 0",
            name="ck_index_manifests_chunk_count_nonnegative",
        ),
        CheckConstraint("embedding_dimension > 0", name="ck_index_manifests_dimension_positive"),
        Index("ix_index_manifests_document_version", "document_id", "version"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    index_config_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expected_chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    collection_name: Mapped[str] = mapped_column(String(255), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(255), nullable=False)
    model_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_dimension: Mapped[int] = mapped_column(Integer, nullable=False)
    distance_metric: Mapped[str] = mapped_column(String(32), nullable=False)
    chunk_metadata: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )

    document_version: Mapped[DocumentVersion] = relationship(back_populates="index_manifests")


class DocumentCleanupTask(TimestampMixin, Base):
    """Durable, tenant-scoped cleanup of one deleted source object."""

    __tablename__ = "document_cleanup_tasks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "version"],
            ["document_versions.document_id", "document_versions.version"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["document_id", "tenant_id"],
            ["documents.id", "documents.tenant_id"],
            name="fk_document_cleanup_tasks_document_tenant",
        ),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        UniqueConstraint("document_id", "version", name="uq_document_cleanup_task_version"),
        CheckConstraint(
            "status IN ('pending', 'processing', 'retry_pending', 'completed', 'failed')",
            name="ck_document_cleanup_tasks_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_document_cleanup_tasks_attempts_nonnegative"),
        Index("ix_document_cleanup_tasks_eligible", "status", "next_attempt_at"),
        Index("ix_document_cleanup_tasks_tenant_document", "tenant_id", "document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    status: Mapped[CleanupStatus] = mapped_column(
        String(32), nullable=False, default=CleanupStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExperimentRun(TimestampMixin, Base):
    """Durable metadata for one controlled reliability experiment run."""

    __tablename__ = "experiment_runs"
    __table_args__ = (
        CheckConstraint(
            "scenario_id ~ '^F-[0-9]{3}$'",
            name="ck_experiment_runs_scenario_id_format",
        ),
        CheckConstraint(
            "scenario_version >= 1",
            name="ck_experiment_runs_scenario_version_positive",
        ),
        CheckConstraint("seed >= 0", name="ck_experiment_runs_seed_nonnegative"),
        CheckConstraint(
            "repetition_index >= 0",
            name="ck_experiment_runs_repetition_nonnegative",
        ),
        CheckConstraint(
            "status IN ('planned', 'running', 'completed', 'failed', 'aborted')",
            name="ck_experiment_runs_status",
        ),
        CheckConstraint(
            "completed_at IS NULL OR status IN ('completed', 'failed', 'aborted')",
            name="ck_experiment_runs_completed_timestamp",
        ),
        Index("ix_experiment_runs_scenario_created", "scenario_id", "created_at"),
        Index("ix_experiment_runs_status_created", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    scenario_id: Mapped[str] = mapped_column(String(5), nullable=False)
    scenario_version: Mapped[int] = mapped_column(Integer, nullable=False)
    base_seed: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    seed: Mapped[int] = mapped_column(BigInteger, nullable=False)
    repetition_index: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[ExperimentRunStatus] = mapped_column(
        String(32), nullable=False, default=ExperimentRunStatus.PLANNED
    )
    configuration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    configuration_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    dependency_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    git_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    git_dirty: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    observations: Mapped[list["ExperimentObservation"]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="ExperimentObservation.observed_at, ExperimentObservation.id",
    )


class ExperimentObservation(TimestampMixin, Base):
    """One raw metric or invariant observation belonging to an experiment run."""

    __tablename__ = "experiment_observations"
    __table_args__ = (
        ForeignKeyConstraint(["run_id"], ["experiment_runs.id"], ondelete="CASCADE"),
        CheckConstraint(
            "length(btrim(metric_name)) > 0",
            name="ck_experiment_observations_metric_name",
        ),
        CheckConstraint(
            "invariant_id IS NULL OR invariant_id ~ '^INV-[0-9]{2}$'",
            name="ck_experiment_observations_invariant_id_format",
        ),
        CheckConstraint(
            "length(btrim(execution_phase)) > 0",
            name="ck_experiment_observations_execution_phase",
        ),
        Index("ix_experiment_observations_run_observed", "run_id", "observed_at", "id"),
        Index("ix_experiment_observations_invariant", "invariant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    metric_name: Mapped[str] = mapped_column(String(255), nullable=False)
    metric_value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    invariant_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    execution_phase: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    run: Mapped[ExperimentRun] = relationship(back_populates="observations")
