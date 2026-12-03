"""Add durable source-object cleanup tasks for logically deleted documents.

Revision ID: 0009_document_cleanup
Revises: 0008_tenant_integrity
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_document_cleanup"
down_revision: str | None = "0008_tenant_integrity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    uuid_type = postgresql.UUID(as_uuid=True)
    timestamp = sa.DateTime(timezone=True)
    op.create_table(
        "document_cleanup_tasks",
        sa.Column("id", uuid_type, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("document_id", uuid_type, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("object_key", sa.String(1024), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text),
        sa.Column("next_attempt_at", timestamp),
        sa.Column("started_at", timestamp),
        sa.Column("completed_at", timestamp),
        sa.Column("failed_at", timestamp),
        sa.Column("claim_token", uuid_type),
        sa.Column("claim_expires_at", timestamp),
        sa.Column("created_at", timestamp, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", timestamp, nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["document_id", "version"],
            ["document_versions.document_id", "document_versions.version"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "tenant_id"],
            ["documents.id", "documents.tenant_id"],
            name="fk_document_cleanup_tasks_document_tenant",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.UniqueConstraint("document_id", "version", name="uq_document_cleanup_task_version"),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'retry_pending', 'completed', 'failed')",
            name="ck_document_cleanup_tasks_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_document_cleanup_tasks_attempts_nonnegative"),
    )
    op.create_index(
        "ix_document_cleanup_tasks_eligible",
        "document_cleanup_tasks",
        ["status", "next_attempt_at"],
    )
    op.create_index(
        "ix_document_cleanup_tasks_tenant_document",
        "document_cleanup_tasks",
        ["tenant_id", "document_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_document_cleanup_tasks_tenant_document", table_name="document_cleanup_tasks")
    op.drop_index("ix_document_cleanup_tasks_eligible", table_name="document_cleanup_tasks")
    op.drop_table("document_cleanup_tasks")
