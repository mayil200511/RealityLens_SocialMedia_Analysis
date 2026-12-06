"""Preserve the complete reviewed configuration on deferred analysis jobs.

Revision ID: 20261201_0005
Revises: 20261201_0004
Create Date: 2026-12-01
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.migrations.ownership import require_database_schema_ownership
from app.migrations.safety import MigrationSafetyError

revision: str = "20261201_0005"
down_revision: Union[str, None] = "20261201_0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    if "configuration_snapshot" in {
        column["name"] for column in sa.inspect(bind).get_columns("analysis_jobs")
    }:
        raise MigrationSafetyError(
            "Migration refused because analysis_jobs.configuration_snapshot already exists."
        )
    op.add_column(
        "analysis_jobs",
        sa.Column("configuration_snapshot", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    try:
        populated = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM analysis_jobs "
                "WHERE configuration_snapshot IS NOT NULL"
            )
        ).scalar_one()
    except Exception as exc:
        raise MigrationSafetyError(
            "Could not verify whether reviewed job configurations would be lost."
        ) from exc
    if populated:
        raise MigrationSafetyError(
            "Migration downgrade refused while jobs contain reviewed configuration snapshots."
        )
    op.drop_column("analysis_jobs", "configuration_snapshot")
