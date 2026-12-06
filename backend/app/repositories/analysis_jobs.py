"""Database operations for user-owned analysis jobs and worker claims."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID
from uuid import uuid4
from threading import Event

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_result import AnalysisResult
from app.schemas.analysis_results import AnalysisJobResult


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ClaimedJob:
    id: UUID
    user_id: UUID
    query: str
    confirmed_query: str | None
    source_config: dict
    technique_config: dict
    configuration_snapshot: dict | None
    attempt_count: int
    lease_token: str
    lease_lost: Event | None = None
    queue_wait_ms: float | None = None


class AnalysisJobRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create(
        self,
        user_id: UUID,
        query: str,
        confirmed_query: str | None,
        source_config: dict,
        technique_config: dict,
    ) -> AnalysisJob:
        job = AnalysisJob(
            user_id=user_id,
            query=query,
            confirmed_query=confirmed_query,
            source_config=source_config,
            technique_config=technique_config,
            status="pending",
            attempt_count=0,
        )
        self.db.add(job)
        self.db.commit()
        self.db.refresh(job)
        return job

    def create_pending_from_draft(
        self,
        *,
        user_id: UUID,
        query: str,
        configuration_snapshot: dict,
    ) -> AnalysisJob:
        """Queue a started draft atomically; caller owns the transaction."""
        sources = configuration_snapshot["sources"]
        sampling = configuration_snapshot["youtube_sampling"]
        analyses = configuration_snapshot["analyses"]
        optional_compatibility_names = {
            "topic_analysis": "topic_identification",
            "aspect_based_sentiment": "aspect_based_sentiment",
            "trend_analysis": "trend_analysis",
            "multilingual_sentiment_analysis": "multilingual_sentiment_analysis",
        }
        job = AnalysisJob(
            user_id=user_id,
            query=query,
            confirmed_query=query,
            status="pending",
            attempt_count=0,
            configuration_snapshot=configuration_snapshot,
            # Compatibility projections for existing job history consumers.
            source_config={
                "selected_sources": ["youtube", "news_rss"],
                "youtube_sampling": sampling,
                "wikipedia_background_context": sources["wikipedia_background_context"],
            },
            technique_config={
                "sentiment_enabled": analyses["sentiment_enabled"],
                "engagement_enabled": analyses["engagement_enabled"],
                "selected_optional_techniques": [
                    optional_compatibility_names[name]
                    for name in analyses["optional_analyses"]
                ],
            },
        )
        self.db.add(job)
        self.db.flush()
        return job

    def get_for_user(self, job_id: UUID, user_id: UUID) -> AnalysisJob | None:
        return self.db.scalar(
            select(AnalysisJob).where(
                AnalysisJob.id == job_id,
                AnalysisJob.user_id == user_id,
            )
        )

    def list_for_user(self, user_id: UUID, limit: int, offset: int) -> list[AnalysisJob]:
        return list(
            self.db.scalars(
                select(AnalysisJob)
                .where(AnalysisJob.user_id == user_id)
                .order_by(AnalysisJob.created_at.desc(), AnalysisJob.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )

    def get_result_for_user(self, job_id: UUID, user_id: UUID) -> AnalysisResult | None:
        return self.db.scalar(
            select(AnalysisResult)
            .join(AnalysisJob, AnalysisJob.id == AnalysisResult.job_id)
            .where(AnalysisResult.job_id == job_id, AnalysisJob.user_id == user_id)
        )

    def claim_next(self, now: datetime | None = None) -> ClaimedJob | None:
        job = self.db.scalar(
            select(AnalysisJob)
            .where(AnalysisJob.status.in_(("pending", "awaiting_execution")))
            .order_by(AnalysisJob.created_at, AnalysisJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None

        job.status = "running"
        claimed_at = now or utc_now()
        created_at = job.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        queue_wait_ms = max(0.0, (claimed_at - created_at).total_seconds() * 1000)
        job.started_at = claimed_at
        job.heartbeat_at = claimed_at
        job.lease_token = str(uuid4())
        job.completed_at = None
        job.error_summary = None
        job.attempt_count += 1
        claimed = ClaimedJob(
            id=job.id,
            user_id=job.user_id,
            query=job.query,
            confirmed_query=job.confirmed_query,
            source_config=dict(job.source_config or {}),
            technique_config=dict(job.technique_config or {}),
            configuration_snapshot=(
                dict(job.configuration_snapshot)
                if job.configuration_snapshot is not None
                else None
            ),
            attempt_count=job.attempt_count,
            lease_token=job.lease_token,
            queue_wait_ms=queue_wait_ms,
        )
        self.db.commit()
        return claimed

    def recover_stale(
        self,
        max_attempts: int,
        stale_after_seconds: int,
        now: datetime | None = None,
    ) -> int:
        current_time = now or utc_now()
        cutoff = current_time - timedelta(seconds=stale_after_seconds)
        last_heartbeat = func.coalesce(AnalysisJob.heartbeat_at, AnalysisJob.started_at)
        stale_jobs = list(
            self.db.scalars(
                select(AnalysisJob)
                .where(
                    AnalysisJob.status == "running",
                    last_heartbeat < cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for job in stale_jobs:
            if job.attempt_count >= max_attempts:
                job.status = "failed"
                job.completed_at = current_time
                job.error_summary = "Processing stopped unexpectedly after the retry limit."
            else:
                job.status = "pending"
                job.started_at = None
                job.error_summary = "Previous processing attempt stopped; retry scheduled."
            job.heartbeat_at = None
            job.lease_token = None
        if stale_jobs:
            self.db.commit()
        return len(stale_jobs)

    def heartbeat(
        self,
        job_id: UUID,
        lease_token: str,
        stale_after_seconds: int,
        now: datetime | None = None,
    ) -> bool:
        current_time = now or utc_now()
        last_heartbeat = func.coalesce(AnalysisJob.heartbeat_at, AnalysisJob.started_at)
        result = self.db.execute(
            update(AnalysisJob)
            .where(
                AnalysisJob.id == job_id,
                AnalysisJob.status == "running",
                AnalysisJob.lease_token == lease_token,
                last_heartbeat >= current_time - timedelta(seconds=stale_after_seconds),
            )
            .values(heartbeat_at=current_time)
        )
        self.db.commit()
        return result.rowcount == 1

    def complete(
        self,
        job_id: UUID,
        lease_token: str,
        stale_after_seconds: int,
        result_data: dict,
        now: datetime | None = None,
    ) -> bool:
        # Defense in depth: callers cannot persist undeclared source text fields.
        result_data = AnalysisJobResult.model_validate(result_data).model_dump(mode="json")
        current_time = now or utc_now()
        last_heartbeat = func.coalesce(AnalysisJob.heartbeat_at, AnalysisJob.started_at)
        job = self.db.scalar(
            select(AnalysisJob)
            .where(
                AnalysisJob.id == job_id,
                AnalysisJob.status == "running",
                AnalysisJob.lease_token == lease_token,
                last_heartbeat >= current_time - timedelta(seconds=stale_after_seconds),
            )
            .with_for_update()
        )
        if job is None:
            self.db.rollback()
            return False

        result = self.db.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        if result is None:
            result = AnalysisResult(job_id=job_id, result_json=result_data)
            self.db.add(result)
        job.status = "completed"
        job.completed_at = current_time
        job.error_summary = None
        job.lease_token = None
        job.heartbeat_at = None
        self.db.commit()
        return True

    def record_failure(
        self,
        job_id: UUID,
        lease_token: str,
        max_attempts: int,
        stale_after_seconds: int,
        now: datetime | None = None,
    ) -> bool:
        current_time = now or utc_now()
        last_heartbeat = func.coalesce(AnalysisJob.heartbeat_at, AnalysisJob.started_at)
        job = self.db.scalar(
            select(AnalysisJob)
            .where(
                AnalysisJob.id == job_id,
                AnalysisJob.status == "running",
                AnalysisJob.lease_token == lease_token,
                last_heartbeat >= current_time - timedelta(seconds=stale_after_seconds),
            )
            .with_for_update()
        )
        if job is None:
            self.db.rollback()
            return False

        if job.attempt_count < max_attempts:
            job.status = "pending"
            job.started_at = None
            job.completed_at = None
            job.error_summary = "Processing attempt failed; retry scheduled."
        else:
            job.status = "failed"
            job.completed_at = current_time
            job.error_summary = "Processing failed after reaching the retry limit."
        job.heartbeat_at = None
        job.lease_token = None
        self.db.commit()
        return True
