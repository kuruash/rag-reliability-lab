"""Allow deleted document filenames to be reused within a tenant.

Revision ID: 0015_partial_name_unique
Revises: 0014_external_identity_status
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_partial_name_unique"
down_revision: str | None = "0014_external_identity_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_documents_tenant_name", "documents", type_="unique")
    op.create_index(
        "uq_documents_active_tenant_name",
        "documents",
        ["tenant_id", "name"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    duplicate = connection.execute(
        sa.text(
            """
            SELECT tenant_id, name
            FROM documents
            GROUP BY tenant_id, name
            HAVING count(*) > 1
            LIMIT 1
            """
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError(
            "cannot downgrade document filename uniqueness while duplicate names exist"
        )

    op.drop_index("uq_documents_active_tenant_name", table_name="documents")
    op.create_unique_constraint("uq_documents_tenant_name", "documents", ["tenant_id", "name"])
