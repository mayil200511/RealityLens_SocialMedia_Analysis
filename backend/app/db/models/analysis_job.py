"""Persisted analysis request and lifecycle state."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, JSON, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class AnalysisJob(Base):
    __tablename__ = "analysis_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'awaiting_execution')",
            name="ck_analysis_jobs_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    lease_token: Mapped[str | None] = mapped_column(String(36))
    query: Mapped[str] = mapped_column(String(2000), nullable=False)
    confirmed_query: Mapped[str | None] = mapped_column(String(2000))
    source_config: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    technique_config: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    # Full, canonical configuration reviewed by the user before Start Analysis.
    # Nullable to preserve compatibility with jobs created before Stage 6.2.
    configuration_snapshot: Mapped[dict | None] = mapped_column(JSON)
    error_summary: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User"] = relationship(back_populates="jobs")
    result: Mapped["AnalysisResult | None"] = relationship(back_populates="job", uselist=False)
