"""Background worker lifecycle, retry, recovery, and shutdown tests."""

from datetime import datetime, timedelta, timezone
from threading import Event
from time import monotonic
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from auth_test_support import attach_auth_session
from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_result import AnalysisResult
from app.db.models.user import User
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.schemas.analysis_results import AnalysisJobResult, PersistedAnalysisSummary
from app.collections.contracts import CollectionSource
from app.worker.service import AnalysisWorker


def test_worker_rechecks_youtube_approval_before_persisting_aggregates(auth_context):
    result = AnalysisJobResult(analysis_summaries=[PersistedAnalysisSummary(
        source=CollectionSource.YOUTUBE,
        analysis="youtube_sentiment",
        subject_index=0,
        sample_count=1,
        positive_count=1,
        neutral_count=0,
        negative_count=0,
    )])
    worker = AnalysisWorker(None, auth_context["settings"])
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        worker._verify_youtube_result_persistence(result)


class AlwaysFailProcessor:
    def process(self, job) -> dict:
        raise RuntimeError("private traceback and credential detail")


def test_claimed_job_passes_canonical_snapshot_to_processor(auth_context: dict, caplog) -> None:
    job_id, _ = create_pending_job(auth_context)
    snapshot = {
        "configuration_version": 1,
        "interpretation": {"original_query": "reviewed query"},
        "sources": {"youtube_required": True, "news_rss_required": True},
        "youtube_sampling": {
            "max_relevant_videos": 5,
            "comments_per_video": 100,
            "max_target_comments": 500,
        },
        "analyses": {"sentiment_enabled": True, "engagement_enabled": True},
    }
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        job.configuration_snapshot = snapshot
        session.commit()

    class SnapshotProcessor:
        received = None

        def process(self, job):
            self.received = job.configuration_snapshot
            return {"simulated": True}

    processor = SnapshotProcessor()
    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"], processor)
    with caplog.at_level("INFO", logger="app.worker.service"):
        assert worker.process_one()
    assert processor.received == snapshot
    assert "analysis_stage_timing stage=worker.queue_wait duration_ms=" in caplog.text
    assert "analysis_stage_timing stage=worker.persist duration_ms=" in caplog.text


def test_repository_refuses_to_persist_raw_external_text(auth_context: dict) -> None:
    job_id, _ = create_pending_job(auth_context)
    with auth_context["sessions"]() as session:
        claim = AnalysisJobRepository(session).claim_next()
        assert claim is not None and claim.id == job_id
        repository = AnalysisJobRepository(session)
        with pytest.raises(ValidationError):
            repository.complete(
                job_id,
                claim.lease_token,
                auth_context["settings"].analysis_job_stale_after_seconds,
                {"raw_comments": ["raw comment body"]},
            )

    with auth_context["sessions"]() as session:
        assert session.scalar(
            select(AnalysisResult).where(AnalysisResult.job_id == job_id)
        ) is None


def create_pending_job(context: dict) -> tuple[UUID, dict[str, str]]:
    with context["sessions"]() as session:
        user = User(
            name="Worker User",
            email="worker@example.com",
            password_hash="unused-test-hash",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        user_id = user.id
        job = AnalysisJob(user_id=user_id, query="worker query", status="pending")
        session.add(job)
        session.flush()
        token = attach_auth_session(session, context["settings"], user_id)
        session.commit()
        job_id = job.id
    return job_id, {"Authorization": f"Bearer {token}"}


def test_worker_failure_retries_then_stops_at_configured_limit(auth_context: dict, caplog) -> None:
    job_id, headers = create_pending_job(auth_context)
    worker = AnalysisWorker(
        auth_context["sessions"], auth_context["settings"], AlwaysFailProcessor()
    )

    with caplog.at_level("ERROR", logger="app.worker.service"):
        assert worker.process_one() is True
    assert "exception_type=RuntimeError" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "private traceback and credential detail" not in caplog.text
    assert "[message redacted]" in caplog.text
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == "pending"
        assert job.attempt_count == 1
        assert job.completed_at is None
        assert job.error_summary == "Processing attempt failed; retry scheduled."
        assert session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id)) is None

    assert worker.process_one() is True
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == "failed"
        assert job.attempt_count == 2
        assert job.completed_at is not None
        assert job.error_summary == "Processing failed after reaching the retry limit."
        assert "private traceback" not in job.error_summary

    response = auth_context["client"].get(
        f"/api/v1/analyses/{job_id}", headers=headers
    )
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "failed"
    assert "private traceback" not in response.text
    assert auth_context["client"].get(
        f"/api/v1/analyses/{job_id}/result", headers=headers
    ).status_code == 409

    assert worker.process_one() is False


