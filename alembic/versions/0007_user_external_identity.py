"""Add verified external identity mappings to users.

Revision ID: 0007_user_external_identity
Revises: 0006_worker_retry_failure
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_user_external_identity"
down_revision: str | None = "0006_worker_retry_failure"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("external_issuer", sa.String(1024), nullable=True))
    op.add_column("users", sa.Column("external_subject", sa.String(512), nullable=True))
    op.create_unique_constraint(
        "uq_users_external_identity", "users", ["external_issuer", "external_subject"]
    )
    op.create_check_constraint(
        "ck_users_external_identity_pair",
        "users",
        "(external_issuer IS NULL) = (external_subject IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_users_external_identity_pair", "users", type_="check")
    op.drop_constraint("uq_users_external_identity", "users", type_="unique")
    op.drop_column("users", "external_subject")
    op.drop_column("users", "external_issuer")
