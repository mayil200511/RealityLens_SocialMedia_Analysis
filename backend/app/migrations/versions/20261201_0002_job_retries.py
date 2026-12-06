"""Add durable worker attempt tracking and constrain job lifecycle states.

Revision ID: 20261201_0002
Revises: 20261201_0001
Create Date: 2026-12-01
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.migrations.ownership import require_database_schema_ownership

revision: str = "20261201_0002"
down_revision: Union[str, None] = "20261201_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    require_database_schema_ownership(op.get_bind())
    # Stage 3 used "queued". Normalize existing jobs before adding the new
    # lifecycle constraint so an upgrade preserves them as pending work.
    op.execute("UPDATE analysis_jobs SET status = 'pending' WHERE status = 'queued'")
    op.add_column(
        "analysis_jobs",
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_check_constraint(
        "ck_analysis_jobs_status",
        "analysis_jobs",
        "status IN ('pending', 'running', 'completed', 'failed')",
    )


def downgrade() -> None:
    require_database_schema_ownership(op.get_bind())
    op.drop_constraint("ck_analysis_jobs_status", "analysis_jobs", type_="check")
    op.execute("UPDATE analysis_jobs SET status = 'queued' WHERE status = 'pending'")
    op.drop_column("analysis_jobs", "attempt_count")
