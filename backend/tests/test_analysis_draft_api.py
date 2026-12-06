"""Owner-scoped draft API tests using only isolated SQLite fixtures."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from auth_test_support import attach_auth_session
from app.collections.contracts import CollectionSource, SourceOutcome, SourceOutcomeStatus
from app.collections.youtube import YouTubeVideoMetadataCollector
from app.db.base import Base
from app.db.models.analysis_draft import AnalysisDraft
from app.db.models.analysis_job import AnalysisJob
from app.db.models.user import User
from app.db.models.user_settings import UserSettings
from app.repositories.analysis_drafts import AnalysisDraftRepository
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.worker.service import AnalysisWorker
from app.worker.processor import CollectionAnalysisProcessor
from app.services.analysis_drafts import AnalysisDraftService
from app.query_understanding.engine import INTERPRETATION_VERSION
import app.services.analysis_drafts as analysis_drafts_module


def make_user(context: dict, email: str) -> tuple[UUID, dict[str, str]]:
    with context["sessions"]() as session:
        user = User(
            name="Draft API User",
            email=email,
            password_hash="test-only",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, context["settings"], user.id)
        session.commit()
        user_id = user.id
    return user_id, {"Authorization": f"Bearer {token}"}


def interpretation() -> dict:
    return {
        "original_query": "Compare Samsung smartphones with Google Pixel camera quality",
        "intent": "comparison",
        "subjects": [
            {
                "name": "Samsung",
                "subject_type": "company_or_brand",
                "context": "smartphones",
                "aspects": [],
            },
            {
                "name": "Google Pixel",
                "subject_type": "product",
                "context": "camera quality",
                "aspects": ["camera quality"],
            },
        ],
        "comparison_relationships": [
            {
                "first_subject": "Samsung",
                "second_subject": "Google Pixel",
                "relationship": "compared_with",
            }
        ],
        "context": None,
        "aspects": [],
        "time_period": "2026",
        "interpretation_version": INTERPRETATION_VERSION,
    }


def full_configuration(**overrides) -> dict:
    value = {
        "interpretation": interpretation(),
        "sources": {
            "youtube_required": True,
            "news_rss_required": True,
            "wikipedia_background_context": False,
        },
        "youtube_sampling": {
            "max_relevant_videos": 5,
            "comments_per_video": 100,
            "max_target_comments": 500,
        },
        "analyses": {
            "sentiment_enabled": True,
            "engagement_enabled": True,
            "optional_analyses": [],
        },
    }
    value.update(overrides)
    return value


def create_draft(context: dict, headers: dict[str, str], **overrides) -> dict:
    response = context["client"].post(
        "/api/v1/analysis-drafts",
        headers=headers,
        json={"configuration": full_configuration(**overrides)},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def start_draft(context: dict, headers: dict[str, str], draft: dict, revision: int = 1):
    return context["client"].post(
        f"/api/v1/analysis-drafts/{draft['id']}/start",
        headers=headers,
        json={"expected_revision": revision},
    )


def test_start_requires_authentication_and_verified_user(auth_context: dict) -> None:
    assert auth_context["client"].post(
        "/api/v1/analysis-drafts/00000000-0000-0000-0000-000000000001/start",
        json={"expected_revision": 1},
    ).status_code == 401
    with auth_context["sessions"]() as session:
        user = User(
            name="Unverified Start User", email="unverified-start@example.com",
            password_hash="test-only", is_verified=False,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, auth_context["settings"], user.id)
        session.commit()
        user_id = user.id
    headers = {"Authorization": "Bearer " + token}
    response = auth_context["client"].post(
        "/api/v1/analysis-drafts/00000000-0000-0000-0000-000000000001/start",
        headers=headers, json={"expected_revision": 1},
    )
    assert response.status_code == 401
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisJob)) is None


def test_start_consumes_draft_and_preserves_complete_snapshot(auth_context: dict) -> None:
    user_id, headers = make_user(auth_context, "start-success@example.com")
    config = full_configuration(
        sources={"youtube_required": True, "news_rss_required": True, "wikipedia_background_context": True},
        analyses={"sentiment_enabled": True, "engagement_enabled": True, "optional_analyses": [
            "trend_analysis", "multilingual_sentiment_analysis",
        ]},
    )
    created = create_draft(auth_context, headers, sources=config["sources"], analyses=config["analyses"])
    response = start_draft(auth_context, headers, created)
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["status"] == "pending"
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        jobs = list(session.scalars(select(AnalysisJob)))
        assert draft.consumed_at is not None
        assert len(jobs) == 1
        job = jobs[0]
        assert job.id == UUID(data["job_id"])
        assert job.user_id == user_id
        assert job.status == "pending"
        assert job.configuration_snapshot == created["configuration"]
        assert job.configuration_snapshot["sources"]["wikipedia_background_context"] is True
        assert job.configuration_snapshot["analyses"]["optional_analyses"] == [
            "trend_analysis", "multilingual_sentiment_analysis",
        ]
        assert job.configuration_snapshot["youtube_sampling"] == config["youtube_sampling"]
        assert job.configuration_snapshot["interpretation"]["interpretation_version"] == INTERPRETATION_VERSION


def test_start_rejects_legacy_interpretation_without_consuming_draft(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "legacy-draft@example.com")
    created = create_draft(auth_context, headers)
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        draft.interpretation_version = "6.1"
        confirmed = dict(draft.confirmed_interpretation_snapshot)
        confirmed["interpretation_version"] = "6.1"
        draft.confirmed_interpretation_snapshot = confirmed
        configuration = dict(draft.configuration_snapshot)
        interpretation_snapshot = dict(configuration["interpretation"])
        interpretation_snapshot["interpretation_version"] = "6.1"
        configuration["interpretation"] = interpretation_snapshot
        draft.configuration_snapshot = configuration
        session.commit()

    response = start_draft(auth_context, headers, created)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "interpretation_version_unsupported"
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        assert draft.consumed_at is None
        assert session.scalar(select(AnalysisJob)) is None


def test_spacex_confirmed_subject_survives_draft_job_and_worker_input(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "spacex-snapshot@example.com")
    client = auth_context["client"]
    understood = client.post(
        "/api/v1/query-understanding", headers=headers, json={"query": "SpaceX owner"}
    )
    assert understood.status_code == 200, understood.text
    interpretation_data = understood.json()["data"]
    subject = interpretation_data["subjects"][0]
    assert (subject["name"], subject["subject_type"]) == ("SpaceX", "company_or_brand")
    assert subject["aliases"] == ["Space X"]
    assert subject["context"] is None

    confirmation = client.post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": interpretation_data["original_query"],
            "intent": "company_reputation",
            "subjects": interpretation_data["subjects"],
            "context": interpretation_data["context"],
            "aspects": interpretation_data["aspects"],
            "time_period": interpretation_data["time_period"],
            "interpretation_version": interpretation_data["interpretation_version"],
        },
    )
    assert confirmation.status_code == 200, confirmation.text
    confirmed = confirmation.json()["data"]["confirmed_interpretation"]
    confirmed_snapshot = {
        key: confirmed[key]
        for key in (
            "original_query", "intent", "subjects", "comparison_relationships",
            "context", "aspects", "time_period", "interpretation_version",
        )
    }
    draft = create_draft(auth_context, headers, interpretation=confirmed_snapshot)
    assert draft["configuration"]["interpretation"] == confirmed_snapshot
    started = start_draft(auth_context, headers, draft)
    assert started.status_code == 202, started.text

    class SnapshotCollector:
        def __init__(self, source):
            self.source = source
            self.received = None

        def collect(self, config):
            self.received = config
            return SourceOutcome(self.source, SourceOutcomeStatus.SUCCESS)

    youtube = SnapshotCollector(CollectionSource.YOUTUBE)
    news = SnapshotCollector(CollectionSource.NEWS_RSS)
    with auth_context["sessions"]() as session:
        claimed = AnalysisJobRepository(session).claim_next()
    assert claimed is not None
    result = CollectionAnalysisProcessor(
        auth_context["settings"], youtube_collector=youtube, news_rss_collector=news
    ).process(claimed)
    assert youtube.received == news.received == draft["configuration"]
    saved_subject = news.received["interpretation"]["subjects"][0]
    assert saved_subject["name"] == "SpaceX"
    assert saved_subject["subject_type"] == "company_or_brand"
    assert saved_subject["aliases"] == ["Space X"]
    assert saved_subject["context"] is None
    assert "owner" in news.received["interpretation"]["original_query"].casefold()
    assert result.source_outcomes[CollectionSource.YOUTUBE].records_seen == 0


@pytest.mark.parametrize(
    ("state", "status_code"), [("expired", 410), ("consumed", 409)]
)
def test_start_rejects_expired_or_consumed_draft(auth_context: dict, state: str, status_code: int) -> None:
    _, headers = make_user(auth_context, f"start-{state}@example.com")
    draft_data = create_draft(auth_context, headers)
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(draft_data["id"]))
        now = datetime.now(timezone.utc)
        if state == "expired":
            draft.created_at = now - timedelta(minutes=16)
            draft.expires_at = now - timedelta(seconds=1)
        else:
            draft.consumed_at = now
        session.commit()
    response = start_draft(auth_context, headers, draft_data)
    assert response.status_code == status_code
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisJob)) is None


def test_start_rejects_non_owner_and_stale_revision(auth_context: dict) -> None:
    _, owner_headers = make_user(auth_context, "start-owner@example.com")
    _, other_headers = make_user(auth_context, "start-other@example.com")
    draft = create_draft(auth_context, owner_headers)
    assert start_draft(auth_context, other_headers, draft).status_code == 404
    assert start_draft(auth_context, owner_headers, draft, revision=2).status_code == 409
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisJob)) is None


def test_draft_expiring_during_validation_is_not_consumed_or_started(
    auth_context: dict, monkeypatch
) -> None:
    _, headers = make_user(auth_context, "start-expiry-boundary@example.com")
    draft = create_draft(auth_context, headers)
    base = datetime.now(timezone.utc)
    expires_at = base + timedelta(seconds=1)
    with auth_context["sessions"]() as session:
        stored = session.get(AnalysisDraft, UUID(draft["id"]))
        stored.expires_at = expires_at
        session.commit()

    instants = iter((base, base + timedelta(seconds=2), base + timedelta(seconds=2)))
    monkeypatch.setattr(analysis_drafts_module, "utc_now", lambda: next(instants))
    response = start_draft(auth_context, headers, draft)
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "analysis_draft_expired"
    with auth_context["sessions"]() as session:
        assert session.get(AnalysisDraft, UUID(draft["id"])).consumed_at is None
        assert session.scalar(select(AnalysisJob)) is None


def test_start_then_update_with_old_revision_is_rejected(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "start-before-update@example.com")
    draft = create_draft(auth_context, headers)
    started = start_draft(auth_context, headers, draft)
    assert started.status_code == 202
    updated = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{draft['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": full_configuration()},
    )
    assert updated.status_code == 409
    with auth_context["sessions"]() as session:
        assert len(list(session.scalars(select(AnalysisJob)))) == 1


def test_overlapping_start_calls_create_at_most_one_job(
    auth_context: dict, tmp_path, monkeypatch
) -> None:
    from app.repositories.analysis_drafts import AnalysisDraftRepository

    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'overlap-start.sqlite'}",
        connect_args={"timeout": 10},
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as session:
        user = User(name="Concurrent", email="overlap-start@example.com", password_hash="test", is_verified=True)
        session.add(user)
        session.flush()
        configuration = full_configuration()
        stored = AnalysisDraft(
            user_id=user.id,
            original_query=configuration["interpretation"]["original_query"],
            confirmed_interpretation_snapshot=configuration["interpretation"],
            configuration_snapshot=configuration,
            interpretation_version=configuration["interpretation"]["interpretation_version"],
            draft_revision=1,
            created_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
        )
        session.add(stored)
        session.commit()
        user_id, draft_id = user.id, stored.id

    barrier = Barrier(2)
    original_consume = AnalysisDraftRepository.consume_for_start

    def synchronized_consume(repository, **kwargs):
        barrier.wait(timeout=5)
        return original_consume(repository, **kwargs)

    monkeypatch.setattr(AnalysisDraftRepository, "consume_for_start", synchronized_consume)

    def invoke_start():
        with sessions() as session:
            try:
                AnalysisDraftService(session, auth_context["settings"]).start(
                    user_id, draft_id, 1
                )
                return "started"
            except Exception as exc:
                return getattr(exc, "status_code", type(exc).__name__)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _index: invoke_start(), range(2)))
        assert outcomes.count("started") == 1
        assert 409 in outcomes
        with sessions() as session:
            assert len(list(session.scalars(select(AnalysisJob)))) == 1
            assert session.get(AnalysisDraft, draft_id).consumed_at is not None
    finally:
        engine.dispose()


def test_overlapping_update_and_start_cannot_both_win(
    auth_context: dict, tmp_path, monkeypatch
) -> None:
    from app.core.errors import ApiError
    from app.repositories.analysis_drafts import AnalysisDraftRepository
    from app.schemas.analyses import AnalysisDraftUpdateRequest, ConfirmedAnalysisConfiguration

    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'overlap-update-start.sqlite'}",
        connect_args={"timeout": 10},
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as session:
        user = User(name="Racing", email="overlap-update-start@example.com", password_hash="test", is_verified=True)
        session.add(user)
        session.flush()
        configuration = full_configuration()
        draft = AnalysisDraft(
            user_id=user.id,
            original_query=configuration["interpretation"]["original_query"],
            confirmed_interpretation_snapshot=configuration["interpretation"],
            configuration_snapshot=configuration,
            interpretation_version=configuration["interpretation"]["interpretation_version"],
            draft_revision=1,
            created_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
        )
        session.add_all([draft, UserSettings(user_id=user.id, preferences={})])
        session.commit()
        user_id, draft_id = user.id, draft.id

    barrier = Barrier(2)
    original_consume = AnalysisDraftRepository.consume_for_start
    original_update = AnalysisDraftRepository.update_for_revision

    def synchronized_consume(repository, **kwargs):
        barrier.wait(timeout=5)
        return original_consume(repository, **kwargs)

    def synchronized_update(repository, **kwargs):
        barrier.wait(timeout=5)
        return original_update(repository, **kwargs)

    monkeypatch.setattr(AnalysisDraftRepository, "consume_for_start", synchronized_consume)
    monkeypatch.setattr(AnalysisDraftRepository, "update_for_revision", synchronized_update)
    replacement = full_configuration(
        analyses={"sentiment_enabled": True, "engagement_enabled": True, "optional_analyses": ["trend_analysis"]}
    )
    request = AnalysisDraftUpdateRequest(
        expected_revision=1,
        configuration=ConfirmedAnalysisConfiguration.model_validate(replacement),
    )

    def invoke(operation: str):
        with sessions() as session:
            service = AnalysisDraftService(session, auth_context["settings"])
            try:
                if operation == "start":
                    service.start(user_id, draft_id, 1)
                else:
                    service.update(user_id, draft_id, request)
                return "success"
            except ApiError as exc:
                return exc.status_code
            except Exception as exc:
                return type(exc).__name__

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            start_future = pool.submit(invoke, "start")
            update_future = pool.submit(invoke, "update")
            outcomes = [start_future.result(), update_future.result()]
        assert outcomes.count("success") == 1
        assert outcomes.count(409) == 1
        with sessions() as session:
            stored = session.get(AnalysisDraft, draft_id)
            jobs = list(session.scalars(select(AnalysisJob)))
            assert (stored.consumed_at is not None) == (len(jobs) == 1)
    finally:
        engine.dispose()


def test_start_duplicate_and_update_start_races_are_fenced(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "start-race@example.com")
    draft = create_draft(auth_context, headers)
    first = start_draft(auth_context, headers, draft)
    second = start_draft(auth_context, headers, draft)
    assert first.status_code == 202
    assert second.status_code == 409
    with auth_context["sessions"]() as session:
        assert len(list(session.scalars(select(AnalysisJob)))) == 1

    _, update_headers = make_user(auth_context, "update-start-race@example.com")
    draft2 = create_draft(auth_context, update_headers)
    replacement = full_configuration(
        analyses={"sentiment_enabled": True, "engagement_enabled": True, "optional_analyses": ["trend_analysis"]}
    )
    updated = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{draft2['id']}", headers=update_headers,
        json={"expected_revision": 1, "configuration": replacement},
    )
    assert updated.status_code == 200
    assert start_draft(auth_context, update_headers, draft2, revision=1).status_code == 409
    assert start_draft(auth_context, update_headers, updated.json()["data"], revision=2).status_code == 202


def test_job_insert_failure_rolls_back_draft_consumption(auth_context: dict, monkeypatch) -> None:
    _, headers = make_user(auth_context, "start-rollback@example.com")
    draft = create_draft(auth_context, headers)
    original = AnalysisJobRepository.create_pending_from_draft

    def insert_then_fail(repository, **kwargs):
        original(repository, **kwargs)
        raise RuntimeError("simulated insert failure")

    monkeypatch.setattr(AnalysisJobRepository, "create_pending_from_draft", insert_then_fail)
    response = start_draft(auth_context, headers, draft)
    assert response.status_code == 500
    with auth_context["sessions"]() as session:
        stored = session.get(AnalysisDraft, UUID(draft["id"]))
        assert stored.consumed_at is None
        assert session.scalar(select(AnalysisJob)) is None


def test_worker_claims_started_draft_and_receives_saved_snapshot(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "started-worker@example.com")
    draft = create_draft(auth_context, headers)
    started = start_draft(auth_context, headers, draft)
    assert started.status_code == 202
    started_data = started.json()["data"]
    assert started_data["status"] == "pending"

    class SnapshotProcessor:
        received = None

        def process(self, job):
            self.received = job.configuration_snapshot
            return {"simulated": True}

    processor = SnapshotProcessor()
    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"], processor)
    assert worker.process_one() is True
    assert processor.received == draft["configuration"]
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, UUID(started_data["job_id"]))
        assert job.status == "completed"
        assert job.configuration_snapshot == draft["configuration"]


def test_started_youtube_job_reaches_worker_but_collection_stays_default_denied(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "youtube-deny-worker@example.com")
    draft = create_draft(auth_context, headers)
    started = start_draft(auth_context, headers, draft)
    assert started.status_code == 202

    class NeverRequestTransport:
        calls = 0

        def get_json(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("Default-denied YouTube must not make an API request.")

    class OfflineNewsCollector:
        def collect(self, _configuration):
            return SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE, ())

    transport = NeverRequestTransport()
    youtube = YouTubeVideoMetadataCollector(auth_context["settings"], transport)
    processor = CollectionAnalysisProcessor(
        auth_context["settings"], youtube_collector=youtube,
        news_rss_collector=OfflineNewsCollector(),
    )
    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"], processor)
    assert worker.process_one() is True
    assert transport.calls == 0
    job_id = started.json()["data"]["job_id"]
    result = auth_context["client"].get(
        f"/api/v1/analyses/{job_id}/result", headers=headers
    )
    assert result.status_code == 200
    result_data = result.json()["data"]["result_data"]
    blocked = [item for item in result_data["analysis_results"]
               if item["result_type"] == "youtube_policy_blocked"]
    assert blocked


def test_create_draft_returns_complete_configuration_and_creates_no_job(
    auth_context: dict,
) -> None:
    user_id, headers = make_user(auth_context, "draft-create@example.com")
    before = datetime.now(timezone.utc)
    result = create_draft(
        auth_context,
        headers,
        sources={"wikipedia_background_context": True},
        analyses={
            "sentiment_enabled": True,
            "engagement_enabled": True,
            "optional_analyses": ["topic_analysis", "trend_analysis"],
        },
    )
    after = datetime.now(timezone.utc)
    assert result["revision"] == 1
    assert result["configuration"]["sources"] == {
        "youtube_required": True,
        "news_rss_required": True,
        "wikipedia_background_context": True,
    }
    assert result["configuration"]["analyses"]["sentiment_enabled"] is True
    assert result["configuration"]["analyses"]["engagement_enabled"] is True
    assert result["configuration"]["interpretation"]["subjects"][1]["context"] == "camera quality"
    assert result["configuration"]["interpretation"]["interpretation_version"] == INTERPRETATION_VERSION
    created_at = datetime.fromisoformat(result["created_at"])
    expires_at = datetime.fromisoformat(result["expires_at"])
    assert before <= created_at <= after
    assert expires_at - created_at == timedelta(minutes=15)
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(result["id"]))
        assert draft is not None
        assert draft.user_id == user_id
        assert draft.draft_revision == 1
        assert draft.consumed_at is None
        assert draft.interpretation_version == INTERPRETATION_VERSION
        assert draft.confirmed_interpretation_snapshot["interpretation_version"] == INTERPRETATION_VERSION
        assert draft.configuration_snapshot["interpretation"]["interpretation_version"] == INTERPRETATION_VERSION
        assert session.scalar(select(AnalysisJob)) is None


def test_create_draft_rejects_unsupported_interpretation_version_without_persisting(
    auth_context: dict,
) -> None:
    _, headers = make_user(auth_context, "unsupported-version@example.com")
    configuration = full_configuration()
    configuration["interpretation"]["interpretation_version"] = "future-client-version"
    response = auth_context["client"].post(
        "/api/v1/analysis-drafts",
        headers=headers,
        json={"configuration": configuration},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "interpretation_version_unsupported"
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisDraft)) is None
        assert session.scalar(select(AnalysisJob)) is None


def test_draft_routes_require_authentication(auth_context: dict) -> None:
    client = auth_context["client"]
    draft_id = "00000000-0000-0000-0000-000000000001"
    body = {"configuration": full_configuration()}
    update = {"expected_revision": 1, "configuration": full_configuration()}
    assert client.post("/api/v1/analysis-drafts", json=body).status_code == 401
    assert client.get(f"/api/v1/analysis-drafts/{draft_id}").status_code == 401
    assert client.put(f"/api/v1/analysis-drafts/{draft_id}", json=update).status_code == 401


def test_draft_routes_reject_a_valid_token_for_an_unverified_user(
    auth_context: dict,
) -> None:
    with auth_context["sessions"]() as session:
        user = User(
            name="Unverified Draft User",
            email="unverified-draft@example.com",
            password_hash="test-only",
            is_verified=False,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, auth_context["settings"], user.id)
        session.commit()
        user_id = user.id
    headers = {
        "Authorization": "Bearer " + token
    }
    client = auth_context["client"]
    create = client.post(
        "/api/v1/analysis-drafts",
        headers=headers,
        json={"configuration": full_configuration()},
    )
    retrieve = client.get(
        "/api/v1/analysis-drafts/00000000-0000-0000-0000-000000000001",
        headers=headers,
    )
    update = client.put(
        "/api/v1/analysis-drafts/00000000-0000-0000-0000-000000000001",
        headers=headers,
        json={"expected_revision": 1, "configuration": full_configuration()},
    )
    assert [create.status_code, retrieve.status_code, update.status_code] == [
        401,
        401,
        401,
    ]
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisDraft)) is None
        assert session.scalar(select(AnalysisJob)) is None


def test_get_draft_is_owner_scoped_and_returns_full_review_configuration(
    auth_context: dict,
) -> None:
    _, owner_headers = make_user(auth_context, "draft-owner-api@example.com")
    _, other_headers = make_user(auth_context, "draft-other-api@example.com")
    created = create_draft(auth_context, owner_headers)
    owned = auth_context["client"].get(
        f"/api/v1/analysis-drafts/{created['id']}", headers=owner_headers
    )
    non_owned = auth_context["client"].get(
        f"/api/v1/analysis-drafts/{created['id']}", headers=other_headers
    )
    missing = auth_context["client"].get(
        "/api/v1/analysis-drafts/00000000-0000-0000-0000-000000000001",
        headers=owner_headers,
    )
    assert owned.status_code == 200
    assert owned.json()["data"]["configuration"] == created["configuration"]
    assert owned.json()["data"]["revision"] == 1
    assert non_owned.status_code == missing.status_code == 404


@pytest.mark.parametrize(
    ("state", "expected_status", "expected_code"),
    [
        ("expired", 410, "analysis_draft_expired"),
        ("consumed", 409, "analysis_draft_consumed"),
    ],
)
def test_get_rejects_expired_and_consumed_drafts(
    auth_context: dict, state: str, expected_status: int, expected_code: str
) -> None:
    _, headers = make_user(auth_context, f"{state}-draft@example.com")
    created = create_draft(auth_context, headers)
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        assert draft is not None
        now = datetime.now(timezone.utc)
        if state == "expired":
            draft.created_at = now - timedelta(minutes=16)
            draft.expires_at = now - timedelta(seconds=1)
        else:
            draft.consumed_at = now
        session.commit()
    response = auth_context["client"].get(
        f"/api/v1/analysis-drafts/{created['id']}", headers=headers
    )
    assert response.status_code == expected_status
    assert response.json()["error"]["code"] == expected_code


@pytest.mark.parametrize(
    "configuration",
    [
        {"sources": {"youtube_required": False}},
        {"sources": {"news_rss_required": False}},
        {"sources": {"selected_sources": ["youtube", "news_rss"]}},
        {"youtube_sampling": {"selected_sources": ["youtube", "wikipedia"]}},
        {"analyses": {"optional_analyses": ["keyword_extraction"]}},
        {"analyses": {"optional_analyses": ["emotion_analysis"]}},
        {"analyses": {"optional_analyses": ["text_similarity"]}},
    ],
)
def test_create_rejects_unsupported_sources_and_analyses(
    auth_context: dict, configuration: dict
) -> None:
    _, headers = make_user(auth_context, "invalid-draft-config@example.com")
    response = auth_context["client"].post(
        "/api/v1/analysis-drafts",
        headers=headers,
        json={"configuration": full_configuration(**configuration)},
    )
    assert response.status_code == 422
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisDraft)) is None
        assert session.scalar(select(AnalysisJob)) is None


def test_create_rejects_client_control_of_draft_metadata(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "metadata-draft@example.com")
    for field, value in (
        ("owner_id", "00000000-0000-0000-0000-000000000001"),
        ("expires_at", "2099-01-01T00:00:00Z"),
        ("consumed_at", None),
        ("draft_revision", 99),
    ):
        configuration = full_configuration(**{field: value})
        response = auth_context["client"].post(
            "/api/v1/analysis-drafts",
            headers=headers,
            json={"configuration": configuration},
        )
        assert response.status_code == 422


def test_create_uses_settings_sampling_defaults_and_enforces_limits(
    auth_context: dict,
) -> None:
    user_id, headers = make_user(auth_context, "sampling-draft@example.com")
    with auth_context["sessions"]() as session:
        session.add(
            UserSettings(
                user_id=user_id,
                preferences={
                    "youtube_sampling": {
                        "max_relevant_videos": 4,
                        "comments_per_video": 50,
                        "max_target_comments": 200,
                    }
                },
            )
        )
        session.commit()
    configuration = full_configuration()
    configuration.pop("youtube_sampling")
    created = auth_context["client"].post(
        "/api/v1/analysis-drafts",
        headers=headers,
        json={"configuration": configuration},
    )
    assert created.status_code == 201, created.text
    assert created.json()["data"]["configuration"]["youtube_sampling"] == {
        "max_relevant_videos": 4,
        "comments_per_video": 50,
        "max_target_comments": 200,
    }

    configuration["youtube_sampling"] = {
        "max_relevant_videos": 21,
        "comments_per_video": 100,
        "max_target_comments": 500,
    }
    rejected = auth_context["client"].post(
        "/api/v1/analysis-drafts",
        headers=headers,
        json={"configuration": configuration},
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "sampling_limit_exceeded"


def test_analysis_preferences_seed_confirmation_and_do_not_change_after_draft(
    auth_context: dict,
) -> None:
    user_id, headers = make_user(auth_context, "analysis-preference-snapshot@example.com")
    preference_payload = {
        "analysis": {
            "sentiment_enabled": False,
            "engagement_enabled": True,
            "optional_techniques": {
                "topic_identification": True,
                "aspect_based_sentiment": True,
                "trend_analysis": True,
            },
        }
    }
    saved = auth_context["client"].put(
        "/api/v1/users/me/settings", headers=headers, json=preference_payload
    )
    assert saved.status_code == 200, saved.text

    configuration = full_configuration()
    configuration.pop("analyses")
    created = auth_context["client"].post(
        "/api/v1/analysis-drafts", headers=headers,
        json={"configuration": configuration},
    )
    assert created.status_code == 201, created.text
    confirmed = created.json()["data"]["configuration"]["analyses"]
    assert confirmed == {
        "sentiment_enabled": False,
        "engagement_enabled": True,
        "optional_analyses": [
            "topic_analysis", "aspect_based_sentiment", "trend_analysis"
        ],
    }

    # Preference edits after draft review do not silently rewrite its selection.
    changed = auth_context["client"].put(
        "/api/v1/users/me/settings", headers=headers,
        json={"analysis": {"sentiment_enabled": True, "engagement_enabled": False}},
    )
    assert changed.status_code == 200, changed.text
    draft_data = created.json()["data"]
    started = start_draft(auth_context, headers, draft_data)
    assert started.status_code == 202, started.text
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, UUID(started.json()["data"]["job_id"]))
        assert job.configuration_snapshot["analyses"] == confirmed


def test_update_increments_revision_preserves_interpretation_and_expiry(
    auth_context: dict,
) -> None:
    _, headers = make_user(auth_context, "update-draft@example.com")
    created = create_draft(auth_context, headers)
    before = created["expires_at"]
    updated_configuration = full_configuration(
        sources={
            "youtube_required": True,
            "news_rss_required": True,
            "wikipedia_background_context": True,
        },
        analyses={
            "sentiment_enabled": True,
            "engagement_enabled": True,
            "optional_analyses": ["aspect_based_sentiment"],
        },
        youtube_sampling={
            "max_relevant_videos": 4,
            "comments_per_video": 50,
            "max_target_comments": 200,
        },
    )
    response = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": updated_configuration},
    )
    assert response.status_code == 200, response.text
    updated = response.json()["data"]
    assert updated["revision"] == 2
    assert updated["expires_at"] == before
    assert updated["configuration"]["interpretation"] == created["configuration"]["interpretation"]
    assert updated["configuration"]["sources"]["wikipedia_background_context"] is True
    assert updated["configuration"]["analyses"]["optional_analyses"] == [
        "aspect_based_sentiment"
    ]
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisJob)) is None


def test_update_rejects_stale_revision_without_overwriting_newer_configuration(
    auth_context: dict,
) -> None:
    _, headers = make_user(auth_context, "stale-update@example.com")
    created = create_draft(auth_context, headers)
    replacement = full_configuration(
        analyses={
            "sentiment_enabled": True,
            "engagement_enabled": True,
            "optional_analyses": ["trend_analysis"],
        }
    )
    first = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": replacement},
    )
    second = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": full_configuration()},
    )
    assert first.status_code == 200
    assert second.status_code == 409
    current = auth_context["client"].get(
        f"/api/v1/analysis-drafts/{created['id']}", headers=headers
    ).json()["data"]
    assert current["revision"] == 2
    assert current["configuration"]["analyses"]["optional_analyses"] == ["trend_analysis"]


def test_update_rejects_interpretation_version_change(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "immutable-version@example.com")
    created = create_draft(auth_context, headers)
    changed = full_configuration()
    changed["interpretation"]["interpretation_version"] = "different-version"
    response = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": changed},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "interpretation_immutable"
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        assert draft.draft_revision == 1
        assert draft.interpretation_version == INTERPRETATION_VERSION
        assert session.scalar(select(AnalysisJob)) is None


def test_update_requires_complete_configuration_and_immutable_interpretation(
    auth_context: dict,
) -> None:
    _, headers = make_user(auth_context, "immutable-update@example.com")
    created = create_draft(auth_context, headers)
    partial = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={
            "expected_revision": 1,
            "configuration": {"interpretation": interpretation()},
        },
    )
    assert partial.status_code == 422

    changed = full_configuration()
    changed["interpretation"]["original_query"] = "Different query"
    response = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": changed},
    )
    assert response.status_code == 422
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        assert draft.draft_revision == 1
        assert draft.original_query == interpretation()["original_query"]
        assert session.scalar(select(AnalysisJob)) is None


@pytest.mark.parametrize("state", ["expired", "consumed"])
def test_update_rejects_expired_or_consumed_draft(
    auth_context: dict, state: str
) -> None:
    _, headers = make_user(auth_context, f"update-{state}@example.com")
    created = create_draft(auth_context, headers)
    with auth_context["sessions"]() as session:
        draft = session.get(AnalysisDraft, UUID(created["id"]))
        now = datetime.now(timezone.utc)
        if state == "expired":
            draft.created_at = now - timedelta(minutes=16)
            draft.expires_at = now - timedelta(seconds=1)
        else:
            draft.consumed_at = now
        session.commit()
    response = auth_context["client"].put(
        f"/api/v1/analysis-drafts/{created['id']}",
        headers=headers,
        json={"expected_revision": 1, "configuration": full_configuration()},
    )
    assert response.status_code in (409, 410)
    with auth_context["sessions"]() as session:
        assert session.scalar(select(AnalysisJob)) is None


def test_repository_rolls_back_a_failed_conditional_update(
    auth_context: dict, monkeypatch
) -> None:
    user_id, headers = make_user(auth_context, "rollback-draft@example.com")
    created = create_draft(auth_context, headers)
    session = auth_context["sessions"]()
    repository = AnalysisDraftRepository(session)

    def fail_commit():
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        repository.update_for_revision(
            draft_id=UUID(created["id"]),
            user_id=user_id,
            expected_revision=1,
            now=datetime.now(timezone.utc),
            configuration_snapshot=full_configuration(),
        )
    session.close()
    with auth_context["sessions"]() as verify_session:
        draft = verify_session.get(AnalysisDraft, UUID(created["id"]))
        assert draft is not None
        assert draft.draft_revision == 1
        assert draft.configuration_snapshot == created["configuration"]
