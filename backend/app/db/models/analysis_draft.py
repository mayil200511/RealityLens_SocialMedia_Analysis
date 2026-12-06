"""Owner-scoped, short-lived analysis configuration awaiting confirmation."""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def draft_expiry(context) -> datetime:
    """Default expiry to fifteen minutes after the row's creation timestamp."""
    parameters = context.get_current_parameters()
    created_at = parameters.get("created_at") or utc_now()
    return created_at + timedelta(minutes=15)


class AnalysisDraft(Base):
    __tablename__ = "analysis_drafts"
    __table_args__ = (
        CheckConstraint("draft_revision >= 1", name="ck_analysis_drafts_revision"),
        CheckConstraint("expires_at > created_at", name="ck_analysis_drafts_expiry"),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="ck_analysis_drafts_consumed_at",
        ),
        Index("ix_analysis_drafts_owner_expiry", "user_id", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    original_query: Mapped[str] = mapped_column(String(2000), nullable=False)
    confirmed_interpretation_snapshot: Mapped[dict] = mapped_column(
        JSON, nullable=False
    )
    configuration_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    interpretation_version: Mapped[str] = mapped_column(String(32), nullable=False)
    draft_revision: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=draft_expiry, nullable=False
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User"] = relationship(back_populates="analysis_drafts")
