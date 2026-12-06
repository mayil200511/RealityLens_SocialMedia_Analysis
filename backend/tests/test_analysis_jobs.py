"""Authenticated analysis-job API tests on isolated SQLite databases."""

from uuid import UUID

import pytest
from sqlalchemy import select

from auth_test_support import attach_auth_session
from app.db.models.analysis_job import AnalysisJob
from app.query_understanding.engine import INTERPRETATION_VERSION
from app.db.models.analysis_result import AnalysisResult
from app.db.models.user import User
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.worker.service import AnalysisWorker
from app.worker.processor import SimulatedAnalysisProcessor


def make_user(context: dict, email: str) -> tuple[UUID, dict[str, str]]:
    with context["sessions"]() as session:
        user = User(
            name="Job Test User",
            email=email,
            password_hash="unused-test-hash",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, context["settings"], user.id)
        session.commit()
        user_id = user.id
    return user_id, {"Authorization": f"Bearer {token}"}


def create_job(context: dict, headers: dict[str, str], query: str = "public topic") -> dict:
    configuration = {
        "interpretation": {
            "original_query": query.strip(), "intent": "product_reviews",
            "subjects": [{"name": "topic", "subject_type": "topic", "context": None, "aspects": []}],
            "comparison_relationships": [], "context": None, "aspects": [],
            "time_period": None, "interpretation_version": INTERPRETATION_VERSION,
        }
    }
    draft = context["client"].post(
        "/api/v1/analysis-drafts", headers=headers, json={"configuration": configuration}
    )
    assert draft.status_code == 201, draft.text
    started = context["client"].post(
        f"/api/v1/analysis-drafts/{draft.json()['data']['id']}/start",
        headers=headers, json={"expected_revision": 1},
    )
    assert started.status_code == 202, started.text
    response = context["client"].get(
        f"/api/v1/analyses/{started.json()['data']['job_id']}", headers=headers
    )
    return response.json()["data"]


def create_pending_job(context: dict, user_id: UUID, query: str = "legacy topic") -> AnalysisJob:
    with context["sessions"]() as session:
        return AnalysisJobRepository(session).create(
            user_id=user_id, query=query, confirmed_query=None,
            source_config={"selected_sources": ["youtube"]},
            technique_config={"sentiment_enabled": True, "engagement_enabled": True},
        )


def test_create_analysis_job_requires_authentication(auth_context: dict) -> None:
    response = auth_context["client"].post(
        "/api/v1/analyses", json={"query": "topic", "selected_sources": ["youtube"]}
    )
    assert response.status_code == 401


def test_all_analysis_and_settings_routes_require_authentication(auth_context: dict) -> None:
    job_id = "00000000-0000-0000-0000-000000000001"
    client = auth_context["client"]
    assert client.get("/api/v1/analyses").status_code == 401
    assert client.get(f"/api/v1/analyses/{job_id}").status_code == 401
    assert client.get(f"/api/v1/analyses/{job_id}/result").status_code == 401
    assert client.get("/api/v1/users/me/settings").status_code == 401
    assert client.put("/api/v1/users/me/settings", json={}).status_code == 401


def test_create_and_retrieve_job_status(auth_context: dict) -> None:
    user_id, headers = make_user(auth_context, "jobs@example.com")
    created = create_job(auth_context, headers, "  clean energy  ")
    assert created["user_id"] == str(user_id)
    assert created["query"] == "clean energy"
    assert created["status"] == "pending"
    assert created["attempt_count"] == 0
    assert created["source_config"]["selected_sources"] == ["youtube", "news_rss"]
    assert created["configuration_snapshot"]["configuration_version"] == 1
    assert created["technique_config"]["sentiment_enabled"] is True
    assert created["technique_config"]["engagement_enabled"] is True

    response = auth_context["client"].get(
        f"/api/v1/analyses/{created['id']}", headers=headers
    )
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "pending"


def test_job_history_is_scoped_to_each_user(auth_context: dict) -> None:
    _, first_headers = make_user(auth_context, "first@example.com")
    _, second_headers = make_user(auth_context, "second@example.com")
    create_job(auth_context, first_headers, "first one")
    create_job(auth_context, first_headers, "first two")
    create_job(auth_context, second_headers, "second one")

    first_list = auth_context["client"].get("/api/v1/analyses", headers=first_headers)
    second_list = auth_context["client"].get("/api/v1/analyses", headers=second_headers)
    assert len(first_list.json()["data"]["items"]) == 2
    assert len(second_list.json()["data"]["items"]) == 1
    assert {item["query"] for item in first_list.json()["data"]["items"]} == {
        "first one",
        "first two",
    }


def test_user_cannot_read_another_users_job(auth_context: dict) -> None:
    _, owner_headers = make_user(auth_context, "owner@example.com")
    _, other_headers = make_user(auth_context, "other@example.com")
    job = create_job(auth_context, owner_headers)

    response = auth_context["client"].get(
        f"/api/v1/analyses/{job['id']}", headers=other_headers
    )
    assert response.status_code == 404


def test_simulated_job_completes_and_result_is_retrievable(auth_context: dict) -> None:
    user_id, headers = make_user(auth_context, "result@example.com")
    job = create_pending_job(auth_context, user_id)

    response = auth_context["client"].get(
        f"/api/v1/analyses/{job.id}/result", headers=headers
    )
    assert response.status_code == 409

    worker = AnalysisWorker(
        auth_context["sessions"], auth_context["settings"], SimulatedAnalysisProcessor()
    )
    assert worker.process_one() is True
    assert worker.process_one() is False

    result_response = auth_context["client"].get(
        f"/api/v1/analyses/{job.id}/result", headers=headers
    )
    assert result_response.status_code == 200
    result = result_response.json()["data"]
    assert result["job_id"] == str(job.id)
    assert result["result_data"]["simulated"] is True
    assert "No external sources were queried" in result["result_data"]["message"]
    with auth_context["sessions"]() as session:
        stored_job = session.get(AnalysisJob, job.id)
        assert stored_job.status == "completed"
        assert stored_job.started_at is not None
        assert stored_job.completed_at is not None
        assert len(list(session.scalars(select(AnalysisResult)))) == 1


def test_worker_claims_pending_job_and_records_attempt(auth_context: dict) -> None:
    user_id, _headers = make_user(auth_context, "claim@example.com")
    job = create_pending_job(auth_context, user_id)

    with auth_context["sessions"]() as session:
        claimed = AnalysisJobRepository(session).claim_next()
        assert claimed is not None
        assert claimed.id == job.id
        assert claimed.attempt_count == 1
        current = session.get(AnalysisJob, claimed.id)
        assert current.status == "running"
        assert AnalysisJobRepository(session).claim_next() is None


def test_analysis_result_is_not_visible_to_another_user(auth_context: dict) -> None:
    owner_id, owner_headers = make_user(auth_context, "result-owner@example.com")
    _, other_headers = make_user(auth_context, "result-other@example.com")
    job = create_pending_job(auth_context, owner_id)
    assert AnalysisWorker(auth_context["sessions"], auth_context["settings"]).process_one()

    response = auth_context["client"].get(
        f"/api/v1/analyses/{job.id}/result", headers=other_headers
    )
    assert response.status_code == 404


def test_direct_analysis_creation_bypass_is_rejected(auth_context: dict) -> None:
    _, headers = make_user(auth_context, "invalid-source@example.com")
    response = auth_context["client"].post(
        "/api/v1/analyses",
        headers=headers,
        json={"query": "topic", "selected_sources": ["youtube"]},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "analysis_draft_required"