def test_worker_recovers_interrupted_job_and_completes_at_most_once(auth_context: dict) -> None:
    job_id, _ = create_pending_job(auth_context)
    with auth_context["sessions"]() as session:
        claim = AnalysisJobRepository(session).claim_next()
        assert claim is not None
        job = session.get(AnalysisJob, job_id)
        job.started_at = datetime.now(timezone.utc) - timedelta(seconds=600)
        job.heartbeat_at = job.started_at
        session.commit()

    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"])
    assert worker.process_one() is True
    assert worker.process_one() is False
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        results = list(
            session.scalars(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        )
        assert job.status == "completed"
        assert job.attempt_count == 2
        assert len(results) == 1


def test_worker_marks_interrupted_job_failed_at_retry_limit(auth_context: dict) -> None:
    job_id, _ = create_pending_job(auth_context)
    with auth_context["sessions"]() as session:
        claim = AnalysisJobRepository(session).claim_next()
        assert claim is not None
        claim = AnalysisJobRepository(session).claim_next()
        # The job remains running on its first claim; a second claim should not steal it.
        assert claim is None
        job = session.get(AnalysisJob, job_id)
        job.attempt_count = auth_context["settings"].analysis_job_max_attempts
        job.started_at = datetime.now(timezone.utc) - timedelta(seconds=600)
        job.heartbeat_at = job.started_at
        session.commit()

    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"])
    assert worker.process_one() is False
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == "failed"
        assert job.completed_at is not None


def test_claim_creates_lease_and_heartbeat_can_refresh(auth_context: dict) -> None:
    job_id, _ = create_pending_job(auth_context)
    claimed_at = datetime.now(timezone.utc)
    with auth_context["sessions"]() as session:
        claimed = AnalysisJobRepository(session).claim_next(now=claimed_at)
        assert claimed is not None
        assert claimed.lease_token
        job = session.get(AnalysisJob, job_id)
        assert job.heartbeat_at.replace(tzinfo=timezone.utc) == claimed_at
        assert job.lease_token == claimed.lease_token

    renewed_at = claimed_at + timedelta(seconds=10)
    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).heartbeat(
            job_id, claimed.lease_token, 300, now=renewed_at
        )
        job = session.get(AnalysisJob, job_id)
        assert job.heartbeat_at.replace(tzinfo=timezone.utc) == renewed_at


def test_recent_heartbeat_is_not_reclaimed_and_expired_lease_is_fenced(auth_context: dict) -> None:
    job_id, _ = create_pending_job(auth_context)
    now = datetime.now(timezone.utc)
    with auth_context["sessions"]() as session:
        old_claim = AnalysisJobRepository(session).claim_next(now=now - timedelta(seconds=20))
        assert old_claim is not None
        assert AnalysisJobRepository(session).recover_stale(2, 300, now=now) == 0
        job = session.get(AnalysisJob, job_id)
        job.heartbeat_at = now - timedelta(seconds=301)
        session.commit()
        assert AnalysisJobRepository(session).recover_stale(2, 300, now=now) == 1
        job = session.get(AnalysisJob, job_id)
        assert job.status == "pending"
        assert job.lease_token is None

    with auth_context["sessions"]() as session:
        new_claim = AnalysisJobRepository(session).claim_next(now=now)
        assert new_claim is not None
        assert new_claim.lease_token != old_claim.lease_token

    with auth_context["sessions"]() as session:
        repo = AnalysisJobRepository(session)
        assert not repo.complete(job_id, old_claim.lease_token, 300, {"simulated": True}, now=now)
        assert not repo.record_failure(job_id, old_claim.lease_token, 2, 300, now=now)
        assert not repo.heartbeat(job_id, old_claim.lease_token, 300, now=now)
        job = session.get(AnalysisJob, job_id)
        assert job.status == "running"
        assert job.lease_token == new_claim.lease_token
        assert repo.complete(job_id, new_claim.lease_token, 300, {"simulated": True}, now=now)
        assert job.status == "completed"


def test_worker_renews_heartbeat_during_processing(auth_context: dict) -> None:
    from threading import Thread
    from time import monotonic, sleep

    from pydantic import SecretStr

    from app.core.config import Settings

    job_id, _ = create_pending_job(auth_context)
    settings = Settings(
        _env_file=None,
        auth_secret_key=SecretStr("S9!wQ2#zK7@pL4$vN8^cR1&xM6*eT3_a"),
        app_env="testing",
        email_backend="memory",
        analysis_job_stale_after_seconds=2,
        analysis_job_heartbeat_interval_seconds=0.05,
    )
    started = Event()
    release = Event()

    class BlockingProcessor:
        def process(self, job) -> dict:
            started.set()
            assert release.wait(3)
            return {"simulated": True}

    worker = AnalysisWorker(auth_context["sessions"], settings, BlockingProcessor())
    thread = Thread(target=worker.process_one)
    thread.start()
    assert started.wait(1)
    with auth_context["sessions"]() as session:
        first_heartbeat = session.get(AnalysisJob, job_id).heartbeat_at
    deadline = monotonic() + 1
    while monotonic() < deadline:
        sleep(0.02)
        with auth_context["sessions"]() as session:
            latest = session.get(AnalysisJob, job_id).heartbeat_at
        if latest and first_heartbeat and latest > first_heartbeat:
            break
    assert latest > first_heartbeat
    release.set()
    thread.join(2)
    assert not thread.is_alive()
    with auth_context["sessions"]() as session:
        assert session.get(AnalysisJob, job_id).status == "completed"


