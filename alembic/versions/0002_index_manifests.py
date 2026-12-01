"""Add indexing manifests for verified Qdrant contents.

Revision ID: 0002_index_manifests
Revises: 0001_initial_schema
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_index_manifests"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "index_manifests",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("index_config_hash", sa.String(64), nullable=False),
        sa.Column("expected_chunk_count", sa.Integer(), nullable=False),
        sa.Column("collection_name", sa.String(255), nullable=False),
        sa.Column("embedding_model", sa.String(255), nullable=False),
        sa.Column("model_revision", sa.String(64), nullable=False),
        sa.Column("embedding_dimension", sa.Integer(), nullable=False),
        sa.Column("distance_metric", sa.String(32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "version"],
            ["document_versions.document_id", "document_versions.version"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("document_id", "version", "index_config_hash"),
        sa.CheckConstraint(
            "expected_chunk_count >= 0",
            name="ck_index_manifests_chunk_count_nonnegative",
        ),
        sa.CheckConstraint(
            "embedding_dimension > 0",
            name="ck_index_manifests_dimension_positive",
        ),
    )
    op.create_index(
        "ix_index_manifests_document_version",
        "index_manifests",
        ["document_id", "version"],
    )


def downgrade() -> None:
    op.drop_index("ix_index_manifests_document_version", table_name="index_manifests")
    op.drop_table("index_manifests")
