"""Store authoritative source metadata for indexed chunks.

Revision ID: 0011_manifest_chunk_metadata
Revises: 0010_canceled_jobs
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_manifest_chunk_metadata"
down_revision: str | None = "0010_canceled_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "index_manifests",
        sa.Column(
            "chunk_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("index_manifests", "chunk_metadata")
