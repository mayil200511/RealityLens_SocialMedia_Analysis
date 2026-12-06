from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.collections.youtube_quota import DatabaseYouTubeQuotaBudget
from app.db.models.youtube_quota_usage import YouTubeQuotaUsage


def quota_db(tmp_path: Path):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'youtube-quota.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 20},
    )

    @event.listens_for(engine, "connect")
    def set_busy_timeout(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20000")
        cursor.close()

    YouTubeQuotaUsage.__table__.create(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def test_daily_limits_are_separate_and_reset_at_midnight_pacific(tmp_path):
    engine, sessions = quota_db(tmp_path)
    budget = DatabaseYouTubeQuotaBudget(sessions)
    before_reset = datetime(2026, 12, 2, 7, 59, tzinfo=timezone.utc)
    after_reset = datetime(2026, 12, 2, 8, 1, tzinfo=timezone.utc)
    assert budget.reserve("project-a", "search", 1, 1, now=before_reset)
    assert not budget.reserve("project-a", "search", 1, 1, now=before_reset)
    assert budget.reserve("project-a", "other", 1, 2, now=before_reset)
    assert budget.reserve("project-a", "search", 1, 1, now=after_reset)
    assert budget.reserve("project-b", "search", 1, 1, now=before_reset)
    engine.dispose()


def test_concurrent_reservations_never_exceed_shared_limit(tmp_path):
    engine, sessions = quota_db(tmp_path)
    budget = DatabaseYouTubeQuotaBudget(sessions)
    barrier = Barrier(24)

    def reserve(_index):
        barrier.wait()
        return budget.reserve("shared-project", "search", 1, 7)

    with ThreadPoolExecutor(max_workers=24) as executor:
        outcomes = list(executor.map(reserve, range(24)))
    assert sum(outcomes) == 7
    with sessions() as session:
        row = session.scalar(select(YouTubeQuotaUsage).where(
            YouTubeQuotaUsage.project_id == "shared-project",
            YouTubeQuotaUsage.bucket == "search",
        ))
        assert row.used == 7
    engine.dispose()


def test_remote_exhaustion_marks_shared_bucket_full(tmp_path):
    engine, sessions = quota_db(tmp_path)
    budget = DatabaseYouTubeQuotaBudget(sessions)
    budget.mark_exhausted("project-a", "other", 9)
    assert not budget.reserve("project-a", "other", 1, 9)
    engine.dispose()


def test_comment_page_reservations_enforce_durable_job_and_video_limits(tmp_path):
    engine, sessions = quota_db(tmp_path)
    budget = DatabaseYouTubeQuotaBudget(sessions)
    kwargs = dict(project_id="project-a", daily_limit=20, job_id="job-uuid",
                  per_job_limit=2, per_video_limit=1)
    assert budget.reserve_comment_page(**kwargs, video_ordinal=0) == "reserved"
    assert budget.reserve_comment_page(**kwargs, video_ordinal=0) == "video_page_limit"
    assert budget.reserve_comment_page(**kwargs, video_ordinal=1) == "reserved"
    assert budget.reserve_comment_page(**kwargs, video_ordinal=2) == "job_page_limit"
    with sessions() as session:
        rows = session.scalars(select(YouTubeQuotaUsage).where(
            YouTubeQuotaUsage.project_id == "project-a"
        )).all()
        # Failed page reservations roll back their daily quota reservation too.
        other = next(row for row in rows if row.bucket == "other")
        assert other.used == 2
    engine.dispose()
