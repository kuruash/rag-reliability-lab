"""Persist the base seed used to derive a trial seed.

Revision ID: 0013_experiment_base_seed
Revises: 0012_experiment_persistence
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_experiment_base_seed"
down_revision: str | None = "0012_experiment_persistence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "experiment_runs",
        sa.Column("base_seed", sa.BigInteger(), nullable=True),
    )
    op.create_check_constraint(
        "ck_experiment_runs_base_seed_nonnegative",
        "experiment_runs",
        "base_seed IS NULL OR base_seed >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_experiment_runs_base_seed_nonnegative",
        "experiment_runs",
        type_="check",
    )
    op.drop_column("experiment_runs", "base_seed")
