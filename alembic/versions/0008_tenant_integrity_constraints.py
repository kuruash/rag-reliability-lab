"""Enforce tenant consistency for documents, jobs, and outbox events.

Revision ID: 0008_tenant_integrity
Revises: 0007_user_external_identity
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_tenant_integrity"
down_revision: str | None = "0007_user_external_identity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_unique_constraint("uq_documents_id_tenant", "documents", ["id", "tenant_id"])
    op.create_foreign_key(
        "fk_ingestion_jobs_document_tenant",
        "ingestion_jobs",
        "documents",
        ["document_id", "tenant_id"],
        ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_outbox_events_document_tenant",
        "outbox_events",
        "documents",
        ["document_id", "tenant_id"],
        ["id", "tenant_id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_outbox_events_document_tenant", "outbox_events", type_="foreignkey")
    op.drop_constraint("fk_ingestion_jobs_document_tenant", "ingestion_jobs", type_="foreignkey")
    op.drop_constraint("uq_documents_id_tenant", "documents", type_="unique")
