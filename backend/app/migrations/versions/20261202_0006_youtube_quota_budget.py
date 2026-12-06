"""Add shared atomic daily YouTube API quota accounting.

Revision ID: 20261202_0006
Revises: 20261201_0005
Create Date: 2026-12-02
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.migrations.ownership import require_database_schema_ownership
from app.migrations.safety import MigrationSafetyError

revision: str = "20261202_0006"
down_revision: Union[str, None] = "20261201_0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    if "youtube_quota_usage" in sa.inspect(bind).get_table_names():
        raise MigrationSafetyError(
            "Migration refused because youtube_quota_usage already exists."
        )
    op.create_table(
        "youtube_quota_usage",
        sa.Column("project_id", sa.String(length=200), nullable=False),
        sa.Column("quota_day", sa.Date(), nullable=False),
        sa.Column("bucket", sa.String(length=160), nullable=False),
        sa.Column("used", sa.Integer(), server_default="0", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("project_id", "quota_day", "bucket", name="pk_youtube_quota_usage"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    try:
        rows = bind.execute(sa.text("SELECT COUNT(*) FROM youtube_quota_usage")).scalar_one()
    except Exception as exc:
        raise MigrationSafetyError("Could not verify whether quota usage would be lost.") from exc
    if rows:
        raise MigrationSafetyError("Migration downgrade refused while quota usage rows exist.")
    op.drop_table("youtube_quota_usage")
