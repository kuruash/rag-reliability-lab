"""Track active and revoked external identity mappings.

Revision ID: 0014_external_identity_status
Revises: 0013_experiment_base_seed
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_external_identity_status"
down_revision: str | None = "0013_experiment_base_seed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("external_identity_status", sa.String(16), nullable=True))
    op.execute(
        sa.text(
            "UPDATE users SET external_identity_status = 'active' "
            "WHERE external_issuer IS NOT NULL AND external_subject IS NOT NULL"
        )
    )
    op.create_check_constraint(
        "ck_users_external_identity_status",
        "users",
        "external_identity_status IS NULL OR external_identity_status IN ('active', 'revoked')",
    )
    op.create_check_constraint(
        "ck_users_external_identity_status_mapping",
        "users",
        "((external_identity_status IS NULL AND external_issuer IS NULL "
        "AND external_subject IS NULL) "
        "OR (external_identity_status = 'active' AND external_issuer IS NOT NULL "
        "AND external_subject IS NOT NULL) "
        "OR (external_identity_status = 'revoked' AND external_issuer IS NOT NULL "
        "AND external_subject IS NOT NULL)) IS TRUE",
    )


def downgrade() -> None:
    connection = op.get_bind()
    revoked_exists = connection.execute(
        sa.text("SELECT 1 FROM users WHERE external_identity_status = 'revoked' LIMIT 1")
    ).scalar()
    if revoked_exists is not None:
        raise RuntimeError(
            "cannot downgrade while revoked external identities exist; "
            "that would discard revocation state"
        )
    op.drop_constraint("ck_users_external_identity_status_mapping", "users", type_="check")
    op.drop_constraint("ck_users_external_identity_status", "users", type_="check")
    op.drop_column("users", "external_identity_status")
