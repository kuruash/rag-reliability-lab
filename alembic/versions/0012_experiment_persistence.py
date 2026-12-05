"""Persist Phase 5 experiment runs and observations.

Revision ID: 0012_experiment_persistence
Revises: 0011_manifest_chunk_metadata
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_experiment_persistence"
down_revision: str | None = "0011_manifest_chunk_metadata"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "experiment_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scenario_id", sa.String(length=5), nullable=False),
        sa.Column("scenario_version", sa.Integer(), nullable=False),
        sa.Column("seed", sa.BigInteger(), nullable=False),
        sa.Column("repetition_index", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("configuration", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("configuration_hash", sa.String(length=64), nullable=False),
        sa.Column("dataset_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("dependency_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("git_commit", sa.String(length=64), nullable=True),
        sa.Column("git_dirty", sa.Boolean(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "scenario_id ~ '^F-[0-9]{3}$'",
            name="ck_experiment_runs_scenario_id_format",
        ),
        sa.CheckConstraint(
            "scenario_version >= 1", name="ck_experiment_runs_scenario_version_positive"
        ),
        sa.CheckConstraint("seed >= 0", name="ck_experiment_runs_seed_nonnegative"),
        sa.CheckConstraint(
            "repetition_index >= 0", name="ck_experiment_runs_repetition_nonnegative"
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'running', 'completed', 'failed', 'aborted')",
            name="ck_experiment_runs_status",
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR status IN ('completed', 'failed', 'aborted')",
            name="ck_experiment_runs_completed_timestamp",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_experiment_runs_scenario_created", "experiment_runs", ["scenario_id", "created_at"]
    )
    op.create_index(
        "ix_experiment_runs_status_created", "experiment_runs", ["status", "created_at"]
    )

    op.create_table(
        "experiment_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("metric_name", sa.String(length=255), nullable=False),
        sa.Column("metric_value", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("invariant_id", sa.String(length=16), nullable=True),
        sa.Column("execution_phase", sa.String(length=64), nullable=False),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(btrim(metric_name)) > 0", name="ck_experiment_observations_metric_name"
        ),
        sa.CheckConstraint(
            "invariant_id IS NULL OR invariant_id ~ '^INV-[0-9]{2}$'",
            name="ck_experiment_observations_invariant_id_format",
        ),
        sa.CheckConstraint(
            "length(btrim(execution_phase)) > 0",
            name="ck_experiment_observations_execution_phase",
        ),
        sa.ForeignKeyConstraint(["run_id"], ["experiment_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_experiment_observations_run_observed",
        "experiment_observations",
        ["run_id", "observed_at", "id"],
    )
    op.create_index(
        "ix_experiment_observations_invariant", "experiment_observations", ["invariant_id"]
    )

    op.execute(
        """
        CREATE FUNCTION validate_experiment_run_status_transition()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.status = OLD.status THEN
                RETURN NEW;
            END IF;
            IF (OLD.status = 'planned' AND NEW.status IN ('running', 'failed', 'aborted'))
               OR (OLD.status = 'running' AND NEW.status IN ('completed', 'failed', 'aborted')) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'invalid experiment run status transition from % to %',
                OLD.status, NEW.status
                USING ERRCODE = 'check_violation';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER experiment_run_status_transition
        BEFORE UPDATE OF status ON experiment_runs
        FOR EACH ROW
        EXECUTE FUNCTION validate_experiment_run_status_transition();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER experiment_run_status_transition ON experiment_runs")
    op.execute("DROP FUNCTION validate_experiment_run_status_transition()")
    op.drop_index("ix_experiment_observations_invariant", table_name="experiment_observations")
    op.drop_index("ix_experiment_observations_run_observed", table_name="experiment_observations")
    op.drop_table("experiment_observations")
    op.drop_index("ix_experiment_runs_status_created", table_name="experiment_runs")
    op.drop_index("ix_experiment_runs_scenario_created", table_name="experiment_runs")
    op.drop_table("experiment_runs")
