"""Add single-active auth sessions and login replacement challenges.

Revision ID: 20261204_0007
Revises: 20261202_0006
Create Date: 2026-12-04
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.migrations.ownership import require_database_schema_ownership
from app.migrations.safety import MigrationSafetyError

revision: str = "20261204_0007"
down_revision: Union[str, None] = "20261202_0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    existing = set(sa.inspect(bind).get_table_names())
    conflicts = existing & {"auth_sessions", "login_challenges"}
    if conflicts:
        raise MigrationSafetyError(
            "Migration refused because an authentication session table already exists."
        )

    op.create_table(
        "auth_sessions",
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("refresh_token_hash", sa.String(length=64), nullable=False),
        sa.Column("csrf_token_hash", sa.String(length=64), nullable=False),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", name="pk_auth_sessions"),
    )
    op.create_index("ix_auth_sessions_session_id", "auth_sessions", ["session_id"], unique=True)

    op.create_table(
        "login_challenges",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resend_available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("resend_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_login_challenges"),
    )
    op.create_index("ix_login_challenges_user_id", "login_challenges", ["user_id"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    require_database_schema_ownership(bind)
    for table in ("login_challenges", "auth_sessions"):
        try:
            rows = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
        except Exception as exc:
            raise MigrationSafetyError(
                "Could not verify whether authentication session data would be lost."
            ) from exc
        if rows:
            raise MigrationSafetyError(
                "Migration downgrade refused while authentication session data exists."
            )
    op.drop_index("ix_login_challenges_user_id", table_name="login_challenges")
    op.drop_table("login_challenges")
    op.drop_index("ix_auth_sessions_session_id", table_name="auth_sessions")
    op.drop_table("auth_sessions")
