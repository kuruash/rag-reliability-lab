"""Add durable canceled state metadata to ingestion jobs.

Revision ID: 0010_canceled_jobs
Revises: 0009_document_cleanup
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_canceled_jobs"
down_revision: str | None = "0009_document_cleanup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("canceled_at", sa.DateTime(timezone=True)))
    op.drop_constraint("ck_ingestion_jobs_status", "ingestion_jobs", type_="check")
    op.create_check_constraint(
        "ck_ingestion_jobs_status",
        "ingestion_jobs",
        "status IN ('pending', 'processing', 'retry_pending', 'completed', 'failed', 'canceled')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_ingestion_jobs_status", "ingestion_jobs", type_="check")
    op.create_check_constraint(
        "ck_ingestion_jobs_status",
        "ingestion_jobs",
        "status IN ('pending', 'processing', 'retry_pending', 'completed', 'failed')",
    )
    op.drop_column("ingestion_jobs", "canceled_at")