def test_worker_stops_gracefully_when_shutdown_is_requested(auth_context: dict) -> None:
    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"])
    stop_event = Event()
    calls = 0

    def process_and_stop() -> bool:
        nonlocal calls
        calls += 1
        stop_event.set()
        return True

    worker.process_one = process_and_stop  # type: ignore[method-assign]
    worker.run_forever(stop_event)
    assert calls == 1


def test_blocked_heartbeat_does_not_block_worker_shutdown(auth_context: dict, monkeypatch) -> None:
    job_id, _ = create_pending_job(auth_context)
    settings = auth_context["settings"].model_copy(
        update={
            "analysis_job_heartbeat_interval_seconds": 0.01,
            "analysis_job_heartbeat_shutdown_timeout_seconds": 0.05,
        }
    )
    entered = Event()
    release = Event()
    finished = Event()

    def blocked_heartbeat(self, *args, **kwargs):
        entered.set()
        try:
            release.wait(3)
            return True
        finally:
            finished.set()

    class WaitForHeartbeat:
        def process(self, job) -> dict:
            assert entered.wait(1)
            return {"simulated": True}

    monkeypatch.setattr(AnalysisJobRepository, "heartbeat", blocked_heartbeat)
    worker = AnalysisWorker(auth_context["sessions"], settings, WaitForHeartbeat())
    start = monotonic()
    try:
        assert worker.process_one()
        elapsed = monotonic() - start
        assert elapsed < 0.5
        with auth_context["sessions"]() as session:
            job = session.get(AnalysisJob, job_id)
            assert job.status == "running"
            assert session.scalar(
                select(AnalysisResult).where(AnalysisResult.job_id == job_id)
            ) is None
    finally:
        release.set()
    assert finished.wait(1)


def test_heartbeat_exception_prevents_finalization(auth_context: dict, monkeypatch) -> None:
    job_id, _ = create_pending_job(auth_context)
    settings = auth_context["settings"].model_copy(
        update={"analysis_job_heartbeat_interval_seconds": 0.01}
    )
    failed = Event()

    def failing_heartbeat(self, *args, **kwargs):
        job = self.db.get(AnalysisJob, job_id)
        job.heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=600)
        self.db.commit()
        failed.set()
        raise RuntimeError("database unavailable")

    class WaitForFailure:
        def process(self, job) -> dict:
            assert failed.wait(1)
            return {"simulated": True}

    monkeypatch.setattr(AnalysisJobRepository, "heartbeat", failing_heartbeat)
    worker = AnalysisWorker(auth_context["sessions"], settings, WaitForFailure())
    assert worker.process_one()
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == "running"
        assert session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id)) is None


@pytest.mark.parametrize("processor_fails", [False, True])
def test_explicit_lease_loss_prevents_completion_and_failure(
    auth_context: dict, monkeypatch, processor_fails: bool
) -> None:
    job_id, _ = create_pending_job(auth_context)
    settings = auth_context["settings"].model_copy(
        update={"analysis_job_heartbeat_interval_seconds": 0.01}
    )
    lost = Event()
    completion_calls = []
    failure_calls = []

    def lease_expired(self, *args, **kwargs):
        lost.set()
        return False

    def record_completion(self, *args, **kwargs):
        completion_calls.append(True)
        return True

    def record_failure(self, *args, **kwargs):
        failure_calls.append(True)
        return True

    class Processor:
        def process(self, job) -> dict:
            assert lost.wait(1)
            assert job.lease_lost is not None and job.lease_lost.is_set()
            if processor_fails:
                raise RuntimeError("lost lease")
            return {"simulated": True}

    monkeypatch.setattr(AnalysisJobRepository, "heartbeat", lease_expired)
    monkeypatch.setattr(AnalysisJobRepository, "complete", record_completion)
    monkeypatch.setattr(AnalysisJobRepository, "record_failure", record_failure)
    worker = AnalysisWorker(auth_context["sessions"], settings, Processor())
    assert worker.process_one()
    assert completion_calls == []
    assert failure_calls == []
    with auth_context["sessions"]() as session:
        assert session.get(AnalysisJob, job_id).status == "running"
