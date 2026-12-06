"""Shared atomic daily API quota reservations and per-job comment page limits."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import case, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from app.db.models.youtube_quota_usage import YouTubeQuotaUsage

PACIFIC = ZoneInfo("America/Los_Angeles")


class YouTubeQuotaBudgetUnavailable(RuntimeError):
    """The shared budget could not be consulted; callers must fail closed."""


class YouTubeQuotaBudget(Protocol):
    def reserve(self, project_id: str, bucket: str, units: int, limit: int,
                *, now: datetime | None = None) -> bool: ...

    def mark_exhausted(self, project_id: str, bucket: str, limit: int,
                       *, now: datetime | None = None) -> None: ...

    def reserve_comment_page(self, project_id: str, daily_limit: int, *, job_id: str,
                             video_ordinal: int, per_job_limit: int,
                             per_video_limit: int) -> str: ...


class DatabaseYouTubeQuotaBudget:
    """Use one atomic SQL upsert for every reservation across all workers.

    The caller's database must have the ``youtube_quota_usage`` migration
    applied. Unsupported dialects and database errors fail closed.
    """

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    @staticmethod
    def _day(now: datetime | None) :
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("Quota clock must be timezone-aware.")
        return current.astimezone(PACIFIC).date()

    def reserve(self, project_id: str, bucket: str, units: int, limit: int,
                *, now: datetime | None = None) -> bool:
        if not project_id or bucket not in {"search", "other"} or units < 1 or limit < 0:
            raise YouTubeQuotaBudgetUnavailable("Invalid quota reservation configuration.")
        if units > limit:
            return False
        day = self._day(now)
        with self._sessions() as session:
            try:
                dialect = session.get_bind().dialect.name
                insert = pg_insert if dialect == "postgresql" else sqlite_insert if dialect == "sqlite" else None
                if insert is None:
                    raise YouTubeQuotaBudgetUnavailable("Atomic quota reservations are unsupported for this database.")
                table = YouTubeQuotaUsage.__table__
                statement = insert(table).values(
                    project_id=project_id, quota_day=day, bucket=bucket,
                    used=units,
                ).on_conflict_do_update(
                    index_elements=[table.c.project_id, table.c.quota_day, table.c.bucket],
                    set_={"used": table.c.used + units, "updated_at": func.now()},
                    where=table.c.used + units <= limit,
                ).returning(table.c.used)
                reserved = session.execute(statement).scalar_one_or_none()
                session.commit()
                return reserved is not None
            except YouTubeQuotaBudgetUnavailable:
                session.rollback()
                raise
            except Exception as exc:
                session.rollback()
                raise YouTubeQuotaBudgetUnavailable("Shared quota reservation failed.") from exc

    @staticmethod
    def _upsert_counter(session, project_id, day, bucket, units, limit):
        dialect = session.get_bind().dialect.name
        insert = pg_insert if dialect == "postgresql" else sqlite_insert if dialect == "sqlite" else None
        if insert is None:
            raise YouTubeQuotaBudgetUnavailable("Atomic quota reservations are unsupported for this database.")
        table = YouTubeQuotaUsage.__table__
        statement = insert(table).values(
            project_id=project_id, quota_day=day, bucket=bucket, used=units,
        ).on_conflict_do_update(
            index_elements=[table.c.project_id, table.c.quota_day, table.c.bucket],
            set_={"used": table.c.used + units, "updated_at": func.now()},
            where=table.c.used + units <= limit,
        ).returning(table.c.used)
        return session.execute(statement).scalar_one_or_none() is not None

    def reserve_comment_page(self, project_id: str, daily_limit: int, *, job_id: str,
                             video_ordinal: int, per_job_limit: int,
                             per_video_limit: int) -> str:
        """Reserve daily quota and both page counters in one transaction.

        Page counter bucket identifiers contain only a job UUID and a stable
        selection ordinal; raw YouTube video IDs are never persisted.
        """
        if (not project_id or not job_id or video_ordinal < 0 or daily_limit < 0
                or per_job_limit < 1 or per_video_limit < 1):
            raise YouTubeQuotaBudgetUnavailable("Invalid comment page reservation.")
        day = self._day(None)
        job_bucket = f"job:{job_id}"
        video_bucket = f"video:{job_id}:{video_ordinal}"
        if len(job_bucket) > 160 or len(video_bucket) > 160:
            raise YouTubeQuotaBudgetUnavailable("Comment page budget key is too long.")
        with self._sessions() as session:
            try:
                if not self._upsert_counter(session, project_id, day, "other", 1, daily_limit):
                    session.rollback()
                    return "quota_exhausted"
                # Job counters use a fixed partition so a retry spanning the
                # Pacific quota reset cannot regain its page allowance.
                durable_partition = date(1970, 1, 1)
                if not self._upsert_counter(session, project_id, durable_partition, job_bucket, 1, per_job_limit):
                    session.rollback()
                    return "job_page_limit"
                if not self._upsert_counter(session, project_id, durable_partition, video_bucket, 1, per_video_limit):
                    session.rollback()
                    return "video_page_limit"
                session.commit()
                return "reserved"
            except YouTubeQuotaBudgetUnavailable:
                session.rollback()
                raise
            except Exception as exc:
                session.rollback()
                raise YouTubeQuotaBudgetUnavailable("Comment page reservation failed.") from exc

    def mark_exhausted(self, project_id: str, bucket: str, limit: int,
                       *, now: datetime | None = None) -> None:
        """Remember a remote quota exhaustion so other workers stop trying."""
        if not project_id or bucket not in {"search", "other"} or limit < 0:
            raise YouTubeQuotaBudgetUnavailable("Invalid quota exhaustion marker.")
        day = self._day(now)
        with self._sessions() as session:
            try:
                dialect = session.get_bind().dialect.name
                insert = pg_insert if dialect == "postgresql" else sqlite_insert if dialect == "sqlite" else None
                if insert is None:
                    raise YouTubeQuotaBudgetUnavailable("Atomic quota reservations are unsupported for this database.")
                table = YouTubeQuotaUsage.__table__
                statement = insert(table).values(
                    project_id=project_id, quota_day=day, bucket=bucket, used=limit,
                ).on_conflict_do_update(
                    index_elements=[table.c.project_id, table.c.quota_day, table.c.bucket],
                    set_={
                        "used": case((table.c.used >= limit, table.c.used), else_=limit),
                        "updated_at": func.now(),
                    },
                )
                session.execute(statement)
                session.commit()
            except YouTubeQuotaBudgetUnavailable:
                session.rollback()
                raise
            except Exception as exc:
                session.rollback()
                raise YouTubeQuotaBudgetUnavailable("Could not record exhausted quota.") from exc


class FailClosedYouTubeQuotaBudget:
    """Safe default for collectors constructed outside the configured worker."""

    def reserve(self, project_id: str, bucket: str, units: int, limit: int,
                *, now: datetime | None = None) -> bool:
        del project_id, bucket, units, limit, now
        raise YouTubeQuotaBudgetUnavailable("No shared YouTube quota budget is configured.")

    def mark_exhausted(self, project_id: str, bucket: str, limit: int,
                       *, now: datetime | None = None) -> None:
        del project_id, bucket, limit, now

    def reserve_comment_page(self, project_id: str, daily_limit: int, *, job_id: str,
                             video_ordinal: int, per_job_limit: int,
                             per_video_limit: int) -> str:
        del project_id, daily_limit, job_id, video_ordinal, per_job_limit, per_video_limit
        raise YouTubeQuotaBudgetUnavailable("No shared YouTube quota budget is configured.")


@dataclass
class YouTubeCommentPageBudget:
    """Count actual commentThreads request attempts for one analysis job."""

    per_video_limit: int
    per_job_limit: int
    job_id: str | None = None
    job_requests: int = 0
    video_requests: dict[str, int] = field(default_factory=dict)
    video_ordinals: dict[str, int] = field(default_factory=dict)
    durable_job_exhausted: bool = False

    def register_videos(self, video_ids: list[str]) -> None:
        for ordinal, video_id in enumerate(video_ids):
            self.video_ordinals.setdefault(video_id, ordinal)

    def ordinal(self, video_id: str) -> int:
        return self.video_ordinals.get(video_id, 0)

    def can_consume(self, video_id: str) -> bool:
        return (
            self.job_requests < self.per_job_limit
            and self.video_requests.get(video_id, 0) < self.per_video_limit
        )

    def consume(self, video_id: str) -> None:
        self.job_requests += 1
        self.video_requests[video_id] = self.video_requests.get(video_id, 0) + 1

    def job_exhausted(self) -> bool:
        return self.durable_job_exhausted or self.job_requests >= self.per_job_limit

    def mark_exhausted(self, video_id: str, scope: str) -> None:
        if scope == "job_page_limit":
            self.durable_job_exhausted = True
        elif scope == "video_page_limit":
            self.video_requests[video_id] = max(
                self.video_requests.get(video_id, 0), self.per_video_limit
            )

    def video_exhausted(self, video_id: str) -> bool:
        return self.video_requests.get(video_id, 0) >= self.per_video_limit
