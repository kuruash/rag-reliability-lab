"""Add outbox dispatcher leases and retry scheduling.

Revision ID: 0004_outbox_dispatch_leases
Revises: 0003_ingestion_jobs_outbox
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_outbox_dispatch_leases"
down_revision: str | None = "0003_ingestion_jobs_outbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "outbox_events",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "outbox_events",
        sa.Column("claim_token", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "outbox_events",
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "outbox_events",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_outbox_events_dispatch_eligibility",
        "outbox_events",
        ["published_at", "next_attempt_at", "claim_expires_at", "created_at"],
    )
    op.execute(
        sa.text(
            "UPDATE outbox_events "
            "SET payload = jsonb_set(payload, '{payload_schema_version}', '1'::jsonb, true) "
            "WHERE NOT (payload ? 'payload_schema_version')"
        )
    )


def downgrade() -> None:
    op.drop_index("ix_outbox_events_dispatch_eligibility", table_name="outbox_events")
    op.drop_column("outbox_events", "claimed_at")
    op.drop_column("outbox_events", "claim_expires_at")
    op.drop_column("outbox_events", "claim_token")
    op.drop_column("outbox_events", "next_attempt_at")
