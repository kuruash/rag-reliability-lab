"""Add fenced ingestion-job leases and bounded poison-message tracking.

Revision ID: 0005_worker_job_leases
Revises: 0004_outbox_dispatch_leases
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_worker_job_leases"
down_revision: str | None = "0004_outbox_dispatch_leases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("claim_token", postgresql.UUID(as_uuid=True)))
    op.add_column("ingestion_jobs", sa.Column("claim_expires_at", sa.DateTime(timezone=True)))
    op.add_column("ingestion_jobs", sa.Column("claimed_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_ingestion_jobs_claim_expiry",
        "ingestion_jobs",
        ["status", "claim_expires_at"],
    )
    op.add_column("outbox_events", sa.Column("rejected_at", sa.DateTime(timezone=True)))
    op.create_index("ix_outbox_events_rejected", "outbox_events", ["rejected_at"])


def downgrade() -> None:
    op.drop_index("ix_outbox_events_rejected", table_name="outbox_events")
    op.drop_column("outbox_events", "rejected_at")
    op.drop_index("ix_ingestion_jobs_claim_expiry", table_name="ingestion_jobs")
    op.drop_column("ingestion_jobs", "claimed_at")
    op.drop_column("ingestion_jobs", "claim_expires_at")
    op.drop_column("ingestion_jobs", "claim_token")
