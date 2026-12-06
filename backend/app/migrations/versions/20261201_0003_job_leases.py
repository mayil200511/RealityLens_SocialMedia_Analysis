"""Add heartbeat and fencing token fields for worker leases.

Revision ID: 20261201_0003
Revises: 20261201_0002
Create Date: 2026-12-01
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.migrations.ownership import require_database_schema_ownership

revision: str = "20261201_0003"
down_revision: Union[str, None] = "20261201_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    require_database_schema_ownership(op.get_bind())
    op.add_column(
        "analysis_jobs",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "analysis_jobs",
        sa.Column("lease_token", sa.String(length=36), nullable=True),
    )


def downgrade() -> None:
    require_database_schema_ownership(op.get_bind())
    op.drop_column("analysis_jobs", "lease_token")
    op.drop_column("analysis_jobs", "heartbeat_at")
