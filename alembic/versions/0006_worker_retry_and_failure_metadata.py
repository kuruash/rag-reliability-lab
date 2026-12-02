"""Add worker failure timestamp metadata.

Revision ID: 0006_worker_retry_failure
Revises: 0005_worker_job_leases
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_worker_retry_failure"
down_revision: str | None = "0005_worker_job_leases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("failed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("ingestion_jobs", "failed_at")
