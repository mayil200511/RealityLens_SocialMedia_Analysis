"""Prepare durable analysis drafts and a worker-deferred job state.

Revision ID: 20261201_0004
Revises: 20261201_0003
Create Date: 2026-12-01
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.migrations.ownership import require_database_schema_ownership
from app.migrations.safety import MigrationSafetyError

revision: str = "20261201_0004"
down_revision: Union[str, None] = "20261201_0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _refuse_downgrade_with_data(bind: sa.Connection) -> None:
    """Keep drafts and deferred jobs intact rather than making them executable."""
    try:
        draft_count = bind.execute(
            sa.text("SELECT COUNT(*) FROM analysis_drafts")
        ).scalar_one()
        deferred_count = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM analysis_jobs "
                "WHERE status = 'awaiting_execution'"
            )
        ).scalar_one()
    except Exception as exc:
        raise MigrationSafetyError(
            "Could not verify that analysis drafts and deferred jobs are empty."
        ) from exc
    if draft_count or deferred_count:
        raise MigrationSafetyError(
            "Migration downgrade refused while analysis drafts or awaiting_execution jobs exist."
        )


def upgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    if "analysis_drafts" in sa.inspect(bind).get_table_names():
        raise MigrationSafetyError(
            "Migration refused because the analysis_drafts table already exists."
        )

    op.create_table(
        "analysis_drafts",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("original_query", sa.String(length=2000), nullable=False),
        sa.Column("confirmed_interpretation_snapshot", sa.JSON(), nullable=False),
        sa.Column("configuration_snapshot", sa.JSON(), nullable=False),
        sa.Column("interpretation_version", sa.String(length=32), nullable=False),
        sa.Column("draft_revision", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("draft_revision >= 1", name="ck_analysis_drafts_revision"),
        sa.CheckConstraint("expires_at > created_at", name="ck_analysis_drafts_expiry"),
        sa.CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="ck_analysis_drafts_consumed_at",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_analysis_drafts_owner_expiry",
        "analysis_drafts",
        ["user_id", "expires_at"],
    )
    op.drop_constraint("ck_analysis_jobs_status", "analysis_jobs", type_="check")
    op.create_check_constraint(
        "ck_analysis_jobs_status",
        "analysis_jobs",
        "status IN ('pending', 'running', 'completed', 'failed', 'awaiting_execution')",
    )


def downgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    _refuse_downgrade_with_data(bind)

    op.drop_constraint("ck_analysis_jobs_status", "analysis_jobs", type_="check")
    op.create_check_constraint(
        "ck_analysis_jobs_status",
        "analysis_jobs",
        "status IN ('pending', 'running', 'completed', 'failed')",
    )
    op.drop_index("ix_analysis_drafts_owner_expiry", table_name="analysis_drafts")
    op.drop_table("analysis_drafts")
